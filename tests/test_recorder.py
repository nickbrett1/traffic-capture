"""Recorder integration tests using a fake MJPEG server and a fake ffmpeg."""

from __future__ import annotations

import json
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from traffic_capture.config import Config
from traffic_capture.recorder import Recorder
from traffic_capture.server import make_server, render_status_page

FAKE_FFMPEG = """#!/usr/bin/env python3
import sys
out = sys.argv[-1]
data = sys.stdin.buffer.read()
with open(out, "wb") as f:
    f.write(data)
"""


def _write_fake_ffmpeg(tmp_path: Path) -> str:
    p = tmp_path / "fake-ffmpeg"
    p.write_text(FAKE_FFMPEG)
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


class _Frames:
    """Tiny fake ustreamer: one JPEG-ish part every ~1/15 s."""

    def __init__(self) -> None:
        self.running = True

    def part(self, n: int) -> bytes:
        jpeg = b"\xff\xd8" + b"\x00" * (1000 + (n % 7)) + b"\xff\xd9"
        header = (
            "--boundarydonotcross\r\n"
            "Content-Type: image/jpeg\r\n"
            f"Content-Length: {len(jpeg)}\r\n"
            f"X-Timestamp: {time.time():.6f}\r\n"
            "\r\n"
        ).encode()
        return header + jpeg


