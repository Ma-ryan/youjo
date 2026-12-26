"""
Post Frames — Moebooru ``PostFrames`` / ``Post::FrameMethods`` port.

A post's frame specification is a semicolon-separated string of crop boxes in
original-image pixel coordinates:

    AxB,CxD;AxB,CxD
    (left x top, width x height)

When saved via ``sync_post_frames(post, spec)``, each target crop is rendered
via pyvips into:

    MEDIA_ROOT/frame/{post_id}-{left}x{top}-{width}x{height}.jpg
    MEDIA_ROOT/frame-preview/{post_id}-{left}x{top}-{width}x{height}.jpg

If the source image file does not exist on disk (e.g. metadata-only test rows),
``frames_pending`` and ``PostFrame`` rows are still persisted cleanly with
``is_created=False``; once files exist, ``frames`` advances to match
``frames_pending`` immediately.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

from django.conf import settings
from django.db import transaction

from booru_core.models import Post, PostFrame

logger = logging.getLogger(__name__)

MAX_FRAMES_PER_POST = 32
FRAME_SAMPLE_MAX_PX = 1280
FRAME_PREVIEW_MAX_PX = 300
FRAME_IMAGE_QUALITY = 95
FRAME_PREVIEW_QUALITY = 85

_FRAME_PART_RE = re.compile(r"^\s*(\d+)\s*x\s*(\d+)\s*,\s*(\d+)\s*x\s*(\d+)\s*$")


def parse_frames(data_string: str | None, post_id: int | None = None) -> list[dict]:
    """Parse Moebooru ``LxT,WxH;...`` into a list of frame dicts."""
    if not data_string:
        return []
    frames: list[dict] = []
    for raw in str(data_string).split(";"):
        raw = raw.strip()
        if not raw:
            continue
        m = _FRAME_PART_RE.match(raw)
        if not m:
            continue
        left, top, width, height = (int(g) for g in m.groups())
        item: dict = {
            "source_left": left,
            "source_top": top,
            "source_width": width,
            "source_height": height,
        }
        if post_id is not None:
            item["post_id"] = post_id
        frames.append(item)
        if len(frames) >= MAX_FRAMES_PER_POST:
            break
    return frames


def format_frames(frames: list[dict]) -> str:
    """Format parsed frame dicts back to Moebooru ``LxT,WxH;...`` string."""
    return ";".join(
        f"{f['source_left']}x{f['source_top']},{f['source_width']}x{f['source_height']}"
        for f in frames
    )


def sanitize_frames(frames: list[dict], post_width: int, post_height: int) -> list[dict]:
    """Clamp each frame to the post's image bounds and drop zero-area frames."""
    w_max = max(0, int(post_width or 0))
    h_max = max(0, int(post_height or 0))
    cleaned: list[dict] = []
    for f in frames[:MAX_FRAMES_PER_POST]:
        left = max(0, min(int(f["source_left"]), w_max))
        top = max(0, min(int(f["source_top"]), h_max))
        width = max(0, min(int(f["source_width"]), w_max - left))
        height = max(0, min(int(f["source_height"]), h_max - top))
        if width <= 0 or height <= 0:
            continue
        item = {
            "source_left": left,
            "source_top": top,
            "source_width": width,
            "source_height": height,
        }
        if "post_id" in f:
            item["post_id"] = f["post_id"]
        cleaned.append(item)
    return cleaned


def _reduce_long_edge(width: int, height: int, max_px: int) -> tuple[int, int]:
    if width <= 0 or height <= 0:
        return 0, 0
    longest = max(width, height)
    if longest <= max_px:
        return width, height
    scale = max_px / longest
    return max(1, int(width * scale + 0.5)), max(1, int(height * scale + 0.5))


def frame_image_dimensions(source_width: int, source_height: int) -> tuple[int, int]:
    return _reduce_long_edge(source_width, source_height, FRAME_SAMPLE_MAX_PX)


