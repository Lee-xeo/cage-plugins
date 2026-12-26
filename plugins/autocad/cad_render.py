"""Stdlib-only CAD geometry parser, SVG vector renderer, and cross-platform PNG rasterizer.

Handles:
- Full AutoCAD 256-color ACI palette + 24-bit TrueColor (DXF group 420)
- MTEXT formatting code stripping (\\f, \\H, \\C, \\P, \\S stacked fractions, %%c/%%d/%%p)
- XML 1.0 control-character sanitization and strict NaN/Inf/overflow protection
- Bounded grid stepping (immune to IEEE-754 non-advancement at huge coordinate offsets)
- Rational NURBS B-spline evaluation (DXF group 41 weights) and HATCH E1/E2/E3/E4 boundaries
- Full DIMENSION rendering (linear, aligned, radius, diameter, angular) + legacy POLYLINE
- Cross-platform PNG rendering: macOS QuickLook (qlmanage), CLI SVG tools (resvg/rsvg-convert/
  magick/inkscape), Windows Microsoft Edge/Chrome headless, and pure-Python stdlib PNG fallback.
"""

from __future__ import annotations

import colorsys
import html
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Full AutoCAD 256-color ACI palette (dark CAD canvas legible)
# ---------------------------------------------------------------------------

_ACI_BASE: dict[int, str] = {
    1: "#FF4D4F",
    2: "#FADB14",
    3: "#52C41A",
    4: "#13C2C2",
    5: "#4096FF",
    6: "#EB2F96",
    7: "#F0F4F8",
    8: "#8C95A6",
    9: "#C2CAD6",
    250: "#4A5160",
    251: "#646D7E",
    252: "#828C9E",
    253: "#A2ACBD",
    254: "#C6CDD9",
    255: "#FFFFFF",
}