def _start_mjpeg_server(frames: _Frames, port: int = 0) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path != "/stream":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=boundarydonotcross")
            self.end_headers()
            n = 0
            try:
                while frames.running:
                    self.wfile.write(frames.part(n))
                    self.wfile.flush()
                    n += 1
                    time.sleep(1 / 15)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def log_message(self, fmt, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def test_records_segments_and_status(tmp_path):
    frames = _Frames()
    server, port = _start_mjpeg_server(frames)
    config = Config(
        source_url=f"http://127.0.0.1:{port}",
        output_dir=str(tmp_path / "out"),
        segment_seconds=1,
        min_free_gb=0.001,
        fps=5,
        crf=26,
        guard_enabled=False,
        stall_timeout_seconds=2.0,
        reconnect_backoff_seconds=0.2,
        ffmpeg_bin=_write_fake_ffmpeg(tmp_path),
    )
    rec = Recorder(config)
    rec.start()
    try:
        time.sleep(2.6)
        snap = rec.snapshot()
        assert snap["recording"] is True
        assert snap["last_frame_age_s"] is not None
        assert snap["segments_today"] >= 2
        assert snap["gaps_today"] == 0
        html = render_status_page(snap)
        assert "traffic-capture" in html
        cur = snap["current_segment"]
        assert cur is not None
        assert "elapsed_s" in cur and "fill_pct" in cur
        assert 0.0 <= cur["fill_pct"] <= 100.0
        assert "Current segment" not in html
        assert "Retention progress" in html
        assert "of 90 days" in html
        assert "Disk space" in html and "GB free" in html
        assert "GB used" not in html
        assert "prune below" not in html and "stop below" not in html
        assert "keep 90 days" not in html
        assert "Last gap" not in html
        assert "GB retained" not in html
        assert "Segments written today" not in html
        assert "tap an image to expand" in html
        assert "Latest guard frame" in html and "— taken " in html
        assert "Latest full frame" not in html
        assert 'id="fs"' in html
        # Segment start is rendered in the configured display timezone, not as a raw UTC stamp.
        assert cur["stamp"] not in html
        tz = snap["display_tz"]
        assert tz
    finally:
        rec.stop()
        frames.running = False
        server.shutdown()
        server.server_close()

    out = tmp_path / "out"
    mp4s = sorted((out / "segments").rglob("*.mp4"))
    assert len(mp4s) >= 2
    for mp4 in mp4s:
        manifest = mp4.with_suffix(".json")
        sidecar = mp4.with_suffix(".jsonl")
        assert manifest.exists()
        assert sidecar.exists()
        lines = [json.loads(x) for x in sidecar.read_text().splitlines()]
        assert lines, "sidecar has frame lines"
        indices = [x["i"] for x in lines]
        assert indices == list(range(len(lines)))
        times = [x["t"] for x in lines]
        assert times == sorted(times)
        assert all(t.endswith("Z") for t in times)
        assert all("bytes" in x for x in lines)
        m = json.loads(manifest.read_text())
        assert m["width"] == 3840 and m["height"] == 540
        assert m["fps"] == 5 and m["codec"] == "h264"
        assert m["frames"] == len(lines)
        # max rate: no more than 5 fps over the segment duration
        if m["duration_s"] > 0:
            assert len(lines) <= 5 * m["duration_s"] + 2
    # scheduled stills are gone: no stills/ dir written by the recorder
    assert not (out / "stills").exists()


def test_stream_loss_records_gap_and_new_segment(tmp_path):
    frames = _Frames()
    server, port = _start_mjpeg_server(frames)
    config = Config(
        source_url=f"http://127.0.0.1:{port}",
        output_dir=str(tmp_path / "out"),
        segment_seconds=60,
        min_free_gb=0.001,
        stall_timeout_seconds=0.6,
        reconnect_backoff_seconds=0.1,
        guard_enabled=False,
        ffmpeg_bin=_write_fake_ffmpeg(tmp_path),
    )
    rec = Recorder(config)
    rec.start()
    try:
        time.sleep(1.2)
        assert rec.snapshot()["recording"] is True
        # Kill the stream.
        frames.running = False
        server.shutdown()
        server.server_close()
        deadline = time.time() + 4
        while time.time() < deadline and not rec.snapshot()["gaps_total"]:
            time.sleep(0.1)
        snap = rec.snapshot()
        assert snap["recording"] is False
        assert snap["gaps_total"] >= 1
        assert snap["last_gap"]["reason"] in ("stream_lost", "stream_stall")
        # Bring a new stream up on the same port.
        frames2 = _Frames()
        server2 = None
        for _ in range(40):
            try:
                server2, _ = _start_mjpeg_server(frames2, port=port)
                break
            except OSError:
                time.sleep(0.1)
        assert server2 is not None
        try:
            deadline = time.time() + 5
            while time.time() < deadline and not rec.snapshot()["recording"]:
                time.sleep(0.1)
            assert rec.snapshot()["recording"] is True
            time.sleep(0.6)
        finally:
            rec.stop()
            frames2.running = False
            server2.shutdown()
    finally:
        rec.stop()

    mp4s = sorted((tmp_path / "out").rglob("*.mp4"))
    assert len(mp4s) >= 2, "new segment started after the gap"


def test_disk_guard_stops_recording(tmp_path):
    frames = _Frames()
    server, port = _start_mjpeg_server(frames)
    config = Config(
        source_url=f"http://127.0.0.1:{port}",
        output_dir=str(tmp_path / "out"),
        min_free_gb=1e9,  # always below threshold
        stall_timeout_seconds=1.0,
        disk_check_interval_seconds=0.1,
        ffmpeg_bin=_write_fake_ffmpeg(tmp_path),
        ntfy_url="http://127.0.0.1:1",  # never a real alert from tests
    )
    rec = Recorder(config)
    rec.start()
    try:
        time.sleep(0.8)
        snap = rec.snapshot()
        assert snap["recording"] is False
        assert snap["stopped_reason"] == "disk_low"
        assert snap["gaps_today"] >= 1
    finally:
        rec.stop()
        frames.running = False
        server.shutdown()
        server.server_close()
    assert list((tmp_path / "out").rglob("*.mp4")) == []


def test_http_surface(tmp_path):
    frames = _JpegFrames(_guard_jpeg())
    server, port = _start_mjpeg_server(frames)
    config = Config(
        source_url=f"http://127.0.0.1:{port}",
        output_dir=str(tmp_path / "out"),
        min_free_gb=0.001,
        guard_enabled=True,
        guard_interval_seconds=1.0,
        guard_frame_width=960,
        guard_frame_height=540,
        guard_frame_quality=80,
        ntfy_url="http://127.0.0.1:1",
        ffmpeg_bin=_write_fake_ffmpeg(tmp_path),
    )
    rec = Recorder(config)
    rec.start()
    httpd = make_server("127.0.0.1", 0, rec)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    hport = httpd.server_address[1]
    import httpx

    base = f"http://127.0.0.1:{hport}"
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            r = httpx.get(base + "/latest.jpg")
            rs = httpx.get(base + "/latest-stream.jpg")
            if r.status_code == 200 and rs.status_code == 200:
                break
            time.sleep(0.1)
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/jpeg"
        hd = httpx.head(base + "/latest.jpg")
        assert hd.status_code == 200
        assert hd.headers["content-type"] == "image/jpeg"
        assert int(hd.headers["content-length"]) == len(r.content)
        h = httpx.get(base + "/healthz")
        assert h.status_code == 200
        j = h.json()
        assert j["ok"] is True and j["recording"] is True
        assert j["guard"]["state"] in ("unknown", "ok")
        rj = httpx.get(base + "/retention.json")
        assert rj.status_code == 200
        rp = rj.json()
        assert set(rp) >= {
            "days",
            "percent",
            "segments",
            "dataset_bytes",
            "free_bytes",
            "target_reached",
        }
        assert 0.0 <= rp["percent"] <= 100.0
        assert rp["days"].endswith(" / 90")
        s = httpx.get(base + "/status")
        assert s.status_code == 200
        assert "text/html" in s.headers["content-type"]
        assert "Recording" in s.text
        assert "Latest traffic stream" in s.text
        assert "Latest guard frame" in s.text
        assert "/latest.jpg" in s.text
        assert "/latest-stream.jpg" in s.text
        assert "Camera position guard" in s.text
        assert 'id="verify-now"' in s.text and "/guard/check" in s.text
        assert "What is recorded" not in s.text
        assert "build dev" in s.text
        assert 'id="build-info"' in s.text
        # house style tokens + iOS/PWA icon wiring
        assert "--bg:#0b1220" in s.text
        # Status page needs the shared button/warning classes, not just the
        # reorient page's own stylesheet.
        assert ".btn{" in s.text and ".reo-cta{" in s.text
        assert 'rel="apple-touch-icon" href="/apple-touch-icon.png"' in s.text
        assert 'rel="manifest" href="/manifest.webmanifest"' in s.text
        assert 'name="apple-mobile-web-app-capable" content="yes"' in s.text
        icon = httpx.get(base + "/apple-touch-icon.png")
        assert icon.status_code == 200
        assert icon.headers["content-type"] == "image/png"
        assert icon.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert httpx.get(base + "/favicon.svg").status_code == 200
        assert httpx.get(base + "/favicon.png").status_code == 200
        assert httpx.get(base + "/icon-192.png").status_code == 200
        assert httpx.get(base + "/icon-512.png").status_code == 200
        assert httpx.get(base + "/icon-maskable-512.png").status_code == 200
        man = httpx.get(base + "/manifest.webmanifest")
        assert man.status_code == 200
        assert "/apple-touch-icon" not in man.text
        assert man.json()["icons"][0]["src"] == "/icon-192.png"
        assert httpx.get(base + "/nope.png").status_code == 404
        root = httpx.get(base + "/", follow_redirects=False)
        assert root.status_code == 302 and root.headers["location"] == "/status"
    finally:
        httpd.shutdown()
        rec.stop()
        frames.running = False
        server.shutdown()
        server.server_close()


# ---- camera-position guard ------------------------------------------------


def _guard_jpeg(shift_x: int = 0, shift_y: int = 0) -> bytes:
    """Synthetic 960x540 full frame with noise texture and distinct landmarks."""
    import io

    import numpy as np
    from PIL import Image

    rng = np.random.default_rng(7)
    arr = rng.integers(0, 256, size=(1080, 1920), dtype=np.uint8)
    # A structured blob at each landmark so a shifted copy still matches.
    for cx, cy in ((1640, 860), (390, 860)):
        arr[cy - 40 : cy + 40, cx - 40 : cx + 40] = 200
    if shift_x or shift_y:
        arr = np.roll(np.roll(arr, shift_y, axis=0), shift_x, axis=1)
    img = Image.fromarray(arr, mode="L")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue()


class _JpegFrames(_Frames):
    """Fake ustreamer serving one valid full-frame JPEG (swappable)."""

    def __init__(self, jpeg: bytes) -> None:
        super().__init__()
        self.jpeg = jpeg
        self._part: bytes | None = None
        self._part_for: bytes | None = None

    def part(self, n: int) -> bytes:
        if self._part is None or self._part_for != self.jpeg:
            jpeg = self.jpeg
            header = (
                "--boundarydonotcross\r\n"
                "Content-Type: image/jpeg\r\n"
                f"Content-Length: {len(jpeg)}\r\n"
                f"X-Timestamp: {time.time():.6f}\r\n"
                "\r\n"
            ).encode()
            self._part = header + jpeg
            self._part_for = jpeg
        return self._part


def test_guard_detects_shifted_frame():
    import numpy as np

    from traffic_capture.guard import check_frame

    rng = np.random.default_rng(3)
    ref = rng.integers(0, 256, size=(1080, 1920)).astype(np.float64)
    ok = check_frame(ref, ref.copy(), 1920, 1080, tolerance_px=8)
    assert ok["state"] == "ok"
    assert ok["drift_px"] == 0.0

    # Shift the frame by (10, -6) px: drift = hypot(10, 6) = 11.66 px.
    shifted = np.roll(np.roll(ref, -6, axis=0), 10, axis=1)
    moved = check_frame(ref, shifted, 1920, 1080, tolerance_px=8)
    assert moved["state"] == "moved"
    assert abs(moved["drift_px"] - (10**2 + 6**2) ** 0.5) < 0.05

    # A blank frame cannot be matched: unmatched, not moved.
    blank = np.zeros_like(ref)
    unmatched = check_frame(ref, blank, 1920, 1080, tolerance_px=8)
    assert unmatched["state"] == "unmatched"


def test_guard_partial_trust_never_reports_ok(monkeypatch):
    import numpy as np

    from traffic_capture import guard

    ref = np.zeros((1080, 1920), dtype=np.float64)

    def result(score, dx, dy, ambiguous=False):
        return {
            "matched": score >= guard.MIN_SCORE,
            "score": score,
            "margin": 0.2,
            "ambiguous": ambiguous,
            "dx": dx,
            "dy": dy,
            "drift_px": (dx * dx + dy * dy) ** 0.5,
            "x": 0,
            "y": 0,
        }

    # One landmark trusted and within tolerance, the other untrusted (e.g. a
    # night-time score below MIN_SCORE): must NOT be reported as ok.
    calls = iter([result(0.9, 0, 0), result(0.1, 0, 0)])
    monkeypatch.setattr(guard, "_match_one", lambda *a, **k: next(calls))
    res = guard.check_frame(ref, ref, 1920, 1080, tolerance_px=8)
    assert res["state"] == "unmatched"
    assert res["drift_px"] is None
    assert res["landmark"] is None

    # A trusted landmark over tolerance still wins over an untrusted one.
    calls = iter([result(0.9, 12.0, 0.0), result(0.1, 0, 0)])
    monkeypatch.setattr(guard, "_match_one", lambda *a, **k: next(calls))
    res = guard.check_frame(ref, ref, 1920, 1080, tolerance_px=8)
    assert res["state"] == "moved"
    assert res["drift_px"] == 12.0

    # All landmarks trusted and within tolerance -> ok.
    calls = iter([result(0.9, 0, 0), result(0.31, 2, 0)])
    monkeypatch.setattr(guard, "_match_one", lambda *a, **k: next(calls))
    res = guard.check_frame(ref, ref, 1920, 1080, tolerance_px=8)
    assert res["state"] == "ok"
    assert res["drift_px"] == 2.0


def test_guard_is_tolerant_to_lighting_change():
    """A non-linear lighting change (gamma) must not trip the guard."""
    import numpy as np

    from traffic_capture.guard import check_frame

    rng = np.random.default_rng(11)
    ref = rng.integers(0, 256, size=(1080, 1920)).astype(np.float64)
    # Darker, lower-contrast scene: gamma 2.2 compresses the bright end.
    dark = 255.0 * (ref / 255.0) ** 2.2
    res = check_frame(ref, dark, 1920, 1080, tolerance_px=8)
    assert res["state"] == "ok"
    assert res["drift_px"] == 0.0


def test_guard_ambiguous_ridge_does_not_report_moved():
    """A patch with a 1-D ridge (aperture problem) must not be trusted for drift."""
    import numpy as np

    from traffic_capture.guard import check_frame

    # Horizontal stripes: sharp vertically, no variation horizontally, so the
    # horizontal offset of any match is unconstrained (a broad correlation
    # ridge). A horizontal shift must not be reported as camera movement.
    rows = np.arange(1080).astype(np.float64)
    col = 128.0 + 120.0 * np.sin(rows / 7.0)
    ref = np.tile(col, (1920, 1)).T.copy()
    shifted = np.roll(ref, 30, axis=1)
    res = check_frame(ref, shifted, 1920, 1080, tolerance_px=8)
    assert res["state"] == "unmatched"
    assert res["drift_px"] is None


def test_select_baseline_hour_picks_nearest_on_clock():
    from traffic_capture.recorder import select_baseline_hour

    assert select_baseline_hour(10, []) is None
    assert select_baseline_hour(10, [10]) == 10
    assert select_baseline_hour(10, [9, 13, 20]) == 9
    assert select_baseline_hour(10, [8, 12]) in (8, 12)
    # Wrap-around: 23:00 and 01:00 are neighbours across midnight.
    assert select_baseline_hour(0, [23, 12]) == 23
    assert select_baseline_hour(23, [1, 12]) == 1


def test_guard_trip_alerts_once_and_healthz_stays_200(tmp_path):
    import httpx

    alerts: list[dict] = []

    class NtfyHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n).decode("utf-8") if n else ""
            alerts.append(
                {
                    "path": self.path,
                    "title": self.headers.get("Title"),
                    "priority": self.headers.get("Priority"),
                    "body": body,
                }
            )
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, fmt, *args):
            pass

    ntfy = ThreadingHTTPServer(("127.0.0.1", 0), NtfyHandler)
    ntfy.daemon_threads = True
    threading.Thread(target=ntfy.serve_forever, daemon=True).start()
    ntfy_port = ntfy.server_address[1]

    frames = _JpegFrames(_guard_jpeg())
    server, port = _start_mjpeg_server(frames)
    config = Config(
        source_url=f"http://127.0.0.1:{port}",
        output_dir=str(tmp_path / "out"),
        segment_seconds=60,
        min_free_gb=0.001,
        stall_timeout_seconds=2.0,
        reconnect_backoff_seconds=0.2,
        ffmpeg_bin=_write_fake_ffmpeg(tmp_path),
        guard_enabled=True,
        guard_interval_seconds=0.2,
        guard_tolerance_px=8.0,
        guard_frame_width=1920,
        guard_frame_height=1080,
        guard_frame_quality=80,
        ntfy_url=f"http://127.0.0.1:{ntfy_port}",
        ntfy_topic="test-topic",
    )
    rec = Recorder(config)
    rec.start()
    httpd = make_server("127.0.0.1", 0, rec)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        # Wait for the baseline bootstrap and a baseline ok check.
        deadline = time.time() + 8
        while time.time() < deadline:
            g = rec.snapshot()["guard"]
            if g["state"] == "ok" and g["baseline_at"]:
                break
            time.sleep(0.1)
        g = rec.snapshot()["guard"]
        assert g["state"] == "ok"
        assert g["baseline_hour"] is not None
        assert g["baselines"] >= 1
        out = tmp_path / "out"
        assert (out / "guard" / "baselines" / f"{g['baseline_hour']:02d}.jpg").exists()
        assert (out / "guard" / "latest.jpg").exists()
        assert list((out / "guard" / "trips").glob("*.jpg")) == []

        # Move the camera: shift the full frame 12 px right, 5 px down.
        frames.jpeg = _guard_jpeg(shift_x=12, shift_y=5)
        deadline = time.time() + 8
        while time.time() < deadline:
            snap = rec.snapshot()
            if snap["guard"]["state"] == "moved":
                break
            time.sleep(0.1)
        assert snap["guard"]["state"] == "moved"
        assert snap["guard"]["drift_px"] > 8.0

        # Exactly one alert on transition, even over several moved checks.
        time.sleep(0.8)
        assert len(alerts) == 1
        assert alerts[0]["path"] == "/test-topic"
        assert alerts[0]["title"] == "traffic-capture: camera moved"
        assert alerts[0]["priority"] == "high"
        assert "guard/trips/" in alerts[0]["body"]
        trips = sorted((out / "guard" / "trips").glob("*.jpg"))
        assert len(trips) == 1

        # /healthz stays 200 with the guard object; /status shows the guard row.
        h = httpx.get(base + "/healthz")
        assert h.status_code == 200
        body = h.json()
        assert body["ok"] is True
        assert body["guard"]["state"] == "moved"
        assert body["guard"]["drift_px"] is not None
        assert body["guard"]["checked_at"] is not None
        st = httpx.get(base + "/status")
        assert st.status_code == 200
        assert "Camera position guard" in st.text
        assert "Camera Moved" in st.text
        assert 'class="btn reo-cta"' in st.text
        # Unmatched (e.g. unverifiable at night) also gets the warning button.
        from traffic_capture.server import _guard_cta

        assert "Camera Unverified" in _guard_cta("unmatched")
        assert 'href="/reorient"' in _guard_cta("unmatched")
        assert _guard_cta("ok") == ""
        assert "Camera Moved" in _guard_cta("moved")
        lj = httpx.get(base + "/latest.jpg")
        assert lj.status_code == 200 and lj.headers["content-type"] == "image/jpeg"
        ls = httpx.get(base + "/latest-stream.jpg")
        assert ls.status_code == 200 and ls.headers["content-type"] == "image/jpeg"
        assert ls.content[:8] == b"\x89PNG\r\n\x1a\n" or ls.content[:3] == b"\xff\xd8\xff"
        # The rolling road-band frame is stored half-scale (1920x270 for 4K).
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(ls.content)) as im:
            # 1920x270: half-scale 3840x540 road-band crop of the guard frame.
            assert im.size == (1920, 270)
    finally:
        httpd.shutdown()
        rec.stop()
        frames.running = False
        server.shutdown()
        server.server_close()
        ntfy.shutdown()
        ntfy.server_close()