def frame_preview_dimensions(source_width: int, source_height: int) -> tuple[int, int]:
    return _reduce_long_edge(source_width, source_height, FRAME_PREVIEW_MAX_PX)


def frame_filename(post_id: int, left: int, top: int, width: int, height: int) -> str:
    return f"{post_id}-{left}x{top}-{width}x{height}.jpg"


def frames_api_data(
    post_id: int,
    data_string: str | None,
    *,
    origin: str = "",
) -> list[dict]:
    """Serialize ``frames`` / ``frames_pending`` array for Moebooru JSON API."""
    frames = parse_frames(data_string, post_id=post_id)
    if not frames:
        return []
    media_url = settings.MEDIA_URL
    out: list[dict] = []
    for f in frames:
        w, h = frame_image_dimensions(f["source_width"], f["source_height"])
        pw, ph = frame_preview_dimensions(f["source_width"], f["source_height"])
        fname = frame_filename(
            post_id, f["source_left"], f["source_top"],
            f["source_width"], f["source_height"],
        )
        url_path = f"{media_url}frame/{fname}"
        preview_path = f"{media_url}frame-preview/{fname}"
        if origin:
            url_path = f"{origin}{url_path}"
            preview_path = f"{origin}{preview_path}"
        out.append({
            "post_id": post_id,
            "source_left": f["source_left"],
            "source_top": f["source_top"],
            "source_width": f["source_width"],
            "source_height": f["source_height"],
            "width": w,
            "height": h,
            "preview_width": pw,
            "preview_height": ph,
            "url": url_path,
            "preview_url": preview_path,
        })
    return out


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    import os
    import tempfile

    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=".frame_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _render_frame_files(
    src_path: Path,
    frame: PostFrame,
    media_root: Path,
) -> bool:
    """Crop ``src_path`` for ``frame`` and write both frame & preview JPEGs."""
    import pyvips as vips

    if not src_path.is_file():
        return False

    img = vips.Image.new_from_file(str(src_path), access="sequential")
    left = max(0, min(frame.source_left, img.width - 1))
    top = max(0, min(frame.source_top, img.height - 1))
    w = max(1, min(frame.source_width, img.width - left))
    h = max(1, min(frame.source_height, img.height - top))

    cropped = img.extract_area(left, top, w, h)
    # Flatten alpha on black background if source is RGBA PNG/WebP
    if cropped.hasalpha():
        cropped = cropped.flatten(background=[0, 0, 0])

    # Frame image (<= 1280px long edge) — scale by long edge so tall/narrow
    # crops where target_w clamps to 1 still shrink height accurately.
    target_w, target_h = frame_image_dimensions(w, h)
    if (target_w, target_h) != (w, h):
        scale = FRAME_SAMPLE_MAX_PX / max(w, h)
        cropped = vips.Image.resize(cropped, scale, kernel="lanczos3")
    cropped = cropped.copy_memory()

    frame_dest = media_root / frame.file_path
    frame_bytes = cropped.write_to_buffer(".jpg", Q=FRAME_IMAGE_QUALITY, interlace=True)
    _atomic_write_bytes(frame_dest, frame_bytes)

    # Frame preview (<= 300px long edge)
    prev_w, prev_h = frame_preview_dimensions(cropped.width, cropped.height)
    preview = cropped
    if (prev_w, prev_h) != (cropped.width, cropped.height):
        prev_scale = FRAME_PREVIEW_MAX_PX / max(cropped.width, cropped.height)
        preview = vips.Image.resize(cropped, prev_scale, kernel="lanczos3")
    prev_dest = media_root / frame.preview_path
    _atomic_write_bytes(prev_dest, preview.write_to_buffer(".jpg", Q=FRAME_PREVIEW_QUALITY))
    return True


