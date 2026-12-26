"""
Pyvips image derivation pipeline.

Design goals (per spec):
* **sequential file access** — libvips streams the source; no full
  uncompressed buffer is held in memory,
* **SIMD-accelerated downscaling** — libvips C code paths. For JPEG sources
  the importer's ``shrink`` option (hardware DCT subsampling) decodes the
  image at 1/2 … 1/16 resolution, then ``resize`` with a Lanczos kernel
  fine-scales to the exact target — the same strategy libvips'
  ``vips_thumbnail`` uses internally,
* **no Pillow, no ImageMagick shell-outs.**

Outputs, sharded under MEDIA_ROOT:

    image/{md5[:2]}/{md5}.{ext}    original (moved, not copied, when possible)
    sample/{md5[:2]}/{md5}.webp    long edge ≤ 1280 px, WebP Q85
                                   (only when the original exceeds 1280 px)
    preview/{md5[:2]}/{md5}.webp   long edge ≤ 300 px, WebP Q80 (Moebooru box)
"""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import pyvips as vips

SAMPLE_MAX_PX = 1280
# Moebooru caps uploads by byte size only (CONFIG["max_image_size"]);
# youjo's libvips pipeline has no decompression-bomb protection of its
# own, so a crafted header declaring a huge frame (e.g. 65535x65535)
# would cost minutes of decode CPU (raster) or a multi-gigabyte single
# frame buffer (video poster). Declared dimensions beyond this bound are
# rejected before any pixel work (documented youjo addition, on top of
# the 256 MiB byte cap).
MAX_IMAGE_DIMENSION = 32768
# Total-pixel cap (decompression bomb, PIL's Image.MAX_IMAGE_PIXELS
# convention): within the per-side bound, 32768x32768 would still decode
# to ~4 GB of pixel buffers. 178,956,970 px ≈ 179 MP is the ecosystem
# standard hard limit.
MAX_IMAGE_PIXELS = 178_956_970
# Moebooru generate_preview: the preview file is a 300 px fit-box
# (Resizer.reduce_to(width: 300, height: 300)). The browse hover overlay
# (ThumbnailView.expand_post) shows this preview, so it must be 300 px — not
# the 150 px index-thumbnail box — to match Moebooru's hover size.
PREVIEW_MAX_PX = 300
SAMPLE_QUALITY = 85
PREVIEW_QUALITY = 80
# Moebooru preview_dimensions: the index/similar/moderate grid renders the
# preview scaled into a 150x150 box (PostHelper#print_preview sets the img
# width/height from it). The stored preview_width/preview_height hold these
# box dims; actual_preview_* hold the raw file dims (the 300 px box above).
PREVIEW_DIM_BOX = 150
_HASH_CHUNK = 2 * 1024 * 1024
_JPEG_EXTS = (".jpg", ".jpeg")
# libvips 8.16's jpegload accepts shrink 1..8 (16 is rejected at runtime)
_JPEG_SHRINK_STEPS = (8, 4, 2)

# dHash grid: 8x8 bits from the horizontal gradients of a 9x8 image
_DHASH_COLS = 8
_DHASH_ROWS = 8


class UnsupportedImageError(ValueError):
    """Raised when the source file is not a recognised raster format."""


_DHASH_COLS = 8
_DHASH_ROWS = 8
#: The hash grid is 9 wide x 8 tall: a horizontal dHash compares each
#: pair of horizontally adjacent pixels, so one row needs COLS+1 pixels
#: to produce COLS bits, over ROWS rows.
_DHASH_GRID_W = _DHASH_COLS + 1
_DHASH_GRID_H = _DHASH_ROWS


