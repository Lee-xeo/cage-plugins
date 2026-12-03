"""Concurrent background task runner, progress tracker, and provider orchestration."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .providers.antigravity import detect_project_hook_configs
from .providers.base import AIProvider, ModelInfo, ProviderStatus, TaskHandle, TurnRequest
from .security import (
    MAX_OUTPUT_RETURN_CHARS,
    build_cli_env,
    is_full_access_allowed,
    is_provider_enabled,
    is_write_allowed,
    mask_proxy_config,
    resolve_effective_mode,
    resolve_prompt_input,
    sanitize_diagnostic,
    validate_effort,
    validate_identifier,
    validate_model_id,
)
from .store import StateStore, is_pid_alive, utc_now

MODEL_CACHE_TTL_SEC = 60.0
PROBE_CACHE_TTL_SEC = 15.0
MAX_LIVE_PREVIEW_CHARS = 12_000
MAX_ACTIVITY_LOG = 30
MAX_WAIT_SECONDS = 25


@dataclass
class TaskRecord:
    id: str
    session_id: str
    provider: str
    project_dir: str
    project_name: str
    prompt_preview: str
    mode: str
    model: str | None
    effort: str | None
    request_id: str | None
    fingerprint: str | None
    service_destination: str = ""
    provider_session_id: str | None = None
    status: str = "queued"  # queued | running | completed | failed | cancelling | cancelled
    phase: str = "queued"
    last_activity: str = "queued"
    started_at: float = field(default_factory=time.monotonic)
    created_at: str = field(default_factory=utc_now)
    changed_at: float = field(default_factory=time.monotonic)
    ended_at: float | None = None
    finished_at: str | None = None
    events_count: int = 0
    partial_text: str = ""
    answer: str | None = None
    error: str | None = None
    usage: dict[str, Any] | None = None
    activities: list[dict[str, Any]] = field(default_factory=list)
    handle: TaskHandle | None = None
    persistence_error: str | None = None
    _pending_finalization: dict[str, Any] | None = None

    def elapsed_ms(self) -> int:
        end = self.ended_at if self.ended_at is not None else time.monotonic()
        return max(0, int((end - self.started_at) * 1000))


class TaskRunner:
    """Coordinates provider discovery, async CLI execution, streaming progress, and cancellation."""

    def __init__(
        self,
        project_dir: str,
        store: StateStore,
        providers: dict[str, AIProvider],
    ) -> None:
        self.project_dir = str(Path(project_dir).resolve()) if project_dir else ""
        self.project_name = Path(self.project_dir).name if self.project_dir else ""
        self.store = store
        self.providers = providers
        self.runner_id = uuid.uuid4().hex

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._tasks: dict[str, TaskRecord] = {}
        self._request_index: dict[str, str] = {}
        self._model_cache: dict[str, tuple[float, list[dict[str, Any]], str | None]] = {}
        self._probe_cache: dict[str, tuple[float, ProviderStatus]] = {}
        self._closed = False
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=12,
            thread_name_prefix="ai-bridge-worker",
        )
        self._hydrate_saved_tasks()

    def _hydrate_saved_tasks(self) -> None:
        """Load historical completed tasks strictly belonging to this project."""
        self.store.cleanup_stale_session_locks()
        for snap in self.store.load_saved_tasks():
            tid = snap.get("id")
            if not isinstance(tid, str) or not tid:
                continue
            if self.project_dir and snap.get("project_dir") != self.project_dir:
                continue
            status = str(snap.get("status") or "completed")
            if status in ("queued", "running", "cancelling"):
                status = "cancelled"
            rec = TaskRecord(
                id=tid,
                session_id=str(snap.get("session_id") or ""),
                provider=str(snap.get("provider") or ""),
                project_dir=str(snap.get("project_dir") or self.project_dir),
                project_name=str(snap.get("project_name") or self.project_name),
                prompt_preview=str(snap.get("prompt_preview") or ""),
                mode=str(snap.get("mode") or "read-only"),
                model=snap.get("model"),
                effort=snap.get("effort"),
                request_id=None,
                fingerprint=None,
                service_destination=str(snap.get("service_destination") or ""),
                status=status,
                phase=str(snap.get("phase") or status),
                last_activity=str(snap.get("last_activity") or status),
                created_at=str(snap.get("created_at") or ""),
                finished_at=snap.get("finished_at"),
                events_count=int(snap.get("events_count") or 0),
                answer=snap.get("answer"),
                error=snap.get("error"),
                usage=snap.get("usage"),
                activities=list(snap.get("activities") or []),
            )
            elapsed_ms = int(snap.get("elapsed_ms") or 0)
            rec.started_at = time.monotonic() - (elapsed_ms / 1000.0)
            rec.ended_at = time.monotonic()
            self._tasks[tid] = rec

    def _get_provider(self, provider_id: str) -> AIProvider:
        pid = (provider_id or "").strip().lower()
        if pid in ("agy", "ag"):
            pid = "antigravity"
        if pid not in self.providers:
            raise ValueError(
                f"Unknown provider '{provider_id}'. Available: {', '.join(sorted(self.providers))}."
            )
        return self.providers[pid]

    def _bin_override(self, provider_id: str, policy: dict[str, Any]) -> str | None:
        pcfg = (policy.get("providers") or {}).get(provider_id) or {}
        val = pcfg.get("bin_path")
        return val if isinstance(val, str) and val.strip() else None

    def _probe_provider_cached(
        self,
        pid: str,
        provider: AIProvider,
        policy: dict[str, Any],
        cli_env: dict[str, str],
        refresh: bool = False,
    ) -> ProviderStatus:
        now = time.monotonic()
        if not refresh:
            with self._lock:
                cached = self._probe_cache.get(pid)
                if cached and now < cached[0]:
                    return cached[1]
        status = provider.probe(
            bin_override=self._bin_override(pid, policy),
            env=cli_env,
            project_dir=self.project_dir,
        )
        with self._lock:
            self._probe_cache[pid] = (time.monotonic() + PROBE_CACHE_TTL_SEC, status)
        return status

    # ---- Discovery ----
    def _collect_providers(
        self,
        include_host_paths: bool = False,
        refresh: bool = False,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        policy = self.store.get_policy()
        cli_env = build_cli_env(policy)
        statuses: list[dict[str, Any]] = []
        for pid, provider in self.providers.items():
            enabled = is_provider_enabled(pid, policy)
            allow_write = is_write_allowed(pid, policy)
            allow_full_access = is_full_access_allowed(pid, policy)
            max_mode = "full-access" if allow_full_access else ("workspace-write" if allow_write else "read-only")
            status = self._probe_provider_cached(pid, provider, policy, cli_env, refresh=refresh)
            mode_destinations = provider.destinations_by_mode(env=cli_env)
            entry: dict[str, Any] = {
                "id": pid,
                "display_name": provider.display_name,
                "enabled": enabled,
                "available": status.available,
                "binary_detected": bool(status.binary_path),
                "authenticated": status.authenticated,
                "account_summary": status.account_summary,
                "service_destination": mode_destinations.get(max_mode, provider.service_destination),
                "service_destinations": mode_destinations,
                "read_only_isolation": provider.read_only_isolation,
                "read_only_boundary": provider.read_only_boundary,
                "version": status.version,
                "error": sanitize_diagnostic(status.error, self.project_dir) if status.error else None,
                "allow_write": allow_write,
                "allow_full_access": allow_full_access,
                "max_mode": max_mode,
                "default_mode": "read-only",
                "requires_risk_ack": pid == "antigravity",
                "capabilities": list(provider.capabilities),
            }
            if pid == "antigravity":
                pcfg = (policy.get("providers") or {}).get(pid) or {}
                entry["risk_acknowledged"] = bool(pcfg.get("risk_acknowledged", False))
                entry["workspace_automation_blockers"] = (
                    detect_project_hook_configs(self.project_dir, env=cli_env) if self.project_dir else []
                )
            if include_host_paths and status.binary_path:
                entry["binary_path"] = sanitize_diagnostic(status.binary_path, self.project_dir)
            statuses.append(entry)
        return policy, statuses

    def list_providers(self, refresh: bool = False) -> dict[str, Any]:
        """Model-safe provider status summary (never leaks host user paths or credentials)."""
        policy, statuses = self._collect_providers(include_host_paths=False, refresh=refresh)
        return {
            "project_name": self.project_name,
            "global_allow_write": bool(policy.get("allow_write", False)),
            "global_allow_full_access": bool(policy.get("allow_full_access", False)),
            "proxy_enabled": bool((policy.get("proxy") or {}).get("enabled", False)),
            "max_concurrent": int(policy.get("max_concurrent", 4)),
            "providers": statuses,
        }

    def list_models(self, provider_id: str, refresh: bool = False) -> dict[str, Any]:
        provider = self._get_provider(provider_id)
        pid = provider.id
        policy = self.store.get_policy()
        if pid == "antigravity" and not is_provider_enabled(pid, policy):
            raise PermissionError(
                "Antigravity is disabled by default because invoking it via third-party automation "
                "does not comply with Google's policies. Please consider carefully and confirm the "
                "risk warning in the Local AI Bridge panel before enabling it."
            )
        now = time.monotonic()
        with self._lock:
            cached = self._model_cache.get(pid)
            if not refresh and cached and now < cached[0]:
                return {
                    "provider": pid,
                    "models": cached[1],
                    "cached": True,
                    **({"error": cached[2]} if cached[2] else {}),
                }
        cli_env = build_cli_env(policy)
        models_out: list[dict[str, Any]] = []
        err_msg: str | None = None
        try:
            models: list[ModelInfo] = provider.list_models(
                bin_override=self._bin_override(pid, policy),
                env=cli_env,
                project_dir=self.project_dir,
            )
            models_out = [m.to_dict() for m in models]
        except Exception as exc:
            err_msg = sanitize_diagnostic(str(exc), self.project_dir)

        with self._lock:
            self._model_cache[pid] = (time.monotonic() + MODEL_CACHE_TTL_SEC, models_out, err_msg)
        return {
            "provider": pid,
            "models": models_out,
            "cached": False,
            **({"error": err_msg} if err_msg else {}),
        }

    # ---- Execution ----
    def start_task(
        self,
        provider_id: str,
        prompt: str | None = None,
        prompt_file: str | None = None,
        session_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
        title: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.project_dir:
            raise RuntimeError("Open a shared project directory before running AI tasks.")

        provider = self._get_provider(provider_id)
        pid = provider.id
        policy = self.store.get_policy()
        if not is_provider_enabled(pid, policy):
            if pid == "antigravity":
                raise PermissionError(
                    "Antigravity is disabled by default because invoking it via third-party automation "
                    "does not comply with Google's policies. Please consider carefully and confirm the "
                    "risk warning in the Local AI Bridge panel before enabling it."
                )
            raise PermissionError(f"Provider '{pid}' is disabled in Local AI Bridge settings.")

        effective_mode = resolve_effective_mode(mode, pid, policy)
        resolved_prompt = resolve_prompt_input(prompt, prompt_file, self.project_dir)
        clean_model = validate_model_id(model)
        clean_effort = validate_effort(effort)
        clean_req_id = validate_identifier(request_id, "request_id") if request_id else None

        fingerprint = hashlib.sha256(
            json.dumps(
                [pid, session_id or "", resolved_prompt, clean_model or "", clean_effort or "", effective_mode],
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()

        with self._lock:
            if self._closed:
                raise RuntimeError("Service is shutting down.")
            if clean_req_id and clean_req_id in self._request_index:
                existing = self._tasks.get(self._request_index[clean_req_id])
                if existing and existing.project_dir == self.project_dir:
                    if existing.fingerprint != fingerprint:
                        raise ValueError("request_id was already used with different arguments.")
                    return self._format_task_for_caller(existing, include_next_check=True)

            active_count = sum(1 for t in self._tasks.values() if t.ended_at is None)
            max_conc = int(policy.get("max_concurrent", 4))
            if active_count >= max_conc:
                raise RuntimeError(
                    f"Concurrency limit reached ({active_count}/{max_conc} tasks running). "
                    "Wait for an active task to finish or cancel one."
                )

            cli_env = build_cli_env(policy)
            effective_destination = provider.describe_destination(effective_mode, env=cli_env)
            task_id = str(uuid.uuid4())
            turn_meta = {
                "mode": effective_mode,
                "model": clean_model,
                "effort": clean_effort,
                "service_destination": effective_destination,
            }

            provider_session_id: str | None = None
            if session_id:
                clean_sid = validate_identifier(session_id, "session_id")
                self._reconcile_pending_finalizations(session_id=clean_sid)
                active_in_sess = next(
                    (
                        t
                        for t in self._tasks.values()
                        if t.session_id == clean_sid
                        and t.ended_at is None
                        and (not self.project_dir or t.project_dir == self.project_dir)
                    ),
                    None,
                )
                if active_in_sess is not None:
                    raise RuntimeError(
                        f"Session '{clean_sid}' already has a turn in progress "
                        f"(task_id '{active_in_sess.id}', phase '{active_in_sess.phase}'). "
                        f"Wait for task '{active_in_sess.id}' to finish via ai_task_status "
                        "or cancel it before retrying your follow-up."
                    )
                pending_in_sess = next(
                    (
                        t
                        for t in self._tasks.values()
                        if t.session_id == clean_sid
                        and t._pending_finalization is not None
                        and (not self.project_dir or t.project_dir == self.project_dir)
                    ),
                    None,
                )
                if pending_in_sess is not None:
                    raise RuntimeError(
                        f"Session '{clean_sid}' could not finalize its previous turn "
                        f"(task_id '{pending_in_sess.id}'): {pending_in_sess.persistence_error or 'storage error'}. "
                        "Restore local state storage and retry."
                    )
                provider_session_id = self.store.begin_followup_turn(
                    session_id=clean_sid,
                    provider_id=pid,
                    task_id=task_id,
                    user_prompt=resolved_prompt,
                    meta=turn_meta,
                    runner_id=self.runner_id,
                )
                final_session_id = clean_sid
            else:
                final_session_id = str(uuid.uuid4())
                short_title = (title or "").strip()[:80] or resolved_prompt.splitlines()[0][:64]
                self.store.create_session_turn(
                    session_id=final_session_id,
                    provider_id=pid,
                    project_name=self.project_name,
                    title=short_title,
                    model=clean_model,
                    effort=clean_effort,
                    mode=effective_mode,
                    task_id=task_id,
                    user_prompt=resolved_prompt,
                    meta=turn_meta,
                    runner_id=self.runner_id,
                )

            rec = TaskRecord(
                id=task_id,
                session_id=final_session_id,
                provider=pid,
                project_dir=self.project_dir,
                project_name=self.project_name,
                prompt_preview=resolved_prompt[:240],
                mode=effective_mode,
                model=clean_model,
                effort=clean_effort,
                request_id=clean_req_id,
                fingerprint=fingerprint,
                service_destination=effective_destination,
                provider_session_id=provider_session_id,
                status="running",
                phase="launching",
                last_activity="launching",
            )
            handle = self._make_handle(rec)
            rec.handle = handle
            self._tasks[task_id] = rec
            if clean_req_id:
                self._request_index[clean_req_id] = task_id

            req = TurnRequest(
                prompt=resolved_prompt,
                project_dir=self.project_dir,
                mode=effective_mode,
                model=clean_model,
                effort=clean_effort,
                provider_session_id=provider_session_id,
                bin_override=self._bin_override(pid, policy),
                env=cli_env,
            )
            self._executor.submit(self._execute_task, rec, provider, req, handle)
            return self._format_task_for_caller(rec, include_next_check=True)

    def _make_handle(self, rec: TaskRecord) -> TaskHandle:
        def on_activity(phase: str, activity: str, detail: str | None = None) -> None:
            with self._cond:
                if rec.ended_at is not None:
                    return
                rec.phase = phase
                rec.last_activity = activity
                rec.events_count += 1
                rec.changed_at = time.monotonic()
                entry: dict[str, Any] = {"at": utc_now(), "phase": phase, "activity": activity}
                if detail:
                    entry["detail"] = sanitize_diagnostic(detail[:200], self.project_dir)
                rec.activities.append(entry)
                if len(rec.activities) > MAX_ACTIVITY_LOG:
                    rec.activities = rec.activities[-MAX_ACTIVITY_LOG:]
                self._cond.notify_all()

        def on_delta(text_chunk: str) -> None:
            if not text_chunk:
                return
            with self._cond:
                if rec.ended_at is not None:
                    return
                combined = rec.partial_text + text_chunk
                if len(combined) > MAX_LIVE_PREVIEW_CHARS:
                    combined = combined[-MAX_LIVE_PREVIEW_CHARS:]
                rec.partial_text = combined
                rec.changed_at = time.monotonic()
                self._cond.notify_all()

        def on_provider_session_id(psid: str) -> None:
            cleaned = str(psid or "").strip()
            if cleaned:
                with self._cond:
                    rec.provider_session_id = cleaned
                self.store.update_session_provider_id(rec.session_id, cleaned)

        return TaskHandle(
            on_activity=on_activity,
            on_delta=on_delta,
            on_provider_session_id=on_provider_session_id,
        )

    def _execute_task(
        self,
        rec: TaskRecord,
        provider: AIProvider,
        req: TurnRequest,
        handle: TaskHandle,
    ) -> None:
        final_status = "failed"
        final_answer: str | None = None
        final_error: str | None = "Task ended unexpectedly."
        final_usage: dict[str, Any] | None = None
        captured_psid: str | None = req.provider_session_id
        finished_ts = utc_now()
        final_elapsed = 0
        try:
            result = provider.run_turn(req, handle)
            with self._cond:
                was_cancelled = handle.cancel_event.is_set() or rec.status == "cancelling"
                captured_psid = (
                    str(result.provider_session_id or rec.provider_session_id or req.provider_session_id or "").strip()
                    or None
                )
            finished_ts = utc_now()
            final_elapsed = rec.elapsed_ms()
            if was_cancelled:
                final_status = "cancelled"
                final_answer = None
                final_error = "Task cancelled by user."
                final_usage = None
            elif result.ok:
                final_status = "completed"
                final_answer = result.answer
                final_error = None
                final_usage = result.usage
            else:
                final_status = "failed"
                final_answer = result.answer or None
                final_error = sanitize_diagnostic(result.error or "Provider returned an error.", self.project_dir)
                final_usage = result.usage
        except Exception as exc:
            err = sanitize_diagnostic(str(exc), self.project_dir)
            with self._cond:
                was_cancelled = handle.cancel_event.is_set() or rec.status == "cancelling"
                captured_psid = str(rec.provider_session_id or req.provider_session_id or "").strip() or None
            final_status = "cancelled" if was_cancelled else "failed"
            final_answer = None
            final_error = "Task cancelled by user." if final_status == "cancelled" else err
            final_usage = None
            finished_ts = utc_now()
            final_elapsed = rec.elapsed_ms()
        finally:
            if final_status == "completed" and final_answer is not None:
                turn_role = "assistant"
                turn_content = final_answer
                turn_meta: dict[str, Any] | None = {"usage": final_usage, "elapsed_ms": final_elapsed}
            else:
                turn_role = "system"
                turn_content = f"[{final_status}] {final_error or ''}".strip()
                turn_meta = None

            pending_payload: dict[str, Any] | None = None
            persist_err: str | None = None
            try:
                self.store.finish_session_turn(
                    rec.session_id,
                    task_id=rec.id,
                    role=turn_role,
                    content=turn_content,
                    provider_session_id=captured_psid,
                    meta=turn_meta,
                )
            except Exception as store_exc:
                persist_err = sanitize_diagnostic(
                    f"Failed to save session turn: {store_exc}",
                    self.project_dir,
                )
                pending_payload = {
                    "intended_status": final_status,
                    "intended_answer": final_answer,
                    "intended_error": final_error,
                    "intended_usage": final_usage,
                    "captured_psid": captured_psid,
                    "finished_ts": finished_ts,
                    "final_elapsed": final_elapsed,
                    "turn_role": turn_role,
                    "turn_content": turn_content,
                    "turn_meta": turn_meta,
                }

            published_status = "failed" if pending_payload is not None else final_status
            published_phase = "persist_failed" if pending_payload is not None else final_status
            published_error = (
                f"{final_error} ({persist_err})"
                if (pending_payload is not None and final_error)
                else (persist_err if pending_payload is not None else final_error)
            )

            # 2) Persist task snapshot independently so a snapshot failure never re-appends a turn.
            snapshot = {
                "id": rec.id,
                "session_id": rec.session_id,
                "provider": rec.provider,
                "project_dir": rec.project_dir,
                "project_name": rec.project_name,
                "prompt_preview": rec.prompt_preview,
                "mode": rec.mode,
                "model": rec.model,
                "effort": rec.effort,
                "service_destination": rec.service_destination,
                "status": published_status,
                "phase": published_phase,
                "last_activity": published_phase,
                "created_at": rec.created_at,
                "finished_at": finished_ts,
                "elapsed_ms": final_elapsed,
                "events_count": rec.events_count,
                "answer": final_answer,
                "error": published_error,
                "usage": final_usage,
                "activities": rec.activities[-15:],
            }
            try:
                self.store.save_task_snapshot(snapshot)
            except Exception:
                pass

            # 3) Always mark TaskRecord finished and wake all waiting status/shutdown callers;
            # never publish "completed" while session state failed to persist.
            with self._cond:
                rec.provider_session_id = captured_psid
                rec._pending_finalization = pending_payload
                rec.persistence_error = persist_err
                rec.status = published_status
                rec.phase = published_phase
                rec.last_activity = published_phase
                rec.answer = final_answer
                rec.error = published_error
                rec.usage = final_usage
                rec.finished_at = finished_ts
                rec.handle = None
                rec.ended_at = time.monotonic()
                rec.changed_at = rec.ended_at
                self._cond.notify_all()

    def _reconcile_pending_finalizations(
        self,
        session_id: str | None = None,
        task_id: str | None = None,
    ) -> None:
        """
        Idempotently retry committing any finished task whose `finish_session_turn` previously
        hit a transient storage error, restoring the intended task & session state once healthy.
        """
        with self._cond:
            candidates = [
                t
                for t in self._tasks.values()
                if t.ended_at is not None
                and t._pending_finalization is not None
                and (not self.project_dir or t.project_dir == self.project_dir)
                and (session_id is None or t.session_id == session_id)
                and (task_id is None or t.id == task_id)
            ]
            for rec in candidates:
                pending = rec._pending_finalization
                if not pending:
                    continue
                try:
                    self.store.finish_session_turn(
                        rec.session_id,
                        task_id=rec.id,
                        role=pending["turn_role"],
                        content=pending["turn_content"],
                        provider_session_id=pending["captured_psid"],
                        meta=pending["turn_meta"],
                    )
                except Exception as exc:
                    err = sanitize_diagnostic(f"Failed to save session turn: {exc}", self.project_dir)
                    rec.persistence_error = err
                    base_err = pending["intended_error"]
                    rec.error = f"{base_err} ({err})" if base_err else err
                    continue

                intended_status = str(pending["intended_status"])
                rec._pending_finalization = None
                rec.persistence_error = None
                rec.status = intended_status
                rec.phase = intended_status
                rec.last_activity = intended_status
                rec.answer = pending["intended_answer"]
                rec.error = pending["intended_error"]
                rec.usage = pending["intended_usage"]
                rec.changed_at = time.monotonic()
                self._cond.notify_all()

                try:
                    self.store.save_task_snapshot(self._persistable_snapshot(rec))
                except Exception:
                    pass

    def _persistable_snapshot(self, rec: TaskRecord) -> dict[str, Any]:
        return {
            "id": rec.id,
            "session_id": rec.session_id,
            "provider": rec.provider,
            "project_dir": rec.project_dir,
            "project_name": rec.project_name,
            "prompt_preview": rec.prompt_preview,
            "mode": rec.mode,
            "model": rec.model,
            "effort": rec.effort,
            "service_destination": rec.service_destination,
            "status": rec.status,
            "phase": rec.phase,
            "last_activity": rec.last_activity,
            "created_at": rec.created_at,
            "finished_at": rec.finished_at,
            "elapsed_ms": rec.elapsed_ms(),
            "events_count": rec.events_count,
            "answer": rec.answer,
            "error": rec.error,
            "usage": rec.usage,
            "activities": rec.activities[-15:],
        }

    def _format_task_for_caller(
        self,
        rec: TaskRecord,
        include_next_check: bool = True,
        offset: int = 0,
        limit: int = MAX_OUTPUT_RETURN_CHARS,
    ) -> dict[str, Any]:
        provider = self.providers.get(rec.provider)
        cached_probe = self._probe_cache.get(rec.provider)
        account_summary = cached_probe[1].account_summary if cached_probe else None
        out: dict[str, Any] = {
            "task_id": rec.id,
            "session_id": rec.session_id,
            "provider": rec.provider,
            "mode": rec.mode,
            "model": rec.model,
            "effort": rec.effort,
            "service_destination": rec.service_destination,
            "status": rec.status,
            "phase": rec.phase,
            "last_activity": rec.last_activity,
            "events_count": rec.events_count,
            "elapsed_ms": rec.elapsed_ms(),
            "created_at": rec.created_at,
            "finished_at": rec.finished_at,
        }
        if provider:
            cli_env = build_cli_env(self.store.get_policy())
            out["service_destination"] = (
                rec.service_destination or provider.describe_destination(rec.mode, env=cli_env)
            )
            if account_summary:
                out["account_summary"] = account_summary
            if rec.mode == "read-only":
                out["read_only_isolation"] = provider.read_only_isolation
                out["read_only_boundary"] = provider.read_only_boundary
        if rec.status in ("queued", "running", "cancelling"):
            if rec.partial_text:
                out["partial_preview"] = rec.partial_text[-2000:]
            if include_next_check:
                after_minutes = 1 if rec.elapsed_ms() < 120_000 else 2
                out["nextCheck"] = {
                    "afterMinutes": after_minutes,
                    "recurring": False,
                    "prompt": (
                        f'Call ai_task_status with task_id "{rec.id}" and wait_seconds 15. '
                        "If still running, schedule one follow-up check using nextCheck. "
                        "Otherwise report the completed result and stop."
                    ),
                }
        elif rec.status == "completed":
            full = rec.answer or ""
            total_len = len(full)
            safe_offset = max(0, min(offset, total_len))
            safe_limit = max(256, min(limit, MAX_OUTPUT_RETURN_CHARS))
            chunk = full[safe_offset : safe_offset + safe_limit]
            out["answer"] = chunk
            out["answer_total_chars"] = total_len
            out["answer_offset"] = safe_offset
            out["answer_truncated"] = (safe_offset + len(chunk)) < total_len
            if rec.usage:
                out["usage"] = rec.usage
        else:
            out["error"] = rec.error or "Task did not complete."
            if rec.answer:
                out["partial_answer"] = rec.answer[:4000]
            if rec._pending_finalization is not None:
                out["persist_pending"] = True
                out["persist_error"] = rec.persistence_error
        return out

    def get_task_status(
        self,
        task_id: str,
        wait_seconds: int = 0,
        offset: int = 0,
        limit: int = MAX_OUTPUT_RETURN_CHARS,
    ) -> dict[str, Any]:
        tid = validate_identifier(task_id, "task_id")
        wait_sec = max(0, min(int(wait_seconds or 0), MAX_WAIT_SECONDS))
        with self._cond:
            rec = self._tasks.get(tid)
            if not rec or (self.project_dir and rec.project_dir != self.project_dir):
                raise ValueError(f"Unknown task_id '{tid}' in the active project.")
            was_running = rec.ended_at is None
            if not was_running and rec._pending_finalization is not None:
                self._reconcile_pending_finalizations(task_id=tid)
            if wait_sec > 0 and rec.ended_at is None and not self._closed:
                initial_change = rec.changed_at
                deadline = time.monotonic() + wait_sec
                while rec.ended_at is None and not self._closed:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=min(0.5, remaining))
                    if rec.ended_at is not None or self._closed:
                        break
                    if rec.changed_at > initial_change and (time.monotonic() - initial_change) >= 2.0:
                        break
            return self._format_task_for_caller(
                rec,
                include_next_check=True,
                offset=offset,
                limit=limit,
            )

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        tid = validate_identifier(task_id, "task_id")
        handle: TaskHandle | None = None
        with self._cond:
            rec = self._tasks.get(tid)
            if not rec or (self.project_dir and rec.project_dir != self.project_dir):
                raise ValueError(f"Unknown task_id '{tid}' in the active project.")
            if rec.ended_at is not None:
                return self._format_task_for_caller(rec, include_next_check=False)
            rec.status = "cancelling"
            rec.phase = "cancelling"
            rec.last_activity = "cancelling"
            rec.changed_at = time.monotonic()
            handle = rec.handle
            self._cond.notify_all()
        if handle:
            handle.cancel()
        with self._cond:
            return self._format_task_for_caller(rec, include_next_check=False)

    def _session_state_fields(
        self,
        sess: dict[str, Any],
        active_by_session: dict[str, str],
        pending_by_session: dict[str, TaskRecord] | None = None,
    ) -> dict[str, Any]:
        sid = str(sess.get("id") or "")
        active_tid = active_by_session.get(sid)
        pending_rec = (pending_by_session or {}).get(sid)
        if not active_tid and pending_rec is None:
            stored_tid = sess.get("active_task_id")
            stored_pid = sess.get("active_pid")
            stored_rid = sess.get("active_runner_id")
            if isinstance(stored_tid, str) and stored_tid:
                if stored_pid == os.getpid():
                    # Another TaskRunner instance in the same process still holds this session turn
                    if isinstance(stored_rid, str) and stored_rid and stored_rid != self.runner_id:
                        active_tid = stored_tid
                elif is_pid_alive(stored_pid):
                    active_tid = stored_tid
        has_active = bool(active_tid)
        has_pending = pending_rec is not None
        has_psid = bool(str(sess.get("provider_session_id") or "").strip())
        out: dict[str, Any] = {
            "active_task_id": active_tid,
            "has_active_turn": has_active,
            "pending_finalization": has_pending,
            "has_provider_session": has_psid,
            "resumable": has_psid and not has_active and not has_pending,
        }
        if pending_rec is not None:
            out["pending_task_id"] = pending_rec.id
            out["persist_error"] = pending_rec.persistence_error
        return out

    # ---- History & Dashboard ----
    def get_session_history(
        self,
        session_id: str | None = None,
        provider: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        target_sid = validate_identifier(session_id, "session_id") if session_id else None
        self._reconcile_pending_finalizations(session_id=target_sid)
        with self._lock:
            active_by_session = {
                t.session_id: t.id
                for t in self._tasks.values()
                if t.ended_at is None and t.session_id and (not self.project_dir or t.project_dir == self.project_dir)
            }
            pending_by_session = {
                t.session_id: t
                for t in self._tasks.values()
                if t._pending_finalization is not None
                and t.session_id
                and (not self.project_dir or t.project_dir == self.project_dir)
            }
        if target_sid:
            sess = self.store.get_session(target_sid)
            if not sess or (self.project_dir and sess.get("project_dir") != self.project_dir):
                raise ValueError(f"Unknown session_id '{target_sid}' in the active project.")
            turns = list(sess.get("turns") or [])
            safe_limit = max(1, min(int(limit or 20), 60))
            return {
                "session": {
                    "id": sess["id"],
                    "provider": sess.get("provider"),
                    "title": sess.get("title"),
                    "project_name": sess.get("project_name"),
                    "model": sess.get("model"),
                    "effort": sess.get("effort"),
                    "mode": sess.get("mode"),
                    "created_at": sess.get("created_at"),
                    "updated_at": sess.get("updated_at"),
                    "turn_count": len(turns),
                    **self._session_state_fields(sess, active_by_session, pending_by_session),
                },
                "turns": turns[-safe_limit:],
            }
        sessions = self.store.list_sessions(
            provider=provider.strip().lower() if provider else None,
            limit=limit,
        )
        summaries = [
            {
                "id": s["id"],
                "provider": s.get("provider"),
                "title": s.get("title"),
                "project_name": s.get("project_name"),
                "model": s.get("model"),
                "effort": s.get("effort"),
                "mode": s.get("mode"),
                "turn_count": len(s.get("turns") or []),
                "updated_at": s.get("updated_at"),
                **self._session_state_fields(s, active_by_session, pending_by_session),
            }
            for s in sessions
        ]
        return {"project_name": self.project_name, "sessions": summaries}

    def dashboard_state(self, refresh: bool = False) -> dict[str, Any]:
        """Fast composite snapshot for the sidebar dashboard UI (credentials masked)."""
        self._reconcile_pending_finalizations()
        policy, providers = self._collect_providers(include_host_paths=True, refresh=refresh)
        safe_policy = dict(policy)
        safe_policy["proxy"] = mask_proxy_config(policy.get("proxy"))

        with self._lock:
            active_by_session = {
                t.session_id: t.id
                for t in self._tasks.values()
                if t.ended_at is None and t.session_id and (not self.project_dir or t.project_dir == self.project_dir)
            }
            pending_by_session = {
                t.session_id: t
                for t in self._tasks.values()
                if t._pending_finalization is not None
                and t.session_id
                and (not self.project_dir or t.project_dir == self.project_dir)
            }
            tasks_list = sorted(
                (t for t in self._tasks.values() if not self.project_dir or t.project_dir == self.project_dir),
                key=lambda t: (t.ended_at is not None, -t.started_at),
            )[:50]
            serialized_tasks = [
                {
                    "id": t.id,
                    "session_id": t.session_id,
                    "provider": t.provider,
                    "project_name": t.project_name,
                    "prompt_preview": t.prompt_preview,
                    "mode": t.mode,
                    "model": t.model,
                    "effort": t.effort,
                    "service_destination": t.service_destination,
                    "status": t.status,
                    "phase": t.phase,
                    "last_activity": t.last_activity,
                    "events_count": t.events_count,
                    "elapsed_ms": t.elapsed_ms(),
                    "created_at": t.created_at,
                    "finished_at": t.finished_at,
                    "partial_text": t.partial_text if t.ended_at is None else "",
                    "answer": t.answer,
                    "error": t.error,
                    "persist_pending": t._pending_finalization is not None,
                    "persist_error": t.persistence_error,
                    "usage": t.usage,
                    "activities": t.activities[-12:],
                }
                for t in tasks_list
            ]
            active_count = sum(1 for t in self._tasks.values() if t.ended_at is None)

        sessions = self.store.list_sessions(limit=40)
        return {
            "project_name": self.project_name,
            "active_count": active_count,
            "policy": safe_policy,
            "providers": providers,
            "tasks": serialized_tasks,
            "sessions": [
                {
                    "id": s["id"],
                    "provider": s.get("provider"),
                    "title": s.get("title"),
                    "model": s.get("model"),
                    "effort": s.get("effort"),
                    "mode": s.get("mode"),
                    "updated_at": s.get("updated_at"),
                    "turn_count": len(s.get("turns") or []),
                    **self._session_state_fields(s, active_by_session, pending_by_session),
                }
                for s in sessions
            ],
        }

    def manage_policy(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        if action == "update_policy":
            policy = self.store.update_policy(payload)
            with self._lock:
                self._model_cache.clear()
                self._probe_cache.clear()
            safe_policy = dict(policy)
            safe_policy["proxy"] = mask_proxy_config(policy.get("proxy"))
            return {"ok": True, "policy": safe_policy}
        if action == "delete_session":
            sid = validate_identifier(str(payload.get("session_id") or ""), "session_id")
            self._reconcile_pending_finalizations(session_id=sid)
            with self._lock:
                has_running = any(
                    t.session_id == sid
                    and t.ended_at is None
                    and (not self.project_dir or t.project_dir == self.project_dir)
                    for t in self._tasks.values()
                )
                ended_task_ids = {
                    t.id
                    for t in self._tasks.values()
                    if t.session_id == sid
                    and t.ended_at is not None
                    and (not self.project_dir or t.project_dir == self.project_dir)
                }
            if has_running:
                raise RuntimeError("Cancel the running turn in this session before deleting it.")
            sess = self.store.get_session(sid)
            if not sess or (self.project_dir and sess.get("project_dir") != self.project_dir):
                return {"ok": False, "session_id": sid}
            deleted = self.store.delete_session(sid, ignore_task_ids=ended_task_ids)
            if deleted:
                with self._lock:
                    for t in self._tasks.values():
                        if t.session_id == sid:
                            t._pending_finalization = None
                            t.persistence_error = None
            return {"ok": deleted, "session_id": sid}
        if action == "clear_finished_tasks":
            self._reconcile_pending_finalizations()
            with self._lock:
                for tid in list(self._tasks):
                    rec = self._tasks[tid]
                    if (
                        rec.ended_at is not None
                        and rec._pending_finalization is None
                        and (not self.project_dir or rec.project_dir == self.project_dir)
                    ):
                        del self._tasks[tid]
            cleared = self.store.clear_finished_tasks()
            return {"ok": True, "cleared": cleared}
        raise ValueError(f"Unknown management action '{action}'.")

    def shutdown(self, wait_workers: bool = True) -> None:
        handles: list[TaskHandle] = []
        with self._cond:
            self._closed = True
            for rec in self._tasks.values():
                if rec.ended_at is None and rec.handle is not None:
                    handles.append(rec.handle)
            self._cond.notify_all()
        for h in handles:
            h.cancel()
        self._executor.shutdown(wait=wait_workers, cancel_futures=True)