def _build_aci_palette() -> dict[int, str]:
    """Build standard 255-entry AutoCAD Color Index palette."""
    palette: dict[int, str] = dict(_ACI_BASE)
    val_levels = (1.0, 0.80, 0.60, 0.50, 0.31)
    for aci in range(10, 250):
        hue_idx = (aci - 10) // 10  # 0..23 -> 0..345 deg
        sub = (aci - 10) % 10
        v = val_levels[sub // 2]
        s = 0.50 if (sub % 2 == 1) else 1.0
        r, g, b = colorsys.hsv_to_rgb(hue_idx / 24.0, s, v)
        palette[aci] = f"#{int(round(r * 255)):02X}{int(round(g * 255)):02X}{int(round(b * 255)):02X}"
    return palette


ACI_HEX: dict[int, str] = _build_aci_palette()


def aci_color(ent_color: int, layer_color: int, true_color: int = 0) -> str:
    if isinstance(true_color, int) and 0 < true_color <= 0xFFFFFF:
        return f"#{true_color:06X}"
    aci = ent_color if 1 <= ent_color <= 255 else layer_color
    aci = abs(aci) if aci else 7
    return ACI_HEX.get(aci, "#F0F4F8")


def _hex_to_rgb(hx: str) -> tuple[int, int, int]:
    h = hx.lstrip("#")
    if len(h) == 6:
        try:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        except ValueError:
            pass
    return (240, 244, 248)


# ---------------------------------------------------------------------------
# XML 1.0 sanitization & MTEXT plain-text cleaner
# ---------------------------------------------------------------------------

_XML_ILLEGAL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MTEXT_STACK_RE = re.compile(r"\\S([^;^/#]*)[/^#]([^;]*);")
_MTEXT_CODE_RE = re.compile(r"\\[fFcChHwWtTqQaApP][^;]*;")
_MTEXT_TOGGLE_RE = re.compile(r"\\[LlOoKk]")
_MTEXT_SPECIAL_RE = re.compile(r"%%([cCdDpPuUoO%])")


def xml_safe(text: Any) -> str:
    s = _XML_ILLEGAL_RE.sub("", str(text) if text is not None else "")
    return html.escape(s, quote=True)


def strip_mtext_formatting(text: str) -> str:
    """Strip AutoCAD MTEXT inline formatting codes into readable plain text."""
    if not text:
        return ""
    s = _XML_ILLEGAL_RE.sub("", text)
    # Protect literal escaped backslash / braces using private-use placeholders
    s = s.replace("\\\\", "\ue000").replace("\\{", "\ue001").replace("\\}", "\ue002")
    s = s.replace("\\P", " ").replace("\\~", " ")
    s = _MTEXT_STACK_RE.sub(lambda m: f"{m.group(1)}/{m.group(2)}" if m.group(2) else m.group(1), s)
    s = _MTEXT_CODE_RE.sub("", s)
    s = _MTEXT_TOGGLE_RE.sub("", s)
    s = s.replace("{", "").replace("}", "")
    s = s.replace("\ue000", "\\").replace("\ue001", "{").replace("\ue002", "}")

    def _repl_special(m: re.Match[str]) -> str:
        ch = m.group(1).lower()
        if ch == "c":
            return "Ø"
        if ch == "d":
            return "°"
        if ch == "p":
            return "±"
        if ch == "%":
            return "%"
        return ""

    s = _MTEXT_SPECIAL_RE.sub(_repl_special, s)
    return re.sub(r"[ \t]{2,}", " ", s).strip()


# ---------------------------------------------------------------------------
# Finite-safe CAD geometry helpers
# ---------------------------------------------------------------------------

_TAU = 2.0 * math.pi
_MAX_COORD = 1e140


def _finite(v: float) -> bool:
    return math.isfinite(v) and abs(v) <= _MAX_COORD


def _finite_pt(x: float, y: float) -> bool:
    return _finite(x) and _finite(y)


def _safe_float(s: str) -> float | None:
    try:
        v = float(s)
    except (TypeError, ValueError):
        return None
    return v if _finite(v) else None


def _parse_pt(s: str) -> tuple[float, float] | None:
    if not s or "," not in s:
        return None
    a, b = s.split(",", 1)
    x = _safe_float(a)
    y = _safe_float(b)
    if x is None or y is None:
        return None
    return (x, y)


def _normalize_arc_span(sa: float, ea: float, ccw: bool = True) -> float | None:
    """Return positive arc sweep in (0, 2*pi] without while-loops."""
    if not (math.isfinite(sa) and math.isfinite(ea)):
        return None
    raw = (ea - sa) if ccw else (sa - ea)
    if not math.isfinite(raw):
        return None
    if abs(raw) >= _TAU - 1e-6:
        # Full circle or multi-turn angle -> normalize modulo 2*pi unless near-exact multiple
        rem = raw % _TAU
        return _TAU if rem <= 1e-6 or rem >= _TAU - 1e-6 else rem
    span = raw % _TAU
    return _TAU if span <= 1e-6 else span


def expand_bulge_seg(
    x1: float, y1: float, x2: float, y2: float, b: float, max_steps: int = 64
) -> list[tuple[float, float]]:
    if not (_finite_pt(x1, y1) and _finite_pt(x2, y2) and math.isfinite(b)):
        return []
    if abs(b) < 1e-6:
        return [(x2, y2)]
    dx, dy = x2 - x1, y2 - y1
    chord = math.hypot(dx, dy)
    if not math.isfinite(chord) or chord < 1e-9:
        return [(x2, y2)]
    theta = 4.0 * math.atan(b)
    sin_half = abs(math.sin(theta / 2.0))
    if sin_half < 1e-9:
        return [(x2, y2)]
    r = chord / (2.0 * sin_half)
    if not math.isfinite(r):
        return [(x2, y2)]
    mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    h_sq = max(r * r - (chord / 2.0) ** 2, 0.0)
    h = math.sqrt(h_sq) if math.isfinite(h_sq) else 0.0
    sign = 1.0 if b > 0 else -1.0
    if abs(b) > 1.0:
        sign = -sign
    cx = mx - sign * h * (dy / chord)
    cy = my + sign * h * (dx / chord)
    a1 = math.atan2(y1 - cy, x1 - cx)
    steps = max(4, min(max_steps, int(math.ceil(abs(theta) / (math.pi / 12.0)))))
    out: list[tuple[float, float]] = []
    for k in range(1, steps + 1):
        ang = a1 + theta * (k / steps)
        px, py = cx + r * math.cos(ang), cy + r * math.sin(ang)
        if _finite_pt(px, py):
            out.append((px, py))
    return out or [(x2, y2)]


def bulge_arc_svg(
    x1: float, y1: float, x2: float, y2: float, bulge: float, sx: Any, sy: Any, scale: float
) -> str:
    if not (_finite_pt(x1, y1) and _finite_pt(x2, y2)):
        return ""
    dx, dy = x2 - x1, y2 - y1
    chord = math.hypot(dx, dy)
    if not math.isfinite(chord) or chord < 1e-9 or not math.isfinite(bulge) or abs(bulge) < 1e-9:
        return f"L {sx(x2):.2f} {sy(y2):.2f}"
    theta = 4.0 * math.atan(abs(bulge))
    sin_half = math.sin(theta / 2.0)
    if sin_half < 1e-9:
        return f"L {sx(x2):.2f} {sy(y2):.2f}"
    r = (chord / 2.0) / sin_half
    r_px = r * scale
    if not math.isfinite(r_px) or r_px > 1e7:
        return f"L {sx(x2):.2f} {sy(y2):.2f}"
    large_arc = 1 if abs(bulge) > 1.0 else 0
    sweep = 0 if bulge > 0 else 1
    return f"A {r_px:.2f} {r_px:.2f} 0 {large_arc} {sweep} {sx(x2):.2f} {sy(y2):.2f}"


def sample_ellipse_pts(
    cx: float,
    cy: float,
    mx: float,
    my: float,
    ratio: float,
    sp: float,
    ep: float,
    steps: int = 48,
    ccw: bool = True,
) -> list[tuple[float, float]]:
    if not (_finite_pt(cx, cy) and _finite_pt(mx, my) and math.isfinite(ratio) and ratio > 0):
        return []
    span = _normalize_arc_span(sp, ep, ccw=ccw)
    if span is None:
        return []
    n_steps = max(8, min(128, int(steps)))
    nx, ny = -my * ratio, mx * ratio
    pts: list[tuple[float, float]] = []
    for i in range(n_steps + 1):
        t = (sp + span * (i / n_steps)) if ccw else (sp - span * (i / n_steps))
        ct, st = math.cos(t), math.sin(t)
        px = cx + mx * ct + nx * st
        py = cy + my * ct + ny * st
        if _finite_pt(px, py):
            pts.append((px, py))
    return pts


def eval_bspline(
    degree: int,
    knots: list[float],
    ctrl: list[tuple[float, float]],
    weights: list[float] | None = None,
    samples: int = 48,
) -> list[tuple[float, float]]:
    """Evaluate non-rational or rational NURBS B-spline via homogeneous De Boor."""
    clean_ctrl = [(x, y) for x, y in ctrl if _finite_pt(x, y)]
    n = len(clean_ctrl)
    if n < 2:
        return clean_ctrl
    p = max(1, min(int(degree), n - 1))
    if len(knots) < n + p + 1 or any(not math.isfinite(k) for k in knots):
        return clean_ctrl
    t_min = knots[p]
    t_max = knots[n]
    if not (math.isfinite(t_min) and math.isfinite(t_max)) or t_max <= t_min:
        return clean_ctrl

    use_weights = (
        weights is not None
        and len(weights) == n
        and all(math.isfinite(w) and w > 0.0 for w in weights)
        and any(abs(w - 1.0) > 1e-6 for w in weights)
    )
    w_list = weights if use_weights else [1.0] * n
    hom = [(clean_ctrl[i][0] * w_list[i], clean_ctrl[i][1] * w_list[i], w_list[i]) for i in range(n)]

    def de_boor(t: float) -> tuple[float, float]:
        if t >= t_max:
            return clean_ctrl[-1]
        k = p
        for idx in range(p, n):
            if knots[idx] <= t < knots[idx + 1]:
                k = idx
                break
        d = [hom[j] for j in range(k - p, k + 1)]
        for r in range(1, p + 1):
            for j in range(p, r - 1, -1):
                denom = knots[j + 1 + k - r] - knots[j + k - p]
                alpha = (t - knots[j + k - p]) / denom if abs(denom) > 1e-12 else 0.0
                x0, y0, w0 = d[j - 1]
                x1, y1, w1 = d[j]
                d[j] = (
                    (1.0 - alpha) * x0 + alpha * x1,
                    (1.0 - alpha) * y0 + alpha * y1,
                    (1.0 - alpha) * w0 + alpha * w1,
                )
        hx, hy, hw = d[p]
        if abs(hw) <= 1e-12:
            return clean_ctrl[-1]
        return (hx / hw, hy / hw)

    n_samples = max(8, min(128, int(samples)))
    out: list[tuple[float, float]] = []
    for i in range(n_samples + 1):
        t = t_min + (t_max - t_min) * (i / n_samples)
        pt = de_boor(t)
        if _finite_pt(pt[0], pt[1]):
            out.append(pt)
    return out


# ---------------------------------------------------------------------------
# Geometry TSV parser (from AutoLISP _emit_ent output)
# ---------------------------------------------------------------------------


def _parse_color_token(tok: str) -> tuple[int, int]:
    """Parse 'aci' or 'aci:truecolor24' token."""
    if ":" in tok:
        a, b = tok.split(":", 1)
        return (int(a), int(b))
    return (int(tok), 0)


def parse_geom_records(raw_geom: str) -> tuple[dict[str, int], list[dict[str, Any]]]:
    layers: dict[str, int] = {"0": 7}
    records: list[dict[str, Any]] = []

    for line in raw_geom.splitlines():
        if not line.strip():
            continue
        f = line.split("\t")
        tag = f[0]
        try:
            if tag == "LAY" and len(f) >= 3:
                lname = _XML_ILLEGAL_RE.sub("", f[1])
                layers[lname] = int(f[2])
            elif tag == "LINE" and len(f) >= 7:
                col, tc = _parse_color_token(f[2])
                x1, y1, x2, y2 = (_safe_float(f[3]), _safe_float(f[4]), _safe_float(f[5]), _safe_float(f[6]))
                if None not in (x1, y1, x2, y2):
                    records.append(
                        {"type": "LINE", "layer": f[1], "color": col, "tc": tc, "x1": x1, "y1": y1, "x2": x2, "y2": y2}
                    )
            elif tag == "LWPOLYLINE" and len(f) >= 5:
                col, tc = _parse_color_token(f[2])
                verts: list[tuple[float, float, float]] = []
                for tok in f[4:]:
                    ps = tok.split(",")
                    if len(ps) >= 3:
                        vx, vy, vb = _safe_float(ps[0]), _safe_float(ps[1]), _safe_float(ps[2])
                        if vx is not None and vy is not None and vb is not None:
                            verts.append((vx, vy, vb))
                if len(verts) >= 2:
                    records.append(
                        {"type": "LWPOLYLINE", "layer": f[1], "color": col, "tc": tc, "closed": f[3] == "1", "verts": verts}
                    )
            elif tag == "CIRCLE" and len(f) >= 6:
                col, tc = _parse_color_token(f[2])
                cx, cy, r = _safe_float(f[3]), _safe_float(f[4]), _safe_float(f[5])
                if cx is not None and cy is not None and r is not None and r > 0:
                    records.append({"type": "CIRCLE", "layer": f[1], "color": col, "tc": tc, "cx": cx, "cy": cy, "r": r})
            elif tag == "ARC" and len(f) >= 8:
                col, tc = _parse_color_token(f[2])
                cx, cy, r = _safe_float(f[3]), _safe_float(f[4]), _safe_float(f[5])
                sa, ea = _safe_float(f[6]), _safe_float(f[7])
                if None not in (cx, cy, r, sa, ea) and r is not None and r > 0:
                    records.append(
                        {"type": "ARC", "layer": f[1], "color": col, "tc": tc, "cx": cx, "cy": cy, "r": r, "sa": sa, "ea": ea}
                    )
            elif tag == "ELLIPSE" and len(f) >= 10:
                col, tc = _parse_color_token(f[2])
                vals = [_safe_float(f[i]) for i in range(3, 10)]
                if all(v is not None for v in vals):
                    cx, cy, mx, my, ratio, sp, ep = vals  # type: ignore[misc]
                    if ratio > 0:
                        records.append(
                            {
                                "type": "ELLIPSE",
                                "layer": f[1],
                                "color": col,
                                "tc": tc,
                                "cx": cx,
                                "cy": cy,
                                "mx": mx,
                                "my": my,
                                "ratio": ratio,
                                "sp": sp,
                                "ep": ep,
                            }
                        )
            elif tag == "SPLINE" and len(f) >= 7:
                col, tc = _parse_color_token(f[2])
                knots = [v for x in f[4].split(";") if x and (v := _safe_float(x)) is not None]
                ctrl = [pt for s in f[5].split(";") if (pt := _parse_pt(s)) is not None]
                fit = [pt for s in f[6].split(";") if (pt := _parse_pt(s)) is not None]
                weights = (
                    [v for x in f[7].split(";") if x and (v := _safe_float(x)) is not None]
                    if len(f) >= 8 and f[7]
                    else []
                )
                if ctrl or fit:
                    records.append(
                        {
                            "type": "SPLINE",
                            "layer": f[1],
                            "color": col,
                            "tc": tc,
                            "deg": int(f[3]),
                            "knots": knots,
                            "ctrl": ctrl,
                            "fit": fit,
                            "weights": weights,
                        }
                    )
            elif tag in ("SOLID", "3DFACE") and len(f) >= 6:
                col, tc = _parse_color_token(f[2])
                pts = [pt for s in f[3:7] if (pt := _parse_pt(s)) is not None]
                if len(pts) >= 3:
                    records.append({"type": tag, "layer": f[1], "color": col, "tc": tc, "pts": pts})
            elif tag == "HATCH" and len(f) >= 5:
                col, tc = _parse_color_token(f[2])
                loops: list[list[tuple[float, float]]] = []
                cur_mode = ""
                pl_verts: list[tuple[float, float, float]] = []
                edge_pts: list[tuple[float, float]] = []

                def flush_loop() -> None:
                    nonlocal pl_verts, edge_pts
                    if cur_mode == "LP" and len(pl_verts) >= 2:
                        poly: list[tuple[float, float]] = [(pl_verts[0][0], pl_verts[0][1])]
                        n = len(pl_verts)
                        for idx in range(n):
                            x1, y1, b = pl_verts[idx]
                            x2, y2, _ = pl_verts[(idx + 1) % n]
                            poly.extend(expand_bulge_seg(x1, y1, x2, y2, b))
                        if len(poly) >= 2:
                            loops.append(poly)
                    elif cur_mode == "LE" and len(edge_pts) >= 2:
                        loops.append(list(edge_pts))
                    pl_verts = []
                    edge_pts = []

                for tok in f[4:]:
                    if tok in ("LP", "LE"):
                        flush_loop()
                        cur_mode = tok
                    elif tok.startswith("V,") and cur_mode == "LP":
                        ps = tok.split(",")
                        if len(ps) >= 3:
                            vx = _safe_float(ps[1])
                            vy = _safe_float(ps[2])
                            vb = _safe_float(ps[3]) if len(ps) >= 4 else 0.0
                            if vx is not None and vy is not None and vb is not None:
                                pl_verts.append((vx, vy, vb))
                    elif tok.startswith("E1,") and cur_mode == "LE":
                        ps = tok.split(",")
                        if len(ps) >= 5:
                            x1, y1, x2, y2 = (_safe_float(ps[1]), _safe_float(ps[2]), _safe_float(ps[3]), _safe_float(ps[4]))
                            if None not in (x1, y1, x2, y2):
                                p1 = (x1, y1)  # type: ignore[assignment]
                                p2 = (x2, y2)  # type: ignore[assignment]
                                if not edge_pts or math.hypot(edge_pts[-1][0] - p1[0], edge_pts[-1][1] - p1[1]) > 1e-4:
                                    edge_pts.append(p1)
                                edge_pts.append(p2)
                    elif tok.startswith("E2,") and cur_mode == "LE":
                        ps = tok.split(",")
                        if len(ps) >= 7:
                            cx, cy, r = _safe_float(ps[1]), _safe_float(ps[2]), _safe_float(ps[3])
                            sa, ea = _safe_float(ps[4]), _safe_float(ps[5])
                            ccw = int(ps[6]) != 0
                            if None not in (cx, cy, r, sa, ea) and r is not None and r > 0:
                                span = _normalize_arc_span(sa, ea, ccw=ccw)  # type: ignore[arg-type]
                                if span is not None:
                                    steps = max(8, min(128, int(math.ceil(span / (math.pi / 16.0)))))
                                    for k in range(steps + 1):
                                        a = (sa + span * k / steps) if ccw else (sa - span * k / steps)  # type: ignore[operator]
                                        px, py = cx + r * math.cos(a), cy + r * math.sin(a)  # type: ignore[operator]
                                        if _finite_pt(px, py):
                                            edge_pts.append((px, py))
                    elif tok.startswith("E3,") and cur_mode == "LE":
                        # Elliptic arc edge: E3,cx,cy,mx,my,ratio,sa,ea,ccw
                        ps = tok.split(",")
                        if len(ps) >= 9:
                            vals = [_safe_float(ps[i]) for i in range(1, 8)]
                            ccw = int(ps[8]) != 0
                            if all(v is not None for v in vals):
                                cx, cy, mx, my, ratio, sa, ea = vals  # type: ignore[misc]
                                edge_pts.extend(sample_ellipse_pts(cx, cy, mx, my, ratio, sa, ea, steps=32, ccw=ccw))
                    elif tok.startswith("E4,") and cur_mode == "LE":
                        # Spline edge: E4,deg,k1;k2;...,x1:y1;x2:y2;...
                        ps = tok.split(",", 3)
                        if len(ps) >= 4:
                            deg = int(ps[1])
                            ks = [v for x in ps[2].split(";") if x and (v := _safe_float(x)) is not None]
                            cps: list[tuple[float, float]] = []
                            for pair in ps[3].split(";"):
                                if ":" in pair:
                                    px_s, py_s = pair.split(":", 1)
                                    px_v, py_v = _safe_float(px_s), _safe_float(py_s)
                                    if px_v is not None and py_v is not None:
                                        cps.append((px_v, py_v))
                            if cps:
                                edge_pts.extend(eval_bspline(deg, ks, cps, samples=32) if ks else cps)
                flush_loop()
                if loops:
                    records.append(
                        {"type": "HATCH", "layer": f[1], "color": col, "tc": tc, "solid": f[3] == "1", "loops": loops}
                    )
            elif tag in ("POINT", "INSERT") and len(f) >= 5:
                col, tc = _parse_color_token(f[2])
                x, y = _safe_float(f[3]), _safe_float(f[4])
                if x is not None and y is not None:
                    records.append({"type": tag, "layer": f[1], "color": col, "tc": tc, "x": x, "y": y})
            elif tag in ("TEXT", "MTEXT") and len(f) >= 8:
                col, tc = _parse_color_token(f[2])
                x, y = _safe_float(f[3]), _safe_float(f[4])
                h = _safe_float(f[5])
                rot = _safe_float(f[6])
                if x is not None and y is not None and h is not None and rot is not None:
                    txt = strip_mtext_formatting(f[7]) if tag == "MTEXT" else _XML_ILLEGAL_RE.sub("", f[7])
                    records.append(
                        {"type": tag, "layer": f[1], "color": col, "tc": tc, "x": x, "y": y, "h": abs(h), "rot": rot, "text": txt}
                    )
            elif tag == "DIMENSION" and len(f) >= 8:
                col, tc = _parse_color_token(f[2])
                # Support both extended format (with dimtype/p15/p16) and legacy 8-9 field format
                if len(f) >= 12:
                    dimtype = int(f[3]) & 7
                    p10, p11, p13, p14, p15, p16 = (
                        _parse_pt(f[4]),
                        _parse_pt(f[5]),
                        _parse_pt(f[6]),
                        _parse_pt(f[7]),
                        _parse_pt(f[8]),
                        _parse_pt(f[9]),
                    )
                    meas = _safe_float(f[10]) if f[10] else None
                    txt = strip_mtext_formatting(f[11]) if len(f) >= 12 else ""
                else:
                    dimtype = 0
                    p10, p11, p13, p14 = _parse_pt(f[3]), _parse_pt(f[4]), _parse_pt(f[5]), _parse_pt(f[6])
                    p15, p16 = None, None
                    meas = _safe_float(f[7]) if f[7] else None
                    txt = strip_mtext_formatting(f[8]) if len(f) >= 9 else ""
                records.append(
                    {
                        "type": "DIMENSION",
                        "layer": f[1],
                        "color": col,
                        "tc": tc,
                        "dimtype": dimtype,
                        "p10": p10,
                        "p11": p11,
                        "p13": p13,
                        "p14": p14,
                        "p15": p15,
                        "p16": p16,
                        "meas": meas,
                        "text": txt,
                    }
                )
        except Exception:
            continue

    return layers, records


# ---------------------------------------------------------------------------
# Safe bounds & grid calculation (immune to IEEE-754 non-advancement & overflow)
# ---------------------------------------------------------------------------

_MAX_GRID_LINES = 48


def _compute_bounds(records: list[dict[str, Any]]) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []

    def add_pt(x: Any, y: Any) -> None:
        if isinstance(x, (int, float)) and isinstance(y, (int, float)) and _finite_pt(float(x), float(y)):
            xs.append(float(x))
            ys.append(float(y))

    for rec in records:
        t = rec.get("type")
        if t == "LINE":
            add_pt(rec.get("x1"), rec.get("y1"))
            add_pt(rec.get("x2"), rec.get("y2"))
        elif t == "LWPOLYLINE":
            verts = rec.get("verts") or []
            n = len(verts)
            for vx, vy, _ in verts:
                add_pt(vx, vy)
            # Sample bulge midpoints so curved polylines don't clip at viewport edge
            count = n if rec.get("closed") else max(0, n - 1)
            for i in range(count):
                x1, y1, b = verts[i]
                if abs(b) > 1e-6:
                    x2, y2, _ = verts[(i + 1) % n]
                    for px, py in expand_bulge_seg(x1, y1, x2, y2, b, max_steps=8):
                        add_pt(px, py)
        elif t == "CIRCLE":
            cx, cy, r = rec.get("cx"), rec.get("cy"), rec.get("r")
            if all(isinstance(v, (int, float)) and _finite(float(v)) for v in (cx, cy, r)) and r > 0:
                add_pt(cx - r, cy - r)
                add_pt(cx + r, cy + r)
        elif t == "ARC":
            cx, cy, r, sa, ea = rec.get("cx"), rec.get("cy"), rec.get("r"), rec.get("sa"), rec.get("ea")
            if all(isinstance(v, (int, float)) and _finite(float(v)) for v in (cx, cy, r, sa, ea)) and r > 0:
                span = _normalize_arc_span(float(sa), float(ea), ccw=True)
                if span is not None:
                    for i in range(17):
                        a = float(sa) + span * i / 16.0
                        add_pt(cx + r * math.cos(a), cy + r * math.sin(a))
        elif t == "ELLIPSE":
            pts = sample_ellipse_pts(
                rec["cx"], rec["cy"], rec["mx"], rec["my"], rec["ratio"], rec["sp"], rec["ep"]
            )
            rec["_pts"] = pts
            for px, py in pts:
                add_pt(px, py)
        elif t == "SPLINE":
            if rec.get("ctrl") and rec.get("knots"):
                pts = eval_bspline(rec.get("deg", 3), rec["knots"], rec["ctrl"], rec.get("weights") or None)
            else:
                pts = [pt for pt in (rec.get("fit") or rec.get("ctrl") or []) if _finite_pt(pt[0], pt[1])]
            rec["_pts"] = pts
            for px, py in pts:
                add_pt(px, py)
        elif t in ("SOLID", "3DFACE"):
            for px, py in rec.get("pts") or []:
                add_pt(px, py)
        elif t == "HATCH":
            for loop in rec.get("loops") or []:
                for px, py in loop:
                    add_pt(px, py)
        elif t in ("POINT", "INSERT"):
            add_pt(rec.get("x"), rec.get("y"))
        elif t in ("TEXT", "MTEXT"):
            x, y = rec.get("x"), rec.get("y")
            add_pt(x, y)
            if isinstance(x, (int, float)) and isinstance(y, (int, float)) and _finite_pt(float(x), float(y)):
                h = max(float(rec.get("h", 2.5)) if _finite(float(rec.get("h", 2.5))) else 2.5, 1.0)
                est_w = max(len(str(rec.get("text", ""))) * h * 0.7, h)
                add_pt(x + est_w, y + h * 1.2)
        elif t == "DIMENSION":
            for key in ("p10", "p11", "p13", "p14", "p15", "p16"):
                pt = rec.get(key)
                if pt:
                    add_pt(pt[0], pt[1])

    if not xs or not ys:
        return (0.0, 100.0, 0.0, 100.0)
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    # Guard span overflow (e.g. -1e308..1e308)
    if not (math.isfinite(xmax - xmin) and math.isfinite(ymax - ymin)):
        return (0.0, 100.0, 0.0, 100.0)
    return (xmin, xmax, ymin, ymax)


def _compute_grid_step(span_x: float, span_y: float) -> float:
    raw_step = max(span_x, span_y) / 8.0
    if not math.isfinite(raw_step) or raw_step <= 0.0:
        return 1.0
    try:
        exp = math.floor(math.log10(raw_step))
        pow10 = 10.0 ** exp
    except (ValueError, OverflowError):
        return 1.0
    if not math.isfinite(pow10) or pow10 <= 0.0:
        return 1.0
    step = pow10 * 10.0
    for mult in (1.0, 2.0, 5.0, 10.0):
        cand = pow10 * mult
        if math.isfinite(cand) and cand >= raw_step:
            step = cand
            break
    return step if (math.isfinite(step) and step > 0.0) else 1.0


def _grid_positions(lo: float, hi: float, step: float) -> list[float]:
    """Return finite grid line coordinates in [lo, hi], guaranteed bounded and loop-safe."""
    if not (math.isfinite(lo) and math.isfinite(hi) and math.isfinite(step) and step > 0.0):
        return []
    mag = max(abs(lo), abs(hi))
    # If float64 spacing at this coordinate magnitude is coarser than step, skip grid lines
    if mag > 0.0 and step <= mag * 1e-12:
        return []
    try:
        start_i = math.floor(lo / step)
        end_i = math.ceil((hi + step * 0.5) / step)
    except (ValueError, OverflowError):
        return []
    count = end_i - start_i + 1
    if count <= 0 or count > _MAX_GRID_LINES * 4:
        return []
    vals: list[float] = []
    prev: float | None = None
    for idx in range(start_i, min(end_i + 1, start_i + _MAX_GRID_LINES)):
        v = idx * step
        if not math.isfinite(v):
            break
        if prev is not None and v <= prev:
            break
        vals.append(v)
        prev = v
    return vals


# ---------------------------------------------------------------------------
# SVG vector preview renderer
# ---------------------------------------------------------------------------

_FONT_SANS = "PingFang SC, Microsoft YaHei, Hiragino Sans GB, Segoe UI, Noto Sans CJK SC, Helvetica Neue, sans-serif"
_FONT_MONO = "PingFang SC, Microsoft YaHei, Menlo, Consolas, monospace"


def render_preview_svg(
    drawing_rel: str,
    layers: dict[str, int],
    records: list[dict[str, Any]],
    width_px: int = 1600,
    height_px: int = 1600,
) -> str:
    width_px = max(200, min(4096, int(width_px)))
    height_px = max(200, min(4096, int(height_px)))

    xmin, xmax, ymin, ymax = _compute_bounds(records)
    span_x = max(xmax - xmin, 1e-3)
    span_y = max(ymax - ymin, 1e-3)
    if not (math.isfinite(span_x) and math.isfinite(span_y)):
        xmin, xmax, ymin, ymax = 0.0, 100.0, 0.0, 100.0
        span_x, span_y = 100.0, 100.0

    pad = max(36.0, min(72.0, width_px * 0.055))
    footer_h = max(32.0, min(48.0, height_px * 0.04))
    avail_w = max(width_px - 2 * pad, 80.0)
    avail_h = max(height_px - 2 * pad - footer_h, 80.0)
    scale = min(avail_w / span_x, avail_h / span_y)
    if not math.isfinite(scale) or scale <= 0.0:
        scale = 1.0

    draw_w = span_x * scale
    draw_h = span_y * scale
    ox = pad + (avail_w - draw_w) / 2.0
    oy = pad + (avail_h - draw_h) / 2.0

    def sx(x: float) -> float:
        return ox + (x - xmin) * scale

    def sy(y: float) -> float:
        return oy + (ymax - y) * scale

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width_px}" height="{height_px}" viewBox="0 0 {width_px} {height_px}">',
        f'  <rect width="{width_px}" height="{height_px}" fill="#181C24"/>',
    ]

    step = _compute_grid_step(span_x, span_y)
    for gx in _grid_positions(xmin, xmax, step):
        px = sx(gx)
        if math.isfinite(px) and 20 <= px <= width_px - 20:
            parts.append(
                f'  <line x1="{px:.1f}" y1="20" x2="{px:.1f}" y2="{height_px - footer_h:.1f}" '
                f'stroke="#252B37" stroke-width="1"/>'
            )
    for gy in _grid_positions(ymin, ymax, step):
        py = sy(gy)
        if math.isfinite(py) and 20 <= py <= height_px - footer_h:
            parts.append(
                f'  <line x1="20" y1="{py:.1f}" x2="{width_px - 20}" y2="{py:.1f}" '
                f'stroke="#252B37" stroke-width="1"/>'
            )

    if xmin - span_x * 0.1 <= 0.0 <= xmax + span_x * 0.1:
        x0 = sx(0.0)
        if math.isfinite(x0):
            parts.append(
                f'  <line x1="{x0:.1f}" y1="20" x2="{x0:.1f}" y2="{height_px - footer_h:.1f}" '
                f'stroke="#344054" stroke-width="1.2" stroke-dasharray="6 4"/>'
            )
    if ymin - span_y * 0.1 <= 0.0 <= ymax + span_y * 0.1:
        y0 = sy(0.0)
        if math.isfinite(y0):
            parts.append(
                f'  <line x1="20" y1="{y0:.1f}" x2="{width_px - 20}" y2="{y0:.1f}" '
                f'stroke="#344054" stroke-width="1.2" stroke-dasharray="6 4"/>'
            )

    stroke_w = max(1.5, min(2.4, width_px / 640.0))

    for rec in records:
        t = rec.get("type")
        lay = str(rec.get("layer", "0"))
        col = aci_color(int(rec.get("color", 256)), layers.get(lay, 7), int(rec.get("tc", 0)))
        if t == "LINE":
            x1, y1, x2, y2 = rec.get("x1"), rec.get("y1"), rec.get("x2"), rec.get("y2")
            if all(isinstance(v, (int, float)) and _finite(float(v)) for v in (x1, y1, x2, y2)):
                parts.append(
                    f'  <line x1="{sx(x1):.2f}" y1="{sy(y1):.2f}" '
                    f'x2="{sx(x2):.2f}" y2="{sy(y2):.2f}" '
                    f'stroke="{col}" stroke-width="{stroke_w:.2f}" stroke-linecap="round"/>'
                )
        elif t == "LWPOLYLINE":
            verts = [v for v in (rec.get("verts") or []) if _finite_pt(v[0], v[1]) and math.isfinite(v[2])]
            if len(verts) >= 2:
                segs = [f"M {sx(verts[0][0]):.2f} {sy(verts[0][1]):.2f}"]
                n = len(verts)
                count = n if rec.get("closed") else n - 1
                for i in range(count):
                    x1, y1, b = verts[i]
                    x2, y2, _ = verts[(i + 1) % n]
                    seg = bulge_arc_svg(x1, y1, x2, y2, b, sx, sy, scale)
                    if seg:
                        segs.append(seg)
                if rec.get("closed"):
                    segs.append("Z")
                parts.append(
                    f'  <path d="{" ".join(segs)}" fill="none" stroke="{col}" stroke-width="{stroke_w:.2f}" stroke-linejoin="round"/>'
                )
        elif t == "CIRCLE":
            cx, cy, r = rec.get("cx"), rec.get("cy"), rec.get("r")
            if all(isinstance(v, (int, float)) and _finite(float(v)) for v in (cx, cy, r)) and r > 0:
                r_px = max(r * scale, 1.0)
                if math.isfinite(r_px):
                    parts.append(
                        f'  <circle cx="{sx(cx):.2f}" cy="{sy(cy):.2f}" '
                        f'r="{r_px:.2f}" fill="none" stroke="{col}" stroke-width="{stroke_w:.2f}"/>'
                    )
        elif t == "ARC":
            cx, cy, r, sa, ea = rec.get("cx"), rec.get("cy"), rec.get("r"), rec.get("sa"), rec.get("ea")
            if all(isinstance(v, (int, float)) and _finite(float(v)) for v in (cx, cy, r, sa, ea)) and r > 0:
                sweep_angle = _normalize_arc_span(float(sa), float(ea), ccw=True)
                if sweep_angle is not None:
                    if sweep_angle >= _TAU - 1e-6:
                        r_px = max(r * scale, 1.0)
                        parts.append(
                            f'  <circle cx="{sx(cx):.2f}" cy="{sy(cy):.2f}" '
                            f'r="{r_px:.2f}" fill="none" stroke="{col}" stroke-width="{stroke_w:.2f}"/>'
                        )
                    else:
                        x1, y1 = cx + r * math.cos(sa), cy + r * math.sin(sa)
                        x2, y2 = cx + r * math.cos(ea), cy + r * math.sin(ea)
                        large = 1 if sweep_angle > math.pi else 0
                        r_px = max(r * scale, 1.0)
                        if _finite_pt(x1, y1) and _finite_pt(x2, y2) and math.isfinite(r_px):
                            parts.append(
                                f'  <path d="M {sx(x1):.2f} {sy(y1):.2f} A {r_px:.2f} {r_px:.2f} 0 {large} 0 '
                                f'{sx(x2):.2f} {sy(y2):.2f}" fill="none" stroke="{col}" stroke-width="{stroke_w:.2f}" stroke-linecap="round"/>'
                            )
        elif t in ("ELLIPSE", "SPLINE"):
            pts = [pt for pt in (rec.get("_pts") or []) if _finite_pt(pt[0], pt[1])]
            if len(pts) >= 2:
                d_str = " ".join(
                    (f"M {sx(px):.2f} {sy(py):.2f}" if i == 0 else f"L {sx(px):.2f} {sy(py):.2f}")
                    for i, (px, py) in enumerate(pts)
                )
                parts.append(
                    f'  <path d="{d_str}" fill="none" stroke="{col}" stroke-width="{stroke_w:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
                )
        elif t in ("SOLID", "3DFACE"):
            pts = [pt for pt in (rec.get("pts") or []) if _finite_pt(pt[0], pt[1])]
            if len(pts) >= 3:
                p_str = " ".join(f"{sx(px):.2f},{sy(py):.2f}" for px, py in pts)
                fill_op = "0.45" if t == "SOLID" else "0.18"
                parts.append(
                    f'  <polygon points="{p_str}" fill="{col}" fill-opacity="{fill_op}" stroke="{col}" stroke-width="1.5"/>'
                )
        elif t == "HATCH":
            loops = rec.get("loops") or []
            is_solid = bool(rec.get("solid", False))
            path_segs: list[str] = []
            for loop in loops:
                clean_loop = [pt for pt in loop if _finite_pt(pt[0], pt[1])]
                if len(clean_loop) >= 2:
                    path_segs.append(f"M {sx(clean_loop[0][0]):.2f} {sy(clean_loop[0][1]):.2f}")
                    for px, py in clean_loop[1:]:
                        path_segs.append(f"L {sx(px):.2f} {sy(py):.2f}")
                    path_segs.append("Z")
            if path_segs:
                fill_op = "0.35" if is_solid else "0.16"
                dash = "" if is_solid else ' stroke-dasharray="4 3"'
                parts.append(
                    f'  <path d="{" ".join(path_segs)}" fill="{col}" fill-opacity="{fill_op}" fill-rule="evenodd" '
                    f'stroke="{col}" stroke-width="1.2"{dash}/>'
                )
        elif t == "POINT":
            x, y = rec.get("x"), rec.get("y")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)) and _finite_pt(float(x), float(y)):
                parts.append(f'  <circle cx="{sx(x):.2f}" cy="{sy(y):.2f}" r="3" fill="{col}"/>')
        elif t == "INSERT":
            x, y = rec.get("x"), rec.get("y")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)) and _finite_pt(float(x), float(y)):
                px, py = sx(x), sy(y)
                parts.append(
                    f'  <g stroke="{col}" stroke-width="1.5">'
                    f'<line x1="{px - 6:.1f}" y1="{py:.1f}" x2="{px + 6:.1f}" y2="{py:.1f}"/>'
                    f'<line x1="{px:.1f}" y1="{py - 6:.1f}" x2="{px:.1f}" y2="{py + 6:.1f}"/>'
                    f"</g>"
                )
        elif t in ("TEXT", "MTEXT"):
            x, y = rec.get("x"), rec.get("y")
            h_raw = rec.get("h", 2.5)
            rot_raw = rec.get("rot", 0.0)
            if (
                isinstance(x, (int, float))
                and isinstance(y, (int, float))
                and _finite_pt(float(x), float(y))
                and isinstance(h_raw, (int, float))
                and math.isfinite(float(h_raw))
                and isinstance(rot_raw, (int, float))
                and math.isfinite(float(rot_raw))
            ):
                px, py = sx(x), sy(y)
                fsize = max(12.0, min(48.0, abs(float(h_raw)) * scale))
                rot_deg = -math.degrees(float(rot_raw))
                txt = xml_safe(rec.get("text", ""))
                tf = f' transform="rotate({rot_deg:.2f} {px:.2f} {py:.2f})"' if abs(rot_deg) > 0.1 else ""
                parts.append(
                    f'  <text x="{px:.2f}" y="{py:.2f}" fill="{col}" font-family="{_FONT_SANS}" '
                    f'font-size="{fsize:.1f}"{tf}>{txt}</text>'
                )
        elif t == "DIMENSION":
            parts.extend(_render_dimension_svg(rec, col, sx, sy, scale))

    parts.append(f'  <rect x="0" y="{height_px - footer_h:.1f}" width="{width_px}" height="{footer_h:.1f}" fill="#11141B"/>')
    summary = f"{drawing_rel}   |   Entities: {len(records)}   |   Bounds: ({xmin:.1f}, {ymin:.1f}) .. ({xmax:.1f}, {ymax:.1f})   |   Grid: {step:g}"
    parts.append(
        f'  <text x="20" y="{height_px - footer_h * 0.36:.1f}" fill="#CBD5E1" font-family="{_FONT_MONO}" font-size="13">{xml_safe(summary)}</text>'
    )
    lx = float(width_px - 20)
    for lname in reversed(sorted(layers.keys())[:6]):
        lcol = aci_color(256, layers[lname])
        safe_name = xml_safe(lname)
        label_w = max(48, len(lname) * 11 + 24)
        lx -= label_w
        if lx < width_px * 0.52:
            break
        parts.append(f'  <rect x="{lx:.0f}" y="{height_px - footer_h * 0.62:.1f}" width="10" height="10" rx="2" fill="{lcol}"/>')
        parts.append(
            f'  <text x="{lx + 15:.0f}" y="{height_px - footer_h * 0.38:.1f}" fill="#CBD5E1" '
            f'font-family="{_FONT_SANS}" font-size="12">{safe_name}</text>'
        )

    parts.append("</svg>\n")
    return "\n".join(parts)


