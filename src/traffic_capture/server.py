"""Minimal HTTP surface for the recorder: /healthz, /retention.json, /status, /latest.jpg.

No framework, no build step: one ThreadingHTTPServer in the recorder process.
"""

from __future__ import annotations

import html
import json
from datetime import UTC, datetime
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from .recorder import Recorder

STATIC_DIR = Path(__file__).resolve().parent / "static"

# House theme: the tokens and base rules of ui-registry @nb/theme
# (http://ryzen:3012/r/theme.json?version=1.18.0), inlined verbatim so the
# page stays a single self-contained HTML document with no build step or
# external CSS fetch. Page-specific rules follow the theme rules.
STATUS_PAGE_CSS = """
:root{color-scheme:dark;--bg:#0b1220;--bg-raised:rgba(30,41,59,.72);--bg-sunken:rgba(2,6,16,.45);--bg-hover:rgba(51,65,85,.6);--bg-selected:#3b4a63;--bg-overlay:rgba(11,18,32,.95);--line:rgba(148,163,184,.16);--line-strong:rgba(148,163,184,.3);--ink:#e2e8f0;--ink-dim:#cbd5e1;--ink-muted:rgba(226,232,240,.62);--ink-faint:rgba(226,232,240,.42);--ink-strong:#f1f5f9;--accent:#38bdf8;--accent-soft:rgba(56,189,248,.16);--accent-line:rgba(56,189,248,.45);--accent-line-strong:rgba(56,189,248,.62);--ok:#34d399;--ok-bg:rgba(52,211,153,.18);--warn:#fb923c;--warn-bg:rgba(251,146,60,.18);--bad:#f87171;--bad-bg:rgba(248,113,113,.22);--neutral:#94a3b8;--neutral-bg:rgba(148,163,184,.16);--mark:#fcd34d;--mark-bg:rgba(252,211,77,.2);--safe-top:env(safe-area-inset-top,0px);--safe-right:env(safe-area-inset-right,0px);--safe-bottom:env(safe-area-inset-bottom,0px);--safe-left:env(safe-area-inset-left,0px);--tap:2rem;--radius:8px;--radius-sm:6px;--radius-pill:999px;--sans:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;--mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace}
*{box-sizing:border-box}
html,body{background:var(--bg);-webkit-text-size-adjust:100%}
body{margin:0;font-family:var(--sans);font-size:13px;line-height:1.45;color:var(--ink);-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline;text-underline-offset:2px}
img,svg,video,canvas,iframe,table{max-width:100%}
code,kbd,.num{font-family:var(--mono);font-variant-numeric:tabular-nums}
code{font-size:.92em;background:var(--bg-sunken);border:1px solid var(--line);border-radius:4px;padding:0 4px}
::selection{background:rgba(125,211,252,.28)}
:focus-visible{outline:2px solid var(--accent);outline-offset:1px;border-radius:3px}
.micro{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--ink-muted)}
.section-title{font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.06em;color:var(--ink-muted);margin:16px 0 6px}
.lede{margin:0 0 4px;font-size:15px;font-weight:600;letter-spacing:-.005em;color:var(--ink)}
.sub-lede{margin:0 0 16px;color:var(--ink-muted);max-width:60ch}
.card{background:var(--bg-raised);border:1px solid var(--line);border-radius:var(--radius)}
.pill{display:inline-block;font-size:10px;font-weight:600;padding:1px 7px;border-radius:var(--radius-pill);white-space:nowrap;background:var(--neutral-bg);color:var(--neutral)}
.pill.ok{background:var(--ok-bg);color:var(--ok)}
.pill.warn{background:var(--warn-bg);color:var(--warn)}
.pill.bad{background:var(--bad-bg);color:var(--bad)}
.pill.info{background:var(--accent-soft);color:var(--accent)}
.hint{color:var(--ink-muted);font-size:11px}
.quiet{color:var(--ink-faint)}
.muted{color:var(--ink-muted)}
mark{background:var(--mark-bg);color:var(--mark);border-radius:2px;padding:0 1px}
@media (max-width:600px){body{font-size:12.5px}}
/* traffic-capture status page */
.topbar{position:sticky;top:0;z-index:10;background:var(--bg-overlay);border-bottom:1px solid var(--line);padding-top:var(--safe-top)}
.topbar .wrap{padding-top:10px;padding-bottom:10px}
.bar{display:flex;align-items:center;justify-content:space-between;gap:12px}
.wordmark{font-weight:600;letter-spacing:-.005em;color:var(--ink-strong)}
.wrap{max-width:68rem;margin:0 auto;padding:16px calc(16px + var(--safe-right)) calc(24px + var(--safe-bottom)) calc(16px + var(--safe-left))}
.stats{margin:0;width:100%}
.stats tr{border-bottom:1px solid var(--line)}
.stats tr:last-child{border-bottom:0}
.stats th{text-align:left;padding:8px 12px;width:15rem;vertical-align:baseline;font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;color:var(--ink-muted)}
.stats td{padding:8px 12px 8px 0;color:var(--ink);font-variant-numeric:tabular-nums}
.stats td.val{font-family:var(--mono);font-size:12px}
.still{padding:10px}
.still button.zoom{display:block;position:relative;width:100%;padding:0;border:0;background:none;cursor:zoom-in;font:inherit;color:inherit;text-align:left;-webkit-tap-highlight-color:transparent}
.still img{display:block;width:100%;height:auto;border-radius:var(--radius-sm);border:1px solid var(--line)}
.still button.zoom::after{content:"\u26f6 full screen";position:absolute;right:10px;bottom:10px;font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.05em;padding:2px 7px;border-radius:var(--radius-pill);background:rgba(11,18,32,.72);color:var(--ink);border:1px solid var(--line-strong);pointer-events:none}
.still .empty{padding:16px;color:var(--ink-muted)}
.hero{padding:14px 16px;margin-top:12px;border-color:var(--accent-line);background:linear-gradient(180deg,var(--accent-soft),transparent 70%),var(--bg-raised)}
.hero-head{display:flex;align-items:baseline;justify-content:space-between;gap:8px;margin-bottom:8px}
.hero-pct{font-size:22px;font-weight:700;letter-spacing:-.02em;color:var(--ink-strong);font-variant-numeric:tabular-nums}
.hero-pct.ok{color:var(--ok)}
.pbar{display:block;width:100%;height:14px;border-radius:999px;background:var(--bg-sunken);border:1px solid var(--line);overflow:hidden}
.pbar>i{display:block;height:100%;background:var(--accent);border-radius:999px}
.pbar.ok>i{background:var(--ok)}
.hero-line{margin-top:10px;font-family:var(--mono);font-size:12px;color:var(--ink-dim)}
.fs{position:fixed;inset:0;z-index:100;background:#000;display:flex;align-items:center;justify-content:center;cursor:zoom-out;padding:calc(8px + var(--safe-top)) calc(8px + var(--safe-right)) calc(8px + var(--safe-bottom)) calc(8px + var(--safe-left))}
.fs[hidden]{display:none}
.fs img{display:block;max-width:100%;max-height:100%;width:auto;height:auto;object-fit:contain;border:0;border-radius:0}
.fs .close{position:absolute;top:calc(8px + var(--safe-top));right:calc(8px + var(--safe-right));min-width:var(--tap);min-height:var(--tap);border-radius:var(--radius-pill);border:1px solid var(--line-strong);background:rgba(11,18,32,.72);color:var(--ink);font-size:16px;line-height:1;cursor:pointer}
.fs .close:hover{background:var(--bg-hover)}
body.fs-open{overflow:hidden}
footer{padding-top:4px}
@media (max-width:600px){.stats th{display:block;width:auto;padding:8px 12px 0}.stats td{display:block;padding:0 12px 8px}}
"""