def sync_post_frames(
    post: Post,
    frames_spec: str,
    *,
    media_root: Path | None = None,
) -> tuple[str, str]:
    """Validate, render (outside the DB transaction), and atomically persist
    post frames.

    Returns ``(post.frames, post.frames_pending)``.
    """
    raw_parsed = sanitize_frames(
        parse_frames(frames_spec, post_id=post.id),
        post.width,
        post.height,
    )
    # Deduplicate identical frame rects while preserving order so unique
    # constraints and PostFrame rows stay 1:1 with canonical specs.
    seen_coords: set[tuple[int, int, int, int]] = set()
    parsed: list[dict[str, int]] = []
    for f in raw_parsed:
        key = (f["source_left"], f["source_top"], f["source_width"], f["source_height"])
        if key not in seen_coords:
            seen_coords.add(key)
            parsed.append(f)

    canonical = format_frames(parsed)
    root = Path(media_root) if media_root else Path(settings.MEDIA_ROOT)
    src_path = root / post.file_path
    is_raster = post.file_ext.lower() not in ("mp4", "webm")

    # Render frame JPEGs outside transaction.atomic() so DB row locks are
    # never held across up to 32 pyvips decodes/encodes.
    rendered_ok: dict[tuple[int, int, int, int], bool] = {}
    all_ready = True
    if parsed:
        if is_raster and src_path.is_file():
            for f in parsed:
                key = (
                    f["source_left"],
                    f["source_top"],
                    f["source_width"],
                    f["source_height"],
                )
                probe_frame = PostFrame(
                    post=post,
                    source_left=f["source_left"],
                    source_top=f["source_top"],
                    source_width=f["source_width"],
                    source_height=f["source_height"],
                )
                if (root / probe_frame.file_path).is_file() and (
                    root / probe_frame.preview_path
                ).is_file():
                    rendered_ok[key] = True
                    continue
                try:
                    ok = _render_frame_files(src_path, probe_frame, root)
                except Exception:
                    logger.exception(
                        "Failed rendering frame %s for post %s", key, post.id
                    )
                    ok = False
                rendered_ok[key] = ok
                if not ok:
                    all_ready = False
        else:
            all_ready = False

    with transaction.atomic():
        locked_post = Post.objects.select_for_update().get(pk=post.pk)
        PostFrame.objects.filter(post=locked_post).update(is_target=False)
        for f in parsed:
            key = (
                f["source_left"],
                f["source_top"],
                f["source_width"],
                f["source_height"],
            )
            is_created = bool(rendered_ok.get(key, False))
            row, created = PostFrame.objects.get_or_create(
                post=locked_post,
                source_left=f["source_left"],
                source_top=f["source_top"],
                source_width=f["source_width"],
                source_height=f["source_height"],
                defaults={"is_target": True, "is_created": is_created},
            )
            if not created:
                update_fields = []
                if not row.is_target:
                    row.is_target = True
                    update_fields.append("is_target")
                if is_created and not row.is_created:
                    row.is_created = True
                    update_fields.append("is_created")
                if update_fields:
                    row.save(update_fields=update_fields)

        locked_post.frames_pending = canonical
        if not canonical or all_ready:
            # Only retire and unlink old frames once the replacement frames are
            # ready (or when clearing frames altogether), and unlink files only
            # after commit so a rolled-back transaction never leaves 404s.
            dropped = list(PostFrame.objects.filter(post=locked_post, is_target=False))
            drop_paths = [
                rel
                for old in dropped
                for rel in (old.file_path, old.preview_path)
            ]
            if dropped:
                PostFrame.objects.filter(id__in=[d.id for d in dropped]).delete()
            PostFrame.objects.filter(post=locked_post, is_target=True).update(
                is_active=True
            )
            locked_post.frames = canonical

            if drop_paths:
                def _unlink_dropped(paths=drop_paths, base=root):
                    for rel in paths:
                        try:
                            (base / rel).unlink()
                        except OSError:
                            pass

                transaction.on_commit(_unlink_dropped)

        locked_post.save(update_fields=["frames", "frames_pending", "updated_at"])
        post.frames = locked_post.frames
        post.frames_pending = locked_post.frames_pending

    return post.frames, post.frames_pending
