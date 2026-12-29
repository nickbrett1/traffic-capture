"""Configuration for the traffic-capture recorder, read from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    source_url: str = "http://tiny:8080"
    output_dir: str = "/datasets/highway-traffic"
    segment_seconds: int = 600
    # Recording stops below min_free_gb; old days are pruned down to
    # prune_free_gb; retention_days drops day folders older than N days
    # (0 disables age-based retention, 0 prune_free_gb disables free-space pruning).
    min_free_gb: float = 150.0
    prune_free_gb: float = 300.0
    retention_days: int = 90
    prune_interval_seconds: float = 3600.0
    fps: int = 5
    crf: int = 32
    # Full-frame guard frame size (1920x1080 downscale of the 4K frame). Used
    # for the guard reference/check frames and the rolling guard/latest.jpg.
    guard_frame_width: int = 1920
    guard_frame_height: int = 1080
    guard_frame_quality: int = 85
    # Camera-position guard (2026-12-19: replaces the scheduled stills).
    guard_enabled: bool = True
    guard_interval_seconds: float = 3600.0
    # Drift that counts as moved, in guard-frame (1920x1080) pixels.
    guard_tolerance_px: float = 8.0
    guard_alert_on_trip: bool = True
    # Rolling road-band snapshot for /status ("latest traffic stream").
    stream_snapshot_interval_seconds: float = 60.0
    # Timezone used to render times on the /status page (healthz stays UTC).
    display_tz: str = "America/New_York"
    # Image build metadata shown in the page footer (set by the Docker image).
    build_id: str = "dev"
    build_time: str = ""
    ntfy_topic: str = "nick-traffic-capture-9831"
    ntfy_url: str = "https://ntfy.sh"
    stall_timeout_seconds: float = 5.0
    reconnect_backoff_seconds: float = 2.0
    disk_check_interval_seconds: float = 5.0
    ffmpeg_bin: str = "ffmpeg"
    # ustreamer 4K frame geometry and the road-band crop (Stage 1 decision).
    crop_width: int = 3840
    crop_height: int = 540
    crop_x: int = 0
    crop_y: int = 940
    health_unrecorded_grace_seconds: float = 30.0

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            source_url=os.environ.get("CAPTURE_SOURCE_URL") or "http://tiny:8080",
            output_dir=os.environ.get("CAPTURE_OUTPUT_DIR") or "/datasets/highway-traffic",
            segment_seconds=_env_int("CAPTURE_SEGMENT_SECONDS", 600),
            min_free_gb=_env_float("CAPTURE_MIN_FREE_GB", 150.0),
            prune_free_gb=_env_float("CAPTURE_PRUNE_FREE_GB", 300.0),
            retention_days=_env_int("CAPTURE_RETENTION_DAYS", 90),
            prune_interval_seconds=_env_float("CAPTURE_PRUNE_INTERVAL_SECONDS", 3600.0),
            fps=_env_int("CAPTURE_FPS", 5),
            crf=_env_int("CAPTURE_CRF", 32),
            guard_frame_width=_env_int("CAPTURE_GUARD_FRAME_WIDTH", 1920),
            guard_frame_height=_env_int("CAPTURE_GUARD_FRAME_HEIGHT", 1080),
            guard_frame_quality=_env_int("CAPTURE_GUARD_FRAME_QUALITY", 85),
            guard_enabled=_env_bool("CAPTURE_GUARD_ENABLED", True),
            guard_interval_seconds=_env_float("CAPTURE_GUARD_INTERVAL_SECONDS", 3600.0),
            guard_tolerance_px=_env_float("CAPTURE_GUARD_TOLERANCE_PX", 8.0),
            guard_alert_on_trip=_env_bool("CAPTURE_GUARD_ALERT_ON_TRIP", True),
            stream_snapshot_interval_seconds=_env_float(
                "CAPTURE_STREAM_SNAPSHOT_INTERVAL_SECONDS", 60.0
            ),
            display_tz=os.environ.get("CAPTURE_DISPLAY_TZ") or "America/New_York",
            build_id=os.environ.get("CAPTURE_BUILD_ID") or "dev",
            build_time=os.environ.get("CAPTURE_BUILD_TIME") or "",
            ntfy_topic=os.environ.get("CAPTURE_NTFY_TOPIC") or "nick-traffic-capture-9831",
            ntfy_url=os.environ.get("CAPTURE_NTFY_URL") or "https://ntfy.sh",
            stall_timeout_seconds=_env_float("CAPTURE_STALL_TIMEOUT_SECONDS", 5.0),
            reconnect_backoff_seconds=_env_float("CAPTURE_RECONNECT_BACKOFF_SECONDS", 2.0),
            disk_check_interval_seconds=_env_float("CAPTURE_DISK_CHECK_INTERVAL_SECONDS", 5.0),
            ffmpeg_bin=os.environ.get("CAPTURE_FFMPEG_BIN") or "ffmpeg",
        )