def perceptual_hash(img) -> int:
    """64-bit dHash (difference hash) of a pyvips image — the perceptual
    hash Moebooru's image services use to index previews.

    Resize to a 9x8 greyscale grid, compare each horizontal pixel pair:
    bit ``y*8+x`` is set when the left pixel is darker than the right
    one. Scale-invariant (a 500 px original and its 300 px preview hash
    identically), ~1 ms on a preview.

    The grid must be 9 wide x 8 tall: the earlier port resized to 8x9
    (transposed) and then read 9 pixels per row, so every row slice
    shifted across scanline boundaries — each "horizontal" comparison
    actually compared row y's rightmost pixel with row y+1's leftmost,
    and the stored hashes were wrong for ~every image. Pixels are read
    with ``write_to_memory()`` (raw 9x8 uchar bytes — no PGM header to
    parse) after ``cast("uchar")``: ``cast("char")`` is *signed* 8-bit
    (vips ``char`` = -128..127) and corrupts every bright pixel.
    """
    grey = img.colourspace("b-w")
    # copy_memory pins the (tiny) grid in RAM: if ``img`` sits on a
    # single-read sequential source, the correction pass / pixel read
    # below must not re-evaluate the lazy chain and re-open the file.
    small = grey.resize(
        _DHASH_GRID_W / grey.width,
        kernel="lanczos3",
        vscale=_DHASH_GRID_H / grey.height,
    ).copy_memory()
    if (small.width, small.height) != (_DHASH_GRID_W, _DHASH_GRID_H):
        # a floating-point scale can round one pixel off on edge aspect
        # ratios — force the exact grid with a correction pass
        small = small.resize(
            _DHASH_GRID_W / small.width,
            kernel="lanczos3",
            vscale=_DHASH_GRID_H / small.height,
        )
        if (small.width, small.height) != (_DHASH_GRID_W, _DHASH_GRID_H):
            raise UnsupportedImageError("unexpected hash grid size")
    if small.bands > 1:
        # colourspace("b-w") on an alpha-carrying image (RGBA PNG/WebP,
        # ...) leaves the alpha behind as a second band in this libvips
        # build, so write_to_memory() would return 2 bytes/pixel and trip
        # the grid-size guard below. Reduce to the luminance band first:
        # the dHash reads brightness only, and note extract_band is
        # 0-based in this pyvips build (band 0 = grey, band 1 = alpha).
        small = small.extract_band(0)
    px = small.cast("uchar").write_to_memory()
    if len(px) != _DHASH_GRID_W * _DHASH_GRID_H:
        raise UnsupportedImageError("unexpected hash grid size")
    bits = 0
    for y in range(_DHASH_ROWS):
        row = px[y * _DHASH_GRID_W:(y + 1) * _DHASH_GRID_W]
        for x in range(_DHASH_COLS):
            bits = (bits << 1) | (1 if row[x] > row[x + 1] else 0)
    return bits


# ---------------------------------------------------------------------------
# Format sniffing (magic bytes — no decoder involved)
# ---------------------------------------------------------------------------
MIME_BY_EXT = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff",
    ".avif": "image/avif",
    ".jxl": "image/jxl",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}

#: container families (spec: raster → pyvips, video → ffmpeg probe + frame)
RASTER_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".avif", ".jxl",
}
VIDEO_EXTS = {".mp4", ".webm"}

# ISO-BMFF (ftyp) major brands (offset 8)
_FTPY_VIDEO_BRANDS = (b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"dash")
_FTPY_AVIF_BRANDS = (b"avif", b"avis")
# Formats that lack universal browser <img> decoding — always generate a
# browser-renderable WebP sample regardless of source dimensions.
_NON_UNIVERSAL_RASTER_EXTS = {".jxl", ".tif", ".tiff", ".bmp"}
# JXL: the container's *first box type* is uppercase "JXL " (the header
# box), followed by an ftyp box whose major brand is lowercase "jxl " —
# both spellings are accepted (defence against non-standard writers)
_FTPY_JXL_BRANDS = (b"jxl ", b"JXL ")

_MAGIC_TABLE = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"BM", ".bmp"),
    (b"II*\x00", ".tif"),
    (b"MM\x00*", ".tif"),
)