def _mk_day(out: Path, day, nbytes: int = 200) -> Path:
    d = out / "segments" / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "seg.mp4").write_bytes(b"x" * nbytes)
    return d


def test_prune_age_and_free_space_with_alert(tmp_path):
    from datetime import UTC, datetime, timedelta

    alerts: list[dict] = []

    class NtfyHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n).decode("utf-8") if n else ""
            alerts.append(
                {
                    "title": self.headers.get("Title"),
                    "priority": self.headers.get("Priority"),
                    "body": body,
                }
            )
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, fmt, *args):
            pass

    ntfy = ThreadingHTTPServer(("127.0.0.1", 0), NtfyHandler)
    ntfy.daemon_threads = True
    threading.Thread(target=ntfy.serve_forever, daemon=True).start()
    ntfy_port = ntfy.server_address[1]
    ntfy_url = f"http://127.0.0.1:{ntfy_port}"
    today = datetime.now(UTC).date()
    try:
        # Age rule: days older than retention_days are removed, newer stay.
        out = tmp_path / "age"
        rec = Recorder(
            Config(
                output_dir=str(out),
                retention_days=3,
                prune_free_gb=0,
                min_free_gb=0.001,
                guard_enabled=False,
                ntfy_url=ntfy_url,
                ntfy_topic="test-topic",
            )
        )
        old = _mk_day(out, today - timedelta(days=5))
        keep = _mk_day(out, today - timedelta(days=1))
        todays = _mk_day(out, today)
        rec._prune_once(time.time())
        assert not old.exists()
        assert keep.exists() and todays.exists()
        assert alerts == []  # age pruning alone does not alert

        # Free-space rule: below the prune target, oldest days go and we alert.
        out2 = tmp_path / "space"
        rec2 = Recorder(
            Config(
                output_dir=str(out2),
                retention_days=0,
                prune_free_gb=1e12,  # effectively always below the target
                min_free_gb=0.001,
                guard_enabled=False,
                ntfy_url=ntfy_url,
                ntfy_topic="test-topic",
            )
        )
        day_old = _mk_day(out2, today - timedelta(days=3))
        day_mid = _mk_day(out2, today - timedelta(days=1))
        day_now = _mk_day(out2, today)
        rec2._prune_once(time.time())
        assert not day_old.exists() and not day_mid.exists()
        assert day_now.exists()  # today is never pruned
        assert len(alerts) == 1
        assert "pruned old segments" in (alerts[0]["title"] or "")
        assert "2 oldest days" in alerts[0]["body"] or "2 oldest day" in alerts[0]["body"]
    finally:
        ntfy.shutdown()
        ntfy.server_close()


