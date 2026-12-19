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

STATUS_PAGE_CSS = """
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:1.5rem;background:#f7f7f8;color:#1b1b1f}
h1{font-size:1.25rem;margin:0 0 1rem}
table{border-collapse:collapse;margin-bottom:1.25rem;background:#fff;min-width:26rem}
th,td{text-align:left;padding:.4rem .7rem;border-bottom:1px solid #e3e3e8;font-size:.95rem}
th{width:14rem;color:#555;font-weight:600}
.good{color:#0a7a2f}.bad{color:#b3261e}
img{max-width:100%;border:1px solid #ccc;border-radius:4px}
"""


def _esc(value: object) -> str:
    return html.escape("" if value is None else str(value))


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


def render_status_page(snap: dict) -> str:
    now = snap["now"]
    mid = datetime.fromtimestamp(now, tz=UTC)
    elapsed_today = mid.hour * 3600 + mid.minute * 60 + mid.second
    elapsed_today = max(1, elapsed_today)
    bytes_today = snap["bytes_today"]
    extrap_gb_day = (bytes_today / elapsed_today) * 86400 / 1e9

    recording = bool(snap["recording"])
    rec_text = "recording" if recording else "NOT recording"
    if snap.get("stopped_reason"):
        rec_text += f" ({snap['stopped_reason']})"
    rec_cls = "good" if recording else "bad"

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
    if snap.get("latest_still_path"):
        still_ts = Path(snap["latest_still_path"]).stem

    rows = [
        ("Recording", f'<span class="{rec_cls}">{_esc(rec_text)}</span>'),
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
        ("Newest still", _esc(still_ts or "none")),
        ("Config", _esc(f"{snap['fps']} fps, CRF {snap['crf']}, segment {snap['segment_seconds']} s")),
    ]
    rows_html = "\n".join(
        f"<tr><th>{_esc(k)}</th><td>{v}</td></tr>" for k, v in rows
    )
    img_html = (
        f'<img src="/latest.jpg?t={int(now)}" alt="newest still">'
        if snap.get("latest_still_path")
        else "<p>No still captured yet.</p>"
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="10">
<title>traffic-capture status</title>
<style>{STATUS_PAGE_CSS}</style>
</head>
<body>
<h1>traffic-capture — status</h1>
<table>
{rows_html}
</table>
<h2 style="font-size:1rem">Newest still</h2>
{img_html}
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    server_version = "traffic-capture/0.1"
    recorder: Recorder  # set on the subclass created in make_server

    _head = False

    def _send(self, status: int, content_type: str, body: bytes, extra=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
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
        self._send(404, "text/plain", b"not found\n")

    def _serve_latest_jpg(self) -> None:
        rec = self.recorder
        snap = rec.snapshot()
        still = snap.get("latest_still_path")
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