def _render_dimension_svg(
    rec: dict[str, Any], col: str, sx: Any, sy: Any, scale: float
) -> list[str]:
    out: list[str] = []
    dimtype = int(rec.get("dimtype", 0)) & 7
    p10 = rec.get("p10")
    p11 = rec.get("p11")
    p13 = rec.get("p13")
    p14 = rec.get("p14")
    p15 = rec.get("p15")
    p16 = rec.get("p16")

    def _valid_pt(pt: Any) -> bool:
        return isinstance(pt, (list, tuple)) and len(pt) >= 2 and _finite_pt(float(pt[0]), float(pt[1]))

    def _dim_label(prefix: str = "", suffix: str = "") -> str:
        lbl = str(rec.get("text") or "").strip()
        if not lbl or lbl == "<>":
            mv = rec.get("meas")
            if isinstance(mv, (int, float)) and math.isfinite(float(mv)):
                val = math.degrees(mv) if suffix == "°" and abs(mv) <= _TAU + 0.01 else float(mv)
                num_s = f"{val:.2f}".rstrip("0").rstrip(".")
                return f"{prefix}{num_s}{suffix}"
            return ""
        return lbl

    # Radius (4) or Diameter (3)
    if dimtype in (3, 4) and _valid_pt(p10) and _valid_pt(p15):
        out.append(
            f'  <g stroke="{col}" stroke-width="1.4" opacity="0.9">'
            f'<line x1="{sx(p10[0]):.2f}" y1="{sy(p10[1]):.2f}" x2="{sx(p15[0]):.2f}" y2="{sy(p15[1]):.2f}"/>'
            f'<circle cx="{sx(p10[0]):.2f}" cy="{sy(p10[1]):.2f}" r="2.5" fill="{col}"/>'
            f'<circle cx="{sx(p15[0]):.2f}" cy="{sy(p15[1]):.2f}" r="2.5" fill="{col}"/>'
            f"</g>"
        )
        if _valid_pt(p11):
            out.append(
                f'  <line x1="{sx(p15[0]):.2f}" y1="{sy(p15[1]):.2f}" x2="{sx(p11[0]):.2f}" y2="{sy(p11[1]):.2f}" '
                f'stroke="{col}" stroke-width="1.2" opacity="0.75" stroke-dasharray="3 2"/>'
            )
            tx, ty = p11[0], p11[1]
        else:
            tx, ty = (p10[0] + p15[0]) / 2.0, (p10[1] + p15[1]) / 2.0
        label = _dim_label(prefix="R" if dimtype == 4 else "Ø")
        if label:
            out.append(
                f'  <text x="{sx(tx):.2f}" y="{sy(ty) - 5:.2f}" text-anchor="middle" fill="{col}" '
                f'font-family="{_FONT_SANS}" font-size="14">{xml_safe(label)}</text>'
            )
        return out

    # Angular (2 or 5)
    if dimtype in (2, 5) and _valid_pt(p13) and _valid_pt(p14) and (_valid_pt(p15) or _valid_pt(p10)):
        vertex = p15 if (dimtype == 5 and _valid_pt(p15)) else p10
        arc_pt = p10 if (dimtype == 5 and _valid_pt(p10)) else (p16 if _valid_pt(p16) else p11)
        if _valid_pt(vertex):
            vx, vy = vertex[0], vertex[1]
            g = [
                f'  <g stroke="{col}" stroke-width="1.4" opacity="0.9">',
                f'<line x1="{sx(vx):.2f}" y1="{sy(vy):.2f}" x2="{sx(p13[0]):.2f}" y2="{sy(p13[1]):.2f}" stroke-dasharray="3 2"/>',
                f'<line x1="{sx(vx):.2f}" y1="{sy(vy):.2f}" x2="{sx(p14[0]):.2f}" y2="{sy(p14[1]):.2f}" stroke-dasharray="3 2"/>',
            ]
            if _valid_pt(arc_pt):
                r = math.hypot(arc_pt[0] - vx, arc_pt[1] - vy)
                if math.isfinite(r) and r > 1e-6:
                    a1 = math.atan2(p13[1] - vy, p13[0] - vx)
                    a2 = math.atan2(p14[1] - vy, p14[0] - vx)
                    span = (a2 - a1) % _TAU
                    if span > math.pi:
                        a1, a2 = a2, a1
                        span = _TAU - span
                    ax1, ay1 = vx + r * math.cos(a1), vy + r * math.sin(a1)
                    ax2, ay2 = vx + r * math.cos(a2), vy + r * math.sin(a2)
                    r_px = max(r * scale, 2.0)
                    g.append(
                        f'<path d="M {sx(ax1):.2f} {sy(ay1):.2f} A {r_px:.2f} {r_px:.2f} 0 0 0 '
                        f'{sx(ax2):.2f} {sy(ay2):.2f}" fill="none"/>'
                    )
            g.append("</g>")
            out.append("".join(g))
            label = _dim_label(suffix="°")
            tpt = p11 if _valid_pt(p11) else (arc_pt if _valid_pt(arc_pt) else vertex)
            if label and _valid_pt(tpt):
                out.append(
                    f'  <text x="{sx(tpt[0]):.2f}" y="{sy(tpt[1]) - 5:.2f}" text-anchor="middle" fill="{col}" '
                    f'font-family="{_FONT_SANS}" font-size="14">{xml_safe(label)}</text>'
                )
            return out

    # Linear (0) or Aligned (1)
    if _valid_pt(p13) and _valid_pt(p14) and _valid_pt(p10):
        if dimtype == 1:
            # Aligned: project p10 onto normal of (p13 -> p14)
            dx, dy = p14[0] - p13[0], p14[1] - p13[1]
            length = math.hypot(dx, dy)
            if length > 1e-9:
                nx, ny = -dy / length, dx / length
                off = (p10[0] - p13[0]) * nx + (p10[1] - p13[1]) * ny
                d1 = (p13[0] + off * nx, p13[1] + off * ny)
                d2 = (p14[0] + off * nx, p14[1] + off * ny)
            else:
                d1, d2 = p13, p14
        else:
            if abs(p14[0] - p13[0]) >= abs(p14[1] - p13[1]):
                d1 = (p13[0], p10[1])
                d2 = (p14[0], p10[1])
            else:
                d1 = (p10[0], p13[1])
                d2 = (p10[0], p14[1])
        out.append(
            f'  <g stroke="{col}" stroke-width="1.4" opacity="0.9">'
            f'<line x1="{sx(p13[0]):.2f}" y1="{sy(p13[1]):.2f}" x2="{sx(d1[0]):.2f}" y2="{sy(d1[1]):.2f}" stroke-dasharray="3 2"/>'
            f'<line x1="{sx(p14[0]):.2f}" y1="{sy(p14[1]):.2f}" x2="{sx(d2[0]):.2f}" y2="{sy(d2[1]):.2f}" stroke-dasharray="3 2"/>'
            f'<line x1="{sx(d1[0]):.2f}" y1="{sy(d1[1]):.2f}" x2="{sx(d2[0]):.2f}" y2="{sy(d2[1]):.2f}"/>'
            f'<circle cx="{sx(d1[0]):.2f}" cy="{sy(d1[1]):.2f}" r="2.5" fill="{col}"/>'
            f'<circle cx="{sx(d2[0]):.2f}" cy="{sy(d2[1]):.2f}" r="2.5" fill="{col}"/>'
            f"</g>"
        )
        label = _dim_label()
        tx, ty = (p11[0], p11[1]) if _valid_pt(p11) else ((d1[0] + d2[0]) / 2.0, (d1[1] + d2[1]) / 2.0)
        if label:
            out.append(
                f'  <text x="{sx(tx):.2f}" y="{sy(ty) - 5:.2f}" text-anchor="middle" fill="{col}" '
                f'font-family="{_FONT_SANS}" font-size="14">{xml_safe(label)}</text>'
            )
    return out


