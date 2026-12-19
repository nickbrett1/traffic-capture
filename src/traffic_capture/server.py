"""Minimal HTTP surface for the recorder: /healthz, /status, /latest.jpg.

No framework, no build step: one ThreadingHTTPServer in the recorder process.
"""

from __future__ import annotations

import html
import json
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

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
.codings{display:grid;grid-template-columns:repeat(auto-fit,minmax(16rem,1fr));gap:8px}
.coding{padding:10px 12px}
.coding .micro{margin-bottom:4px}
.coding p{margin:0;color:var(--ink-dim);font-size:12px}
.coding code{white-space:nowrap}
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
.still img{display:block;width:100%;height:auto;border-radius:var(--radius-sm);border:1px solid var(--line)}
.still .empty{padding:16px;color:var(--ink-muted)}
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


def iso_mtime(path: str) -> str:
    try:
        dt = datetime.fromtimestamp(Path(path).stat().st_mtime, tz=UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        return "n/a"


def _fmt_interval(seconds: float) -> str:
    if seconds >= 3600 and seconds % 3600 == 0:
        h = int(seconds // 3600)
        return f"{h} h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds // 60)} min"
    return f"{seconds:g} s"


def render_status_page(snap: dict) -> str:
    now = snap["now"]
    mid = datetime.fromtimestamp(now, tz=UTC)
    elapsed_today = mid.hour * 3600 + mid.minute * 60 + mid.second
    elapsed_today = max(1, elapsed_today)
    bytes_today = snap["bytes_today"]
    extrap_gb_day = (bytes_today / elapsed_today) * 86400 / 1e9

    recording = bool(snap["recording"])
    rec_text = "recording" if recording else "not recording"
    if snap.get("stopped_reason"):
        rec_text += f" — {snap['stopped_reason']}"
    pill_cls = "ok" if recording else "bad"

    age = snap["last_frame_age_s"]
    age_text = "n/a" if age is None else f"{age:.2f} s"

    cur = snap["current_segment"]
    if cur:
        cur_text = f"{cur['stamp']} — {cur['frames']} frames"
    else:
        cur_text = "none"

    free = snap["disk_free_gb"]
    free_text = "unknown" if free is None else f"{free:.1f} GB"
    disk_guard = f"stop below {snap['min_free_gb']:.0f} GB"

    last_gap = snap.get("last_gap")
    if last_gap:
        gap_text = (
            f"{last_gap.get('from')} → {last_gap.get('to') or 'open'} "
            f"({last_gap.get('reason')})"
        )
    else:
        gap_text = "none"

    still_ts = ""
    if snap.get("latest_frame_path"):
        still_ts = f"rolling frame at {iso_mtime(snap['latest_frame_path'])}"

    guard = snap.get("guard") or {}
    g_state = guard.get("state") or "unknown"
    g_cls = {"ok": "ok", "moved": "bad", "unmatched": "warn"}.get(g_state, "")
    g_drift = guard.get("drift_px")
    g_parts = [g_state]
    if g_drift is not None:
        g_parts.append(f"drift {g_drift:.1f} px at {guard.get('landmark') or 'n/a'}")
    if guard.get("checked_at"):
        g_parts.append(f"checked {guard['checked_at']}")
    g_parts.append(f"tolerance {guard.get('tolerance_px', snap.get('guard_tolerance_px', 8)):g} px")
    g_text = " · ".join(g_parts)

    rows = [
        ("Recording", f'<span class="pill {pill_cls}">{_esc(rec_text)}</span>'),
        ("Last frame age", _esc(age_text)),
        ("Current segment", _esc(cur_text)),
        ("Segments written today (UTC)", _esc(snap["segments_today"])),
        (
            "Bytes written today (UTC)",
            _esc(f"{_fmt_bytes(bytes_today)} — ~{extrap_gb_day:.2f} GB/day extrapolated"),
        ),
        ("Disk free", _esc(f"{free_text} ({disk_guard})")),
        ("Gaps today", _esc(snap["gaps_today"])),
        ("Last gap", _esc(gap_text)),
        (
            "Camera position guard",
            f'<span class="pill {g_cls}">{_esc(g_state)}</span> '
            f'<span class="hint">{_esc(g_text)}</span>',
        ),
        ("Latest full frame (rolling)", _esc(still_ts or "none")),
        (
            "Config",
            _esc(
                f"{snap['fps']} fps, CRF {snap['crf']}, "
                f"segment {snap['segment_seconds']} s, "
                f"guard every {_fmt_interval(guard.get('interval_seconds', 3600.0))}"
            ),
        ),
    ]
    rows_html = "\n".join(
        f'<tr><th>{_esc(k)}</th><td class="val">{v}</td></tr>' for k, v in rows
    )
    img_html = (
        f'<img src="/latest.jpg?t={int(now)}" alt="latest full frame">'
        if snap.get("latest_frame_path")
        else '<p class="empty">No guard frame captured yet.</p>'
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
<p class="lede">Highway traffic recorder</p>
<p class="sub-lede">Live status of the ustreamer stream on tiny and what it writes to ryzen: the road-band video, plus an in-recorder guard that checks the camera has not moved.</p>
<h2 class="section-title">What is recorded</h2>
<div class="codings">
<div class="card coding">
<div class="micro">1 · Traffic stream — video</div>
<p><code>segments/YYYY/MM/DD/*.mp4</code> — road-band crop of the 4K frame (rows 940–1480 → 3840×540), 5 fps, H.264 CRF {snap['crf']}, in {_fmt_interval(float(snap['segment_seconds']))} segments, with a per-frame <code>.jsonl</code> sidecar and a <code>.json</code> manifest. This is what the detector is re-run over.</p>
</div>
<div class="card coding">
<div class="micro">2 · Camera position guard</div>
<p><code>guard/reference.jpg</code> baseline plus a full-frame check every {_esc(_fmt_interval(guard.get('interval_seconds', 3600.0)))}: landmarks R2 and L1 (below the road band) are template-matched, and drift over {_esc(f"{guard.get('tolerance_px', 8):g}")} px sets <code>moved</code>, writes one evidence still to <code>guard/trips/</code> and alerts on ntfy. Nothing is archived unless the camera moves.</p>
</div>
</div>
<h2 class="section-title">Recorder</h2>
<div class="card">
<table class="stats">
{rows_html}
</table>
</div>
<h2 class="section-title">Latest full frame (rolling guard/latest.jpg)</h2>
<div class="card still">
{img_html}
</div>
<footer class="micro" style="margin-top:12px">Refreshes every 10 s</footer>
</main>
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
            self._serve_latest_jpg()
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

    def _serve_latest_jpg(self) -> None:
        rec = self.recorder
        snap = rec.snapshot()
        still = snap.get("latest_frame_path")
        if not still:
            self._send(404, "text/plain", b"no still yet\n")
            return
        try:
            still_path = Path(still).resolve()
            root = Path(rec.config.output_dir).resolve()
            still_path.relative_to(root)
        except (OSError, ValueError):
            self._send(404, "text/plain", b"no still yet\n")
            return
        try:
            data = still_path.read_bytes()
        except OSError:
            self._send(404, "text/plain", b"no still yet\n")
            return
        self._send(200, "image/jpeg", data)

    def log_message(self, fmt: str, *args) -> None:
        """Quiet the default one-line-per-request stderr logging."""


def make_server(host: str, port: int, recorder: Recorder) -> ThreadingHTTPServer:
    handler = type("_RecorderHandler", (_Handler,), {"recorder": recorder})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
