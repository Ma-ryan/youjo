#!/usr/bin/env python3
"""Regenerate placeholder media for posts whose originals are blank.

One-shot maintenance script for the dev board: earlier seeding runs stored
flat near-white JPEGs as "originals", so the index rendered as a wall of
white thumbnails. This script regenerates deterministic abstract art
(perlin backdrop + geometric accents, seeded by md5) at each post's stored
dimensions and re-runs the canonical pyvips processor, which re-shards the
original and rebuilds sample + preview. Post size/dimension columns are
re-synced afterwards.

Usage:  .venv/bin/python scripts/regen_blank_media.py [--dry-run]
"""
from __future__ import annotations

import os
import random
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
os.chdir(BASE)

import django  # noqa: E402

django.setup()

import pyvips as vips  # noqa: E402

from booru_core.models import Post  # noqa: E402
from booru_media.processor import process_source  # noqa: E402

MEDIA_ROOT = BASE / "media"
BLANK_THRESHOLD = 500  # bytes; real previews are >= ~1 KB
# genuine user uploads — never regenerate these
REAL_UPLOAD_MD5S = {"c07706f24de0d39981c2191b7e961326"}


def gen_art(w: int, h: int, seed: int):
    """Deterministic abstract art: soft perlin backdrop, geometric accents."""
    rng = random.Random(seed)
    bands = []
    # cell_size is in source pixels; the preview downscales to a 150px box,
    # so scale the cell to keep ~100px features at preview size
    cell = max(10, int(100 * max(w, h) / 150))
    for ch in range(3):
        p = vips.Image.perlin(
            w, h, seed=(seed + ch * 7919) % (2**31), cell_size=cell
        )
        bands.append(p.linear(150, 68, uchar=True))  # soft mid-tone backdrop
    art = bands[0].bandjoin(bands[1]).bandjoin(bands[2])
    # occasional large muted wash
    if rng.random() < 0.5:
        rw, rh = w // rng.randint(2, 3), h // rng.randint(2, 3)
        x, y = rng.randint(-rw // 2, max(0, w - rw // 2)), rng.randint(-rh // 2, max(0, h - rh // 2))
        col = [rng.randint(60, 200) for _ in range(3)]
        art = art.draw_rect(col, max(0, x), max(0, y), rw, rh, fill=True)
        art = art.draw_smudge(max(0, x), max(0, y), rw, rh)
    # vivid accent circles
    for _ in range(3):
        cx, cy = rng.randint(0, w), rng.randint(0, h)
        r = rng.randint(w // 10, w // 4)
        col = [rng.randint(0, 255) for _ in range(3)]
        art = art.draw_circle(col, cx, cy, r, fill=True)
    # crisp blocks
    for _ in range(2):
        rw, rh = w // rng.randint(5, 8), h // rng.randint(6, 9)
        x, y = rng.randint(0, w - rw), rng.randint(0, h - rh)
        col = [rng.randint(0, 255) for _ in range(3)]
        art = art.draw_rect(col, x, y, rw, rh, fill=True)
    return art


def main() -> None:
    dry = "--dry-run" in sys.argv
    force_all = "--all" in sys.argv
    tmp_dir = MEDIA_ROOT / ".tmp"
    tmp_dir.mkdir(exist_ok=True)

    todo = []
    for p in Post.objects.order_by("id").values_list(
        "id", "md5", "file_ext", "width", "height"
    ):
        if p[1] in REAL_UPLOAD_MD5S:
            continue
        rel = f"preview/{p[1][:2]}/{p[1]}.webp"
        path = MEDIA_ROOT / rel
        if path.exists() and (
            force_all or path.stat().st_size < BLANK_THRESHOLD
        ):
            todo.append(p)

    print(f"{len(todo)} posts with blank media", flush=True)
    if dry:
        return

    t0 = time.time()
    for n, (pid, md5, ext, w, h) in enumerate(todo, 1):
        w = max(64, min(4096, w or 1280))
        h = max(64, min(4096, h or 720))
        seed = int(md5, 16)
        src = tmp_dir / f"{md5}.jpg"
        gen_art(w, h, seed).write_to_file(str(src), Q=85)
        pi = process_source(src, MEDIA_ROOT, md5=md5, ext="." + (ext or "jpg"))
        Post.objects.filter(id=pid).update(
            file_size=pi.file_size,
            sample_width=pi.sample_width,
            sample_height=pi.sample_height,
            sample_file_size=pi.sample_file_size,
            actual_preview_width=pi.actual_preview_width,
            actual_preview_height=pi.actual_preview_height,
        )
        if n % 100 == 0 or n == len(todo):
            rate = n / (time.time() - t0)
            eta = (len(todo) - n) / rate if rate else 0
            print(f"  {n}/{len(todo)}  {rate:.1f}/s  eta {eta:.0f}s", flush=True)

    print(f"done in {time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