# ---------------------------------------------------------------------------
# Pure-Python zero-dependency PNG software rasterizer fallback
# ---------------------------------------------------------------------------


def _encode_png_rgb(width: int, height: int, rgb: bytes | bytearray) -> bytes:
    stride = width * 3
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # Filter type None
        start = y * stride
        raw.extend(rgb[start : start + stride])

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def rasterize_records_png(
    layers: dict[str, int],
    records: list[dict[str, Any]],
    width_px: int = 1024,
    height_px: int = 1024,
) -> bytes:
    """Zero-dependency pure-Python software PNG rasterizer (guaranteed cross-platform fallback)."""
    w = max(200, min(1600, int(width_px)))
    h = max(200, min(1600, int(height_px)))
    bg = bytes((0x18, 0x1C, 0x24))
    buf = bytearray(bg * (w * h))

    def set_px(x: int, y: int, r: int, g: int, b: int, alpha: float = 1.0) -> None:
        if 0 <= x < w and 0 <= y < h:
            idx = (y * w + x) * 3
            if alpha >= 0.999:
                buf[idx] = r
                buf[idx + 1] = g
                buf[idx + 2] = b
            else:
                inv = 1.0 - alpha
                buf[idx] = int(buf[idx] * inv + r * alpha)
                buf[idx + 1] = int(buf[idx + 1] * inv + g * alpha)
                buf[idx + 2] = int(buf[idx + 2] * inv + b * alpha)

    def draw_line(x0: float, y0: float, x1: float, y1: float, rgb: tuple[int, int, int], thick: int = 1, alpha: float = 1.0) -> None:
        if not (_finite_pt(x0, y0) and _finite_pt(x1, y1)):
            return
        ix0, iy0 = int(round(x0)), int(round(y0))
        ix1, iy1 = int(round(x1)), int(round(y1))
        # Clip rough bounding box before stepping
        if max(ix0, ix1) < -thick or min(ix0, ix1) >= w + thick or max(iy0, iy1) < -thick or min(iy0, iy1) >= h + thick:
            return
        dx, dy = abs(ix1 - ix0), abs(iy1 - iy0)
        sx_d = 1 if ix0 < ix1 else -1
        sy_d = 1 if iy0 < iy1 else -1
        err = dx - dy
        r, g, b = rgb
        max_iter = w + h + 16
        steps = 0
        x, y = ix0, iy0
        while steps <= max_iter:
            if thick <= 1:
                set_px(x, y, r, g, b, alpha)
            else:
                set_px(x, y, r, g, b, alpha)
                set_px(x + 1, y, r, g, b, alpha)
                set_px(x, y + 1, r, g, b, alpha)
            if x == ix1 and y == iy1:
                break
            e2 = 2 * err
            if e2 > -dy:
                err -= dy
                x += sx_d
            if e2 < dx:
                err += dx
                y += sy_d
            steps += 1

    def fill_poly(pts_px: list[tuple[float, float]], rgb: tuple[int, int, int], alpha: float) -> None:
        pts_px = [(x, y) for x, y in pts_px if _finite_pt(x, y)]
        if len(pts_px) < 3:
            return
        ys = [p[1] for p in pts_px]
        y_lo = max(0, int(math.floor(min(ys))))
        y_hi = min(h - 1, int(math.ceil(max(ys))))
        r, g, b = rgb
        n = len(pts_px)
        for py in range(y_lo, y_hi + 1):
            scan_y = py + 0.5
            xs_hit: list[float] = []
            for i in range(n):
                x1, y1 = pts_px[i]
                x2, y2 = pts_px[(i + 1) % n]
                if (y1 <= scan_y < y2) or (y2 <= scan_y < y1):
                    xh = x1 + (scan_y - y1) * (x2 - x1) / (y2 - y1)
                    if _finite(xh):
                        xs_hit.append(xh)
            xs_hit.sort()
            for i in range(0, len(xs_hit) - 1, 2):
                x_lo = max(0, int(math.floor(xs_hit[i])))
                x_hi = min(w - 1, int(math.ceil(xs_hit[i + 1])))
                for px in range(x_lo, x_hi + 1):
                    set_px(px, py, r, g, b, alpha)

    xmin, xmax, ymin, ymax = _compute_bounds(records)
    span_x = max(xmax - xmin, 1e-3)
    span_y = max(ymax - ymin, 1e-3)
    if not (_finite(span_x) and _finite(span_y)):
        xmin, xmax, ymin, ymax = 0.0, 100.0, 0.0, 100.0
        span_x, span_y = 100.0, 100.0
    pad = max(24.0, w * 0.05)
    avail_w = max(w - 2 * pad, 80.0)
    avail_h = max(h - 2 * pad, 80.0)
    scale = min(avail_w / span_x, avail_h / span_y)
    if not math.isfinite(scale) or scale <= 0.0:
        scale = 1.0
    ox = pad + (avail_w - span_x * scale) / 2.0
    oy = pad + (avail_h - span_y * scale) / 2.0

    def sx(x: float) -> float:
        return ox + (x - xmin) * scale

    def sy(y: float) -> float:
        return oy + (ymax - y) * scale

    step = _compute_grid_step(span_x, span_y)
    grid_rgb = (0x25, 0x2B, 0x37)
    for gx in _grid_positions(xmin, xmax, step):
        px = sx(gx)
        if _finite(px) and 12 <= px <= w - 12:
            draw_line(px, 12, px, h - 12, grid_rgb, thick=1)
    for gy in _grid_positions(ymin, ymax, step):
        py = sy(gy)
        if _finite(py) and 12 <= py <= h - 12:
            draw_line(12, py, w - 12, py, grid_rgb, thick=1)

    for rec in records:
        t = rec.get("type")
        lay = str(rec.get("layer", "0"))
        rgb = _hex_to_rgb(aci_color(int(rec.get("color", 256)), layers.get(lay, 7), int(rec.get("tc", 0))))
        if t == "LINE":
            draw_line(sx(rec["x1"]), sy(rec["y1"]), sx(rec["x2"]), sy(rec["y2"]), rgb, thick=2)
        elif t == "LWPOLYLINE":
            verts = rec.get("verts") or []
            n = len(verts)
            count = n if rec.get("closed") else max(0, n - 1)
            for i in range(count):
                x1, y1, b = verts[i]
                x2, y2, _ = verts[(i + 1) % n]
                seg_pts = [(x1, y1)] + expand_bulge_seg(x1, y1, x2, y2, b, max_steps=32)
                for j in range(len(seg_pts) - 1):
                    draw_line(sx(seg_pts[j][0]), sy(seg_pts[j][1]), sx(seg_pts[j + 1][0]), sy(seg_pts[j + 1][1]), rgb, thick=2)
        elif t == "CIRCLE":
            cx, cy, r = rec.get("cx"), rec.get("cy"), rec.get("r")
            if not (isinstance(cx, (int, float)) and isinstance(cy, (int, float)) and isinstance(r, (int, float))):
                continue
            if not (_finite_pt(cx, cy) and _finite(r) and r > 0.0):
                continue
            r_px = r * scale * 0.5
            steps = 96 if (not _finite(r_px) or r_px >= 96.0) else max(24, int(r_px))
            prev = (sx(cx + r), sy(cy))
            for k in range(1, steps + 1):
                a = _TAU * k / steps
                cur = (sx(cx + r * math.cos(a)), sy(cy + r * math.sin(a)))
                draw_line(prev[0], prev[1], cur[0], cur[1], rgb, thick=2)
                prev = cur
        elif t == "ARC":
            cx, cy, r, sa, ea = rec.get("cx"), rec.get("cy"), rec.get("r"), rec.get("sa"), rec.get("ea")
            if not all(isinstance(v, (int, float)) and _finite(v) for v in (cx, cy, r, sa, ea)) or r <= 0.0:
                continue
            span = _normalize_arc_span(sa, ea, ccw=True)
            if span is not None and _finite(span):
                steps = max(12, min(72, int(math.ceil(span / (math.pi / 18.0)))))
                prev = (sx(cx + r * math.cos(sa)), sy(cy + r * math.sin(sa)))
                for k in range(1, steps + 1):
                    a = sa + span * k / steps
                    cur = (sx(cx + r * math.cos(a)), sy(cy + r * math.sin(a)))
                    draw_line(prev[0], prev[1], cur[0], cur[1], rgb, thick=2)
                    prev = cur
        elif t in ("ELLIPSE", "SPLINE"):
            pts = rec.get("_pts") or []
            for i in range(len(pts) - 1):
                draw_line(sx(pts[i][0]), sy(pts[i][1]), sx(pts[i + 1][0]), sy(pts[i + 1][1]), rgb, thick=2)
        elif t in ("SOLID", "3DFACE"):
            pts = [
                (spx, spy)
                for px, py in (rec.get("pts") or [])
                if _finite_pt(px, py)
                for spx, spy in ((sx(px), sy(py)),)
                if _finite_pt(spx, spy)
            ]
            if len(pts) >= 3:
                fill_poly(pts, rgb, 0.42 if t == "SOLID" else 0.18)
                for i in range(len(pts)):
                    p1, p2 = pts[i], pts[(i + 1) % len(pts)]
                    draw_line(p1[0], p1[1], p2[0], p2[1], rgb, thick=1)
        elif t == "HATCH":
            alpha = 0.35 if rec.get("solid") else 0.18
            for loop in rec.get("loops") or []:
                pts = [
                    (spx, spy)
                    for px, py in loop
                    if _finite_pt(px, py)
                    for spx, spy in ((sx(px), sy(py)),)
                    if _finite_pt(spx, spy)
                ]
                if len(pts) >= 3:
                    fill_poly(pts, rgb, alpha)
                for i in range(len(pts)):
                    p1, p2 = pts[i], pts[(i + 1) % len(pts)]
                    draw_line(p1[0], p1[1], p2[0], p2[1], rgb, thick=1)
        elif t in ("POINT", "INSERT"):
            rx, ry = rec.get("x"), rec.get("y")
            if isinstance(rx, (int, float)) and isinstance(ry, (int, float)) and _finite_pt(rx, ry):
                px, py = sx(rx), sy(ry)
                draw_line(px - 5, py, px + 5, py, rgb, thick=2)
                draw_line(px, py - 5, px, py + 5, rgb, thick=2)
        elif t == "DIMENSION":
            p10, p13, p14, p15 = rec.get("p10"), rec.get("p13"), rec.get("p14"), rec.get("p15")
            dt = int(rec.get("dimtype", 0)) & 7
            if dt in (3, 4) and p10 and p15 and _finite_pt(p10[0], p10[1]) and _finite_pt(p15[0], p15[1]):
                draw_line(sx(p10[0]), sy(p10[1]), sx(p15[0]), sy(p15[1]), rgb, thick=1)
            elif p13 and p14 and p10 and _finite_pt(p13[0], p13[1]) and _finite_pt(p14[0], p14[1]) and _finite_pt(p10[0], p10[1]):
                dx13 = p14[0] - p13[0]
                dy13 = p14[1] - p13[1]
                if not (_finite(dx13) and _finite(dy13)):
                    continue
                if abs(dx13) >= abs(dy13):
                    d1, d2 = (p13[0], p10[1]), (p14[0], p10[1])
                else:
                    d1, d2 = (p10[0], p13[1]), (p10[0], p14[1])
                draw_line(sx(p13[0]), sy(p13[1]), sx(d1[0]), sy(d1[1]), rgb, thick=1)
                draw_line(sx(p14[0]), sy(p14[1]), sx(d2[0]), sy(d2[1]), rgb, thick=1)
                draw_line(sx(d1[0]), sy(d1[1]), sx(d2[0]), sy(d2[1]), rgb, thick=1)

    return _encode_png_rgb(w, h, buf)


