"""
Video container probing + poster-frame extraction (spec: AVIF/BMP/TIFF/
video ingestion pipelines).

ffmpeg/ffprobe are shell-ed (libvips has no video support): the container
is *never* decoded by the web process — ffprobe only reads the stream
header, and ffmpeg extracts exactly one frame for the pyvips-derived WebP
sample/preview. Network access is impossible: ``-protocol_whitelist file``
pins every input/output to the local filesystem.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path


class VideoProcessingError(ValueError):
    """Raised when ffprobe or ffmpeg fails on a video container."""


def probe_video(src_path: Path) -> dict:
    """Extract width, height, and duration via ffprobe safely."""
    cmd = [
        "ffprobe",
        "-v", "error",
        # parity with the ffmpeg transcode below: the input is a local
        # MEDIA_ROOT path, but restrict to the file protocol so a hostile
        # path cannot trigger any other ffmpeg protocol handler
        "-protocol_whitelist", "file",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,duration:format=duration",
        "-of", "json",
        str(src_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=10)
        data = json.loads(res.stdout)
        stream = data["streams"][0]
        width = int(stream["width"])
        height = int(stream["height"])
        if width <= 0 or height <= 0:
            raise VideoProcessingError(f"Invalid video dimensions: {width}x{height}")
        duration = float(stream.get("duration") or data["format"].get("duration") or 0.0)
        return {"width": width, "height": height, "duration": duration}
    except Exception as exc:
        raise VideoProcessingError(f"Failed to probe video stream: {exc}") from exc


def extract_poster_frame(src_path: Path, dest_poster_jpg: Path, duration: float) -> None:
    """Extract a representative single frame to JPEG for pyvips ingestion.
    Seeks to 1.0s (or halfway if duration < 2.0s) to avoid black fade-ins.
    """
    seek_time = str(min(1.0, duration / 2.0)) if duration > 0 else "0.0"
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-protocol_whitelist", "file",
        "-ss", seek_time,
        "-i", str(src_path),
        "-frames:v", "1",
        "-q:v", "2",
        "-y",
        str(dest_poster_jpg),
    ]
    try:
        dest_poster_jpg.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(cmd, capture_output=True, check=True, timeout=15)
    except Exception as exc:
        raise VideoProcessingError(f"Failed to extract video poster frame: {exc}") from exc