def _esc(value: object) -> str:
    return html.escape("" if value is None else str(value))


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def _static_bytes(name: str) -> bytes | None:
    path = STATIC_DIR / name
    try:
        return path.read_bytes()
    except OSError:
        return None


MANIFEST = json.dumps(
    {
        "name": "traffic-capture",
        "short_name": "traffic",
        "description": "Highway traffic recorder status page.",
        "start_url": "/status",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b1220",
        "theme_color": "#0b1220",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    },
    indent=2,
)


@lru_cache(maxsize=8)
def _zone(name: str):
    try:
        return ZoneInfo(name or "America/New_York")
    except Exception:  # noqa: BLE001 - missing tzdata falls back to UTC
        return UTC


def _fmt_local_dt(dt: datetime, tz_name: str, now_local: datetime) -> str:
    loc = dt.astimezone(_zone(tz_name))
    if loc.date() == now_local.date():
        return loc.strftime("%H:%M:%S %Z")
    return loc.strftime("%Y-%m-%d %H:%M %Z")


def _fmt_local_iso(value: str | None, tz_name: str, now_local: datetime) -> str:
    if not value:
        return "n/a"
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    return _fmt_local_dt(dt, tz_name, now_local)


def _fmt_local_mtime(path: str, tz_name: str, now_local: datetime) -> str:
    try:
        return _fmt_local_dt(
            datetime.fromtimestamp(Path(path).stat().st_mtime, tz=UTC),
            tz_name,
            now_local,
        )
    except OSError:
        return "n/a"