# ---------------------------------------------------------------------------
# Cross-platform SVG -> PNG backend dispatcher
# ---------------------------------------------------------------------------


def _no_window_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _find_windows_browser() -> Path | None:
    """Locate preinstalled Microsoft Edge or Google Chrome for headless SVG rasterization."""
    candidates: list[Path] = []
    for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env_key, "").strip()
        if not base:
            continue
        bp = Path(base)
        candidates.extend(
            [
                bp / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                bp / "Google" / "Chrome" / "Application" / "chrome.exe",
            ]
        )
    for name in ("msedge.exe", "msedge", "chrome.exe", "chrome"):
        w = shutil.which(name)
        if w:
            candidates.append(Path(w))
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _try_cli_svg_to_png(svg_path: Path, png_path: Path, max_size: int) -> bool:
    kw = _no_window_kwargs()
    tools: list[tuple[str, list[str]]] = [
        ("resvg", ["resvg", "--width", str(max_size), "--height", str(max_size), str(svg_path), str(png_path)]),
        ("rsvg-convert", ["rsvg-convert", "-w", str(max_size), "-h", str(max_size), "-o", str(png_path), str(svg_path)]),
        ("inkscape", ["inkscape", str(svg_path), f"--export-filename={png_path}", f"--export-width={max_size}", f"--export-height={max_size}"]),
        ("magick", ["magick", "-background", "#181C24", str(svg_path), "-resize", f"{max_size}x{max_size}", str(png_path)]),
    ]
    for bin_name, cmd in tools:
        found = shutil.which(bin_name)
        if not found:
            continue
        cmd = [found] + cmd[1:]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=20, **kw)
            if proc.returncode == 0 and png_path.is_file() and png_path.stat().st_size > 64:
                return True
        except Exception:
            continue
    return False