#: JXL bare-codestream signatures: 0xFF + bit-depth marker (0x0A = 8/10-bit,
#: 0x0C = 12-bit, 0x0E = 16-bit). Checked in sniff_extension before the
#: fixed-length table (a 2-byte prefix, not a unique fixed magic).
_JXL_CODESTREAM_MAGIC = (b"\xff\x0a", b"\xff\x0c", b"\xff\x0e")


def sniff_extension(head: bytes) -> str | None:
    """Detect the container extension from magic bytes."""
    if len(head) >= 2:
        # JXL bare codestream — 0xFF + bit-depth marker (no container box)
        if head[:2] in _JXL_CODESTREAM_MAGIC:
            return ".jxl"
    if len(head) >= 12:
        # WebM/Matroska — EBML document header
        if head.startswith(b"\x1a\x45\xdf\xa3"):
            return ".webm"
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return ".webp"
        # JXL container — first box type is "JXL " (header box)
        if head[4:8] == b"JXL ":
            return ".jxl"
        if head[4:8] == b"ftyp":
            brand = head[8:12]
            if brand in _FTPY_JXL_BRANDS:
                return ".jxl"
            if brand in _FTPY_AVIF_BRANDS:
                return ".avif"
            if brand == b"mif1" and len(head) >= 20:
                compat = head[16:]
                if any(
                    compat[i : i + 4] in _FTPY_AVIF_BRANDS
                    for i in range(0, len(compat) - 3, 4)
                ):
                    return ".avif"
            if brand in _FTPY_VIDEO_BRANDS:
                return ".mp4"
    for magic, ext in _MAGIC_TABLE:
        if head.startswith(magic):
            return ext
    return None


def md5_file(path: str | Path) -> str:
    """Streaming MD5 — constant memory regardless of file size.

    ``hashlib`` releases the GIL while updating, so this can run in a
    background thread overlapped with the (also GIL-free) libvips decode.
    """
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_HASH_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Result object
# ---------------------------------------------------------------------------
@dataclass
class ProcessedImage:
    md5: str
    ext: str                      # with leading dot, e.g. ".jpg"
    mime: str
    width: int
    height: int
    file_size: int
    bit_depth: int
    has_icc_profile: bool
    sample_width: int | None
    sample_height: int | None
    sample_file_size: int
    preview_width: int
    preview_height: int
    actual_preview_width: int
    actual_preview_height: int
    image_path: str               # relative to MEDIA_ROOT
    sample_path: str | None       # relative to MEDIA_ROOT
    preview_path: str             # relative to MEDIA_ROOT
    jpeg_width: int | None = None
    jpeg_height: int | None = None
    jpeg_file_size: int = 0
    jpeg_path: str | None = None  # relative to MEDIA_ROOT
    image_hash: int | None = None  # 64-bit dHash of the preview (image search)
    timings_ms: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 2)


def _bit_depth(head: bytes, img) -> int:
    """File bit depth: from libvips metadata when available, else format rules."""
    try:
        v = img.get("bitdepth")
        if v:
            return int(v)
    except Exception:
        pass
    # PNG stores the bit depth in IHDR (byte 24) — prefer it over
    # bits-per-sample, which libvips reports as 8 even for 16-bit PNGs
    if len(head) > 24 and head[:8] == b"\x89PNG\r\n\x1a\n":
        return head[24]
    # JXL (and a few other loaders) expose bits-per-sample instead
    try:
        v = img.get("bits-per-sample")
        if v:
            return int(v)
    except Exception:
        pass
    return 8  # JPEG/WebP/BMP/AVIF/JXL decode to 8-bit in libvips by default


def _has_icc_profile(img) -> bool:
    try:
        return bool(img.get("icc-profile-data"))
    except Exception:
        return False


def _jpeg_shrink(long_edge: int, target: int) -> int:
    """Largest JPEG shrink step (power of two) keeping ≥ target px on the
    long edge, so the importer decodes at reduced resolution."""
    for step in _JPEG_SHRINK_STEPS:
        if long_edge // step >= target:
            return step
    return 1