def iso_mtime(path: str) -> str:
    try:
        dt = datetime.fromtimestamp(Path(path).stat().st_mtime, tz=UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return "n/a"


def _fmt_duration(seconds: float) -> str:
    total = int(round(seconds))
    m, sec = divmod(max(0, total), 60)
    return f"{m}:{sec:02d}"


def _fmt_interval(seconds: float) -> str:
    if seconds >= 3600 and seconds % 3600 == 0:
        h = int(seconds // 3600)
        return f"{h} h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds // 60)} min"
    return f"{seconds:g} s"


def _disk_cell(snap: dict, extrap_gb_day: float) -> str:
    """Dataset footprint, free space, and projected 90-day steady-state size."""
    free = snap.get("disk_free_gb")
    if free is None:
        return _esc("unknown")
    ret = snap.get("retention") or {}
    parts = []
    ds_bytes = ret.get("dataset_bytes")
    if ds_bytes is None:
        ds_bytes = ret.get("bytes")
    if ds_bytes is not None:
        parts.append(f"{_fmt_bytes(int(ds_bytes))} used by this dataset")
    parts.append(f"{free:.1f} GB free")
    target = int(snap.get("retention_days") or 0)
    if target > 0 and extrap_gb_day > 0:
        steady_gb = extrap_gb_day * target
        est = f"~{extrap_gb_day:.1f} GB/day → ~{steady_gb:.0f} GB at {target}-day steady state"
        if steady_gb <= free:
            est += " (fits)"
        else:
            est += f" (exceeds free by ~{steady_gb - free:.0f} GB)"
        parts.append(est)
    return _esc(" — ".join(parts))


def _retention_payload(snap: dict) -> dict:
    """Flat JSON view of retention progress for dashboard widgets (gethomepage)."""
    target = int(snap.get("retention_days") or 0)
    ret = snap.get("retention") or {}
    have = int(ret.get("day_count") or 0)
    pct = 0.0
    if target > 0:
        pct = round(max(0.0, min(100.0, have / target * 100.0)), 1)
    free_gb = snap.get("disk_free_gb")
    return {
        "days": f"{have} / {target}" if target > 0 else "off",
        "day_count": have,
        "target_days": target,
        "percent": pct,
        "segments": int(ret.get("segments") or 0),
        "dataset_bytes": int(ret.get("dataset_bytes") or ret.get("bytes") or 0),
        "free_bytes": None if free_gb is None else int(free_gb * 1024**3),
        "oldest_day": ret.get("oldest_day"),
        "target_reached": bool(ret.get("alerted")) or (target > 0 and have >= target),
        "scanned_at": ret.get("scanned_at"),
    }


def _retention_hero(snap: dict) -> str:
    """Prominent top card: retained-days progress towards the retention target."""
    target = int(snap.get("retention_days") or 0)
    ret = snap.get("retention") or {}
    if target <= 0:
        return (
            '<section class="card hero"><div class="hero-line">'
            "retention disabled</div></section>"
        )
    have = int(ret.get("day_count") or 0)
    pct = max(0.0, min(100.0, have / target * 100.0))
    reached = bool(ret.get("alerted")) or have >= target
    cls = "ok" if reached else ""
    bar = f'<span class="pbar {cls}"><i style="width:{pct:.1f}%"></i></span>'
    text = f"{have} of {target} days ({pct:.0f}%)"
    if ret.get("segments") is not None:
        text += f" — {ret['segments']} segments"
    if reached:
        text += " — target reached"
    oldest = ret.get("oldest_day")
    if oldest:
        try:
            oldest_fmt = datetime.strptime(oldest, "%Y-%m-%d").strftime("%a %d %b %Y")
        except ValueError:
            oldest_fmt = oldest
        text += f" — oldest {oldest_fmt}"
    return (
        '<section class="card hero">'
        '<div class="hero-head">'
        '<span class="micro">Retention progress</span>'
        f'<span class="hero-pct {cls}">{pct:.0f}%</span>'
        "</div>"
        f"{bar}"
        f'<div class="hero-line">{_esc(text)}</div>'
        "</section>"
    )


def render_status_page(snap: dict) -> str:
    now = snap["now"]
    tz_name = snap.get("display_tz") or "America/New_York"
    mid = datetime.fromtimestamp(now, tz=UTC)
    now_local = mid.astimezone(_zone(tz_name))
    elapsed_today = mid.hour * 3600 + mid.minute * 60 + mid.second
    elapsed_today = max(1, elapsed_today)
    bytes_today = snap["bytes_today"]
    hist_gb_day = (snap.get("retention") or {}).get("gb_per_day")
    if hist_gb_day and hist_gb_day > 0:
        extrap_gb_day = float(hist_gb_day)
        rate_text = f"~{extrap_gb_day:.2f} GB/day average over retained data"
    else:
        extrap_gb_day = (bytes_today / elapsed_today) * 86400 / 1e9
        rate_text = f"~{extrap_gb_day:.2f} GB/day extrapolated"

    recording = bool(snap["recording"])
    rec_text = "recording" if recording else "not recording"
    if snap.get("stopped_reason"):
        rec_text += f" — {snap['stopped_reason']}"
    pill_cls = "ok" if recording else "bad"

    disk_text = _disk_cell(snap, extrap_gb_day)

    last_gap = snap.get("last_gap")
    if last_gap:
        gap_to = (
            _fmt_local_iso(last_gap.get("to"), tz_name, now_local)
            if last_gap.get("to")
            else "open"
        )
        gap_text = (
            f"{_fmt_local_iso(last_gap.get('from'), tz_name, now_local)} → {gap_to} "
            f"({last_gap.get('reason')})"
        )
    else:
        gap_text = "none"

    guard_taken = ""
    if snap.get("latest_frame_path"):
        guard_mtime = _fmt_local_mtime(snap["latest_frame_path"], tz_name, now_local)
        checked = (snap.get("guard") or {}).get("checked_at")
        guard_taken = _fmt_local_iso(checked, tz_name, now_local) if checked else guard_mtime

    stream_taken = ""
    if snap.get("latest_stream_path"):
        stream_taken = _fmt_local_mtime(
            snap["latest_stream_path"], tz_name, now_local
        )

    guard = snap.get("guard") or {}
    g_state = guard.get("state") or "unknown"
    g_cls = {"ok": "ok", "moved": "bad", "unmatched": "warn"}.get(g_state, "")
    g_drift = guard.get("drift_px")
    g_parts = [g_state]
    if g_drift is not None:
        g_parts.append(f"drift {g_drift:.1f} px at {guard.get('landmark') or 'n/a'}")
    if guard.get("checked_at"):
        g_parts.append(
            f"checked {_fmt_local_iso(guard['checked_at'], tz_name, now_local)}"
        )
    if guard.get("baseline_hour") is not None:
        base = f"baseline {guard['baseline_hour']:02d}:00"
        if guard.get("baseline_at"):
            base += f" ({_fmt_local_iso(guard['baseline_at'], tz_name, now_local)})"
        if guard.get("baselines"):
            base += f" of {guard['baselines']}"
        g_parts.append(base)
    g_parts.append(f"tolerance {guard.get('tolerance_px', snap.get('guard_tolerance_px', 8)):g} px")
    g_text = " · ".join(g_parts)

    rows = [
        ("Recording", f'<span class="pill {pill_cls}">{_esc(rec_text)}</span>'),
        (
            "Bytes written today",
            _esc(f"{_fmt_bytes(bytes_today)} — {rate_text}"),
        ),
        ("Disk space", _esc(disk_text)),
        ("Gaps today", _esc(snap["gaps_today"])),
    ]
    if last_gap:
        rows.append(("Last gap", _esc(gap_text)))
    rows += [
        (
            "Camera position guard",
            f'<span class="pill {g_cls}">{_esc(g_state)}</span> '
            f'<span class="hint">{_esc(g_text)}</span>',
        ),
        (
            "Config",
            _esc(
                f"{snap['fps']} fps, CRF {snap['crf']}, "
                f"segment {_fmt_interval(float(snap['segment_seconds']))}, "
                f"guard every {_fmt_interval(guard.get('interval_seconds', 3600.0))}"
            ),
        ),
    ]
    rows_html = "\n".join(
        f'<tr><th>{_esc(k)}</th><td class="val">{v}</td></tr>' for k, v in rows
    )
    guard_img = (
        '<button class="zoom" type="button" data-shot="guard" '
        'aria-label="Expand guard frame to full screen">'
        f'<img src="/latest.jpg?t={int(now)}" alt="latest guard frame">'
        "</button>"
        if snap.get("latest_frame_path")
        else '<p class="empty">No guard frame captured yet.</p>'
    )
    stream_img = (
        '<button class="zoom" type="button" data-shot="stream" '
        'aria-label="Expand traffic stream frame to full screen">'
        f'<img src="/latest-stream.jpg?t={int(now)}" alt="latest traffic stream frame">'
        "</button>"
        if snap.get("latest_stream_path")
        else '<p class="empty">No stream frame captured yet.</p>'
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>traffic-capture status</title>
<meta http-equiv="refresh" content="10">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="icon" href="/favicon.png" sizes="32x32" type="image/png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="manifest" href="/manifest.webmanifest">
<meta name="theme-color" content="#0b1220">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="traffic-capture">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<style>{STATUS_PAGE_CSS}</style>
</head>
<body>
<header class="topbar">
<div class="wrap bar">
<span class="wordmark">traffic-capture</span>
<span class="pill {pill_cls}">{_esc(rec_text)}</span>
</div>
</header>
<main class="wrap">
{_retention_hero(snap)}
<p class="lede" style="margin-top:16px">Highway traffic recorder</p>
<h2 class="section-title">Latest traffic stream <span class="quiet" style="text-transform:none;letter-spacing:0">— taken {_esc(stream_taken or "n/a")}</span></h2>
<div class="card still">
{stream_img}
</div>
<h2 class="section-title">Latest guard frame <span class="quiet" style="text-transform:none;letter-spacing:0">— taken {_esc(guard_taken or "n/a")}</span></h2>
<div class="card still">
{guard_img}
</div>
<h2 class="section-title">Recorder</h2>
<div class="card">
<table class="stats">
{rows_html}
</table>
</div>
<footer class="micro" style="margin-top:12px">Refreshes every 10 s · tap an image to expand</footer>
</main>
<div class="fs" id="fs" hidden>
<img id="fs-img" alt="">
<button class="close" type="button" aria-label="Close full screen">\u2715</button>
</div>
<script>
(function () {{
  var KEY = 'trafficCaptureFullscreen';
  var fs = document.getElementById('fs');
  var fimg = document.getElementById('fs-img');
  function open(key) {{
    var img = document.querySelector('.zoom[data-shot="' + key + '"] img');
    if (!img) return;
    fimg.src = img.currentSrc || img.src;
    fimg.alt = img.alt;
    fs.hidden = false;
    document.body.classList.add('fs-open');
  }}
  function close() {{
    fs.hidden = true;
    fimg.removeAttribute('src');
    document.body.classList.remove('fs-open');
    try {{ sessionStorage.removeItem(KEY); }} catch (e) {{}}
  }}
  document.querySelectorAll('.zoom').forEach(function (btn) {{
    btn.addEventListener('click', function () {{
      var key = btn.getAttribute('data-shot');
      open(key);
      try {{ sessionStorage.setItem(KEY, key); }} catch (e) {{}}
    }});
  }});
  fs.addEventListener('click', close);
  document.addEventListener('keydown', function (e) {{
    if (e.key === 'Escape' && !fs.hidden) close();
  }});
  try {{
    var saved = sessionStorage.getItem(KEY);
    if (saved) open(saved);
  }} catch (e) {{}}
}})();
</script>
</body>
</html>
"""


STATIC_ROUTES = {
    "/favicon.svg": "image/svg+xml",
    "/favicon.png": "image/png",
    "/favicon-64.png": "image/png",
    "/apple-touch-icon.png": "image/png",
    "/icon-192.png": "image/png",
    "/icon-512.png": "image/png",
    "/icon-maskable-512.png": "image/png",
}


class _Handler(BaseHTTPRequestHandler):
    server_version = "traffic-capture/0.1"
    recorder: Recorder  # set on the subclass created in make_server

    _head = False

    def _send(self, status: int, content_type: str, body: bytes, extra=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if not extra or "Cache-Control" not in extra:
            self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if not self._head:
            self.wfile.write(body)

    def do_HEAD(self) -> None:  # noqa: N802
        self._head = True
        self.do_GET()

    def _path(self) -> str:
        return self.path.split("?", 1)[0]

    def _health_payload(self) -> tuple[int, dict]:
        rec = self.recorder
        snap = rec.snapshot()
        now = snap["now"]
        # grace is measured from process start
        uptime = now - rec.start_wall
        age = snap["last_frame_age_s"]
        recording = bool(snap["recording"])
        recently_recorded = recording and age is not None and age <= 30.0
        in_grace = uptime <= rec.config.health_unrecorded_grace_seconds
        ok = recently_recorded or in_grace
        payload = {
            "status": "ok" if ok else "error",
            "ok": ok,
            "recording": recording,
            "last_frame_age_s": age,
            "disk_free_gb": (
                None if snap["disk_free_gb"] is None else round(snap["disk_free_gb"], 1)
            ),
            "stopped_reason": snap["stopped_reason"],
            "segments_today": snap["segments_today"],
            "gaps_today": snap["gaps_today"],
            "guard": {
                "state": (snap.get("guard") or {}).get("state", "unknown"),
                "drift_px": (snap.get("guard") or {}).get("drift_px"),
                "checked_at": (snap.get("guard") or {}).get("checked_at"),
            },
        }
        return (200 if ok else 503), payload

    def do_GET(self) -> None:  # noqa: N802
        path = self._path()
        rec = self.recorder
        if path == "/healthz":
            status, payload = self._health_payload()
            self._send(
                status, "application/json", json.dumps(payload).encode("utf-8")
            )
            return
        if path == "/retention.json":
            snap = rec.snapshot()
            body = json.dumps(_retention_payload(snap)).encode("utf-8")
            self._send(200, "application/json", body)
            return
        if path in ("/", "/status"):
            if path == "/":
                self.send_response(302)
                self.send_header("Location", "/status")
                self.end_headers()
                return
            snap = rec.snapshot()
            body = render_status_page(snap).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", body)
            return
        if path == "/latest.jpg":
            self._serve_latest("latest_frame_path")
            return
        if path == "/latest-stream.jpg":
            self._serve_latest("latest_stream_path")
            return
        if path == "/manifest.webmanifest":
            self._send(
                200,
                "application/manifest+json",
                MANIFEST.encode("utf-8"),
                {"Cache-Control": "public, max-age=3600"},
            )
            return
        if path in STATIC_ROUTES:
            data = _static_bytes(path.lstrip("/"))
            if data is not None:
                self._send(
                    200,
                    STATIC_ROUTES[path],
                    data,
                    {"Cache-Control": "public, max-age=86400"},
                )
                return
        self._send(404, "text/plain", b"not found\n")

    def _serve_latest(self, key: str) -> None:
        rec = self.recorder
        snap = rec.snapshot()
        image_path = snap.get(key)
        if not image_path:
            self._send(404, "text/plain", b"no frame yet\n")
            return
        try:
            resolved = Path(image_path).resolve()
            root = Path(rec.config.output_dir).resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            self._send(404, "text/plain", b"no frame yet\n")
            return
        try:
            data = resolved.read_bytes()
        except OSError:
            self._send(404, "text/plain", b"no frame yet\n")
            return
        self._send(200, "image/jpeg", data)

    def log_message(self, fmt: str, *args) -> None:
        """Quiet the default one-line-per-request stderr logging."""


def make_server(host: str, port: int, recorder: Recorder) -> ThreadingHTTPServer:
    handler = type("_RecorderHandler", (_Handler,), {"recorder": recorder})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