def test_retention_full_alert_fires_once(tmp_path):
    """One ntfy when retained data spans the full 90-day-style window."""
    from datetime import UTC, datetime, timedelta

    from traffic_capture.recorder import Recorder

    alerts: list[dict] = []

    class NtfyHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n).decode("utf-8") if n else ""
            alerts.append(
                {
                    "title": self.headers.get("Title"),
                    "priority": self.headers.get("Priority"),
                    "body": body,
                }
            )
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, fmt, *args):
            pass

    ntfy = ThreadingHTTPServer(("127.0.0.1", 0), NtfyHandler)
    ntfy.daemon_threads = True
    threading.Thread(target=ntfy.serve_forever, daemon=True).start()
    ntfy_port = ntfy.server_address[1]
    today = datetime.now(UTC).date()
    try:
        out = tmp_path / "full"
        rec = Recorder(
            Config(
                output_dir=str(out),
                retention_days=3,
                prune_free_gb=0,
                min_free_gb=0.001,
                guard_enabled=False,
                ntfy_url=f"http://127.0.0.1:{ntfy_port}",
                ntfy_topic="test-topic",
            )
        )
        # Only two days present: not yet a full window, no alert.
        _mk_day(out, today - timedelta(days=1))
        _mk_day(out, today)
        rec._prune_once(time.time())
        assert alerts == []

        # Add the oldest day of the window: full span reached, alert once.
        _mk_day(out, today - timedelta(days=2))
        rec._prune_once(time.time())
        assert len(alerts) == 1
        assert alerts[0]["title"] == "traffic-capture: 3 days of data retained"
        assert alerts[0]["priority"] == "default"
        assert str(today - timedelta(days=2)) in alerts[0]["body"]
        assert list(out.glob(".retention_full_3d"))

        # Subsequent sweeps do not repeat the alert.
        rec._prune_once(time.time())
        assert len(alerts) == 1
    finally:
        ntfy.shutdown()
        ntfy.server_close()