def _try_browser_svg_to_png(svg_text: str, tmp_dir: Path, png_path: Path, max_size: int) -> bool:
    browser = _find_windows_browser()
    if browser is None:
        return False
    html_path = tmp_dir / "preview.html"
    profile_dir = tmp_dir / "browser-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    html_doc = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>html,body{margin:0;padding:0;width:100%;height:100%;overflow:hidden;background:#181C24}"
        "svg{display:block;width:100vw;height:100vh}</style></head>"
        f"<body>{svg_text}</body></html>"
    )
    html_path.write_text(html_doc, encoding="utf-8")
    kw = _no_window_kwargs()
    for headless_flag in ("--headless=new", "--headless"):
        cmd = [
            str(browser),
            headless_flag,
            "--disable-gpu",
            "--hide-scrollbars",
            "--force-device-scale-factor=1",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            f"--user-data-dir={profile_dir}",
            f"--window-size={max_size},{max_size}",
            f"--screenshot={png_path}",
            html_path.resolve().as_uri(),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=25, **kw)
            if proc.returncode == 0 and png_path.is_file() and png_path.stat().st_size > 64:
                return True
        except Exception:
            continue
    return False


def render_svg_to_png(
    svg_text: str,
    layers: dict[str, int],
    records: list[dict[str, Any]],
    max_size: int,
    tmp_dir: Path,
) -> tuple[bytes, str]:
    """Render SVG preview to PNG bytes across macOS and Windows; returns (png_bytes, backend)."""
    svg_path = tmp_dir / "preview.svg"
    svg_path.write_text(svg_text, encoding="utf-8")
    png_path = tmp_dir / "preview.png"

    # 1. macOS native QuickLook thumbnailer (zero deps, full CJK + SVG support)
    if sys.platform == "darwin" and shutil.which("qlmanage"):
        try:
            ql = subprocess.run(
                ["qlmanage", "-t", "-s", str(max_size), "-o", str(tmp_dir), str(svg_path)],
                capture_output=True,
                text=True,
                timeout=20,
            )
            ql_png = tmp_dir / "preview.svg.png"
            if ql.returncode == 0 and ql_png.is_file() and ql_png.stat().st_size > 64:
                return ql_png.read_bytes(), "qlmanage"
        except Exception:
            pass

    # 2. Fast CLI SVG rasterizers (cross-platform)
    if _try_cli_svg_to_png(svg_path, png_path, max_size):
        return png_path.read_bytes(), "cli-svg"

    # 3. Windows / desktop Chromium/Edge headless SVG rasterizer
    if sys.platform == "win32" and _try_browser_svg_to_png(svg_text, tmp_dir, png_path, max_size):
        return png_path.read_bytes(), "browser-headless"

    # 4. Pure-Python stdlib PNG rasterizer fallback (guaranteed never to fail)
    return rasterize_records_png(layers, records, width_px=min(max_size, 1200), height_px=min(max_size, 1200)), "stdlib-raster"
