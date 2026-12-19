"""The recorder: pulls the MJPEG stream and writes H.264 segments + JPEG stills.

Layout under CAPTURE_OUTPUT_DIR (/datasets/highway-traffic):

    segments/YYYY/MM/DD/YYYYMMDDTHHMMSSZ.mp4     # 3840x540, 5 fps, libx264
    segments/YYYY/MM/DD/YYYYMMDDTHHMMSSZ.jsonl   # per-frame arrivals (sidecar)
    segments/YYYY/MM/DD/YYYYMMDDTHHMMSSZ.json    # manifest (completion marker)
    stills/YYYY/MM/DD/YYYYMMDDTHHMMSSZ.jpg       # full scene, 1920x1080

Files are written as *.tmp and renamed on close; the manifest is renamed last,
so a segment with a .json manifest is complete.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from .config import Config
from .mjpeg import MjpegStream, StreamError

log = logging.getLogger("traffic_capture.recorder")


def utc_from_epoch(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=UTC)


def iso_ms(ts: float) -> str:
    dt = utc_from_epoch(ts)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def day_parts(ts: float) -> tuple[str, str, str]:
    dt = utc_from_epoch(ts)
    return dt.strftime("%Y"), dt.strftime("%m"), dt.strftime("%d")


def segment_stamp(ts: float) -> str:
    return utc_from_epoch(ts).strftime("%Y%m%dT%H%M%SZ")


class ActiveSegment:
    def __init__(
        self,
        stamp: str,
        start_wall: float,
        mp4_path: Path,
        jsonl_path: Path,
        manifest_path: Path,
        proc: subprocess.Popen,
        sidecar,
    ) -> None:
        self.stamp = stamp
        self.start_wall = start_wall
        self.mp4_path = mp4_path
        self.jsonl_path = jsonl_path
        self.manifest_path = manifest_path
        self.proc = proc
        self.sidecar = sidecar
        self.frames = 0
        self.last_frame_wall = start_wall
        self.gaps: list[dict] = []

    @property
    def tmp_mp4(self) -> Path:
        return self.mp4_path.with_suffix(".mp4.tmp")

    @property
    def tmp_jsonl(self) -> Path:
        return self.jsonl_path.with_suffix(".jsonl.tmp")


class Recorder:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.start_wall = time.time()
        self.thread = threading.Thread(target=self._run, name="recorder", daemon=True)

        # Shared state (read by the HTTP server under self.lock).
        self.recording = False
        self.last_frame_wall: float | None = None
        self.segment: ActiveSegment | None = None
        self.gap_open: dict | None = None
        self.gaps: list[dict] = []
        self.gaps_total = 0
        self.stopped_reason: str | None = None
        self.bytes_today = 0
        self.segments_today = 0
        self.disk_free_gb: float | None = None
        self.latest_still_path: str | None = None

        self._last_slot: int = -1
        self._last_still_slot: int = -1

        self.segments_dir = Path(config.output_dir) / "segments"
        self.stills_dir = Path(config.output_dir) / "stills"

    # ---- lifecycle -----------------------------------------------------

    def start(self) -> None:
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        self.stills_dir.mkdir(parents=True, exist_ok=True)
        self._seed_from_disk()
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=30)

    def _seed_from_disk(self) -> None:
        """Seed today's counters and the latest still from existing files."""
        now = time.time()
        y, m, d = day_parts(now)
        day_dirs = [self.segments_dir / y / m / d, self.stills_dir / y / m / d]
        total = 0
        segments = 0
        for ddir in day_dirs:
            if not ddir.is_dir():
                continue
            for p in ddir.iterdir():
                if not p.is_file():
                    continue
                total += p.stat().st_size
                if p.suffix == ".mp4":
                    segments += 1
        latest: Path | None = None
        if self.stills_dir.is_dir():
            for p in self.stills_dir.rglob("*.jpg"):
                if latest is None or p.name > latest.name:
                    latest = p
        with self.lock:
            self.bytes_today = total
            self.segments_today = segments
            if latest is not None:
                self.latest_still_path = str(latest)
        self._update_disk_free()

    # ---- gaps ----------------------------------------------------------

    def _open_gap(self, reason: str, start: float | None = None) -> None:
        with self.lock:
            if self.gap_open is None:
                self.gap_open = {
                    "from": iso_ms(start if start is not None else time.time()),
                    "to": None,
                    "reason": reason,
                    "_from_epoch": start if start is not None else time.time(),
                }

    def _close_gap(self, at: float | None = None) -> None:
        now = at if at is not None else time.time()
        with self.lock:
            if self.gap_open is None:
                return
            gap = self.gap_open
            start_epoch = gap.get("_from_epoch", now)
            gap["to"] = iso_ms(now)
            gap["duration_s"] = round(max(0.0, now - start_epoch), 3)
            gap.pop("_from_epoch", None)
            self.gap_open = None
            self.gaps.append(gap)
            self.gaps_total += 1
            if len(self.gaps) > 200:
                self.gaps = self.gaps[-200:]

    def _record_closed_gap(self, start: float, end: float, reason: str) -> None:
        with self.lock:
            self.gaps.append(
                {
                    "from": iso_ms(start),
                    "to": iso_ms(end),
                    "duration_s": round(max(0.0, end - start), 3),
                    "reason": reason,
                }
            )
            self.gaps_total += 1
            if len(self.gaps) > 200:
                self.gaps = self.gaps[-200:]

    def gaps_today(self) -> list[dict]:
        today = utc_from_epoch(time.time()).strftime("%Y-%m-%d")
        with self.lock:
            result = [g for g in self.gaps if g["from"].startswith(today)]
            if self.gap_open is not None and self.gap_open["from"].startswith(today):
                result.append(
                    {k: v for k, v in self.gap_open.items() if not k.startswith("_")}
                )
            return result

    # ---- disk ----------------------------------------------------------

    def _update_disk_free(self) -> float | None:
        try:
            usage = shutil.disk_usage(self.config.output_dir)
            free_gb = usage.free / (1024**3)
        except OSError as exc:
            log.warning("disk_usage failed: %s", exc)
            return None
        with self.lock:
            self.disk_free_gb = free_gb
        return free_gb

    # ---- main loop -----------------------------------------------------

    def _run(self) -> None:
        while not self.stop_event.is_set():
            free = self._update_disk_free()
            if free is not None and free < self.config.min_free_gb:
                self._enter_stopped("disk_low")
                if self.gap_open is None:
                    self._open_gap("disk_low")
                self.stop_event.wait(self.config.disk_check_interval_seconds)
                continue
            if self.stopped_reason == "disk_low":
                log.info("disk free %.1f GB back above threshold, resuming", free or 0.0)
                with self.lock:
                    self.stopped_reason = None
            self._stream_once()
        # Clean shutdown: close any active segment normally.
        if self.segment is not None:
            self._close_segment(time.time(), "shutdown")

    def _enter_stopped(self, reason: str) -> None:
        if self.segment is not None:
            self._close_segment(time.time(), reason)
        with self.lock:
            self.recording = False
            self.stopped_reason = reason

    def _stream_once(self) -> None:
        stream = MjpegStream(
            self.config.source_url, timeout=self.config.stall_timeout_seconds
        )
        try:
            stream.connect()
        except StreamError as exc:
            log.warning("stream connect failed: %s", exc)
            self._open_gap("stream_lost")
            self.stop_event.wait(self.config.reconnect_backoff_seconds)
            return
        conn_last = time.time()
        try:
            while not self.stop_event.is_set():
                try:
                    frame = stream.read_frame()
                except StreamError as exc:
                    now = time.time()
                    if now - conn_last >= self.config.stall_timeout_seconds:
                        reason = "stream_stall"
                    else:
                        reason = "stream_lost"
                    log.warning("stream read error (%s): %s", reason, exc)
                    self._handle_stream_loss(reason, conn_last, now)
                    return
                conn_last = time.time()
                self._on_frame(frame, conn_last)
        finally:
            stream.close()
            if self.segment is not None:
                self._close_segment(
                    time.time(), "shutdown" if self.stop_event.is_set() else "stream_lost"
                )

    def _handle_stream_loss(self, reason: str, start: float, end: float) -> None:
        if self.segment is not None:
            self._close_segment(end, reason, gap_from=start)
            self._record_closed_gap(start, end, reason)
        elif self.gap_open is not None:
            # close the current open gap and open a new one with this reason
            self._close_gap(end)
            self._open_gap(reason, start)
        else:
            self._open_gap(reason, start)
        with self.lock:
            self.recording = False
            self.stopped_reason = reason
        self.stop_event.wait(self.config.reconnect_backoff_seconds)

    def _on_frame(self, frame, wall: float) -> None:
        with self.lock:
            self.last_frame_wall = wall

        # Stills every N seconds, independent of the segment.
        still_slot = int(wall / self.config.still_interval_seconds)
        if still_slot > self._last_still_slot:
            self._last_still_slot = still_slot
            self._write_still(frame.data, wall)

        fps = self.config.fps
        slot = int(wall * fps)
        if slot <= self._last_slot:
            return
        self._last_slot = slot

        # Gap recovery: a stream that comes back starts a new segment.
        if self.gap_open is not None:
            self._close_gap(wall)

        if self.segment is not None and (
            wall - self.segment.start_wall >= self.config.segment_seconds
        ):
            self._close_segment(wall, "duration")
        if self.segment is None:
            if not self._open_segment(wall):
                return

        seg = self.segment
        assert seg is not None
        line = (
            json.dumps({"t": iso_ms(wall), "i": seg.frames, "bytes": len(frame.data)})
            + "\n"
        )
        try:
            seg.proc.stdin.write(frame.data)
            seg.sidecar.write(line)
        except (BrokenPipeError, OSError, ValueError) as exc:
            log.warning("ffmpeg/sidecar write failed: %s", exc)
            self._close_segment(wall, "ffmpeg_exit", failed=True)
            return
        seg.frames += 1
        seg.last_frame_wall = wall
        with self.lock:
            self.recording = True
            self.stopped_reason = None

    # ---- segment management -------------------------------------------

    def _open_segment(self, wall: float) -> bool:
        free = self._update_disk_free()
        if free is not None and free < self.config.min_free_gb:
            self._enter_stopped("disk_low")
            if self.gap_open is None:
                self._open_gap("disk_low", wall)
            return False

        y, m, d = day_parts(wall)
        day_dir = self.segments_dir / y / m / d
        day_dir.mkdir(parents=True, exist_ok=True)
        stamp_ts = wall
        stamp = segment_stamp(stamp_ts)
        base = day_dir / stamp
        while base.with_suffix(".mp4").exists():
            stamp_ts += 1.0
            stamp = segment_stamp(stamp_ts)
            base = day_dir / stamp
        mp4_path = base.with_suffix(".mp4")
        jsonl_path = base.with_suffix(".jsonl")
        manifest_path = base.with_suffix(".json")
        tmp_mp4 = day_dir / (stamp + ".mp4.tmp")
        tmp_jsonl = day_dir / (stamp + ".jsonl.tmp")

        c = self.config
        args = [
            c.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "mjpeg",
            "-framerate",
            str(c.fps),
            "-i",
            "pipe:0",
            "-vf",
            f"crop={c.crop_width}:{c.crop_height}:{c.crop_x}:{c.crop_y}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            str(c.crf),
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(c.fps),
            "-g",
            str(c.fps * 10),
            "-an",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(tmp_mp4),
        ]
        try:
            proc = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            sidecar = open(tmp_jsonl, "w", encoding="utf-8")
        except OSError as exc:
            log.error("could not start segment: %s", exc)
            self._open_gap("ffmpeg_exit", wall)
            with self.lock:
                self.stopped_reason = "ffmpeg_exit"
            self.stop_event.wait(self.config.reconnect_backoff_seconds)
            return False

        with self.lock:
            self.segment = ActiveSegment(
                stamp=stamp,
                start_wall=wall,
                mp4_path=mp4_path,
                jsonl_path=jsonl_path,
                manifest_path=manifest_path,
                proc=proc,
                sidecar=sidecar,
            )
            self.recording = True
            self.stopped_reason = None
        log.info("segment started: %s", mp4_path)
        return True

    def _close_segment(
        self,
        end_wall: float,
        reason: str,
        gap_from: float | None = None,
        failed: bool = False,
    ) -> None:
        with self.lock:
            seg = self.segment
            self.segment = None
            self.recording = False
        if seg is None:
            return
        try:
            if seg.proc.stdin:
                seg.proc.stdin.close()
        except OSError:
            pass
        try:
            seg.sidecar.close()
        except OSError:
            pass
        try:
            rc = seg.proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            seg.proc.kill()
            rc = seg.proc.wait(timeout=10)
        stderr = b""
        try:
            if seg.proc.stderr is not None:
                stderr = seg.proc.stderr.read() or b""
                seg.proc.stderr.close()
        except OSError:
            pass

        end_ts = max(seg.start_wall, seg.last_frame_wall)
        if gap_from is not None:
            seg.gaps.append(
                {
                    "from": iso_ms(gap_from),
                    "to": iso_ms(end_wall),
                    "reason": reason,
                }
            )

        ok = rc == 0 and not failed and seg.frames > 0 and seg.tmp_mp4.exists()
        if ok:
            try:
                os.replace(seg.tmp_mp4, seg.mp4_path)
                os.replace(seg.tmp_jsonl, seg.jsonl_path)
                duration = max(0.001, end_ts - seg.start_wall)
                size = seg.mp4_path.stat().st_size
                manifest = {
                    "start": iso_ms(seg.start_wall),
                    "end": iso_ms(end_ts),
                    "frames": seg.frames,
                    "fps": self.config.fps,
                    "width": self.config.crop_width,
                    "height": self.config.crop_height,
                    "crop": (
                        f"{self.config.crop_width}:{self.config.crop_height}:"
                        f"{self.config.crop_x}:{self.config.crop_y}"
                    ),
                    "codec": "h264",
                    "crf": self.config.crf,
                    "bytes": size,
                    "duration_s": round(duration, 3),
                    "bitrate_bps": int(size * 8 / duration),
                    "closed_reason": reason,
                    "gaps": seg.gaps,
                }
                tmp_manifest = seg.manifest_path.with_suffix(".json.tmp")
                tmp_manifest.write_text(json.dumps(manifest, indent=2) + "\n")
                os.replace(tmp_manifest, seg.manifest_path)
                with self.lock:
                    self.bytes_today += size
                    if seg.jsonl_path.exists():
                        self.bytes_today += seg.jsonl_path.stat().st_size
                    self.segments_today += 1
                log.info(
                    "segment closed: %s frames=%d bytes=%d reason=%s",
                    seg.mp4_path,
                    seg.frames,
                    size,
                    reason,
                )
            except OSError as exc:
                log.error("segment finalize failed: %s", exc)
                ok = False
        if not ok:
            for p in (seg.tmp_mp4, seg.tmp_jsonl):
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            if stderr:
                log.error("ffmpeg stderr: %s", stderr.decode("utf-8", "replace")[-800:])
            if seg.frames == 0 and gap_from is None:
                # Nothing was captured between segment start and this failure.
                self._open_gap(reason, seg.start_wall)

    # ---- stills --------------------------------------------------------

    def _write_still(self, jpeg: bytes, wall: float) -> None:
        c = self.config
        y, m, d = day_parts(wall)
        day_dir = self.stills_dir / y / m / d
        try:
            day_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("still dir create failed: %s", exc)
            return
        out = day_dir / (segment_stamp(wall) + ".jpg")
        tmp = day_dir / (segment_stamp(wall) + ".jpg.tmp")
        args = [
            c.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "mjpeg",
            "-i",
            "pipe:0",
            "-frames:v",
            "1",
            "-vf",
            f"scale={c.still_width}:{c.still_height}",
            "-c:v",
            "mjpeg",
            "-q:v",
            str(c.still_quality),
            "-f",
            "image2",
            str(tmp),
        ]
        try:
            proc = subprocess.run(
                args,
                input=jpeg,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("still ffmpeg failed: %s", exc)
            return
        if proc.returncode != 0 or not tmp.exists():
            log.warning(
                "still ffmpeg rc=%s: %s",
                proc.returncode,
                (proc.stderr or b"").decode("utf-8", "replace")[-300:],
            )
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return
        try:
            os.replace(tmp, out)
            size = out.stat().st_size
        except OSError as exc:
            log.warning("still rename failed: %s", exc)
            return
        with self.lock:
            self.latest_still_path = str(out)
            self.bytes_today += size

    # ---- state snapshot for the HTTP server ---------------------------

    def snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            last_frame = self.last_frame_wall
            last_age = None if last_frame is None else round(max(0.0, now - last_frame), 2)
            seg = self.segment
            current = None
            if seg is not None:
                current = {
                    "stamp": seg.stamp,
                    "start": iso_ms(seg.start_wall),
                    "frames": seg.frames,
                    "path": str(seg.mp4_path),
                }
            snap = {
                "now": now,
                "started_at": iso_ms(self.start_wall),
                "recording": self.recording,
                "last_frame_age_s": last_age,
                "current_segment": current,
                "segments_today": self.segments_today,
                "bytes_today": self.bytes_today,
                "gaps_total": self.gaps_total,
                "gap_open": (
                    {k: v for k, v in self.gap_open.items() if not k.startswith("_")}
                    if self.gap_open is not None
                    else None
                ),
                "last_gap": (
                    {k: v for k, v in self.gap_open.items() if not k.startswith("_")}
                    if self.gap_open is not None
                    else (self.gaps[-1] if self.gaps else None)
                ),
                "stopped_reason": self.stopped_reason,
                "disk_free_gb": self.disk_free_gb,
                "min_free_gb": self.config.min_free_gb,
                "latest_still_path": self.latest_still_path,
                "segment_seconds": self.config.segment_seconds,
                "crf": self.config.crf,
                "fps": self.config.fps,
                "still_interval_seconds": self.config.still_interval_seconds,
            }
        snap["gaps_today"] = len(self.gaps_today())
        return snap
