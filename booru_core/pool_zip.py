"""Pool ZIP downloads (Moebooru ``pool#zip``, modernised).

Moebooru streams pool zips through an nginx module that assembles the
archive on the fly from per-file crc32/size metadata (``X-Archive-Files``).
youjo builds a real streaming ZIP instead (``ZIP_STORED`` entries, zip64
when a limit is exceeded): image bytes flow straight into the response
with at most **one read chunk (1 MiB) buffered in memory** — on-disk
entries are crc'd and streamed in chunks, never fully materialised —
and no nginx dependency.

Entry filenames follow Moebooru ``Pool::ZipMethods#get_zip_data``: the
leading numeric run of each sequence is zero-padded to the longest such
run across the pool (minimum 3 digits, hyphen ranges pad every part,
suffixes are kept) and duplicates get a `` (N)`` suffix.
"""
from __future__ import annotations

import re
import struct
import time
import zlib
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# ---------------------------------------------------------------------------
# Entry filenames
# ---------------------------------------------------------------------------


def max_sequence_digits(sequences: Sequence[str]) -> int:
    """Moebooru padding target: the longest leading numeric run (a hyphen
    range counts each of its parts), at least 3 digits.

    ``("1", "5", "10a", "12")`` -> 3; ``("88-89",)`` -> 3;
    ``("1234-5678",)`` -> 4; ``("abc",)`` -> 3.
    """
    max_digits = 3
    for seq in sequences:
        m = re.match(r"^([0-9]+(?:-[0-9]+)*)", seq or "")
        for part in (m.group(1) if m else "").split("-"):
            max_digits = max(max_digits, len(part))
    return max_digits


def entry_filename(sequence: str, max_digits: int, dup_count: int = 1) -> str:
    """Moebooru entry name (without extension): pad the leading numeric run,
    keep the suffix (``45a`` -> ``045a``, ``88-89`` -> ``088-089``,
    ``abc`` -> ``abc``); duplicates get `` (N)``.

    (Pads every hyphen-separated part, per Moebooru's documented intent —
    its regex only matched one digit per part.)"""
    m = re.match(r"^([0-9]+(?:-[0-9]+)*)(.*)$", sequence or "")
    if m:
        name = "-".join(p.zfill(max_digits) for p in m.group(1).split("-"))
        name += m.group(2)
    else:
        name = sequence or ""
    if dup_count > 1:
        name += f" ({dup_count})"
    return name


def safe_entry_name(name: str) -> str:
    """Zip-safe form of an entry name (zip-slip defence).

    Pool sequences are free text (``PoolPost.sequence``), so a crafted
    value like ``../../evil`` would otherwise become a traversal path in
    the archive and be followed by naive extraction tools. Strip any
    directory portion, keep only filename-safe characters, and drop
    leading dots (no hidden files, no ``.``/``..``).
    """
    name = name.replace("\\", "/")
    name = name.rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9 _.\-()]", "_", name)
    name = name.strip().lstrip(".")
    return name or "_"


# ---------------------------------------------------------------------------
# Streaming ZIP writer (stored entries)
# ---------------------------------------------------------------------------

_ZIP_STORED = 0
_DATA_DESC_FLAG = 0x0008
_UTF8_FLAG = 0x0800
_ENTRY_FLAGS = _UTF8_FLAG | _DATA_DESC_FLAG
_MAX32 = 0xFFFFFFFF
_MAX16 = 0xFFFF


def _dos_datetime() -> tuple[int, int]:
    t = time.gmtime()
    return (
        (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2),
        (((t.tm_year - 1980) & 0x7F) << 9) | (t.tm_mon << 5) | t.tm_mday,
    )


def _zip64_extra(values: Sequence[int]) -> bytes:
    body = b"".join(struct.pack("<Q", v) for v in values)
    return struct.pack("<HH", 1, len(body)) + body


def pool_zip_entries(members, media_root) -> Iterator[tuple[str, Path]]:
    """Yield the archive entries for a member list of ``(pool_post, post)``
    pairs: Moebooru filename rules (numeric padding, duplicate `` (N)``
    suffix, post extension) plus the on-disk media path; files missing on
    disk are skipped.

    A generator on purpose: a pool can hold hundreds of high-resolution
    images, and materialising the whole archive in a list would buffer
    hundreds of megabytes in the server process (OOM DoS). ``zip_stream``
    consumes it lazily and reads each file in bounded chunks, so at most
    **one read chunk** is resident at a time.

    Entry names are deduped *after* sanitisation: sequences are free text
    and two distinct raw sequences can sanitise to the same zip-safe name
    (``a/b`` and ``b`` both become ``b``) — deduping on the raw name would
    leave two identically-named entries in the archive.
    """
    max_digits = max_sequence_digits([pp.sequence for pp, _ in members])
    used: set[str] = set()
    for pp, post in members:
        path = Path(media_root) / post.file_path
        if not path.is_file():
            continue
        base = entry_filename(pp.sequence, max_digits)
        # zip-slip defence: sequences are free text, so the name is
        # sanitised before it becomes an archive entry path. The post
        # extension is a short alphanumeric token (png/jpg/webm/…) and is
        # appended verbatim.
        safe_base = safe_entry_name(base)
        # Keep entry filename well within 255-byte filesystem/ZIP limits even
        # when deduplication appends " (N)".
        ext_suffix = f".{post.file_ext}"
        max_base_bytes = max(1, 240 - len(ext_suffix.encode("utf-8")))
        while len(safe_base.encode("utf-8")) > max_base_bytes:
            safe_base = safe_base[:-1]
        safe_base = safe_base or "file"
        name = f"{safe_base}{ext_suffix}"
        if name in used:
            n = 2
            while f"{safe_base} ({n}){ext_suffix}" in used:
                n += 1
            name = f"{safe_base} ({n}){ext_suffix}"
        used.add(name)
        yield name, path