def _decode(src_path: str | Path, width: int, height: int, target: int,
            is_jpeg: bool, ext: str = ""):
    """Sequential decode of ``src_path`` with JPEG shrink-on-read chosen so
    the decoded image stays ≥ ``target`` px on its long edge."""
    kwargs: dict = {"access": "sequential"}
    if is_jpeg:
        shrink = _jpeg_shrink(max(width, height), target)
        if shrink > 1:
            kwargs["shrink"] = shrink
    elif ext in (".tif", ".tiff"):
        # Multi-page TIFF protection: libvips' tiffload otherwise stacks
        # every page vertically (height × pages). Pin page 0, single read.
        kwargs["page"] = 0
        kwargs["n"] = 1
    return vips.Image.new_from_file(str(src_path), **kwargs)


def _to_long_edge(img, target: int):
    """Resize ``img`` so its long edge equals ``target`` px (no upscaling)."""
    scale = target / max(img.width, img.height)
    if scale >= 0.999:
        return img
    return vips.Image.resize(img, scale, kernel="lanczos3")


def _to_box(img, width: int, height: int):
    """Resize ``img`` to fit inside ``width``x``height`` (no upscaling) —
    Moebooru ``Resizer.reduce_to`` box semantics."""
    scale = min(width / img.width, height / img.height)
    if scale >= 0.999:
        return img
    return vips.Image.resize(img, scale, kernel="lanczos3")


def _reduce_to_box_dims(width: int, height: int,
                        box: int = PREVIEW_DIM_BOX) -> tuple[int, int]:
    """Moebooru ``Resizer.reduce_to`` on plain dims: fit ``width``x``height``
    into a ``box``x``box`` square, never enlarging (Ruby ``.round`` = half
    away from zero, so int(x + 0.5), not Python's banker's round)."""
    scale = min(1.0, box / width, box / height)
    return int(width * scale + 0.5), int(height * scale + 0.5)


