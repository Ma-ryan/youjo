"""Synthetic image generation for seeding/benchmarks (pyvips, no Pillow)."""
from __future__ import annotations

from pathlib import Path

import pyvips as vips


def make_gradient_jpeg(path: str | Path, width: int, height: int,
                       seed: int = 0, quality: int = 85) -> Path:
    """Create a colourful noise JPEG (fast, deterministic per seed colour)."""
    path = Path(path)
    # per-post colour, kept bright so JPEG compression stays cheap
    r = 120 + (seed * 37) % 135
    g = 120 + (seed * 97) % 135
    b = 120 + (seed * 53) % 135
    noise = vips.Image.gaussnoise(width, height, sigma=40)
    img = noise.linear([r, g, b], [30, 30, 30])
    data = img.write_to_buffer(".jpg", Q=quality)
    path.write_bytes(data)
    return path
