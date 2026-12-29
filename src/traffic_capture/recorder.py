"""The recorder: pulls the MJPEG stream, writes H.264 segments + runs the guard.

Layout under CAPTURE_OUTPUT_DIR (/datasets/highway-traffic):

    segments/YYYY/MM/DD/YYYYMMDDTHHMMSSZ.mp4     # 3840x540, 5 fps, libx264
    segments/YYYY/MM/DD/YYYYMMDDTHHMMSSZ.jsonl   # per-frame arrivals (sidecar)
    segments/YYYY/MM/DD/YYYYMMDDTHHMMSSZ.json    # manifest (completion marker)
    guard/baselines/HH.jpg                       # one full frame per local hour (00-23)
    guard/latest.jpg                             # rolling full frame, overwritten
    guard/trips/YYYYMMDDTHHMMSSZ.jpg             # evidence, only on a trip
    stream/latest.jpg                            # rolling road-band frame, overwritten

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
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image

from .config import Config
from .guard import (
    FULL_FRAME_SIZE,
    check_frame,
    decode_image,
    landmarks_for,
    save_jpeg,
    to_gray,
    write_evidence,
)
from .mjpeg import MjpegStream, StreamError

log = logging.getLogger("traffic_capture.recorder")

# Refresh the current hour's baseline only on a healthy check with tiny drift,
# so a slow camera walk cannot be absorbed into the baseline.
BASELINE_REFRESH_MAX_DRIFT_PX = 2.0

# UI "reorient camera" mode: while active, match the live frame against the
# baseline every couple of seconds and expose the per-landmark offsets so the
# user gets immediate feedback while nudging the mount. It never writes
# baselines, trip evidence, or alerts. The mode auto-expires so a forgotten tab
# cannot keep the matcher running forever.
REORIENT_INTERVAL_SECONDS = 1.5
REORIENT_TTL_SECONDS = 15 * 60.0


def utc_from_epoch(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, tz=UTC)


def iso_ms(ts: float) -> str:
    dt = utc_from_epoch(ts)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def day_parts(ts: float) -> tuple[str, str, str]:
    dt = utc_from_epoch(ts)
    return dt.strftime("%Y"), dt.strftime("%m"), dt.strftime("%d")


@lru_cache(maxsize=8)
def _zone(name: str) -> ZoneInfo | type(UTC):
    try:
        return ZoneInfo(name or "America/New_York")
    except Exception:  # noqa: BLE001 - unknown zone falls back to UTC
        return UTC


def local_hour(ts: float, tz_name: str) -> int:
    """Hour of day (0-23) of `ts` in the configured display timezone."""
    return utc_from_epoch(ts).astimezone(_zone(tz_name)).hour


def select_baseline_hour(hour: int, available: list[int]) -> int | None:
    """Pick the baseline hour closest to `hour` on the 24-hour clock."""
    if not available:
        return None

    def key(h: int) -> tuple[int, int]:
        diff = abs(h - hour)
        return min(diff, 24 - diff), (h - hour) % 24

    return min(sorted(available), key=key)


def landmarks_peaked_within(res: dict, max_drift_px: float) -> bool:
    """True when every landmark's correlation peak sits within `max_drift_px`
    of its expected position, even if some are below the trust threshold.

    Used only to let an hour's baseline refresh across a lighting change: a
    night baseline compared against a daylight frame can drop below MIN_SCORE
    while every landmark still peaks at ~0 offset, which would otherwise leave
    the guard `unmatched` at that hour forever. Ambiguous (ridge) peaks, noise
    level scores, and any peak off by more than `max_drift_px` do not qualify.
    """
    lms = res.get("landmarks") or {}
    if not lms:
        return False
    for m in lms.values():
        if m.get("drift_px") is None or m.get("ambiguous"):
            return False
        if m["drift_px"] > max_drift_px:
            return False
        if not m.get("matched") and (m.get("score") or 0.0) < 0.12:
            return False
        if (m.get("margin") or 0.0) < 0.02:
            return False
    return True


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
        self._counter_day: date | None = None
        self.disk_free_gb: float | None = None
        self.disk_used_gb: float | None = None
        self.disk_total_gb: float | None = None
        self.retention: dict | None = None
        self.latest_frame_path: str | None = None
        self.latest_stream_path: str | None = None

        # Camera-position guard state.
        self._guard_info: dict = {
            "state": "unknown",
            "drift_px": None,
            "checked_at": None,
            "landmark": None,
            "landmarks": {},
            "tolerance_px": config.guard_tolerance_px,
            "interval_seconds": config.guard_interval_seconds,
            "enabled": config.guard_enabled,
            "baseline_hour": None,
            "baseline_at": None,
            "baselines": 0,
        }
        self._guard_busy = False
        self._guard_next_check_wall = 0.0
        self._guard_prev_state = "unknown"
        self._guard_last_alert_wall = 0.0
        self._guard_last_heal_wall = 0.0
        self._guard_executor: ThreadPoolExecutor | None = None
        # Reorient-mode state (see start_reorient / _run_reorient_check).
        self._reorient_until = 0.0
        self._reorient_next_check_wall = 0.0
        self._reorient_last: dict | None = None
        self._reorient_ref_img: tuple[str, float, Image.Image] | None = None
        self._stream_busy = False
        self._stream_next_wall = 0.0
        self._stream_executor: ThreadPoolExecutor | None = None
        self._prune_busy = False
        self._prune_next_wall = 0.0
        self._prune_executor: ThreadPoolExecutor | None = None

        self._last_slot: int = -1

        self.segments_dir = Path(config.output_dir) / "segments"
        self.guard_dir = Path(config.output_dir) / "guard"
        self.guard_trips_dir = self.guard_dir / "trips"
        self.guard_baselines_dir = self.guard_dir / "baselines"
        self.guard_latest_path = self.guard_dir / "latest.jpg"
        self.guard_reorient_dir = self.guard_dir / "reorient"
        self.guard_reorient_latest_path = self.guard_reorient_dir / "latest.jpg"
        self.stream_dir = Path(config.output_dir) / "stream"
        self.stream_latest_path = self.stream_dir / "latest.jpg"

    # ---- lifecycle -----------------------------------------------------

    def start(self) -> None:
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        self.guard_dir.mkdir(parents=True, exist_ok=True)
        self.guard_trips_dir.mkdir(parents=True, exist_ok=True)
        self.guard_baselines_dir.mkdir(parents=True, exist_ok=True)
        self.guard_reorient_dir.mkdir(parents=True, exist_ok=True)
        self.stream_dir.mkdir(parents=True, exist_ok=True)
        self._seed_from_disk()
        if self.config.guard_enabled:
            self._guard_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="guard"
            )
        self._stream_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="stream-snapshot"
        )
        self._prune_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="prune"
        )
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=30)
        if self._guard_executor is not None:
            self._guard_executor.shutdown(wait=False, cancel_futures=True)
        if self._stream_executor is not None:
            self._stream_executor.shutdown(wait=False, cancel_futures=True)
        if self._prune_executor is not None:
            self._prune_executor.shutdown(wait=False, cancel_futures=True)

    def _seed_from_disk(self) -> None:
        """Seed today's counters and locate the rolling frames."""
        now = time.time()
        y, m, d = day_parts(now)
        ddir = self.segments_dir / y / m / d
        total = 0
        segments = 0
        if ddir.is_dir():
            for p in ddir.iterdir():
                if not p.is_file():
                    continue
                total += p.stat().st_size
                if p.suffix == ".mp4":
                    segments += 1
        with self.lock:
            self.bytes_today = total
            self.segments_today = segments
            self._counter_day = utc_from_epoch(now).date()
            if self.guard_latest_path.exists():
                self.latest_frame_path = str(self.guard_latest_path)
            if self.stream_latest_path.exists():
                self.latest_stream_path = str(self.stream_latest_path)
        self._update_disk_free()

    def _roll_day(self, wall: float) -> None:
        """Reset the per-day counters when the UTC date changes."""
        today = utc_from_epoch(wall).date()
        with self.lock:
            if self._counter_day == today:
                return
            self._counter_day = today
            self.bytes_today = 0
            self.segments_today = 0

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
            used_gb = usage.used / (1024**3)
            total_gb = usage.total / (1024**3)
        except OSError as exc:
            log.warning("disk_usage failed: %s", exc)
            return None
        with self.lock:
            self.disk_free_gb = free_gb
            self.disk_used_gb = used_gb
            self.disk_total_gb = total_gb
        return free_gb

    # ---- retention / pruning -------------------------------------------

    def _segment_day_dirs(self) -> list[tuple[date, Path]]:
        """All day folders under segments/YYYY/MM/DD, oldest first."""
        out: list[tuple[date, Path]] = []
        if not self.segments_dir.is_dir():
            return out
        for year_dir in self.segments_dir.iterdir():
            if not (year_dir.is_dir() and year_dir.name.isdigit()):
                continue
            for month_dir in year_dir.iterdir():
                if not (month_dir.is_dir() and month_dir.name.isdigit()):
                    continue
                for day_dir in month_dir.iterdir():
                    if not (day_dir.is_dir() and day_dir.name.isdigit()):
                        continue
                    try:
                        d = date(int(year_dir.name), int(month_dir.name), int(day_dir.name))
                    except ValueError:
                        continue
                    out.append((d, day_dir))
        out.sort(key=lambda t: t[0])
        return out

    def _delete_day_dir(self, day_dir: Path) -> int:
        """Remove one day folder; returns bytes freed. Skips today or later."""
        today = utc_from_epoch(time.time()).date()
        days = self._segment_day_dirs()
        for d, p in days:
            if p == day_dir and d >= today:
                return 0
        freed = 0
        for p in day_dir.rglob("*"):
            if p.is_file():
                try:
                    freed += p.stat().st_size
                except OSError:
                    pass
        try:
            shutil.rmtree(day_dir)
        except OSError as exc:
            log.warning("prune failed for %s: %s", day_dir, exc)
            return 0
        # Clean up empty month/year parents, best effort.
        parent = day_dir.parent
        for _ in range(2):
            try:
                if parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
                else:
                    break
            except OSError:
                break
            parent = parent.parent
        log.info("pruned segment day: %s (%.1f MB)", day_dir, freed / (1024**2))
        return freed

    def _prune_once(self, wall: float) -> None:
        """Age prune (retention_days) then free-space prune (prune_free_gb)."""
        c = self.config
        today = utc_from_epoch(wall).date()
        deleted_days = 0
        freed_bytes = 0

        # 1) Age-based: drop day folders older than retention_days.
        if c.retention_days > 0:
            cutoff = today - timedelta(days=c.retention_days)
            for d, path in self._segment_day_dirs():
                if d < cutoff:
                    freed_bytes += self._delete_day_dir(path)
                    deleted_days += 1

        # 2) Free-space floor: prune oldest days until free >= prune_free_gb.
        free = self._update_disk_free()
        pruned_for_space = 0
        start_free = free
        if c.prune_free_gb > 0 and free is not None and free < c.prune_free_gb:
            for d, path in self._segment_day_dirs():
                if d >= today:
                    break
                freed_bytes += self._delete_day_dir(path)
                deleted_days += 1
                pruned_for_space += 1
                free = self._update_disk_free()
                if free is not None and free >= c.prune_free_gb:
                    break
        self._update_disk_free()
        if pruned_for_space:
            after = self.disk_free_gb
            self._ntfy(
                "traffic-capture: pruned old segments (low disk)",
                "default",
                f"Free space was {start_free:.1f} GB (below prune target "
                f"{c.prune_free_gb:g} GB); deleted {pruned_for_space} oldest day"
                f"{'s' if pruned_for_space != 1 else ''}, freed "
                f"{freed_bytes / (1024**3):.1f} GB, now "
                f"{'unknown' if after is None else f'{after:.1f} GB'} free. "
                f"Retention {c.retention_days} days. Status: http://ryzen:8860/status",
            )
        if deleted_days:
            log.info(
                "prune: deleted %d day(s), freed %.1f MB, free now %s GB",
                deleted_days,
                freed_bytes / (1024**2),
                "n/a" if self.disk_free_gb is None else f"{self.disk_free_gb:.1f}",
            )
        info = self._scan_retention()
        self._maybe_alert_retention_full(today, info)

    def _scan_retention(self) -> dict:
        """Summarise retained segment days/bytes for the UI and alert check."""
        c = self.config
        dirs = self._segment_day_dirs()
        days = [d for d, _ in dirs]
        total_bytes = 0
        segment_count = 0
        mp4_bytes = 0
        recorded_seconds = 0.0
        for _d, day_dir in dirs:
            try:
                for f in day_dir.iterdir():
                    if f.is_file():
                        size = f.stat().st_size
                        total_bytes += size
                        if f.suffix == ".mp4":
                            segment_count += 1
                            mp4_bytes += size
                            duration = float(c.segment_seconds)
                            try:
                                manifest = json.loads(
                                    f.with_suffix(".json").read_text(encoding="utf-8")
                                )
                                duration = float(manifest.get("duration_s", duration))
                            except (OSError, ValueError, TypeError):
                                pass
                            if duration > 0:
                                recorded_seconds += duration
            except OSError:
                pass
        gb_per_day = (
            (mp4_bytes / 1e9) / (recorded_seconds / 86400.0)
            if recorded_seconds > 0
            else None
        )
        # Whole dataset footprint: segments plus guard/stream/stills outputs.
        out_root = Path(c.output_dir)
        dataset_bytes = 0
        for sub in ("guard", "stream", "stills"):
            sub_dir = out_root / sub
            if sub_dir.is_dir():
                for f in sub_dir.rglob("*"):
                    if f.is_file():
                        try:
                            dataset_bytes += f.stat().st_size
                        except OSError:
                            pass
        dataset_bytes += total_bytes
        oldest = days[0] if days else None
        newest = days[-1] if days else None
        span = (newest - oldest).days + 1 if days else 0
        target = c.retention_days
        marker = out_root / f".retention_full_{target}d"
        info = {
            "day_count": len(days),
            "oldest_day": oldest.isoformat() if oldest else None,
            "newest_day": newest.isoformat() if newest else None,
            "span_days": span,
            "bytes": total_bytes,
            "segments": segment_count,
            "recorded_seconds": round(recorded_seconds, 3),
            "gb_per_day": gb_per_day,
            "dataset_bytes": dataset_bytes,
            "target_days": target,
            "alerted": marker.exists() if target > 0 else False,
            "scanned_at": iso_ms(time.time()),
        }
        with self.lock:
            self.retention = info
        return {"oldest": oldest, "newest": newest, "span": span, "days": days}

    def _maybe_alert_retention_full(self, today: date, summary: dict | None = None) -> None:
        """One-time ntfy when retained data spans the full retention window."""
        c = self.config
        if c.retention_days <= 0:
            return
        out_dir = Path(c.output_dir)
        marker = out_dir / f".retention_full_{c.retention_days}d"
        if marker.exists():
            return
        if summary is None:
            days = [d for d, _ in self._segment_day_dirs()]
            oldest = days[0] if days else None
            newest = days[-1] if days else None
            span = (newest - oldest).days + 1 if days else 0
            summary = {"oldest": oldest, "newest": newest, "span": span, "days": days}
        days = summary["days"]
        newest = summary["newest"]
        oldest = summary["oldest"]
        span = summary["span"]
        if not days or newest is None or newest < today - timedelta(days=1):
            return
        if span < c.retention_days:
            return
        title = f"traffic-capture: {c.retention_days} days of data retained"
        body = (
            f"Retained segment data now spans the full {c.retention_days}-day "
            f"window: oldest day {oldest}, {len(days)} day folders present "
            f"(span {span} days). "
            f"Free space: {'unknown' if self.disk_free_gb is None else f'{self.disk_free_gb:.1f} GB'}. "
            f"Status: http://ryzen:8860/status"
        )
        if self._ntfy(title, "default", body):
            try:
                marker.write_text(f"{oldest}\n", encoding="utf-8")
            except OSError as exc:
                log.warning("failed to write retention marker %s: %s", marker, exc)

    def _prune_run(self, wall: float) -> None:
        try:
            self._prune_once(wall)
        except Exception as exc:  # noqa: BLE001 - pruning must never break recording
            log.warning("prune sweep failed: %s", exc)
        finally:
            with self.lock:
                self._prune_busy = False

    def _maybe_schedule_prune(self, wall: float) -> None:
        ex = self._prune_executor
        if ex is None:
            return
        with self.lock:
            if self._prune_busy or wall < self._prune_next_wall:
                return
            self._prune_busy = True
            self._prune_next_wall = wall + self.config.prune_interval_seconds
        try:
            ex.submit(self._prune_run, wall)
        except RuntimeError:
            with self.lock:
                self._prune_busy = False

    # ---- main loop -----------------------------------------------------

    def _run(self) -> None:
        while not self.stop_event.is_set():
            free = self._update_disk_free()
            if free is not None and free < self.config.min_free_gb:
                self._stop_for_disk_low(free)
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

    def _stop_for_disk_low(self, free: float | None) -> None:
        """Stop recording for low disk and alert once on the transition."""
        first = self.stopped_reason != "disk_low"
        self._enter_stopped("disk_low")
        if first:
            c = self.config
            free_txt = "unknown" if free is None else f"{free:.1f} GB"
            self._ntfy(
                "traffic-capture: disk low - recording stopped",
                "high",
                f"Free space {free_txt} is below CAPTURE_MIN_FREE_GB "
                f"({c.min_free_gb:g} GB). Retention {c.retention_days} days, "
                f"prune target {c.prune_free_gb:g} GB free. Recording is stopped "
                "until space is freed. Status: http://ryzen:8860/status",
            )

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
        self._roll_day(wall)
        with self.lock:
            self.last_frame_wall = wall

        # The camera-position guard, the rolling road-band snapshot and the
        # retention/pruning sweep run off the frame-reading thread.
        self._maybe_schedule_guard(frame.data, wall)
        self._maybe_schedule_stream_snapshot(frame.data, wall)
        self._maybe_schedule_prune(wall)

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
            was_disk_low = self.stopped_reason == "disk_low"
            self.recording = True
            self.stopped_reason = None
        if was_disk_low:
            free = self.disk_free_gb
            free_txt = "unknown" if free is None else f"{free:.1f} GB"
            log.info("disk free %s back above threshold, resuming", free_txt)
            self._ntfy(
                "traffic-capture: recording resumed",
                "low",
                f"Disk free is back above CAPTURE_MIN_FREE_GB "
                f"({self.config.min_free_gb:g} GB; now {free_txt}). Recording resumed.",
            )

    # ---- segment management -------------------------------------------

    def _open_segment(self, wall: float) -> bool:
        free = self._update_disk_free()
        if free is not None and free < self.config.min_free_gb:
            self._stop_for_disk_low(free)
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

    # ---- camera-position guard ----------------------------------------

    def _maybe_schedule_guard(self, jpeg: bytes, wall: float) -> None:
        """Hand a copy of this frame to the guard worker, never overlapping.

        While reorient mode is active, run the lightweight read-only match at
        REORIENT_INTERVAL_SECONDS instead of the hourly guard check; the hourly
        schedule stays untouched and resumes when the mode ends.
        """
        if not self.config.guard_enabled:
            return
        ex = self._guard_executor
        if ex is None:
            return
        reorient = False
        with self.lock:
            reorient = wall < self._reorient_until
            if reorient:
                if self._guard_busy or wall < self._reorient_next_check_wall:
                    return
                self._guard_busy = True
                self._reorient_next_check_wall = wall + REORIENT_INTERVAL_SECONDS
            else:
                if self._guard_busy or wall < self._guard_next_check_wall:
                    return
                self._guard_busy = True
                self._guard_next_check_wall = wall + self.config.guard_interval_seconds
        try:
            if reorient:
                ex.submit(self._run_reorient_check, jpeg, wall)
            else:
                ex.submit(self._run_guard_check, jpeg, wall)
        except RuntimeError:
            with self.lock:
                self._guard_busy = False

    # ---- reorient camera mode (UI) ------------------------------------

    def start_reorient(self, ttl_seconds: float = REORIENT_TTL_SECONDS) -> dict:
        """Turn on live reorient feedback for `ttl_seconds` (auto-expires)."""
        now = time.time()
        with self.lock:
            self._reorient_until = now + max(1.0, ttl_seconds)
            self._reorient_next_check_wall = 0.0
        log.info("reorient mode started (ttl %.0fs)", ttl_seconds)
        return self.reorient_snapshot()

    def stop_reorient(self) -> dict:
        """Leave reorient mode and let the normal guard check run immediately."""
        with self.lock:
            was_active = time.time() < self._reorient_until
            self._reorient_until = 0.0
            self._reorient_next_check_wall = 0.0
            # Run a normal guard check on the next frame so /status and alerts
            # reflect where the camera ended up.
            self._guard_next_check_wall = 0.0
        if was_active:
            log.info("reorient mode stopped")
        return self.reorient_snapshot()

    def adopt_reorient_baseline(self) -> dict:
        """Adopt the current reorient frame as the guard baseline for every hour.

        Explicit, user-confirmed action from the /reorient page: once the mount
        has been moved to a new (intentional) framing, the old baselines are no
        longer the reference. Every existing hourly baseline plus the current
        hour is overwritten with the latest reorient frame, so the guard does
        not report the old framing as "moved" from another hour's baseline;
        each hour's baseline then refreshes to its own lighting as the day
        goes on. Only allowed while reorient mode is active.
        """
        now = time.time()
        with self.lock:
            active = now < self._reorient_until
        if not active:
            return {
                "adopted": False,
                "reason": "reorient mode is not active",
                **self.reorient_snapshot(),
            }
        try:
            data = self.guard_reorient_latest_path.read_bytes()
        except OSError:
            return {
                "adopted": False,
                "reason": "no live frame captured yet",
                **self.reorient_snapshot(),
            }
        c = self.config
        try:
            decode_image(data, c.guard_frame_width, c.guard_frame_height)
        except Exception:  # noqa: BLE001 - refuse to seed a corrupt baseline
            return {
                "adopted": False,
                "reason": "live frame could not be decoded",
                **self.reorient_snapshot(),
            }
        hour = local_hour(now, c.display_tz)
        hours = sorted(set(self._guard_baselines()) | {hour})
        adopted_at = iso_ms(now)
        try:
            self.guard_baselines_dir.mkdir(parents=True, exist_ok=True)
            for h in hours:
                path = self.guard_baselines_dir / f"{h:02d}.jpg"
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_bytes(data)
                tmp.replace(path)
        except OSError as exc:
            log.warning("adopting reorient baseline failed: %s", exc)
            return {
                "adopted": False,
                "reason": f"could not write baseline: {exc}",
                **self.reorient_snapshot(),
            }
        with self.lock:
            self._reorient_ref_img = None
            self._guard_info.update(
                state="ok",
                drift_px=0.0,
                checked_at=adopted_at,
                landmark=None,
                landmarks={},
                baseline_hour=hour,
                baseline_at=adopted_at,
                baselines=len(hours),
            )
            self._guard_prev_state = "ok"
        log.info(
            "guard baseline adopted from reorient frame: hours=%s",
            ",".join(f"{h:02d}" for h in hours),
        )
        return {
            "adopted": True,
            "adopted_at": adopted_at,
            "hours": hours,
            **self.reorient_snapshot(),
        }

    def request_guard_check(self) -> bool:
        """Schedule an immediate normal guard check on the next frame.

        Returns False while reorient mode is active: its live read-only check
        is already running every couple of seconds and a normal check would
        race with it.
        """
        with self.lock:
            if time.time() < self._reorient_until:
                return False
            self._guard_next_check_wall = 0.0
        log.info("guard check requested")
        return True

    def reorient_baseline(self, wall: float | None = None) -> tuple[Path | None, int | None]:
        """The baseline JPEG the guard would compare against right now."""
        now = time.time() if wall is None else wall
        baselines = self._guard_baselines()
        hour = select_baseline_hour(
            local_hour(now, self.config.display_tz), sorted(baselines)
        )
        if hour is None:
            return None, None
        return baselines[hour], hour

    def reorient_snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            active = now < self._reorient_until
            remaining = max(0.0, self._reorient_until - now)
            last = dict(self._reorient_last) if self._reorient_last else {}
            has_frame = self.guard_reorient_latest_path.exists()
        base_path, ref_hour = self.reorient_baseline(now)
        return {
            "active": active,
            "remaining_s": round(remaining, 1),
            "guard_enabled": self.config.guard_enabled,
            "tolerance_px": self.config.guard_tolerance_px,
            "display_tz": self.config.display_tz,
            "width": self.config.guard_frame_width,
            "height": self.config.guard_frame_height,
            "build_id": self.config.build_id,
            "build_time": self.config.build_time,
            "baseline_hour": last.get("baseline_hour", ref_hour),
            "baseline_at": last.get("baseline_at"),
            "baseline_available": base_path is not None,
            "current_available": has_frame,
            "checked_at": last.get("checked_at"),
            "state": last.get("state", "unknown"),
            "drift_px": last.get("drift_px"),
            "landmark": last.get("landmark"),
            "landmarks": dict(last.get("landmarks") or {}),
        }

    def _write_reorient_latest(self, img) -> None:
        try:
            self.guard_reorient_dir.mkdir(parents=True, exist_ok=True)
            save_jpeg(
                img,
                self.guard_reorient_latest_path,
                quality=self.config.guard_frame_quality,
            )
        except OSError as exc:
            log.warning("reorient frame write failed: %s", exc)

    def _reorient_ref(self, path: Path, w: int, h: int):
        """Decode (and cache) the baseline image used by reorient checks."""
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        with self.lock:
            cached = self._reorient_ref_img
        if cached and cached[0] == str(path) and cached[1] == mtime:
            return cached[2]
        img = decode_image(path.read_bytes(), w, h)
        with self.lock:
            self._reorient_ref_img = (str(path), mtime, img)
        return img

    def _run_reorient_check(self, jpeg: bytes, wall: float) -> None:
        """Read-only live match for reorient mode: no baselines/trips/alerts."""
        try:
            c = self.config
            w, h = c.guard_frame_width, c.guard_frame_height
            img = decode_image(jpeg, w, h)
            ref_path, ref_hour = self.reorient_baseline(wall)
            if ref_path is None:
                result = {
                    "state": "unknown",
                    "drift_px": None,
                    "landmark": None,
                    "landmarks": {},
                }
                ref_at = None
            else:
                ref_img = self._reorient_ref(ref_path, w, h)
                result = check_frame(
                    to_gray(ref_img), to_gray(img), w, h, c.guard_tolerance_px
                )
                try:
                    ref_at = iso_ms(ref_path.stat().st_mtime)
                except OSError:
                    ref_at = None
            self._write_reorient_latest(img)
            now = time.time()
            expected = landmarks_for(w, h)
            per = {}
            for name, m in (result.get("landmarks") or {}).items():
                cx, cy = expected.get(name, (0.0, 0.0))
                per[name] = {**m, "expected_x": round(cx, 1), "expected_y": round(cy, 1)}
            with self.lock:
                self._reorient_last = {
                    "checked_at": iso_ms(now),
                    "state": result["state"],
                    "drift_px": result["drift_px"],
                    "landmark": result["landmark"],
                    "landmarks": per,
                    "baseline_hour": ref_hour,
                    "baseline_at": ref_at,
                }
        except Exception as exc:  # noqa: BLE001 - live feedback must never break recording
            log.warning("reorient check failed: %s", exc)
        finally:
            with self.lock:
                self._guard_busy = False

    def _guard_baselines(self) -> dict[int, Path]:
        """Map hour-of-day -> saved baseline JPEG under guard/baselines/."""
        out: dict[int, Path] = {}
        if self.guard_baselines_dir.is_dir():
            for p in self.guard_baselines_dir.iterdir():
                if p.suffix == ".jpg" and p.stem.isdigit():
                    hour = int(p.stem)
                    if 0 <= hour <= 23:
                        out[hour] = p
        return out

    def _run_guard_check(self, jpeg: bytes, wall: float) -> None:
        try:
            c = self.config
            w, h = c.guard_frame_width, c.guard_frame_height
            img = decode_image(jpeg, w, h)
            now_hour = local_hour(wall, c.display_tz)
            baselines = self._guard_baselines()
            self._write_guard_latest(img)
            hour_path = self.guard_baselines_dir / f"{now_hour:02d}.jpg"

            if not baselines:
                # No baselines yet: this frame becomes the baseline for the
                # current local hour. Re-baselining by hand = delete the
                # baselines dir and restart (the next frame bootstraps).
                save_jpeg(img, hour_path, quality=c.guard_frame_quality)
                checked_at = iso_ms(time.time())
                with self.lock:
                    self._guard_info.update(
                        state="ok",
                        drift_px=0.0,
                        checked_at=checked_at,
                        landmark=None,
                        landmarks={},
                        baseline_hour=now_hour,
                        baseline_at=checked_at,
                        baselines=1,
                    )
                    self._guard_prev_state = "ok"
                log.info(
                    "guard baseline captured: hour=%02d path=%s", now_hour, hour_path
                )
                return

            ref_hour = select_baseline_hour(now_hour, sorted(baselines))
            ref_path = baselines[ref_hour]
            ref_img = decode_image(ref_path.read_bytes(), w, h)
            ref_at = iso_ms(ref_path.stat().st_mtime)
            frame_gray = to_gray(img)
            ref_gray = to_gray(ref_img)
            res = check_frame(ref_gray, frame_gray, w, h, c.guard_tolerance_px)
            now = time.time()
            checked_at = iso_ms(now)

            # Keep the rolling hourly set current: seed/refresh the baseline
            # for the current hour, but only while the camera looks healthy
            # and sits within a tight drift of the baseline it matched.
            refreshed = False
            healed = False
            drift = res["drift_px"]
            tight = min(BASELINE_REFRESH_MAX_DRIFT_PX, c.guard_tolerance_px)
            refresh_ok = res["state"] == "ok" and drift is not None and drift <= tight
            if res["state"] == "unmatched" and landmarks_peaked_within(res, tight):
                # Cross-lighting deadlock: the match cannot be trusted (e.g. a
                # night baseline vs a daylight frame) but every landmark still
                # peaks within the tight refresh drift, so refresh this hour's
                # baseline and re-check right away against the fresh one.
                refresh_ok = True
                healed = True
            if refresh_ok:
                try:
                    save_jpeg(img, hour_path, quality=c.guard_frame_quality)
                    refreshed = True
                except OSError as exc:
                    log.warning("guard baseline write failed: %s", exc)
            if refreshed and now_hour == ref_hour:
                ref_at = checked_at
            baseline_count = len(baselines) + (1 if refreshed and now_hour not in baselines else 0)

            with self.lock:
                prev = self._guard_prev_state
                self._guard_info.update(
                    state=res["state"],
                    drift_px=res["drift_px"],
                    checked_at=checked_at,
                    landmark=res["landmark"],
                    landmarks=res["landmarks"],
                    baseline_hour=ref_hour,
                    baseline_at=ref_at,
                    baselines=baseline_count,
                )
                self._guard_prev_state = res["state"]
            log.info(
                "guard check: state=%s drift_px=%s landmark=%s baseline=%02d",
                res["state"],
                res["drift_px"],
                res["landmark"],
                ref_hour,
            )
            if refreshed:
                log.info(
                    "guard baseline captured: hour=%02d path=%s", now_hour, hour_path
                )
            if refreshed and healed:
                # Re-check immediately against the fresh baseline (settles to
                # ok when the only problem was lighting), at most once a minute
                # so a permanently low-contrast frame cannot spin the matcher.
                with self.lock:
                    if now - self._guard_last_heal_wall > 60.0:
                        self._guard_last_heal_wall = now
                        self._guard_next_check_wall = 0.0
            evidence = None
            if res["state"] == "moved" and (
                prev != "moved"
                or now - self._guard_last_alert_wall >= 6 * 3600
            ):
                # One evidence still per trip (and at most one refresh per 6 h
                # while the camera stays moved), not one per hourly check.
                evidence = self._write_trip_evidence(img, ref_img, now)
            self._maybe_alert(res, prev, checked_at, evidence, now)
        except Exception as exc:  # noqa: BLE001 - the guard must never break recording
            log.warning("guard check failed: %s", exc)
            with self.lock:
                self._guard_next_check_wall = min(
                    self._guard_next_check_wall,
                    time.time() + min(self.config.guard_interval_seconds, 60.0),
                )
        finally:
            with self.lock:
                self._guard_busy = False

    def _write_guard_latest(self, img) -> None:
        try:
            size = save_jpeg(
                img, self.guard_latest_path, quality=self.config.guard_frame_quality
            )
        except OSError as exc:
            log.warning("guard latest jpg failed: %s", exc)
            return
        with self.lock:
            self.latest_frame_path = str(self.guard_latest_path)
            self.bytes_today += size

    def _write_trip_evidence(self, img, ref_img, wall: float) -> str | None:
        stamp = segment_stamp(wall)
        path = self.guard_trips_dir / f"{stamp}.jpg"
        try:
            size = write_evidence(ref_img, img, path, note=iso_ms(wall))
        except Exception as exc:  # noqa: BLE001
            log.warning("guard evidence write failed: %s", exc)
            return None
        with self.lock:
            self.bytes_today += size
        return f"guard/trips/{path.name}"

    def _maybe_alert(
        self,
        res: dict,
        prev_state: str,
        checked_at: str,
        evidence_path: str | None,
        wall: float,
    ) -> None:
        c = self.config
        state = res["state"]
        title = None
        priority = "default"
        if state == "moved" and c.guard_alert_on_trip:
            if prev_state != "moved":
                title = "traffic-capture: camera moved"
                priority = "high"
            elif wall - self._guard_last_alert_wall >= 6 * 3600:
                # Still moved: re-alert at most once every 6 h.
                title = "traffic-capture: camera still moved"
                priority = "high"
        elif state == "ok" and prev_state == "moved":
            title = "traffic-capture: camera back in place"
            priority = "low"
        if title is None:
            return
        drift = res["drift_px"]
        drift_text = "n/a" if drift is None else f"{drift:.1f} px"
        body = (
            f"Camera guard state: {state}; drift {drift_text} at "
            f"{res['landmark'] or 'n/a'} (tolerance {c.guard_tolerance_px:g} px, "
            f"unit = guard frame {c.guard_frame_width}x{c.guard_frame_height} pixels); "
            f"checked_at {checked_at}."
        )
        if evidence_path:
            body += f" Evidence still: {evidence_path}."
        body += " Status: http://ryzen:8860/status"
        sent = self._ntfy(title, priority, body)
        if sent:
            self._guard_last_alert_wall = wall

    def _ntfy(self, title: str, priority: str, body: str) -> bool:
        c = self.config
        url = c.ntfy_url.rstrip("/") + "/" + urllib.parse.quote(c.ntfy_topic, safe="")
        req = urllib.request.Request(
            url,
            data=body.encode("utf-8"),
            method="POST",
            headers={
                "Title": title,
                "Priority": priority,
                "Content-Type": "text/plain; charset=utf-8",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
        except Exception as exc:  # noqa: BLE001 - network failure never breaks the guard
            log.warning("ntfy post failed (%s): %s", title, exc)
            return False
        log.info("ntfy alert sent: %s", title)
        return True

    # ---- rolling road-band snapshot (latest traffic stream) ------------

    def _maybe_schedule_stream_snapshot(self, jpeg: bytes, wall: float) -> None:
        ex = self._stream_executor
        if ex is None:
            return
        with self.lock:
            if self._stream_busy or wall < self._stream_next_wall:
                return
            self._stream_busy = True
            self._stream_next_wall = (
                wall + self.config.stream_snapshot_interval_seconds
            )
        try:
            ex.submit(self._run_stream_snapshot, jpeg)
        except RuntimeError:
            with self.lock:
                self._stream_busy = False

    def _run_stream_snapshot(self, jpeg: bytes) -> None:
        try:
            c = self.config
            full_w, full_h = FULL_FRAME_SIZE
            img = decode_image(jpeg, full_w, full_h)
            # Same proportions as the configured 4K crop (rows 940-1480 of 2160).
            w, h = img.size
            y0 = round(c.crop_y / full_h * h)
            y1 = round((c.crop_y + c.crop_height) / full_h * h)
            band = img.crop((0, y0, w, y1))
            # Half scale keeps the wide band sharp without a 3840 px-wide page.
            out_w = max(1, band.width // 2)
            out_h = max(1, round(band.height * out_w / band.width))
            band = band.resize((out_w, out_h), Image.BILINEAR)
            size = save_jpeg(band, self.stream_latest_path, quality=80)
        except Exception as exc:  # noqa: BLE001 - never break the recorder
            log.warning("stream snapshot failed: %s", exc)
        else:
            with self.lock:
                self.latest_stream_path = str(self.stream_latest_path)
                self.bytes_today += size
        finally:
            with self.lock:
                self._stream_busy = False

    # ---- state snapshot for the HTTP server ---------------------------

    def snapshot(self) -> dict:
        now = time.time()
        self._roll_day(now)
        with self.lock:
            last_frame = self.last_frame_wall
            last_age = None if last_frame is None else round(max(0.0, now - last_frame), 2)
            seg = self.segment
            current = None
            if seg is not None:
                elapsed = max(0.0, now - seg.start_wall)
                seg_seconds = max(1, self.config.segment_seconds)
                current = {
                    "stamp": seg.stamp,
                    "start": iso_ms(seg.start_wall),
                    "frames": seg.frames,
                    "elapsed_s": round(elapsed, 1),
                    "fill_pct": round(min(100.0, elapsed / seg_seconds * 100.0), 1),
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
                "disk_used_gb": self.disk_used_gb,
                "disk_total_gb": self.disk_total_gb,
                "min_free_gb": self.config.min_free_gb,
                "prune_free_gb": self.config.prune_free_gb,
                "retention_days": self.config.retention_days,
                "retention": dict(self.retention) if self.retention else None,
                "latest_frame_path": self.latest_frame_path,
                "latest_stream_path": self.latest_stream_path,
                "segment_seconds": self.config.segment_seconds,
                "crf": self.config.crf,
                "fps": self.config.fps,
                "display_tz": self.config.display_tz,
                "build_id": self.config.build_id,
                "build_time": self.config.build_time,
                "guard": {
                    **self._guard_info,
                    "landmarks": dict(self._guard_info.get("landmarks") or {}),
                },
            }
        snap["gaps_today"] = len(self.gaps_today())
        return snap