def _write_webp(img, path: Path, quality: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = img.write_to_buffer(".webp", Q=quality)
    with open(path, "wb") as fh:
        fh.write(data)


def _derive_jpeg(
    src_path: Path,
    width: int,
    height: int,
    file_size: int,
    md5: str,
    media_root: Path,
    ext: str,
    subdir: str = "",
) -> tuple[int | None, int | None, int, str | None]:
    """Moebooru ``Post#generate_jpeg``: produce a high-quality progressive JPEG
    derivative under ``data/jpeg/{md5[:2]}/{md5}.jpg`` for PNG uploads.

    Skipped when ``settings.JPEG_ENABLE`` is false, when ``subdir`` is non-empty
    (inline images do not carry JPEG derivatives), when the source is not PNG,
    or when the re-encoded JPEG would not be smaller than the original PNG.
    """
    from django.conf import settings as dj_settings

    if subdir or ext != ".png" or not getattr(dj_settings, "JPEG_ENABLE", False):
        return None, None, 0, None

    max_w = int(getattr(dj_settings, "JPEG_MAX_WIDTH", 3500))
    max_h = int(getattr(dj_settings, "JPEG_MAX_HEIGHT", 3500))
    ratio = float(getattr(dj_settings, "JPEG_RATIO", 1.25))
    quality = int(getattr(dj_settings, "JPEG_QUALITY", 94))

    img = vips.Image.new_from_file(str(src_path), access="sequential")
    if img.hasalpha():
        # 16-bit (ushort) PNGs use 65535 for white — flattening with [255,255,255]
        # renders transparent pixels nearly solid black.
        bg_val = 65535 if img.format == "ushort" else 255
        img = img.flatten(background=[bg_val, bg_val, bg_val])

    # Match Moebooru Resizer.reduce_to with jpeg_ratio: only downscale when the
    # source exceeds max_w * ratio or max_h * ratio.
    if width > max_w * ratio or height > max_h * ratio:
        img = _to_box(img, max_w, max_h)

    jpeg_bytes = img.write_to_buffer(".jpg", Q=quality, interlace=True)
    if len(jpeg_bytes) >= file_size:
        return None, None, 0, None

    jpeg_rel = f"{subdir}jpeg/{md5[:2]}/{md5}.jpg"
    jpeg_dest = media_root / jpeg_rel
    jpeg_dest.parent.mkdir(parents=True, exist_ok=True)
    jpeg_dest.write_bytes(jpeg_bytes)
    return img.width, img.height, len(jpeg_bytes), jpeg_rel


def _derive_derivatives(src_path: Path, width: int, height: int, md5: str,
                        media_root: Path, is_jpeg: bool, ext: str = "",
                        sample_box: tuple[int, int] | None = None,
                        subdir: str = ""):
    """Sample (≤1280 px WebP Q85, only when larger; ``sample_box`` switches
    to Moebooru's inline fit-box) + preview (150 px WebP Q80) from a raster
    on disk. One decode: when a sample is produced, the preview is derived
    from the in-memory sample instead of re-reading.

    Returns ``(sample_width, sample_height, sample_file_size, sample_rel,
    preview_width, preview_height, preview_rel, image_hash)`` — the hash
    is the dHash of the just-derived preview (image search).
    """
    sample_width = sample_height = None
    sample_file_size = 0
    sample_rel: str | None = None
    if sample_box is not None:
        # Moebooru inline sample: fit inside the box (no upscaling); no
        # sample when the box is not smaller than the original.
        scale = min(sample_box[0] / width, sample_box[1] / height, 1.0)
        target_w = round(width * scale)
        target_h = round(height * scale)
        make_sample = (target_w, target_h) != (width, height)
        target = max(target_w, target_h) if make_sample else 0
        make_resizer = lambda img: _to_box(img, sample_box[0], sample_box[1])
    else:
        make_sample = (
            max(width, height) > SAMPLE_MAX_PX
            or (ext or "").lower() in _NON_UNIVERSAL_RASTER_EXTS
        )
        target = SAMPLE_MAX_PX
        make_resizer = lambda img: _to_long_edge(img, SAMPLE_MAX_PX)
    if make_sample:
        decoded = _decode(src_path, width, height, target or PREVIEW_MAX_PX,
                          is_jpeg, ext)
        # Materialise the resized sample (<=1280px, ~6.5 MiB max) rather than
        # the full-resolution source (which can exceed 500 MiB): the sequential
        # source streams once through the resizer into RAM, then both the WebP
        # encode and the preview reuse that small in-memory sample.
        sample = make_resizer(decoded).copy_memory()
        sample_rel = f"{subdir}sample/{md5[:2]}/{md5}.webp"
        _write_webp(sample, media_root / sample_rel, SAMPLE_QUALITY)
        sample_width, sample_height = sample.width, sample.height
        sample_file_size = (media_root / sample_rel).stat().st_size
        # preview from the in-memory sample (no second file decode)
        preview = _to_long_edge(sample, PREVIEW_MAX_PX)
    else:
        decoded = _decode(src_path, width, height, PREVIEW_MAX_PX, is_jpeg, ext)
        preview = _to_long_edge(decoded, PREVIEW_MAX_PX)
    # The preview may still sit on a single-read sequential source (the
    # no-sample branch never materialises it). Force one read now so the
    # WebP write and the perceptual hash — a second read of the same
    # chain — are both safe.
    preview = preview.copy_memory()
    preview_rel = f"{subdir}preview/{md5[:2]}/{md5}.webp"
    _write_webp(preview, media_root / preview_rel, PREVIEW_QUALITY)
    image_hash = perceptual_hash(preview)
    return (sample_width, sample_height, sample_file_size, sample_rel,
            preview.width, preview.height, preview_rel, image_hash)


def _process_video(src_path: str | Path, media_root: Path, ext: str, md5: str,
                   timings: dict, subdir: str = "") -> ProcessedImage:
    """Video ingestion (spec §3): ffprobe for native dimensions, store the
    original container, extract ONE poster frame via ffmpeg, then run that
    JPEG through the standard raster derivation for the WebP sample/preview.

    The poster JPEG is transient (written under MEDIA_ROOT/.tmp, unlinked
    afterwards) — the sharded ``image/`` original stays the video itself, so
    the Moebooru JSON schema is unchanged (``file_url`` → video, WebP
    derivatives as usual).
    """
    from booru_media.video import (
        VideoProcessingError,
        extract_poster_frame,
        probe_video,
    )

    src = Path(src_path)

    # -- probe (width/height/duration via ffprobe) ----------------------------
    t = time.perf_counter()
    probe = probe_video(src)
    width, height = probe["width"], probe["height"]
    duration = probe["duration"]
    timings["probe_ms"] = _elapsed_ms(t)
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        # before the poster frame is decoded (a single full-resolution
        # frame of a 65535x65535 stream is ~12.9 GB of RAM)
        raise VideoProcessingError(
            f"video exceeds the {MAX_IMAGE_DIMENSION} px limit "
            f"({width} x {height})"
        )
    if width * height > MAX_IMAGE_PIXELS:
        # within the per-side bound but still gigabytes of pixels
        raise VideoProcessingError(
            f"video exceeds the {MAX_IMAGE_PIXELS} total-pixel limit "
            f"({width} x {height})"
        )

    # -- store the original container -----------------------------------------
    t = time.perf_counter()
    image_rel = f"{subdir}image/{md5[:2]}/{md5}{ext}"
    dest = media_root / image_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    existed_before = dest.exists()
    if not existed_before:
        try:
            os.replace(src, dest)
        except OSError:
            shutil.copyfile(src, dest)
        try:
            os.chmod(dest, 0o644)
        except OSError:
            pass
    file_size = dest.stat().st_size
    timings["store_ms"] = _elapsed_ms(t)

    # -- poster frame → standard WebP sample/preview derivation ---------------
    import tempfile

    tmp_dir = media_root / ".tmp"
    tmp_dir.mkdir(exist_ok=True)
    fd, poster_name = tempfile.mkstemp(
        dir=str(tmp_dir), prefix=f"{md5}_", suffix="_poster.jpg"
    )
    os.close(fd)
    poster = Path(poster_name)
    t = time.perf_counter()
    try:
        extract_poster_frame(dest, poster, duration)
        (sample_width, sample_height, sample_file_size, sample_rel,
         preview_width, preview_height, preview_rel, image_hash) = _derive_derivatives(
            poster, width, height, md5, media_root, is_jpeg=True, ext=".jpg",
            subdir=subdir)
    except Exception:
        # Only remove stored media when this request created the original;
        # never delete committed live files belonging to an existing upload.
        if not existed_before:
            cleanup_stored_media(media_root, md5, ext, subdir)
        raise
    finally:
        if poster.exists():
            poster.unlink()
    timings["derive_ms"] = _elapsed_ms(t)

    timings["total_ms"] = round(sum(timings.values()), 2)

    # Moebooru preview_dimensions: the grid img dims are the preview file
    # reduced to the 150x150 box (never enlarged)
    box_width, box_height = _reduce_to_box_dims(preview_width, preview_height)

    return ProcessedImage(
        md5=md5,
        ext=ext,
        mime=MIME_BY_EXT.get(ext, "application/octet-stream"),
        width=width,
        height=height,
        file_size=file_size,
        bit_depth=8,
        has_icc_profile=False,
        sample_width=sample_width,
        sample_height=sample_height,
        sample_file_size=sample_file_size,
        preview_width=box_width,
        preview_height=box_height,
        actual_preview_width=preview_width,
        actual_preview_height=preview_height,
        image_path=image_rel,
        sample_path=sample_rel,
        preview_path=preview_rel,
        image_hash=image_hash,
        timings_ms=timings,
    )


def cleanup_stored_media(media_root: str | Path, md5: str, ext: str,
                         subdir: str = "") -> None:
    """Unlink the stored original + derivatives of a failed ingest.

    Once the source file has been moved into the media tree, any later
    failure (derivation, perceptual hash, the post/inline DB insert)
    would otherwise leave orphaned files that no Post references —
    Moebooru's post-create is transactional and leaves no partial
    media, so youjo matches that on its error paths."""
    media_root = Path(media_root)
    for rel in (
        f"{subdir}image/{md5[:2]}/{md5}{ext}",
        f"{subdir}sample/{md5[:2]}/{md5}.webp",
        f"{subdir}jpeg/{md5[:2]}/{md5}.jpg",
        f"{subdir}preview/{md5[:2]}/{md5}.webp",
    ):
        try:
            (media_root / rel).unlink()
        except OSError:
            pass  # already gone (or never written) — nothing to do


def process_upload(uploaded_file, media_root: str | Path) -> ProcessedImage:
    """Convenience entry point for Django uploads.

    Materializes the upload to disk (Django already temp-files uploads above
    2.5 MB) and runs :func:`process_source`. Use
    :mod:`booru_media.ingest` for the full upload path (duplicate detection
    happens before any decoding work there).
    """
    name = getattr(uploaded_file.file, "name", None)
    tmp_name: str | None = None
    if name and os.path.exists(name):
        src_path: str | Path = name
    else:
        import tempfile

        fd, tmp_name = tempfile.mkstemp(prefix="youjo_upload_", suffix=".bin")
        with os.fdopen(fd, "wb") as out:
            for chunk in uploaded_file.chunks():
                out.write(chunk)
        src_path = tmp_name
    try:
        return process_source(src_path, media_root)
    finally:
        if tmp_name is not None and os.path.exists(tmp_name):
            os.unlink(tmp_name)


def crop_to_region(src_path: str | Path, media_root: str | Path, *,
                   left: float, top: float, right: float, bottom: float,
                   quality: int = 95, subdir: str = "") -> ProcessedImage:
    """Moebooru ``Inline#crop``: extract a normalised region (fractions of
    the image, 0..1) from a stored raster, re-encode it as JPEG, and run
    the full pipeline on the result (new md5, sample + preview derived).

    ``src_path`` is NOT consumed — the caller manages the old file's
    lifetime (Moebooru deletes the pre-crop file once the InlineImage is
    destroyed).
    """
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError("invalid crop region")
    img = vips.Image.new_from_file(str(src_path), access="sequential")
    x0 = round(left * img.width)
    y0 = round(top * img.height)
    w = round(right * img.width) - x0
    h = round(bottom * img.height) - y0
    if w < 1 or h < 1:
        raise ValueError("crop region too small")
    # pyvips/libvips argument order: extract_area(left, top, width, height)
    cropped = img.extract_area(x0, y0, w, h)
    fd, tmp_name = tempfile.mkstemp(prefix="youjo_crop_", suffix=".jpg")
    os.close(fd)
    try:
        data = cropped.write_to_buffer(".jpg", Q=quality)
        with open(tmp_name, "wb") as fh:
            fh.write(data)
        return process_source(tmp_name, media_root, subdir=subdir)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------
def process_source(src_path: str | Path, media_root: str | Path,
                   *, md5: str | None = None, ext: str | None = None,
                   sample_box: tuple[int, int] | None = None,
                   subdir: str = "") -> ProcessedImage:
    """Derive sample + preview for a file already on disk.

    The source file is *consumed*: it is moved to its sharded location when
    the filesystem allows (``os.replace``), otherwise copied. Pass
    precomputed ``md5``/``ext`` to avoid a second sniff/hash pass.

    ``sample_box`` (Moebooru ``inline_sample_width/height``) switches the
    sample from the ≤1280 px long edge to a fit-inside-box derivation.

    Video containers (``.mp4``/``.webm``) are routed to
    :func:`_process_video` — ffprobe for native dimensions, one extracted
    poster frame drives the standard WebP sample/preview derivation.
    """
    media_root = Path(media_root)
    timings: dict[str, float] = {}

    # -- sniff + hash (hash overlaps the decode in a background thread) ------
    t = time.perf_counter()
    with open(src_path, "rb") as fh:
        head = fh.read(32)
    if ext is None:
        ext = sniff_extension(head)
        if ext is None:
            raise UnsupportedImageError(
                f"unrecognised media format (magic: {head[:8]!r})"
            )
    hash_thread = None
    if md5 is None:
        import threading

        box: dict = {}

        def _hash() -> None:
            box["md5"] = md5_file(src_path)

        hash_thread = threading.Thread(target=_hash, daemon=True)
        hash_thread.start()
    timings["sniff_ms"] = _elapsed_ms(t)

    # -- video containers: probe + poster-frame pipeline ----------------------
    if ext in VIDEO_EXTS:
        if hash_thread is not None:
            hash_thread.join()
            md5 = box["md5"]
        return _process_video(src_path, media_root, ext, md5, timings,
                              subdir=subdir)

    # -- open (sequential access; header only, no pixel decode yet) ----------
    header = vips.Image.new_from_file(str(src_path), access="sequential")
    width, height = header.width, header.height
    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
        # header-only check: the file has not been consumed (stored) yet,
        # so the caller's temp-file cleanup leaves nothing behind
        raise UnsupportedImageError(
            f"image exceeds the {MAX_IMAGE_DIMENSION} px limit "
            f"({width} x {height})"
        )
    if width * height > MAX_IMAGE_PIXELS:
        raise UnsupportedImageError(
            f"image exceeds the {MAX_IMAGE_PIXELS} total-pixel limit "
            f"({width} x {height})"
        )
    bit_depth = _bit_depth(head, header)
    has_icc = _has_icc_profile(header)

    # -- store the original ---------------------------------------------------
    # (needs the md5 for the sharded path → collect the hash first)
    if hash_thread is not None:
        hash_thread.join()
        md5 = box["md5"]
    t = time.perf_counter()
    image_rel = f"{subdir}image/{md5[:2]}/{md5}{ext}"
    dest = media_root / image_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    existed_before = dest.exists()
    if not existed_before:
        try:
            os.replace(src_path, dest)
        except OSError:
            shutil.copyfile(src_path, dest)
        try:
            os.chmod(dest, 0o644)
        except OSError:
            pass
    file_size = dest.stat().st_size
    timings["store_ms"] = _elapsed_ms(t)

    is_jpeg = ext in _JPEG_EXTS

    # -- sample + preview from the stored original ----------------------------
    t = time.perf_counter()
    try:
        (sample_width, sample_height, sample_file_size, sample_rel,
         preview_width, preview_height, preview_rel, image_hash) = (
            _derive_derivatives(
                dest, width, height, md5, media_root, is_jpeg, ext,
                sample_box, subdir=subdir))
        jpeg_width, jpeg_height, jpeg_file_size, jpeg_rel = _derive_jpeg(
            dest, width, height, file_size, md5, media_root, ext, subdir=subdir
        )
    except Exception:
        # Only remove stored media when this request created the original;
        # never delete committed live files belonging to an existing upload.
        if not existed_before:
            cleanup_stored_media(media_root, md5, ext, subdir)
        raise
    timings["derive_ms"] = _elapsed_ms(t)

    timings["total_ms"] = round(sum(timings.values()), 2)

    # Moebooru preview_dimensions: the grid img dims are the preview file
    # reduced to the 150x150 box (never enlarged)
    box_width, box_height = _reduce_to_box_dims(preview_width, preview_height)

    return ProcessedImage(
        md5=md5,
        ext=ext,
        mime=MIME_BY_EXT.get(ext, "application/octet-stream"),
        width=width,
        height=height,
        file_size=file_size,
        bit_depth=bit_depth,
        has_icc_profile=has_icc,
        sample_width=sample_width,
        sample_height=sample_height,
        sample_file_size=sample_file_size,
        preview_width=box_width,
        preview_height=box_height,
        actual_preview_width=preview_width,
        actual_preview_height=preview_height,
        image_path=image_rel,
        sample_path=sample_rel,
        preview_path=preview_rel,
        jpeg_width=jpeg_width,
        jpeg_height=jpeg_height,
        jpeg_file_size=jpeg_file_size,
        jpeg_path=jpeg_rel,
        image_hash=image_hash,
        timings_ms=timings,
    )
