"""
Pyvips processor tests: sharding, sample/preview derivation rules,
format sniffing, duplicate detection through the ingest service.
"""
from __future__ import annotations

import hashlib

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from booru_media.ingest import ingest_upload
from booru_media.processor import UnsupportedImageError, process_upload

from conftest import make_jpeg_bytes, make_jxl_bytes


@pytest.fixture
def media_root(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    return root


def _upload(width, height, name="upload.jpg", **kw):
    return SimpleUploadedFile(name, make_jpeg_bytes(width, height),
                              content_type="image/jpeg", **kw)


# ---------------------------------------------------------------------------
# process_upload
# ---------------------------------------------------------------------------
def test_small_image_no_sample(media_root):
    proc = process_upload(_upload(800, 600), media_root)
    assert (media_root / proc.image_path).is_file()
    assert (media_root / proc.preview_path).is_file()
    # 800x600 < 1280 → no sample
    assert proc.sample_width is None
    assert proc.sample_path is None
    assert proc.sample_file_size == 0
    # sharding: /{md5[:2]}/{md5}.{ext}
    assert proc.image_path == f"image/{proc.md5[:2]}/{proc.md5}.jpg"
    assert proc.preview_path == f"preview/{proc.md5[:2]}/{proc.md5}.webp"
    # md5 matches the source bytes
    assert proc.md5 == hashlib.md5(make_jpeg_bytes(800, 600)).hexdigest()
    assert proc.mime == "image/jpeg"
    # preview keeps aspect ratio within the 300 px box (600*300/800 = 225)
    assert proc.actual_preview_width == 300
    assert proc.actual_preview_height in (224, 225)
    # preview_dimensions (Moebooru 150x150 grid box): half the file dims
    assert proc.preview_width == 150
    assert proc.preview_height in (112, 113)
    # preview is a real WebP
    head = (media_root / proc.preview_path).read_bytes()[:12]
    assert head[:4] == b"RIFF" and head[8:12] == b"WEBP"


def test_large_landscape_sample(media_root):
    proc = process_upload(_upload(2560, 1920), media_root)
    assert proc.sample_width == 1280
    assert proc.sample_height == 960
    assert (media_root / proc.sample_path).is_file()
    assert proc.sample_file_size > 0
    assert proc.actual_preview_width == 300
    assert proc.actual_preview_height in (224, 225)
    assert proc.preview_width == 150
    assert proc.preview_height in (112, 113)


def test_portrait_image_constrains_height(media_root):
    proc = process_upload(_upload(1000, 2400), media_root)
    # sample: long edge 1280
    assert proc.sample_height == 1280
    assert proc.sample_width in (533, 534)
    # preview: 300 tall
    assert proc.actual_preview_height == 300
    assert proc.actual_preview_width in (124, 125)
    # 150x150 grid box: half the file dims
    assert proc.preview_height == 150
    assert proc.preview_width in (62, 63)


def test_square_image(media_root):
    proc = process_upload(_upload(1600, 1600), media_root)
    assert (proc.sample_width, proc.sample_height) == (1280, 1280)
    assert (proc.actual_preview_width, proc.actual_preview_height) == (300, 300)
    assert (proc.preview_width, proc.preview_height) == (150, 150)


def test_unsupported_format_rejected(media_root):
    with pytest.raises(UnsupportedImageError):
        process_upload(SimpleUploadedFile("x.bin", b"not an image at all"),
                       media_root)


def test_timings_recorded(media_root):
    proc = process_upload(_upload(1600, 1200), media_root)
    assert proc.timings_ms["total_ms"] > 0
    assert {"sniff_ms", "store_ms", "derive_ms"} <= set(proc.timings_ms)


# ---------------------------------------------------------------------------
# ingest: duplicate detection BEFORE processing
# ---------------------------------------------------------------------------
@pytest.mark.django_db
def test_ingest_creates_post_and_tags(db, tmp_path):
    post, created, proc = ingest_upload(_upload(700, 500), tags=["1girl", "solo"],
                                        rating="s", media_root=tmp_path)
    assert created is True
    assert proc is not None
    assert post.md5 == proc.md5
    assert post.cached_tags == "1girl solo"
    assert post.tag_array == ["1girl", "solo"]
    assert (tmp_path / post.file_path).is_file()
    assert (tmp_path / post.preview_path).is_file()
    from booru_core.models import Tag
    assert Tag.objects.get(name="1girl").post_count == 1
    assert Tag.objects.get(name="solo").post_count == 1


@pytest.mark.django_db
def test_ingest_duplicate_skips_processing(db, tmp_path):
    post1, created1, _ = ingest_upload(_upload(700, 500), tags=["a"],
                                       media_root=tmp_path)
    assert created1
    post2, created2, proc2 = ingest_upload(_upload(700, 500), tags=["b"],
                                           media_root=tmp_path)
    assert created2 is False
    assert proc2 is None  # no second decode/derivation pass
    assert post2.pk == post1.pk
    from booru_core.models import Tag
    # the duplicate's tags must NOT have been counted
    assert not Tag.objects.filter(name="b").exists()
    assert Tag.objects.get(name="a").post_count == 1


@pytest.mark.django_db
def test_tag_counts_increment_atomically(db, tmp_path):
    ingest_upload(_upload(300, 200), tags=["shared"], media_root=tmp_path)
    ingest_upload(_upload(301, 201), tags=["shared"], media_root=tmp_path)
    from booru_core.models import Tag
    assert Tag.objects.get(name="shared").post_count == 2


# ---------------------------------------------------------------------------
# new raster formats + video (AVIF / BMP / TIFF / MP4 / WebM)
# ---------------------------------------------------------------------------
import shutil as _shutil
import subprocess as _subprocess

from booru_media.processor import sniff_extension

_FFMPEG = _shutil.which("ffmpeg")
_FFMPEG_REQUIRED = pytest.mark.skipif(
    _FFMPEG is None, reason="ffmpeg not installed (video/TIFF fixtures)")


def _ffmpeg(args, dest):
    _subprocess.run(
        [_FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args, str(dest)],
        check=True, capture_output=True, timeout=60)


def test_sniff_avif_bmp_tiff():
    # AVIF — ISO-BMFF ftyp with avif/avis major brand, or mif1 with avif/avis compatible brand
    assert sniff_extension(b"\x00\x00\x00\x20ftypavif") == ".avif"
    assert sniff_extension(b"\x00\x00\x00\x20ftypavis") == ".avif"
    assert sniff_extension(b"\x00\x00\x00\x20ftypmif1\x00\x00\x00\x00miafavif") == ".avif"
    # Generic mif1 without avif/avis compatible brand (e.g. HEIC) must not be mislabeled .avif
    assert sniff_extension(b"\x00\x00\x00\x20ftypmif1\x00\x00\x00\x00heic") is None
    # MP4 — ftyp with video brands
    for brand in (b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"dash"):
        assert sniff_extension(b"\x00\x00\x00\x18ftyp" + brand) == ".mp4"
    # WebM — EBML/Matroska document header
    assert sniff_extension(b"\x1a\x45\xdf\xa3" + b"\x00" * 20) == ".webm"
    # BMP
    assert sniff_extension(b"BM" + b"\x00" * 24) == ".bmp"
    # TIFF little-endian + big-endian
    assert sniff_extension(b"II*\x00" + b"\x00" * 24) == ".tif"
    assert sniff_extension(b"MM\x00*" + b"\x00" * 24) == ".tif"
    # regression: existing rasters still sniff correctly
    assert sniff_extension(b"\xff\xd8\xff\xe0" + b"\x00" * 24) == ".jpg"
    assert sniff_extension(b"\x89PNG\r\n\x1a\n" + b"\x00" * 24) == ".png"
    assert sniff_extension(b"RIFF" + b"\x00\x00\x00\x00WEBP") == ".webp"
    # MIME table
    from booru_media.processor import MIME_BY_EXT, RASTER_EXTS, VIDEO_EXTS
    assert MIME_BY_EXT[".mp4"] == "video/mp4"
    assert MIME_BY_EXT[".webm"] == "video/webm"
    assert MIME_BY_EXT[".avif"] == "image/avif"
    assert MIME_BY_EXT[".bmp"] == "image/bmp"
    assert MIME_BY_EXT[".tif"] == "image/tiff"
    assert {".mp4", ".webm"} <= VIDEO_EXTS
    assert {".bmp", ".tif", ".tiff", ".avif"} <= RASTER_EXTS
    assert not (RASTER_EXTS & VIDEO_EXTS)


def test_sniff_jxl():
    # JXL container — first box type is uppercase "JXL " (header box);
    # a real file's ftyp box (major brand lowercase "jxl ") follows
    real_head = b"\x00\x00\x00\x0cJXL " + b"\x0d\x0a\x87\x0a"
    assert sniff_extension(real_head) == ".jxl"
    # non-standard writer that leads with the ftyp box instead
    assert sniff_extension(b"\x00\x00\x00\x14ftypjxl ") == ".jxl"
    assert sniff_extension(b"\x00\x00\x00\x14ftypJXL ") == ".jxl"
    # JXL bare codestream — 0xFF + bit-depth marker (0x0A 8/10-bit,
    # 0x0C 12-bit, 0x0E 16-bit)
    for second in (0x0A, 0x0C, 0x0E):
        assert sniff_extension(bytes((0xFF, second)) + b"\x00" * 24) == ".jxl"
    # regression: existing rasters still sniff correctly
    assert sniff_extension(b"\xff\xd8\xff\xe0" + b"\x00" * 24) == ".jpg"
    from booru_media.processor import MIME_BY_EXT, RASTER_EXTS

    assert MIME_BY_EXT[".jxl"] == "image/jxl"
    assert ".jxl" in RASTER_EXTS


@pytest.mark.django_db
def test_ingest_jxl(media_root):
    """A JPEG XL upload is accepted end-to-end: stored as .jxl, sample/
    preview derived to WebP, and the dHash is computed (similar-posts
    eligible)."""
    from booru_core.models import Post

    body = make_jxl_bytes(800, 600)
    md5 = hashlib.md5(body).hexdigest()
    upload = SimpleUploadedFile("upload.jxl", body, content_type="image/jxl")

    post, created, proc = ingest_upload(upload, ["jxl"], "q", "", None,
                                        media_root=media_root)
    assert created is True
    assert proc.ext == ".jxl"
    assert proc.mime == "image/jxl"
    assert post.file_ext == "jxl"
    # the original is stored under its md5 with the jxl extension
    assert (media_root / f"image/{md5[:2]}/{md5}.jxl").is_file()
    # derivatives are WebP
    assert proc.preview_path.endswith(".webp")
    assert (media_root / proc.preview_path).is_file()
    # dHash was computed → the post can be a similar-posts candidate
    assert proc.image_hash is not None
    assert post.image_hash == proc.image_hash
    assert "jxl" in post.tag_array


def test_multipage_tiff_loads_single_frame(media_root):
    """A 2-page TIFF must decode as page 0 (64x48), not a 96px strip.

    Fixture: a 64x96 image saved with ``page_height=48`` → two 64x48 pages
    (ffmpeg's image2 muxer refuses multi-frame TIFFs).
    """
    import pyvips as v

    img = v.Image.gaussnoise(64, 96, sigma=20, seed=7)
    if img.bands == 1:
        img = img.bandjoin(img).bandjoin(img)
    tiff = media_root / "multipage.tiff"
    img.tiffsave(str(tiff), page_height=48)

    # sanity: the file really has 2 pages — n=-1 stacks them into a 96px strip
    stacked = v.Image.new_from_file(str(tiff), access="sequential", n=-1)
    assert stacked.height == 96
    p0 = v.Image.new_from_file(
        str(tiff), access="sequential", page=0, n=1)
    assert (p0.width, p0.height) == (64, 48)

    proc = process_upload(
        SimpleUploadedFile("multi.tiff", tiff.read_bytes(),
                           content_type="image/tiff"), media_root)
    assert proc.ext == ".tif"
    assert proc.mime == "image/tiff"
    # page 0 dimensions through the pipeline, NOT the combined height strip
    assert proc.width == 64
    assert proc.height == 48
    assert (media_root / proc.image_path).is_file()
    assert (media_root / proc.preview_path).is_file()


@_FFMPEG_REQUIRED
def test_video_ingest_pipeline(media_root):
    """A 1s 320x240 testsrc MP4: MD5 of the container, relocation to
    /image/{shard}/, and valid WebP preview (+ no sample, 320 < 1280)."""
    import hashlib

    mp4 = media_root / "clip.mp4"
    _ffmpeg(
        ["-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=10",
         "-pix_fmt", "yuv420p", "-c:v", "libx264", "-movflags", "+faststart"], mp4)
    expected_md5 = hashlib.md5(mp4.read_bytes()).hexdigest()

    proc = process_upload(
        SimpleUploadedFile("clip.mp4", mp4.read_bytes(),
                           content_type="video/mp4"), media_root)

    # container metadata
    assert proc.ext == ".mp4"
    assert proc.mime == "video/mp4"
    assert proc.width == 320
    assert proc.height == 240
    assert proc.md5 == expected_md5
    # original video relocated to the sharded /image/ path
    assert proc.image_path == f"image/{proc.md5[:2]}/{proc.md5}.mp4"
    stored = media_root / proc.image_path
    assert stored.is_file()
    assert hashlib.md5(stored.read_bytes()).hexdigest() == expected_md5
    assert proc.file_size == stored.stat().st_size
    # 320x240 < 1280 → no sample; preview derived from the poster frame
    assert proc.sample_width is None
    assert proc.sample_path is None
    assert proc.preview_path == f"preview/{proc.md5[:2]}/{proc.md5}.webp"
    preview = media_root / proc.preview_path
    assert preview.is_file()
    head = preview.read_bytes()[:12]
    assert head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    assert proc.actual_preview_width == 300
    assert proc.actual_preview_height in (224, 225)
    assert proc.preview_width == 150
    assert proc.preview_height in (112, 113)
    # the transient poster JPEG is cleaned up (not persisted)
    assert not list((media_root / ".tmp").glob("*_poster.jpg"))


# ---------------------------------------------------------------------------
# perceptual hash (image search)
# ---------------------------------------------------------------------------
def _square_jpeg(x0, size=120, y0=20, w=60, h=60, quality=90):
    """A white square on a black field — deterministic, and the square's
    position is exactly what dHash sees."""
    import pyvips as vips

    img = vips.Image.black(size, size).draw_rect(255, x0, y0, w, h)
    return img.write_to_buffer(".jpg", Q=quality)


def test_perceptual_hash_scale_invariant():
    from booru_core.similar import hamming_distance
    from booru_media.processor import perceptual_hash

    a = vips_image_from(_square_jpeg(10, size=120))
    b = vips_image_from(_square_jpeg(20, size=240, y0=40, w=120, h=120))
    c = vips_image_from(_square_jpeg(70, size=120))
    # re-encoding the same composition at another size perturbs only a
    # handful of bits (JPEG noise); a shifted square flips many more
    assert hamming_distance(perceptual_hash(a), perceptual_hash(b)) <= 16
    assert hamming_distance(perceptual_hash(a), perceptual_hash(c)) >= 16
    h = perceptual_hash(a)
    assert 0 <= h < (1 << 64)


def vips_image_from(jpeg_bytes):
    import pyvips as vips

    return vips.Image.new_from_buffer(jpeg_bytes, "", access="random")


def test_perceptual_hash_rgba_png_single_band():
    """An alpha-carrying image must not break the grid read: in this
    libvips build ``colourspace("b-w")`` on a 4-band RGBA image leaves a
    second (alpha) band, so the grid had to be reduced to one band
    before ``write_to_memory()`` — otherwise the 2-bytes/pixel buffer
    trips the 72-byte grid-size guard with 'unexpected hash grid size'
    (post 12051: a 1024x1024 RGBA PNG)."""
    from booru_media.processor import perceptual_hash

    import pyvips as vips

    noise = vips.Image.gaussnoise(64, 64, sigma=40, seed=7)
    rgb = noise.linear([200, 100, 50], [0.5, 1.0, 1.5])
    rgba = rgb.bandjoin(vips.Image.black(64, 64) + 1.0).cast("uchar")
    assert rgba.bands == 4
    img = vips.Image.new_from_buffer(rgba.write_to_buffer(".png"), "",
                                     access="random")
    assert img.bands == 4
    h = perceptual_hash(img)
    assert 0 <= h < (1 << 64)
    # the hash reads luminance only: identical to the same pixels
    # without the alpha band
    rgb_img = vips.Image.new_from_buffer(
        rgb.cast("uchar").write_to_buffer(".png"), "", access="random")
    assert perceptual_hash(rgb_img) == h


def test_ingest_stores_image_hash(db, tmp_path):
    post, created, proc = ingest_upload(
        _upload_from(_square_jpeg(10), "a.jpg"), tags=["square"],
        media_root=tmp_path)
    assert created
    assert proc.image_hash is not None
    assert post.image_hash == proc.image_hash
    # a re-upload of the same bytes dedupes (same md5) and keeps the hash
    post2, created2, _ = ingest_upload(
        _upload_from(_square_jpeg(10), "a2.jpg"), tags=["square"],
        media_root=tmp_path)
    assert not created2
    assert post2.id == post.id
    # a differently-placed square is a different hash
    post3, _, proc3 = ingest_upload(
        _upload_from(_square_jpeg(70), "c.jpg"), tags=["square"],
        media_root=tmp_path)
    assert post3.image_hash is not None
    assert post3.image_hash != post.image_hash


def _upload_from(jpeg_bytes, name):
    return SimpleUploadedFile(name, jpeg_bytes, content_type="image/jpeg")


def test_ingest_rejects_oversized_upload(tmp_path, monkeypatch):
    """The materialiser must not trust the reverse proxy's upload limit:
    a body over MAX_IMAGE_SIZE is cut off mid-stream, the partial temp
    file is removed, and the error surfaces (Moebooru relies on nginx's
    client_max_body_size; under a direct connection an uncapped chunk
    loop would fill the disk)."""
    import glob
    import io
    import os
    import tempfile

    from booru_media import download
    from booru_media.ingest import UnsupportedImageError, ingest_upload

    class _Big:
        file = io.BytesIO()

        def chunks(self, chunk_size=32 * 1024 * 1024):
            for _ in range(3):
                yield b"\x00" * chunk_size

    monkeypatch.setattr(download, "MAX_IMAGE_SIZE", 32 * 1024 * 1024)
    tmpdir = tempfile.gettempdir()
    before = set(glob.glob(os.path.join(tmpdir, "youjo_upload_*")))
    with pytest.raises(UnsupportedImageError, match="file is too large"):
        ingest_upload(_Big(), tags=["x"], media_root=tmp_path)
    assert set(glob.glob(os.path.join(tmpdir, "youjo_upload_*"))) == before


@pytest.mark.django_db
def test_ingest_db_failure_leaves_no_orphans(tmp_path, monkeypatch):
    """Regression: process_source moves the original into the media tree
    BEFORE the Post row is inserted. A DB failure in between used to leave
    image/preview files with no Post referencing them — orphaned forever."""
    import glob

    import booru_media.ingest as ingest_mod

    def boom(proc, **kw):
        raise RuntimeError("db down")

    import os

    monkeypatch.setattr(ingest_mod, "create_post_for_ingestion", boom)
    with pytest.raises(RuntimeError, match="db down"):
        ingest_upload(_upload(800, 600), tags=["x"], media_root=tmp_path)
    # no stored files of any kind (empty shard dirs are harmless)
    leftovers = [p for p in glob.glob(str(tmp_path / "**"), recursive=True)
                 if os.path.isfile(p)]
    assert leftovers == []


def test_derive_failure_leaves_no_orphans(media_root, monkeypatch):
    """Regression: a late derivation failure (the perceptual hash, after
    the preview file was written and the original moved into the tree)
    must remove the stored files, not leave them orphaned."""
    import booru_media.processor as proc_mod

    def boom(img):
        raise RuntimeError("hash boom")

    import glob

    monkeypatch.setattr(proc_mod, "perceptual_hash", boom)
    with pytest.raises(RuntimeError, match="hash boom"):
        process_upload(_upload(800, 600), media_root)
    # the preview write precedes the hash — the file existed and must be
    # gone again (empty shard dirs are harmless)
    assert glob.glob(str(media_root / "**" / "*.webp"), recursive=True) == []
    assert glob.glob(str(media_root / "**" / "*.jpg"), recursive=True) == []


@pytest.mark.django_db
def test_losing_concurrent_duplicate_keeps_winner_file(media_root, monkeypatch):
    """Two uploads of the same file race on Post.md5 (unique): the
    loser's failed insert must not unlink the file the winner's
    already-committed row references — the pre-check cleanup orphaned
    the winner's post (missing file on a live row)."""
    from django.db import IntegrityError

    import booru_media.ingest as ingest_mod
    from booru_core.models import Post

    body = make_jpeg_bytes(800, 600)
    md5 = hashlib.md5(body).hexdigest()
    # no row yet: the pre-check inside ingest_upload must pass, and the
    # "winner" commits its row concurrently during our (failing) insert
    def lose_race(proc, **kw):
        Post.objects.create(
            md5=md5, file_ext="jpg", file_size=len(body),
            width=800, height=600, cached_tags="", tag_array=[],
        )
        raise IntegrityError("duplicate key value violates unique constraint")

    monkeypatch.setattr(ingest_mod, "create_post_for_ingestion", lose_race)
    with pytest.raises(IntegrityError):
        ingest_upload(_upload(800, 600), ["t"], "q", "", None,
                      media_root=media_root)
    # the winner's file must still be there
    assert (media_root / f"image/{md5[:2]}/{md5}.jpg").is_file()


# ---------------------------------------------------------------------------
# dimension guard (libvips has no decompression-bomb protection of its own)
# ---------------------------------------------------------------------------

def _giant_png(width: int, height: int) -> bytes:
    """A minimal PNG whose header declares ``width x height``. The IDAT is
    truncated — libvips only needs the header for the dimension check, so
    the file stays a few hundred bytes no matter how huge the claim."""
    import struct
    import zlib

    def chunk(ctype: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + ctype + data
                + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00" + b"\x00" * 64)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def test_giant_declared_dimensions_rejected(media_root):
    """A header declaring a side beyond MAX_IMAGE_DIMENSION is rejected
    before any pixel work (minutes of decode CPU / GBs of RAM would
    otherwise be spent on a few-hundred-byte file)."""
    upload = SimpleUploadedFile("giant.png", _giant_png(70000, 1),
                                content_type="image/png")
    with pytest.raises(UnsupportedImageError, match="px limit"):
        process_upload(upload, media_root)
    # the file was never consumed (stored)
    assert not (media_root / "image").exists()


def test_video_giant_dimensions_rejected(media_root, monkeypatch):
    """Same guard on the video path, checked off the ffprobe result before
    a full-resolution poster frame is decoded (a 65535x65535 frame is
    ~12.9 GB of RAM)."""
    from booru_media import video as video_mod
    from booru_media.video import VideoProcessingError

    monkeypatch.setattr(
        video_mod, "probe_video",
        lambda src: {"width": 70000, "height": 70000, "duration": 1.0})
    mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16  # ftyp sniff only
    upload = SimpleUploadedFile("giant.mp4", mp4, content_type="video/mp4")
    with pytest.raises(VideoProcessingError, match="px limit"):
        process_upload(upload, media_root)
    assert not (media_root / "image").exists()


def test_total_pixel_cap_rejected(media_root):
    """Regression: the per-side 32768 bound alone still allowed a
    32768x32768 frame — ~4 GB of pixel buffers to decode. The total-pixel
    cap (PIL's 178,956,970 px convention) rejects it before any pixel
    work."""
    upload = SimpleUploadedFile("pixels.png", _giant_png(20000, 10000),
                                content_type="image/png")
    with pytest.raises(UnsupportedImageError, match="total-pixel limit"):
        process_upload(upload, media_root)
    assert not (media_root / "image").exists()


def test_video_total_pixel_cap_rejected(media_root, monkeypatch):
    from booru_media import video as video_mod
    from booru_media.video import VideoProcessingError

    monkeypatch.setattr(
        video_mod, "probe_video",
        lambda src: {"width": 20000, "height": 10000, "duration": 1.0})
    mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 16  # ftyp sniff only
    upload = SimpleUploadedFile("pixels.mp4", mp4, content_type="video/mp4")
    with pytest.raises(VideoProcessingError, match="total-pixel limit"):
        process_upload(upload, media_root)
    assert not (media_root / "image").exists()