#: Read chunk for on-disk entries — bounds resident memory to one chunk
#: per entry instead of the whole file.
_CHUNK = 1 << 20


def _entry_known_size(data) -> int:
    """Cheap O(1) size probe (stat or len) used to decide ZIP64 local header
    format before single-pass streaming."""
    if isinstance(data, (bytes, bytearray)):
        return len(data)
    return Path(data).stat().st_size


def _entry_chunks(data) -> Iterator[bytes]:
    """Yield the payload bytes. In-memory payloads go out whole (they are
    already resident); on-disk payloads are streamed in bounded chunks."""
    if isinstance(data, (bytes, bytearray)):
        yield data
        return
    with open(data, "rb") as fh:
        while True:
            chunk = fh.read(_CHUNK)
            if not chunk:
                break
            yield chunk


def zip_stream(
    entries: Iterable[tuple[str, "bytes | Path"]]
) -> Iterator[bytes]:
    """Stream a ZIP archive of ``(name, data)`` entries in a **single pass**
    per file using ZIP bit-3 Data Descriptors (stored, UTF-8 names, zip64
    when a 16/32-bit limit is exceeded).

    ``data`` may be in-memory bytes or an on-disk path; paths are read once
    in ``_CHUNK`` pieces, computing CRC32 incrementally while streaming, so
    large pools cut disk I/O in half and hold at most one chunk in memory.
    """
    dos_time, dos_date = _dos_datetime()
    central: list[tuple[bytes, bytes, int, int, int, int]] = []
    offset = 0
    count = 0
    need_zip64_eocd = False

    for name, data in entries:
        name_b = name.encode("utf-8")
        try:
            known_size = _entry_known_size(data)
        except OSError:
            continue
        entry_zip64 = known_size > _MAX32
        version_needed = 45 if entry_zip64 else 20
        local_extra = _zip64_extra([0, 0]) if entry_zip64 else b""
        hdr_size = 0xFFFFFFFF if entry_zip64 else 0
        local = struct.pack(
            "<IHHHHHIIIHH",
            0x04034B50, version_needed, _ENTRY_FLAGS, _ZIP_STORED,
            dos_time, dos_date, 0, hdr_size, hdr_size,
            len(name_b), len(local_extra),
        )
        yield local + name_b + local_extra

        crc = 0
        size = 0
        for chunk in _entry_chunks(data):
            crc = zlib.crc32(chunk, crc) & 0xFFFFFFFF
            size += len(chunk)
            yield chunk

        if entry_zip64:
            desc = struct.pack("<IIQQ", 0x08074B50, crc, size, size)
        else:
            desc = struct.pack("<IIII", 0x08074B50, crc, size, size)
        yield desc

        if size > _MAX32 or offset > _MAX32 or count + 1 > _MAX16:
            need_zip64_eocd = True
        cd_ver = 45 if (size > _MAX32 or offset > _MAX32) else 20
        central.append(
            (name_b, _zip64_central(size, offset), crc, size, offset, cd_ver)
        )
        offset += len(local) + len(name_b) + len(local_extra) + size + len(desc)
        count += 1

    cd_offset = offset
    for name_b, extra, crc, size, off, cd_ver in central:
        size32 = min(size, _MAX32)
        off32 = min(off, _MAX32)
        cd = struct.pack(
            "<IHHHHHHIIIHHHHHII",
            0x02014B50, cd_ver, cd_ver, _ENTRY_FLAGS, _ZIP_STORED,
            dos_time, dos_date, crc, size32, size32,
            len(name_b), len(extra), 0, 0, 0, 0, off32,
        )
        yield cd + name_b + extra
        offset += len(cd) + len(extra) + len(name_b)
    cd_size = offset - cd_offset

    # The 32-bit classic EOCD must not be overflowed by a central directory
    # whose start offset or total size crossed 4 GiB *between* entry checks
    # (the crossing can happen inside the last entry's data). Force a ZIP64
    # EOCD in that case; otherwise struct.pack("<I…") would raise on the
    # 32-bit cd_offset field.
    if cd_offset > _MAX32 or cd_size > _MAX32:
        need_zip64_eocd = True

    if need_zip64_eocd or count > _MAX16:
        eocd64_size = struct.calcsize("<IQHHLLQQQQ") - 12
        eocd64 = struct.pack(
            "<IQHHLLQQQQ",
            0x06064B50, eocd64_size, 45, 45, 0, 0,
            count, count, cd_size, cd_offset,
        )
        eocd64_offset = offset
        yield eocd64
        offset += len(eocd64)
        yield struct.pack("<IIQI", 0x07064B50, 0, eocd64_offset, 1)
        offset += 20
        count_hi = min(count, _MAX16)
        cd_size_lo = min(cd_size, _MAX32)
        cd_offset_lo = min(cd_offset, _MAX32)
    else:
        count_hi, cd_size_lo, cd_offset_lo = count, cd_size, cd_offset

    yield struct.pack(
        "<IHHHHIIH",
        0x06054B50, 0, 0, count_hi, count_hi, cd_size_lo, cd_offset_lo, 0,
    )


def _zip64_central(size: int, offset: int) -> bytes:
    fields: list[int] = []
    if size > _MAX32:
        fields += [size, size]
    if offset > _MAX32:
        fields.append(offset)
    return _zip64_extra(fields) if fields else b""