def test_retention_progress_in_snapshot(tmp_path):
    """Snapshot exposes retained-day progress and the status page renders a bar."""
    from datetime import UTC, datetime, timedelta

    from traffic_capture.recorder import Recorder

    today = datetime.now(UTC).date()
    out = tmp_path / "out"
    rec = Recorder(
        Config(
            output_dir=str(out),
            retention_days=90,
            prune_free_gb=0,
            min_free_gb=0.001,
            guard_enabled=False,
            ntfy_url="http://127.0.0.1:1",
        )
    )
    for n in range(3):
        _mk_day(out, today - timedelta(days=n), nbytes=300)  # writes seg.mp4
    rec._prune_once(time.time())
    snap = rec.snapshot()
    ret = snap["retention"]
    assert ret is not None
    assert ret["day_count"] == 3
    assert ret["target_days"] == 90
    assert ret["oldest_day"] == (today - timedelta(days=2)).isoformat()
    assert ret["bytes"] >= 3 * 300
    assert ret["segments"] == 3
    assert ret["recorded_seconds"] == 3 * 600
    # No manifests in the fixture: duration falls back to segment_seconds.
    expected_rate = (900 / 1e9) / (1800 / 86400)
    assert abs(ret["gb_per_day"] - expected_rate) < 1e-9
    html = render_status_page(snap)
    assert "3 of 90 days (3%)" in html
    assert "— 3 segments" in html
    assert 'class="card hero"' in html
    assert 'class="pbar' in html
    # Retention progress sits above the images and the recorder table.
    assert html.index("Retention progress") < html.index("Latest traffic stream")
    assert html.index("Retention progress") < html.index("Recorder</h2>")
    oldest_fmt = (today - timedelta(days=2)).strftime("%a %d %b %Y")
    assert f"oldest {oldest_fmt}" in html
    # No gaps recorded yet: the Last gap row is hidden.
    assert "Last gap" not in html
    assert "GB used" not in html
    assert "GB retained" not in html
    assert "GB free" in html
    # Rate comes from retained history, not just today's elapsed clock.
    assert "average over retained data" in html
    assert "extrapolated" not in html
    from traffic_capture.server import _retention_payload

    payload = _retention_payload(snap)
    assert payload["days"] == "3 / 90"
    assert payload["percent"] == 3.3
    assert payload["segments"] == 3
    assert payload["dataset_bytes"] >= 900
    assert payload["target_reached"] is False
    assert payload["oldest_day"] == (today - timedelta(days=2)).isoformat()


