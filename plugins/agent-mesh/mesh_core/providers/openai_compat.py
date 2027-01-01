"""
OpenAI-compatible reasoning / chat API provider adapter.
"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any
from urllib.parse import urlparse

from ..security import is_loopback_host, validate_api_base, validate_conversation_id
from ..storage import (
    MODELS_FILE,
    TASK_REGISTRY,
    ActiveTaskHandle,
    StateLock,
    get_secret,
    load_json_file,
)
from .base import (
    ProviderAdapter,
    ProviderMeta,
    finalize_turn,
    prepare_turn_sync,
    read_local_session_summary,
    update_streaming_reply,
)

MAX_API_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB
_ERROR_PREFIXES = ("[Error] ", "[API Error] ", "[Codex Error] ", "[Instance Error] ", "[Interrupted] ")


def build_chat_completions_url(api_base: str) -> str:
    base = validate_api_base(api_base).rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1") or base.endswith("/v1beta") or base.endswith("/v2"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _extract_message_text(raw: Any) -> str:
    """Normalize OpenAI content whether returned as a string or multimodal content-part list."""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content") or ""
                if isinstance(txt, str):
                    parts.append(txt)
        return "".join(parts)
    if raw is None:
        return ""
    return str(raw)


def _extract_reasoning_text(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in ("reasoning_content", "reasoning", "thinking"):
        val = obj.get(key)
        if isinstance(val, str) and val:
            return val
    return ""


def _is_skipped_history_turn(turn: dict[str, Any]) -> bool:
    if turn.get("cancelled") or turn.get("is_error"):
        return True
    role = turn.get("role")
    if role not in ("user", "assistant"):
        return True
    content = str(turn.get("content") or "")
    if role == "assistant" and content.startswith(_ERROR_PREFIXES):
        return True
    return False


def resolve_model_runtime(collab: dict[str, Any], proj_key: str) -> dict[str, str]:
    mref = str(collab.get("model_ref") or "").strip()
    if mref:
        with StateLock():
            models_map = load_json_file(MODELS_FILE)
        mcfg = models_map.get(mref)
        if not isinstance(mcfg, dict) or not mcfg:
            raise RuntimeError(
                f"Configured model '{mref}' was deleted or not found. Rebind the collaborator in Model Settings."
            )
        return {
            "api_base": str(mcfg.get("api_base") or "").strip(),
            "model_id": str(mcfg.get("model_id") or "").strip(),
            "thinking_level": str(mcfg.get("thinking_level") or "").strip(),
            "system_prompt": str(mcfg.get("system_prompt") or "").strip(),
            "api_key": get_secret(f"model:{mref}"),
        }
    return {
        "api_base": str(collab.get("api_base") or "").strip(),
        "model_id": str(collab.get("model_id") or "").strip(),
        "thinking_level": str(collab.get("thinking_level") or "").strip(),
        "system_prompt": str(collab.get("system_prompt") or "").strip(),
        "api_key": get_secret(proj_key),
    }


def _close_connection_now(conn: http.client.HTTPConnection) -> None:
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
    try:
        conn.close()
    except Exception:
        pass


def _make_cancellable_opener(
    handle: ActiveTaskHandle,
    bypass_proxy: bool,
) -> tuple[urllib.request.OpenerDirector, list[Any], threading.Lock]:
    """
    Build a urllib opener whose underlying HTTP/HTTPS connections are tracked before
    connect() so task cancellation can shut down the TCP socket immediately even while
    waiting for response headers (TTFB), while keeping native system proxy and TLS behavior.
    """
    conn_lock = threading.Lock()
    active_conns: set[http.client.HTTPConnection] = set()
    active_resps: list[Any] = []

    def _abort() -> None:
        with conn_lock:
            conns = list(active_conns)
            resps = list(active_resps)
        for conn in conns:
            _close_connection_now(conn)
        for resp in resps:
            try:
                resp.close()
            except Exception:
                pass

    handle.add_cancel_hook(_abort)

    class _TrackedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            if handle.cancel_event.is_set():
                raise InterruptedError("cancelled")
            with conn_lock:
                active_conns.add(self)
            try:
                super().connect()
            except BaseException:
                with conn_lock:
                    active_conns.discard(self)
                raise
            if handle.cancel_event.is_set():
                with conn_lock:
                    active_conns.discard(self)
                _close_connection_now(self)
                raise InterruptedError("cancelled")

        def close(self) -> None:
            with conn_lock:
                active_conns.discard(self)
            super().close()

    class _TrackedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            if handle.cancel_event.is_set():
                raise InterruptedError("cancelled")
            with conn_lock:
                active_conns.add(self)
            try:
                super().connect()
            except BaseException:
                with conn_lock:
                    active_conns.discard(self)
                raise
            if handle.cancel_event.is_set():
                with conn_lock:
                    active_conns.discard(self)
                _close_connection_now(self)
                raise InterruptedError("cancelled")

        def close(self) -> None:
            with conn_lock:
                active_conns.discard(self)
            super().close()

    class _TrackedHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req: urllib.request.Request) -> Any:
            return self.do_open(_TrackedHTTPConnection, req)

    class _TrackedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> Any:
            return self.do_open(_TrackedHTTPSConnection, req, context=self._context)

    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                "HTTP redirects are disabled for API endpoints",
                headers,
                None,
            )

    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler({}) if bypass_proxy else urllib.request.ProxyHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        _NoRedirectHandler(),
        _TrackedHTTPHandler(),
        _TrackedHTTPSHandler(),
    ):
        opener.add_handler(handler)
    return opener, active_resps, conn_lock


def _parse_sse_response(
    resp: Any,
    handle: ActiveTaskHandle | None = None,
    on_progress: Any = None,
) -> dict[str, Any]:
    reply_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    last_emit = time.monotonic()
    total_bytes = 0

    while True:
        if handle and handle.cancel_event.is_set():
            raise InterruptedError("cancelled")
        raw_line = resp.readline()
        if not raw_line:
            break
        total_bytes += len(raw_line)
        if total_bytes > MAX_API_RESPONSE_BYTES:
            raise RuntimeError("Streaming API response exceeded size limit")
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            evt = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(evt, dict) and evt.get("error"):
            err_obj = evt["error"]
            raise RuntimeError(str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj))
        choices = evt.get("choices") or [] if isinstance(evt, dict) else []
        if not choices or not isinstance(choices[0], dict):
            continue
        delta = choices[0].get("delta") or choices[0].get("message") or {}
        if not isinstance(delta, dict):
            continue
        txt = _extract_message_text(delta.get("content"))
        rtxt = _extract_reasoning_text(delta)
        if txt:
            reply_chunks.append(txt)
        if rtxt:
            reasoning_chunks.append(rtxt)
        if on_progress and (txt or rtxt):
            now = time.monotonic()
            if now - last_emit >= 0.45:
                last_emit = now
                on_progress("".join(reply_chunks), "".join(reasoning_chunks))

    return {
        "choices": [
            {
                "message": {
                    "content": "".join(reply_chunks),
                    "reasoning_content": "".join(reasoning_chunks),
                }
            }
        ]
    }


def _read_chat_response(
    resp: Any,
    handle: ActiveTaskHandle | None = None,
    on_progress: Any = None,
) -> dict[str, Any]:
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/event-stream" in ctype:
        return _parse_sse_response(resp, handle=handle, on_progress=on_progress)
    raw = resp.read(MAX_API_RESPONSE_BYTES + 1)
    if len(raw) > MAX_API_RESPONSE_BYTES:
        raise RuntimeError("API response exceeded maximum allowed size")
    text = raw.decode("utf-8", errors="replace")
    stripped = text.lstrip()
    if stripped.startswith("data:"):
        # Handle gateways that omit text/event-stream header while emitting SSE.
        lines = text.splitlines()
        reply_chunks: list[str] = []
        reasoning_chunks: list[str] = []
        for line in lines:
            s = line.strip()
            if not s.startswith("data:"):
                continue
            payload = s[5:].strip()
            if payload == "[DONE]":
                break
            try:
                evt = json.loads(payload)
            except json.JSONDecodeError:
                continue
            choices = evt.get("choices") or [] if isinstance(evt, dict) else []
            if choices and isinstance(choices[0], dict):
                delta = choices[0].get("delta") or choices[0].get("message") or {}
                txt = _extract_message_text(delta.get("content"))
                rtxt = _extract_reasoning_text(delta)
                if txt:
                    reply_chunks.append(txt)
                if rtxt:
                    reasoning_chunks.append(rtxt)
        return {"choices": [{"message": {"content": "".join(reply_chunks), "reasoning_content": "".join(reasoning_chunks)}}]}
    parsed = json.loads(text)
    return parsed if isinstance(parsed, dict) else {}


def _run_openai_compat_turn(
    conversation_id: str,
    handle: ActiveTaskHandle,
    turns: list[dict[str, Any]],
    api_base: str,
    api_key: str,
    model: str,
    system_prompt: str,
    thinking_level: str = "",
) -> None:
    try:
        url = build_chat_completions_url(api_base)

        messages: list[dict[str, str]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt.strip()})
        for t in turns:
            if not _is_skipped_history_turn(t):
                messages.append({"role": t["role"], "content": _extract_message_text(t.get("content"))})

        payload: dict[str, Any] = {"model": model, "messages": messages, "stream": True}
        valid_effort = thinking_level.strip().lower()
        if valid_effort in ("minimal", "low", "medium", "high", "xhigh"):
            payload["reasoning_effort"] = valid_effort

        headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "text/event-stream, application/json"}
        if api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"

        parsed_host = (urlparse(url).hostname or "").lower()
        opener, active_resp, resp_lock = _make_cancellable_opener(
            handle,
            bypass_proxy=is_loopback_host(parsed_host),
        )

        def _on_progress(partial_txt: str, partial_reason: str) -> None:
            if not handle.cancel_event.is_set():
                update_streaming_reply(conversation_id, partial_txt, partial_reason)

        def _post(body_obj: dict[str, Any]) -> dict[str, Any]:
            if handle.cancel_event.is_set():
                raise InterruptedError("cancelled")
            req = urllib.request.Request(
                url,
                data=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            resp = opener.open(req, timeout=180)
            with resp_lock:
                active_resp.append(resp)
            try:
                return _read_chat_response(resp, handle=handle, on_progress=_on_progress)
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
                with resp_lock:
                    if resp in active_resp:
                        active_resp.remove(resp)

        reply_text = ""
        reasoning_text = ""
        error_msg: str | None = None
        try:
            try:
                obj = _post(payload)
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:500]
                if exc.code in (400, 422) and ("reasoning_effort" in payload or payload.get("stream")):
                    fb = dict(payload)
                    if "reasoning_effort" in fb:
                        fb.pop("reasoning_effort", None)
                    else:
                        fb["stream"] = False
                    try:
                        obj = _post(fb)
                    except urllib.error.HTTPError as exc2:
                        if exc2.code in (400, 422) and fb.get("stream"):
                            fb["stream"] = False
                            obj = _post(fb)
                        else:
                            raise RuntimeError(f"API HTTP {exc2.code}: {exc2.read().decode('utf-8', errors='replace')[:500]}") from exc2
                else:
                    raise RuntimeError(f"API HTTP {exc.code}: {err_body}") from exc
            choices = obj.get("choices") or []
            if choices and isinstance(choices[0], dict):
                msg = choices[0].get("message") or {}
                reply_text = _extract_message_text(msg.get("content")).strip()
                reasoning_text = _extract_reasoning_text(msg).strip()
            if not reply_text and reasoning_text:
                reply_text = reasoning_text
            if not reply_text:
                error_msg = f"Empty response from API: {json.dumps(obj, ensure_ascii=False)[:300]}"
        except InterruptedError:
            return
        except urllib.error.HTTPError as exc:
            error_msg = f"API HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')[:500]}"
        except Exception as exc:
            if handle.cancel_event.is_set():
                return
            error_msg = f"API request failed: {exc}"

        if handle.cancel_event.is_set():
            return

        finalize_turn(
            conversation_id,
            reply_text=reply_text,
            reasoning_text=reasoning_text,
            error_msg=error_msg,
            error_prefix="[API Error]",
        )
    except Exception as exc:
        if not handle.cancel_event.is_set():
            finalize_turn(conversation_id, error_msg=str(exc), error_prefix="[API Error]")
    finally:
        TASK_REGISTRY.unregister(conversation_id, handle)


def test_model_connection(
    api_base: str,
    api_key: str,
    model: str,
    thinking_level: str = "",
) -> dict[str, Any]:
    """Send a lightweight probe completion request to verify endpoint connectivity."""
    url = build_chat_completions_url(api_base)
    handle = ActiveTaskHandle("00000000-0000-4000-8000-000000000000")
    parsed_host = (urlparse(url).hostname or "").lower()
    opener, active_resp, resp_lock = _make_cancellable_opener(
        handle,
        bypass_proxy=is_loopback_host(parsed_host),
    )
    headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 16,
        "stream": False,
    }
    valid_effort = thinking_level.strip().lower()
    if valid_effort in ("minimal", "low", "medium", "high", "xhigh"):
        payload["reasoning_effort"] = valid_effort

    t0 = time.monotonic()

    def _probe(body_obj: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        resp = opener.open(req, timeout=15)
        with resp_lock:
            active_resp.append(resp)
        try:
            return _read_chat_response(resp)
        finally:
            try:
                resp.close()
            except Exception:
                pass
            with resp_lock:
                if resp in active_resp:
                    active_resp.remove(resp)

    try:
        try:
            obj = _probe(payload)
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 422) and "reasoning_effort" in payload:
                fb = dict(payload)
                fb.pop("reasoning_effort", None)
                obj = _probe(fb)
            else:
                raise
        latency_ms = int((time.monotonic() - t0) * 1000)
        choices = obj.get("choices") or []
        msg = choices[0].get("message") or {} if choices and isinstance(choices[0], dict) else {}
        preview = (_extract_message_text(msg.get("content")) or _extract_reasoning_text(msg)).strip()[:200]
        return {
            "ok": True,
            "latency_ms": latency_ms,
            "model_id": model,
            "reply_preview": preview or "(connected)",
            "error": None,
        }
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "model_id": model,
            "reply_preview": "",
            "error": f"HTTP {exc.code}: {err_body}",
        }
    except Exception as exc:
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "model_id": model,
            "reply_preview": "",
            "error": str(exc),
        }


class OpenAICompatAdapter(ProviderAdapter):
    meta = ProviderMeta(
        type_id="openai_compat",
        display_name="API Model",
        tag_class="api",
        uses_local_session=True,
        supports_cancel=True,
    )

    def normalize_collaborator(
        self,
        raw: dict[str, Any],
        project_workspace: str,
        models_map: dict[str, Any],
        instances: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        mref = str(raw.get("model_ref") or "").strip()
        mcfg = models_map.get(mref) if mref else None
        return {
            "id": str(raw.get("id") or (f"model:{mref}" if mref else "api")),
            "type": "openai_compat",
            "model_ref": mref,
            "label": str((mcfg or {}).get("name") or raw.get("label") or mref or raw.get("default_model") or "API"),
            "model_id": str((mcfg or {}).get("model_id") or raw.get("model_id") or raw.get("default_model") or ""),
            "api_base": str((mcfg or {}).get("api_base") or raw.get("api_base") or ""),
            "thinking_level": str((mcfg or {}).get("thinking_level") or raw.get("thinking_level") or ""),
        }

    def clean_collaborator_input(
        self,
        raw: dict[str, Any],
        idx: int,
        project_workspace: str,
    ) -> dict[str, Any] | None:
        mref = str(raw.get("model_ref") or "").strip()
        if not mref:
            return None
        return {
            "id": str(raw.get("id") or f"model:{mref}"),
            "type": "openai_compat",
            "model_ref": mref,
            "label": str(raw.get("label") or mref),
        }

    def start_conversation(
        self,
        proj: dict[str, Any],
        collab: dict[str, Any],
        prompt: str,
        title: str | None,
        project_dir: str | None,
        model: str | None,
        profile: str | None,
    ) -> dict[str, Any]:
        rt = resolve_model_runtime(collab, proj["key"])
        api_base = validate_api_base(rt["api_base"])
        chosen_model = str(model or rt["model_id"] or "").strip()
        if not chosen_model:
            raise RuntimeError("Model configuration missing model_id")
        conv_id = str(uuid.uuid4())
        conv_defaults = {
            "conversation_id": conv_id,
            "provider": "openai_compat",
            "project_key": proj["key"],
            "collaborator_id": collab["id"],
            "collaborator_label": collab.get("label") or chosen_model,
            "model_ref": collab.get("model_ref") or "",
            "project_id": "",
            "workspace_path": proj.get("workspace_path") or "",
            "api_base": api_base,
            "title": title or f"{proj['display_name']} · {collab.get('label') or chosen_model}",
            "model": chosen_model,
            "thinking_level": rt["thinking_level"],
        }
        handle, turns, _ = prepare_turn_sync(
            conv_id,
            prompt,
            initial_status="running",
            register_task=True,
            extra_conv_fields=conv_defaults,
            conv_defaults=conv_defaults,
        )

        threading.Thread(
            target=_run_openai_compat_turn,
            args=(conv_id, handle, turns, api_base, rt["api_key"], chosen_model, rt["system_prompt"], rt["thinking_level"]),
            daemon=True,
        ).start()
        return {
            "ok": True,
            "provider": "openai_compat",
            "mode": "api",
            "conversation_id": conv_id,
            "project_key": proj["key"],
            "collaborator_id": collab["id"],
            "collaborator_label": collab.get("label"),
            "project_id": "",
            "model": chosen_model,
            "brief_path": None,
            "stderr": "",
        }

    def send_followup(
        self,
        conversation_id: str,
        rec: dict[str, Any],
        message: str,
        title: str | None,
        project_dir: str | None,
    ) -> dict[str, Any]:
        cid = validate_conversation_id(conversation_id)
        collab_stub = {
            "model_ref": rec.get("model_ref") or "",
            "api_base": rec.get("api_base") or "",
            "model_id": rec.get("model") or "",
            "thinking_level": rec.get("thinking_level") or "",
        }
        rt = resolve_model_runtime(collab_stub, str(rec.get("project_key") or ""))
        api_base = validate_api_base(rt["api_base"])
        chosen_model = str(rt["model_id"] or rec.get("model") or "").strip()
        if not chosen_model:
            raise RuntimeError("API session missing model")
        handle, turns, pre_step = prepare_turn_sync(
            cid,
            message,
            initial_status="running",
            register_task=True,
            extra_conv_fields={
                "api_base": api_base,
                "model": chosen_model,
                "thinking_level": rt["thinking_level"],
            },
            conv_defaults=rec,
        )
        threading.Thread(
            target=_run_openai_compat_turn,
            args=(cid, handle, turns, api_base, rt["api_key"], chosen_model, rt["system_prompt"], rt["thinking_level"]),
            daemon=True,
        ).start()
        return {
            "ok": True,
            "provider": "openai_compat",
            "conversation_id": cid,
            "previous_step_index": pre_step,
            "brief_path": None,
            "stderr": "",
        }
