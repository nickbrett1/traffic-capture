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
    min_free_gb: float = 100.0
    fps: int = 5
    crf: int = 32
    # 2026-12-19: hourly, not 5 s. The 5 s cadence was never justified: the guard
    # and the "what did it look like" check want minute-scale at most, and
    # Open-Meteo covers the weather join. 1440/day (~0.2 GB/day) instead of
    # 17,280/day (~2.4 GB/day).
    still_interval_seconds: float = 3600.0
    still_width: int = 1920
    still_height: int = 1080
    still_quality: int = 5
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
            min_free_gb=_env_float("CAPTURE_MIN_FREE_GB", 100.0),
            fps=_env_int("CAPTURE_FPS", 5),
            crf=_env_int("CAPTURE_CRF", 32),
            still_interval_seconds=_env_float("CAPTURE_STILL_INTERVAL_SECONDS", 3600.0),
            still_width=_env_int("CAPTURE_STILL_WIDTH", 1920),
            still_height=_env_int("CAPTURE_STILL_HEIGHT", 1080),
            still_quality=_env_int("CAPTURE_STILL_QUALITY", 5),
            stall_timeout_seconds=_env_float("CAPTURE_STALL_TIMEOUT_SECONDS", 5.0),
            reconnect_backoff_seconds=_env_float("CAPTURE_RECONNECT_BACKOFF_SECONDS", 2.0),
            disk_check_interval_seconds=_env_float("CAPTURE_DISK_CHECK_INTERVAL_SECONDS", 5.0),
            ffmpeg_bin=os.environ.get("CAPTURE_FFMPEG_BIN") or "ffmpeg",
        )