def test_day_rollover_resets_daily_counters(tmp_path):
    """Per-day byte/segment counters reset when the UTC date changes."""
    from datetime import UTC, datetime, timedelta

    out = tmp_path / "out"
    out.mkdir()
    rec = Recorder(
        Config(
            output_dir=str(out),
            guard_enabled=False,
            ntfy_url="http://127.0.0.1:1",
        )
    )
    rec._seed_from_disk()
    rec.bytes_today = 1234
    rec.segments_today = 5
    now = datetime.now(UTC)
    rec._roll_day(now.timestamp())
    assert rec.bytes_today == 1234 and rec.segments_today == 5
    rec._roll_day((now + timedelta(days=1)).timestamp())
    assert rec.bytes_today == 0 and rec.segments_today == 0
    # snapshot() also rolls the day lazily, before the next frame arrives.
    rec._counter_day = (now - timedelta(days=1)).date()
    rec.bytes_today = 999
    rec.segments_today = 3
    snap = rec.snapshot()
    assert snap["bytes_today"] == 0 and snap["segments_today"] == 0


def test_disk_low_stop_alerts_once(tmp_path):
    from traffic_capture.recorder import Recorder

    alerts: list[dict] = []

    class NtfyHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            alerts.append(
                {
                    "title": self.headers.get("Title"),
                    "priority": self.headers.get("Priority"),
                    "body": self.rfile.read(n).decode("utf-8") if n else "",
                }
            )
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, fmt, *args):
            pass

    ntfy = ThreadingHTTPServer(("127.0.0.1", 0), NtfyHandler)
    ntfy.daemon_threads = True
    threading.Thread(target=ntfy.serve_forever, daemon=True).start()
    try:
        rec = Recorder(
            Config(
                output_dir=str(tmp_path / "out"),
                min_free_gb=150.0,
                guard_enabled=False,
                ntfy_url=f"http://127.0.0.1:{ntfy.server_address[1]}",
                ntfy_topic="test-topic",
            )
        )
        rec._stop_for_disk_low(80.0)
        rec._stop_for_disk_low(70.0)  # already stopped: no second alert
        assert rec.stopped_reason == "disk_low"
        assert len(alerts) == 1
        assert alerts[0]["title"] == "traffic-capture: disk low - recording stopped"
        assert alerts[0]["priority"] == "high"
    finally:
        ntfy.shutdown()
        ntfy.server_close()


