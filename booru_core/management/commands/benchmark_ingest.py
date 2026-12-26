"""
Benchmark the pyvips ingestion pipeline with a large (~50 MB) JPEG.

Generates a noisy-gradient JPEG of the target size (file generation is NOT
counted), then times ``process_source`` end-to-end:

    hash (streaming MD5) → store (rename/copy) → sample → preview

Usage:
    python manage.py benchmark_ingest --target-mb 50 --runs 3
"""
from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path

import pyvips as vips
from django.core.management.base import BaseCommand


def _make_big_jpeg(path: Path, target_mb: float) -> int:
    """Generate a JPEG of ~target_mb by tuning noise sigma. Returns size in bytes."""
    w, h = 12000, 8000
    sigma = 40.0
    size = 0
    for _attempt in range(8):
        noise = vips.Image.gaussnoise(w, h, sigma=sigma)
        img = noise.linear([180, 140, 220], [40, 40, 40])
        data = img.write_to_buffer(".jpg", Q=85)
        path.write_bytes(data)
        size = path.stat().st_size
        if size >= target_mb * 0.98 * 1_000_000:
            return size
        if size < target_mb * 1_000_000:
            sigma *= 1.25
        else:
            sigma *= 0.9
    return size


class Command(BaseCommand):
    help = "Benchmark pyvips ingestion with a large JPEG (default ~50 MB)."

    def add_arguments(self, parser):
        parser.add_argument("--target-mb", type=float, default=50.0)
        parser.add_argument("--runs", type=int, default=3)

    def handle(self, *args, **opts):
        from booru_media.processor import process_source

        target_mb = opts["target_mb"]
        runs = max(1, opts["runs"])
        tmpdir = Path(tempfile.mkdtemp(prefix="youjo_bench_"))
        try:
            master = tmpdir / "master.jpg"
            self.stdout.write(f"Generating ~{target_mb:.0f} MB test JPEG (not timed) ...")
            t0 = time.perf_counter()
            size = _make_big_jpeg(master, target_mb)
            gen_s = time.perf_counter() - t0
            self.stdout.write(f"  generated {size / 1_000_000:.2f} MB in {gen_s:.1f}s")

            media_root = tmpdir / "media"
            results = []
            for run in range(runs):
                src = tmpdir / f"run{run}.jpg"
                shutil.copyfile(master, src)
                t0 = time.perf_counter()
                proc = process_source(src, media_root)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                results.append((dt_ms, proc, proc.timings_ms))
                t = proc.timings_ms
                self.stdout.write(
                    f"  run {run + 1}: {dt_ms:8.1f} ms total | "
                    f"sniff {t.get('sniff_ms', 0):5.1f} | "
                    f"store {t.get('store_ms', 0):5.1f} | "
                    f"derive(hash+decode+encode) {t.get('derive_ms', 0):6.1f}"
                )

            best = min(r[0] for r in results)
            avg = sum(r[0] for r in results) / len(results)
            self.stdout.write(self.style.SUCCESS(
                f"best {best:.1f} ms | avg {avg:.1f} ms "
                f"({'PASS' if best < 150 else 'MISS'} vs 150 ms target)"
            ))
            if results:
                p = results[0][1]
                self.stdout.write(
                    f"  output: {p.width}x{p.height} → sample "
                    f"{p.sample_width}x{p.sample_height}, preview "
                    f"{p.actual_preview_width}x{p.actual_preview_height}"
                )
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