def test_reorient_mode_live_feedback_and_no_side_effects(tmp_path, monkeypatch):
    """Reorient mode gives live drift/offset feedback without trips or alerts."""
    import httpx

    monkeypatch.setattr("traffic_capture.recorder.REORIENT_INTERVAL_SECONDS", 0.2)
    frames = _JpegFrames(_guard_jpeg())
    server, port = _start_mjpeg_server(frames)
    config = Config(
        source_url=f"http://127.0.0.1:{port}",
        output_dir=str(tmp_path / "out"),
        segment_seconds=60,
        min_free_gb=0.001,
        stall_timeout_seconds=2.0,
        reconnect_backoff_seconds=0.2,
        ffmpeg_bin=_write_fake_ffmpeg(tmp_path),
        guard_enabled=True,
        guard_interval_seconds=60.0,
        guard_tolerance_px=8.0,
        guard_frame_width=1920,
        guard_frame_height=1080,
        guard_frame_quality=80,
        ntfy_url="http://127.0.0.1:1",
        ntfy_topic="test-topic",
    )
    rec = Recorder(config)
    rec.start()
    httpd = make_server("127.0.0.1", 0, rec)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        # Bootstrap baseline from the initial (correctly aimed) frame.
        deadline = time.time() + 8
        while time.time() < deadline:
            g = rec.snapshot()["guard"]
            if g["state"] == "ok" and g["baseline_at"]:
                break
            time.sleep(0.1)
        assert rec.snapshot()["guard"]["state"] == "ok"
        out = tmp_path / "out"
        baselines = sorted((out / "guard" / "baselines").glob("*.jpg"))
        assert len(baselines) == 1

        # Status page has no always-on "Reorient camera" button; the mode is
        # entered from the warning banner when the camera is moved.
        st = httpx.get(base + "/status")
        assert "Reorient camera" not in st.text
        assert 'href="/reorient"' not in st.text

        # Enter reorient mode via the UI's POST.
        r = httpx.post(base + "/reorient/start")
        assert r.status_code == 200
        assert r.json()["active"] is True
        # A manual guard check is declined while reorient mode is running.
        gc = httpx.post(base + "/guard/check")
        assert gc.status_code == 200
        assert gc.json()["requested"] is False

        # Page and static/JPEG endpoints exist.
        page = httpx.get(base + "/reorient")
        assert page.status_code == 200
        assert "text/html" in page.headers["content-type"]
        assert "reorient" in page.text.lower()
        assert 'id="view"' in page.text and 'id="blend"' in page.text
        assert "landmarks" in page.text
        # Night-time helpers: contrast-lifted live frame + adaptive wireframe
        # threshold + tentative low-confidence landmark guidance.
        assert "liftCanvas" in page.text
        assert "tentative" in page.text
        assert 'id="fs-toggle"' in page.text and 'id="reo-fs"' in page.text
        assert "build dev" in page.text
        bimg = httpx.get(base + "/reorient/baseline.jpg")
        assert bimg.status_code == 200
        assert bimg.headers["content-type"] == "image/jpeg"

        # Nudge the camera: live status reports per-landmark offset within ~1 s.
        frames.jpeg = _guard_jpeg(shift_x=12, shift_y=5)
        deadline = time.time() + 8
        status = {}
        while time.time() < deadline:
            rj = httpx.get(base + "/reorient/status.json")
            status = rj.json()
            if status.get("state") == "moved" and status.get("landmarks"):
                break
            time.sleep(0.1)
        assert status["active"] is True
        assert status["state"] == "moved"
        assert status["drift_px"] > 8.0
        assert status["baseline_available"] is True
        assert status["current_available"] is True
        lms = status["landmarks"]
        assert set(lms) == {"R2", "L1"}
        for m in lms.values():
            assert "expected_x" in m and "expected_y" in m
            assert "dx" in m and "dy" in m
        worst = lms[status["landmark"]]
        assert abs(worst["dx"] - 12) <= 2
        assert abs(worst["dy"] - 5) <= 2
        cimg = httpx.get(base + "/reorient/current.jpg")
        assert cimg.status_code == 200
        assert cimg.headers["content-type"] == "image/jpeg"

        # Reorient checks are read-only: no evidence stills, no baseline writes.
        assert list((out / "guard" / "trips").glob("*.jpg")) == []
        assert sorted((out / "guard" / "baselines").glob("*.jpg")) == baselines

        # Nudge it back: live feedback returns to ok without a normal hourly check.
        frames.jpeg = _guard_jpeg()
        deadline = time.time() + 8
        while time.time() < deadline:
            status = httpx.get(base + "/reorient/status.json").json()
            if status.get("state") == "ok" and status.get("drift_px", 99) <= 8.0:
                break
            time.sleep(0.1)
        assert status["state"] == "ok"
        assert status["drift_px"] <= 8.0

        # Leaving reorient mode schedules an immediate normal guard check.
        stop = httpx.post(base + "/reorient/stop")
        assert stop.status_code == 200
        assert stop.json()["active"] is False
        deadline = time.time() + 8
        while time.time() < deadline:
            g = rec.snapshot()["guard"]
            if g["state"] == "ok" and g["checked_at"] and g["checked_at"] != status["checked_at"]:
                break
            time.sleep(0.1)
        assert rec.snapshot()["guard"]["state"] == "ok"
        assert list((out / "guard" / "trips").glob("*.jpg")) == []
        # "Verify now" runs a normal guard check immediately.
        before_check = rec.snapshot()["guard"]["checked_at"]
        gc = httpx.post(base + "/guard/check")
        assert gc.status_code == 200
        body = gc.json()
        assert body["requested"] is True
        assert body["guard"]["checked_at"] != before_check
        assert body["guard"]["state"] == "ok"
        assert httpx.post(base + "/nope").status_code == 404
    finally:
        httpd.shutdown()
        rec.stop()
        frames.running = False
        server.shutdown()
        server.server_close()


def test_reorient_adopt_baseline(tmp_path, monkeypatch):
    """Adopting the current framing replaces every hour's guard baseline."""
    import httpx

    monkeypatch.setattr("traffic_capture.recorder.REORIENT_INTERVAL_SECONDS", 0.2)
    frames = _JpegFrames(_guard_jpeg())
    server, port = _start_mjpeg_server(frames)
    config = Config(
        source_url=f"http://127.0.0.1:{port}",
        output_dir=str(tmp_path / "out"),
        segment_seconds=60,
        min_free_gb=0.001,
        stall_timeout_seconds=2.0,
        reconnect_backoff_seconds=0.2,
        ffmpeg_bin=_write_fake_ffmpeg(tmp_path),
        guard_enabled=True,
        guard_interval_seconds=60.0,
        guard_tolerance_px=8.0,
        guard_frame_width=1920,
        guard_frame_height=1080,
        guard_frame_quality=80,
        ntfy_url="http://127.0.0.1:1",
        ntfy_topic="test-topic",
    )
    rec = Recorder(config)
    rec.start()
    httpd = make_server("127.0.0.1", 0, rec)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    out = tmp_path / "out"
    try:
        # Bootstrap the original baseline framing.
        deadline = time.time() + 8
        while time.time() < deadline:
            g = rec.snapshot()["guard"]
            if g["state"] == "ok" and g["baseline_at"]:
                break
            time.sleep(0.1)
        assert rec.snapshot()["guard"]["state"] == "ok"
        baselines_dir = out / "guard" / "baselines"
        old = {p.name: p.read_bytes() for p in baselines_dir.glob("*.jpg")}
        assert old

        # Not in reorient mode: adopting is refused.
        r = httpx.post(base + "/reorient/adopt")
        assert r.status_code == 200
        assert r.json()["adopted"] is False

        # Deliberately re-aim the camera: the guard now sees a 25 px move.
        frames.jpeg = _guard_jpeg(shift_x=25, shift_y=-10)
        httpx.post(base + "/reorient/start")
        page = httpx.get(base + "/reorient")
        assert 'id="adopt"' in page.text and 'id="adopt-confirm"' in page.text
        deadline = time.time() + 8
        status = {}
        while time.time() < deadline:
            status = httpx.get(base + "/reorient/status.json").json()
            if status.get("state") == "moved" and status.get("current_available"):
                break
            time.sleep(0.1)
        assert status["state"] == "moved"

        r = httpx.post(base + "/reorient/adopt")
        assert r.status_code == 200
        body = r.json()
        assert body["adopted"] is True
        hours = body["hours"]
        assert hours and all(0 <= h <= 23 for h in hours)
        # Every hour file now holds one copy of the new-framing live frame.
        new = {p.name: p.read_bytes() for p in baselines_dir.glob("*.jpg")}
        assert set(new) == {f"{h:02d}.jpg" for h in hours}
        assert len(set(new.values())) == 1
        for name, data in new.items():
            if name in old:
                assert data != old[name]
        assert rec.snapshot()["guard"]["state"] == "ok"

        # Reorient feedback now compares the live frame against itself: ok, ~0 px.
        deadline = time.time() + 8
        while time.time() < deadline:
            status = httpx.get(base + "/reorient/status.json").json()
            if status.get("state") == "ok" and status.get("drift_px") is not None:
                break
            time.sleep(0.1)
        assert status["state"] == "ok"
        assert status["drift_px"] <= 2.0

        # Leaving reorient mode keeps the new framing: the guard stays ok.
        httpx.post(base + "/reorient/stop")
        deadline = time.time() + 8
        while time.time() < deadline:
            g = rec.snapshot()["guard"]
            if g["state"] == "ok" and g["checked_at"] != status["checked_at"]:
                break
            time.sleep(0.1)
        assert rec.snapshot()["guard"]["state"] == "ok"
        assert list((out / "guard" / "trips").glob("*.jpg")) == []
    finally:
        httpd.shutdown()
        rec.stop()
        frames.running = False
        server.shutdown()
        server.server_close()


def test_landmarks_peaked_within_gates_lighting_heal():
    """Cross-lighting baseline refresh only when every peak sits at ~0 offset."""
    from traffic_capture.recorder import landmarks_peaked_within

    # Day frame vs night baseline: R2 below trust threshold but peaking at 0,0.
    res = {
        "state": "unmatched",
        "landmarks": {
            "R2": {"matched": False, "score": 0.21, "margin": 0.054, "ambiguous": False, "drift_px": 0.0},
            "L1": {"matched": True, "score": 0.35, "margin": 0.16, "ambiguous": False, "drift_px": 0.0},
        },
    }
    assert landmarks_peaked_within(res, 2.0) is True

    def with_lm(**over):
        out = {"state": "unmatched", "landmarks": {k: dict(v) for k, v in res["landmarks"].items()}}
        out["landmarks"]["R2"].update(over)
        return out

    assert landmarks_peaked_within(with_lm(drift_px=14.0), 2.0) is False
    assert landmarks_peaked_within(with_lm(ambiguous=True), 2.0) is False
    assert landmarks_peaked_within(with_lm(score=0.04, margin=0.003), 2.0) is False
    assert landmarks_peaked_within(with_lm(margin=0.001), 2.0) is False
    assert landmarks_peaked_within(with_lm(drift_px=None), 2.0) is False
    assert landmarks_peaked_within({"state": "unmatched", "landmarks": {}}, 2.0) is False


def test_build_footer_formats_short_id_and_local_time():
    from traffic_capture.server import _build_footer

    assert _build_footer({}) == "build dev"
    full = "0123456789abcdef0123456789abcdef01234567"
    # 01:05Z on 29 Dec is 20:05 EST on 28 Dec in the default display timezone.
    out = _build_footer({"build_id": full, "build_time": "2026-12-29T01:05:00Z"})
    assert out == "build 0123456789ab · built 2026-12-28 20:05 EST"
    out_utc = _build_footer(
        {
            "build_id": full,
            "build_time": "2026-12-29T01:05:00Z",
            "display_tz": "UTC",
        }
    )
    assert out_utc == "build 0123456789ab · built 2026-12-29 01:05 UTC"
    bad = _build_footer({"build_id": "x", "build_time": "not-a-date"})
    assert bad == "build x · built not-a-date"
