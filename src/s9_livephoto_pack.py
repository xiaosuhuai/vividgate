#!/usr/bin/env python3
"""
s9_livephoto_pack.py — Zero-reencode Apple Live Photo byte-level packager for Panasonic LUMIX DC-S9.

Bit-verified against real iPhone Live Photo reference (IMG_0915.HEIC + IMG_0915.MOV, iOS 27.0.1):
  - JPEG: patches ExifIFD MakerNote (tag 0x927C) IN-PLACE with an 81-byte Apple iOS MakerNote
    containing Tag 0x0001 (version=17) and Tag 0x0011 (ContentIdentifier = 36-char uppercase UUID).
  - MOV (moov/meta): injects
      * com.apple.quicktime.live-photo.auto (type 0x16, 1-byte u8 = 1)
      * com.apple.quicktime.content.identifier (type 0x01, UTF-8 UUID)
      * com.apple.quicktime.creationdate (type 0x01, ISO-8601 timestamp if provided)
  - MOV (mebx timed metadata track): exact 1:1 match to real iPhone still-image-time track:
      * tkhd flags=0x0F, duration = still_offset_movie_ts + still_tick_movie_ts
      * edts/elst: 2 entries — [empty edit media_time=-1 for still_offset] + [media_time=0 for 1 tick]
      * tref/cdsc -> video track ID (1)
      * mdhd timescale=600, duration=1
      * hdlr mhlr/meta/appl comp_flags=1 '\x13Core Media Metadata'
      * minf/gmhd/gmin (exact 32-byte Apple generic media header, NOT nmhd)
      * stsd -> mebx -> keys -> local_key(1) -> keyd('mdta'+'com.apple.quicktime.still-image-time') + dtyp(0, 0x41)
      * stts=(1, 1), stsc=(1, 1, 1), stsz=(const=9, count=1) — ZERO 0-byte samples!
      * mdat sample (9 bytes): 00 00 00 09  00 00 00 01  FF (SInt8 = -1)
"""
from __future__ import annotations

import argparse
import os
import shutil
import struct
import uuid
from typing import Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Generic ISO BMFF / QuickTime box helpers
# ---------------------------------------------------------------------------

def make_box(box_type: bytes, payload: bytes) -> bytes:
    assert len(box_type) == 4
    size = 8 + len(payload)
    if size <= 0xFFFFFFFF:
        return struct.pack(">I4s", size, box_type) + payload
    return struct.pack(">I4sQ", 1, box_type, size + 8) + payload


def make_full_box(box_type: bytes, version: int, flags: int, payload: bytes) -> bytes:
    vf = ((version & 0xFF) << 24) | (flags & 0xFFFFFF)
    return make_box(box_type, struct.pack(">I", vf) + payload)


def parse_boxes_mem(buf: bytes, start: int = 0, end: Optional[int] = None) -> List[Tuple[bytes, int, int, int]]:
    if end is None:
        end = len(buf)
    out = []
    pos = start
    while pos + 8 <= end:
        sz, typ = struct.unpack_from(">I4s", buf, pos)
        hdr = 8
        if sz == 1:
            if pos + 16 > end:
                break
            sz = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr = 16
        elif sz == 0:
            sz = end - pos
        if sz < hdr or pos + sz > end:
            raise ValueError(f"Malformed box {typ!r} at {pos}: size={sz}, end={end}")
        out.append((typ, pos, hdr, pos + sz))
        pos += sz
    return out


def parse_top_boxes_file(f) -> List[Tuple[bytes, int, int, int]]:
    f.seek(0, os.SEEK_END)
    file_size = f.tell()
    out = []
    pos = 0
    while pos + 8 <= file_size:
        f.seek(pos)
        hdr_bytes = f.read(8)
        if len(hdr_bytes) < 8:
            break
        sz, typ = struct.unpack(">I4s", hdr_bytes)
        hdr = 8
        if sz == 1:
            sz = struct.unpack(">Q", f.read(8))[0]
            hdr = 16
        elif sz == 0:
            sz = file_size - pos
        if sz < hdr or pos + sz > file_size:
            raise ValueError(f"Malformed top-level box {typ!r} at {pos}: size={sz}, file={file_size}")
        out.append((typ, pos, hdr, pos + sz))
        pos += sz
    return out


# ---------------------------------------------------------------------------
# JPEG Apple MakerNote (Tag 0x0011 ContentIdentifier) Patcher
# ---------------------------------------------------------------------------

def build_apple_makernote(asset_uuid: str) -> bytes:
    """
    Build an Apple iOS MakerNote block (Big-Endian 'MM') matching real iOS 27:
      - Header: 'Apple iOS\\x00\\x00\\x01MM' (14 bytes)
      - Tag 0x0001 (MakerNoteVersion, SLONG=9, count=1, value=17)
      - Tag 0x0011 (ContentIdentifier, ASCII=2, count=37, offset=44 relative to byte 0)
    """
    uuid_bytes = asset_uuid.encode("ascii") + b"\x00"
    assert len(uuid_bytes) == 37, f"Expected 36-char UUID, got {asset_uuid!r}"
    header = b"Apple iOS\x00\x00\x01MM"
    num_entries = struct.pack(">H", 2)
    e0 = struct.pack(">HHII", 0x0001, 9, 1, 17)
    e1 = struct.pack(">HHII", 0x0011, 2, len(uuid_bytes), 44)
    next_ifd = struct.pack(">I", 0)
    blob = header + num_entries + e0 + e1 + next_ifd + uuid_bytes
    assert len(blob) == 81
    return blob


def patch_jpeg_inplace(jpg_path: str, asset_uuid: str, spoof_apple_make: bool = False) -> dict:
    """
    Patch a Panasonic LUMIX S9 JPEG IN-PLACE with Apple MakerNote Tag 0x0011 (ContentIdentifier).
    Optionally replaces IFD0 Make ('Panasonic') with 'Apple' in-place for diagnostic testing.
    """
    apple_mn = build_apple_makernote(asset_uuid)

    with open(jpg_path, "r+b") as f:
        head_buf = f.read(131072)
        if len(head_buf) < 4 or head_buf[:2] != b"\xFF\xD8":
            raise ValueError(f"Not a JPEG file: {jpg_path}")

        pos = 2
        exif_seg_start = None
        exif_seg_len = None
        while pos + 4 <= len(head_buf):
            if head_buf[pos] != 0xFF:
                raise ValueError(f"Unexpected JPEG byte at {pos}")
            marker = head_buf[pos + 1]
            if marker == 0xDA:
                break
            seg_len = struct.unpack_from(">H", head_buf, pos + 2)[0]
            if marker == 0xE1 and head_buf[pos + 4 : pos + 10] == b"Exif\x00\x00":
                exif_seg_start = pos
                exif_seg_len = seg_len
                break
            pos += 2 + seg_len

        if exif_seg_start is None:
            raise ValueError(f"No APP1 Exif segment found in {jpg_path}")

        tiff_base = exif_seg_start + 10
        bo = head_buf[tiff_base : tiff_base + 2]
        endian = "<" if bo == b"II" else ">" if bo == b"MM" else None
        if endian is None:
            raise ValueError(f"Unknown TIFF byte order {bo!r}")

        ifd0_off = struct.unpack_from(endian + "I", head_buf, tiff_base + 4)[0]
        ifd0_cnt = struct.unpack_from(endian + "H", head_buf, tiff_base + ifd0_off)[0]

        exif_ifd_off = None
        make_entry = None
        for i in range(ifd0_cnt):
            eo = tiff_base + ifd0_off + 2 + i * 12
            tag, typ, cnt, val = struct.unpack_from(endian + "HHII", head_buf, eo)
            if tag == 0x8769:
                exif_ifd_off = val
            elif tag == 0x010F:
                make_entry = (eo, typ, cnt, val)
        if exif_ifd_off is None:
            raise ValueError("No ExifIFD pointer (0x8769) in IFD0")

        if spoof_apple_make and make_entry is not None:
            meo, mtyp, mcnt, mval = make_entry
            if mcnt >= 6:
                f.seek(tiff_base + mval)
                f.write(b"Apple\x00" + b"\x00" * (mcnt - 6))
                f.seek(meo)
                f.write(struct.pack(endian + "HHII", 0x010F, 2, 6, mval))

        exif_cnt = struct.unpack_from(endian + "H", head_buf, tiff_base + exif_ifd_off)[0]
        mn_entry_pos = None
        mn_old_cnt = 0
        mn_val_off = 0
        for i in range(exif_cnt):
            eo = tiff_base + exif_ifd_off + 2 + i * 12
            tag, typ, cnt, val = struct.unpack_from(endian + "HHII", head_buf, eo)
            if tag == 0x927C:
                mn_entry_pos = eo
                mn_old_cnt = cnt
                mn_val_off = val
                break

        if mn_entry_pos is None or mn_old_cnt < len(apple_mn):
            raise ValueError(
                f"Existing MakerNote missing or too small (entry={mn_entry_pos}, old_cnt={mn_old_cnt})"
            )

        mn_file_off = tiff_base + mn_val_off
        if mn_file_off + len(apple_mn) > exif_seg_start + 2 + exif_seg_len:
            raise ValueError("MakerNote offset exceeds APP1 segment bounds")

        f.seek(mn_file_off)
        f.write(apple_mn)
        f.seek(mn_entry_pos)
        f.write(struct.pack(endian + "HHII", 0x927C, 7, len(apple_mn), mn_val_off))
        f.flush()

    return {
        "mode": "inplace",
        "maker_note_offset": mn_file_off,
        "old_maker_note_bytes": mn_old_cnt,
        "new_maker_note_bytes": len(apple_mn),
        "spoof_apple_make": spoof_apple_make,
        "bytes_written": len(apple_mn) + 12,
    }


def extract_jpeg_content_id(jpg_path: str) -> Optional[str]:
    with open(jpg_path, "rb") as f:
        buf = f.read(131072)
    if buf[:2] != b"\xFF\xD8":
        return None
    pos = 2
    while pos + 4 <= len(buf):
        if buf[pos] != 0xFF:
            break
        m = buf[pos + 1]
        if m == 0xDA:
            break
        seg_len = struct.unpack_from(">H", buf, pos + 2)[0]
        if m == 0xE1 and buf[pos + 4 : pos + 10] == b"Exif\x00\x00":
            tiff = pos + 10
            e = "<" if buf[tiff : tiff + 2] == b"II" else ">"
            ifd0 = struct.unpack_from(e + "I", buf, tiff + 4)[0]
            n0 = struct.unpack_from(e + "H", buf, tiff + ifd0)[0]
            exif_off = None
            for i in range(n0):
                tag, typ, cnt, val = struct.unpack_from(e + "HHII", buf, tiff + ifd0 + 2 + i * 12)
                if tag == 0x8769:
                    exif_off = val
                    break
            if exif_off is None:
                return None
            ne = struct.unpack_from(e + "H", buf, tiff + exif_off)[0]
            for i in range(ne):
                tag, typ, cnt, val = struct.unpack_from(e + "HHII", buf, tiff + exif_off + 2 + i * 12)
                if tag == 0x927C:
                    mn = buf[tiff + val : tiff + val + cnt]
                    if len(mn) < 16 or not mn.startswith(b"Apple iOS\x00"):
                        return None
                    me = ">" if mn[12:14] == b"MM" else "<"
                    mn_cnt = struct.unpack_from(me + "H", mn, 14)[0]
                    for j in range(mn_cnt):
                        mt, mtype, mcnt, mval = struct.unpack_from(me + "HHII", mn, 16 + j * 12)
                        if mt == 0x0011:
                            return mn[mval : mval + mcnt].rstrip(b"\x00").decode("ascii")
        pos += 2 + seg_len
    return None


# ---------------------------------------------------------------------------
# QuickTime MOV Apple Live Photo Metadata & mebx Timed Metadata Track
# ---------------------------------------------------------------------------

KEY_CONTENT_ID = b"com.apple.quicktime.content.identifier"
KEY_LIVE_AUTO = b"com.apple.quicktime.live-photo.auto"
KEY_CREATION_DATE = b"com.apple.quicktime.creationdate"
KEY_STILL_IMAGE_TIME = b"com.apple.quicktime.still-image-time"

# Exact 9-byte sample verified from real iPhone IMG_0915.MOV:
#   [size=9][local_key_id=1][SInt8 = -1 (0xFF)]
MEBX_SAMPLE_BYTES = struct.pack(">IIb", 9, 1, -1)


def build_qt_meta_with_live_tags(
    existing_meta_payload: Optional[bytes],
    asset_uuid: str,
    creation_date: Optional[str] = None,
    target_total_size: Optional[int] = None,
) -> bytes:
    """
    Build a QuickTime-style moov/meta box (NO 4-byte version/flags header!) preserving
    existing mdta keys (e.g. Panasonic Semi-Pro XML) and adding/updating:
      - com.apple.quicktime.live-photo.auto = uint8(1) (type 0x16)
      - com.apple.quicktime.content.identifier = asset_uuid (type 0x01)
      - com.apple.quicktime.creationdate = creation_date (type 0x01, optional)
    """
    hdlr_box = None
    existing_keys: List[bytes] = []
    existing_ilst_items: Dict[int, bytes] = {}

    if existing_meta_payload is not None:
        child_start = 0
        if len(existing_meta_payload) >= 8 and existing_meta_payload[4:8] not in (b"hdlr", b"keys", b"ilst", b"free"):
            child_start = 4
        for typ, bstart, bhdr, bend in parse_boxes_mem(existing_meta_payload, child_start, len(existing_meta_payload)):
            body = existing_meta_payload[bstart + bhdr : bend]
            if typ == b"hdlr":
                hdlr_box = existing_meta_payload[bstart:bend]
            elif typ == b"keys":
                cnt = struct.unpack_from(">I", body, 4)[0]
                kpos = 8
                for _ in range(cnt):
                    ksz = struct.unpack_from(">I", body, kpos)[0]
                    existing_keys.append(body[kpos : kpos + ksz])
                    kpos += ksz
            elif typ == b"ilst":
                ipos = 0
                while ipos + 8 <= len(body):
                    isz, idx = struct.unpack_from(">II", body, ipos)
                    existing_ilst_items[idx] = body[ipos + 8 : ipos + isz]
                    ipos += isz

    if hdlr_box is None:
        # Exact 34-byte QT mdta hdlr matching IMG_0915.MOV
        hdlr_payload = struct.pack(">I4s4sIII", 0, b"\x00\x00\x00\x00", b"mdta", 0, 0, 0) + b"\x00\x00"
        hdlr_box = make_box(b"hdlr", hdlr_payload)

    def upsert_mdta(key_name: bytes, data_type: int, value_bytes: bytes) -> None:
        data_box = make_box(b"data", struct.pack(">II", data_type, 0) + value_bytes)
        for i, k in enumerate(existing_keys, start=1):
            if k[4:8] == b"mdta" and k[8:] == key_name:
                existing_ilst_items[i] = data_box
                return
        existing_keys.append(struct.pack(">I4s", 8 + len(key_name), b"mdta") + key_name)
        existing_ilst_items[len(existing_keys)] = data_box

    upsert_mdta(KEY_LIVE_AUTO, 0x16, b"\x01")
    upsert_mdta(KEY_CONTENT_ID, 0x01, asset_uuid.encode("ascii"))
    if creation_date:
        upsert_mdta(KEY_CREATION_DATE, 0x01, creation_date.encode("ascii"))

    keys_box = make_box(b"keys", struct.pack(">II", 0, len(existing_keys)) + b"".join(existing_keys))
    ilst_body = b"".join(
        struct.pack(">II", 8 + len(existing_ilst_items[idx]), idx) + existing_ilst_items[idx]
        for idx in sorted(existing_ilst_items)
    )
    ilst_box = make_box(b"ilst", ilst_body)

    content = hdlr_box + keys_box + ilst_box
    if target_total_size is not None:
        rem = target_total_size - (8 + len(content))
        if rem < 8 and rem != 0:
            raise ValueError(f"Not enough free space inside moov/meta (rem={rem})")
        if rem >= 8:
            content += make_box(b"free", b"\x00" * (rem - 8))
    return make_box(b"meta", content)


def build_mebx_still_image_track(
    track_id: int,
    video_track_id: int,
    movie_timescale: int,
    movie_duration: int,
    sample_file_offset: int,
    still_time_sec: float = 1.5,
    creation_time: int = 0,
    modification_time: int = 0,
) -> bytes:
    """
    Build a QuickTime timed metadata track ('meta' / 'mebx') bit-matching real iPhone IMG_0915.MOV:
      - Single sample (duration=1 @ timescale=600, size=9, payload=00000009 00000001 FF)
      - 2-entry edts/elst: empty edit (media_time=-1) up to still_time_sec, then 1 tick at media_time=0
      - tref/cdsc referencing video_track_id
      - minf/gmhd/gmin (Apple generic media header, exact 32 bytes)
    """
    meta_ts = 600
    one_meta_tick_in_movie_ts = max(1, int(round(movie_timescale / float(meta_ts))))
    still_offset_movie_ts = int(round(still_time_sec * movie_timescale))
    still_offset_movie_ts = max(0, min(still_offset_movie_ts, max(0, movie_duration - one_meta_tick_in_movie_ts)))

    tkhd_dur = still_offset_movie_ts + one_meta_tick_in_movie_ts

    # tkhd (version 0, flags = 0x00000F)
    unity_matrix = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
    tkhd_payload = (
        struct.pack(">IIIIII", creation_time, modification_time, track_id, 0, tkhd_dur, 0)
        + struct.pack(">IIhhhh", 0, 0, 0, 0, 0, 0)
        + unity_matrix
        + struct.pack(">II", 0, 0)
    )
    tkhd = make_full_box(b"tkhd", 0, 0x00000F, tkhd_payload)

    # edts / elst — EXACT iPhone empty-edit timing pattern (NO 0-byte samples!)
    if still_offset_movie_ts > 0:
        elst_body = (
            struct.pack(">I", 2)
            + struct.pack(">IiI", still_offset_movie_ts, -1, 0x00010000)
            + struct.pack(">IiI", one_meta_tick_in_movie_ts, 0, 0x00010000)
        )
    else:
        elst_body = struct.pack(">I", 1) + struct.pack(">IiI", one_meta_tick_in_movie_ts, 0, 0x00010000)
    edts = make_box(b"edts", make_full_box(b"elst", 0, 0, elst_body))

    # tref / cdsc -> video track ID (EXACT match to IMG_0915.MOV)
    tref = make_box(b"tref", make_box(b"cdsc", struct.pack(">I", video_track_id)))

    # mdhd (version 0, timescale=600, duration=1)
    mdhd = make_full_box(
        b"mdhd", 0, 0,
        struct.pack(">IIIIHH", creation_time, modification_time, meta_ts, 1, 0x55C4, 0),
    )

    # mdia/hdlr: mhlr/meta/appl, comp_flags=1 (EXACT match to IMG_0915.MOV)
    hdlr_mdia = make_full_box(
        b"hdlr", 0, 0,
        struct.pack(">4s4s4sII", b"mhlr", b"meta", b"appl", 1, 0) + b"\x13Core Media Metadata",
    )

    # minf/gmhd/gmin (EXACT 32 bytes from IMG_0915.MOV)
    gmin = make_full_box(b"gmin", 0, 0, struct.pack(">HHHHHH", 0x0040, 0x8000, 0x8000, 0x8000, 0, 0))
    gmhd = make_box(b"gmhd", gmin)

    hdlr_minf = make_full_box(
        b"hdlr", 0, 0,
        struct.pack(">4s4s4sII", b"dhlr", b"alis", b"appl", 0, 0) + b"\x17Core Media Data Handler",
    )
    alis_entry = make_full_box(b"alis", 0, 1, b"")
    dref = make_full_box(b"dref", 0, 0, struct.pack(">I", 1) + alis_entry)
    dinf = make_box(b"dinf", dref)

    # stsd -> mebx -> keys -> local_key(1) -> keyd + dtyp(0, 0x41)
    keyd = make_box(b"keyd", b"mdta" + KEY_STILL_IMAGE_TIME)
    dtyp = make_box(b"dtyp", struct.pack(">II", 0, 0x41))
    local_key_1 = struct.pack(">II", 8 + len(keyd) + len(dtyp), 1) + keyd + dtyp
    mebx_keys = make_box(b"keys", local_key_1)
    mebx = make_box(b"mebx", b"\x00" * 6 + struct.pack(">H", 1) + mebx_keys)
    stsd = make_full_box(b"stsd", 0, 0, struct.pack(">I", 1) + mebx)

    # Single sample (EXACT match to IMG_0915.MOV: stts=(1,1), stsc=(1,1,1), stsz=(9,1))
    stts = make_full_box(b"stts", 0, 0, struct.pack(">III", 1, 1, 1))
    stsc = make_full_box(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, 1, 1))
    stsz = make_full_box(b"stsz", 0, 0, struct.pack(">II", len(MEBX_SAMPLE_BYTES), 1))
    if sample_file_offset <= 0xFFFFFFFF:
        chunk_off_box = make_full_box(b"stco", 0, 0, struct.pack(">II", 1, sample_file_offset))
    else:
        chunk_off_box = make_full_box(b"co64", 0, 0, struct.pack(">IQ", 1, sample_file_offset))

    stbl = make_box(b"stbl", stsd + stts + stsc + stsz + chunk_off_box)
    minf = make_box(b"minf", gmhd + hdlr_minf + dinf + stbl)
    mdia = make_box(b"mdia", mdhd + hdlr_mdia + minf)
    return make_box(b"trak", tkhd + edts + tref + mdia)


def _read_mvhd_info(moov_bytes: bytes) -> Tuple[int, int, int, int, int, int]:
    for typ, bstart, bhdr, bend in parse_boxes_mem(moov_bytes, 8, len(moov_bytes)):
        if typ == b"mvhd":
            ver = moov_bytes[bstart + bhdr]
            if ver == 0:
                ctime, mtime, ts, dur = struct.unpack_from(">IIII", moov_bytes, bstart + bhdr + 4)
                next_tid = struct.unpack_from(">I", moov_bytes, bstart + bhdr + 96)[0]
            else:
                ctime, mtime, ts, dur = struct.unpack_from(">QQIQ", moov_bytes, bstart + bhdr + 4)
                next_tid = struct.unpack_from(">I", moov_bytes, bstart + bhdr + 108)[0]
            return bstart, bhdr, ts, dur, next_tid, ctime
    raise ValueError("mvhd not found inside moov")


def _find_video_track_id(moov_bytes: bytes) -> int:
    for typ, bstart, bhdr, bend in parse_boxes_mem(moov_bytes, 8, len(moov_bytes)):
        if typ != b"trak":
            continue
        tid = None
        is_vide = False
        for t2, s2, h2, e2 in parse_boxes_mem(moov_bytes, bstart + bhdr, bend):
            if t2 == b"tkhd":
                ver = moov_bytes[s2 + h2]
                tid = struct.unpack_from(">I", moov_bytes, s2 + h2 + (12 if ver == 0 else 20))[0]
            elif t2 == b"mdia":
                for t3, s3, h3, e3 in parse_boxes_mem(moov_bytes, s2 + h2, e2):
                    if t3 == b"hdlr" and moov_bytes[s3 + h3 + 8 : s3 + h3 + 12] == b"vide":
                        is_vide = True
        if is_vide and tid is not None:
            return tid
    return 1


def _update_mvhd_next_track_id(moov_buf: bytearray, mvhd_start: int, mvhd_hdr: int, new_next_tid: int) -> None:
    ver = moov_buf[mvhd_start + mvhd_hdr]
    off = mvhd_start + mvhd_hdr + (96 if ver == 0 else 108)
    struct.pack_into(">I", moov_buf, off, new_next_tid)


def _shift_chunk_offsets_in_moov(moov_buf: bytearray, delta: int) -> None:
    CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}

    def walk(start: int, end: int) -> None:
        for typ, bstart, bhdr, bend in parse_boxes_mem(bytes(moov_buf), start, end):
            if typ in CONTAINERS:
                walk(bstart + bhdr, bend)
            elif typ == b"stco":
                cnt = struct.unpack_from(">I", moov_buf, bstart + bhdr + 4)[0]
                for i in range(cnt):
                    p = bstart + bhdr + 8 + i * 4
                    val = struct.unpack_from(">I", moov_buf, p)[0]
                    new_val = val + delta
                    if new_val < 0 or new_val > 0xFFFFFFFF:
                        raise OverflowError(f"stco overflow: {val} + {delta}")
                    struct.pack_into(">I", moov_buf, p, new_val)
            elif typ == b"co64":
                cnt = struct.unpack_from(">I", moov_buf, bstart + bhdr + 4)[0]
                for i in range(cnt):
                    p = bstart + bhdr + 8 + i * 8
                    val = struct.unpack_from(">Q", moov_buf, p)[0]
                    struct.pack_into(">Q", moov_buf, p, val + delta)

    walk(8, len(moov_buf))


def patch_mov_inplace_s9(
    mov_path: str,
    asset_uuid: str,
    still_time_sec: float = 1.5,
    creation_date: Optional[str] = None,
) -> dict:
    """
    S9 Native Fast In-Place Patcher (1:1 prototype of future CPU3 Linux C daemon):
    Zero mdat copying, zero co64 offset rewrites, < 4 KB total I/O!
    """
    with open(mov_path, "r+b") as f:
        top = parse_top_boxes_file(f)
        moov_idx = next((i for i, b in enumerate(top) if b[0] == b"moov"), None)
        mdat_idx = next((i for i, b in enumerate(top) if b[0] == b"mdat"), None)
        if moov_idx is None or mdat_idx is None:
            raise ValueError("Missing moov or mdat")
        if mdat_idx != len(top) - 1:
            raise ValueError("mdat is not the last top-level box")
        if moov_idx + 1 >= len(top) or top[moov_idx + 1][0] != b"free":
            raise ValueError("No post-moov free box available")

        _, moov_start, moov_hdr, moov_end = top[moov_idx]
        _, free_start, free_hdr, free_end = top[moov_idx + 1]
        _, mdat_start, mdat_hdr, mdat_end = top[mdat_idx]
        assert moov_hdr == 8 and moov_end == free_start

        moov_children = []
        pos = moov_start + 8
        while pos + 8 <= moov_end:
            f.seek(pos)
            sz, typ = struct.unpack(">I4s", f.read(8))
            chdr = 8
            if sz == 1:
                sz = struct.unpack(">Q", f.read(8))[0]
                chdr = 16
            moov_children.append((typ, pos, chdr, pos + sz))
            pos += sz

        mvhd_info = next((c for c in moov_children if c[0] == b"mvhd"), None)
        meta_info = next((c for c in moov_children if c[0] == b"meta"), None)
        if mvhd_info is None or meta_info is None:
            raise ValueError("moov missing mvhd or meta")

        f.seek(mvhd_info[1])
        mvhd_raw = bytearray(f.read(mvhd_info[3] - mvhd_info[1]))
        ver = mvhd_raw[8]
        if ver == 0:
            ctime, mtime, ts, dur = struct.unpack_from(">IIII", mvhd_raw, 12)
            next_tid_off = 8 + 96
        else:
            ctime, mtime, ts, dur = struct.unpack_from(">QQIQ", mvhd_raw, 12)
            next_tid_off = 8 + 108
        next_tid = struct.unpack_from(">I", mvhd_raw, next_tid_off)[0]

        meta_start, meta_hdr, meta_end = meta_info[1], meta_info[2], meta_info[3]
        meta_total = meta_end - meta_start
        f.seek(meta_start + meta_hdr)
        old_meta_payload = f.read(meta_total - meta_hdr)
        new_meta_box = build_qt_meta_with_live_tags(
            old_meta_payload, asset_uuid, creation_date=creation_date, target_total_size=meta_total
        )
        assert len(new_meta_box) == meta_total

        sample_offset = mdat_end
        mebx_trak = build_mebx_still_image_track(
            track_id=next_tid,
            video_track_id=1,
            movie_timescale=ts,
            movie_duration=dur,
            sample_file_offset=sample_offset,
            still_time_sec=still_time_sec,
            creation_time=ctime,
            modification_time=mtime,
        )

        free_total = free_end - free_start
        new_free_size = free_total - len(mebx_trak)
        if new_free_size < 8:
            raise ValueError(f"Post-moov free box too small ({free_total} < {len(mebx_trak) + 8})")

        # 1) Append 9-byte mebx sample at EOF (extending mdat) and update mdat size
        new_mdat_size = (mdat_end - mdat_start) + len(MEBX_SAMPLE_BYTES)
        f.seek(mdat_end)
        f.write(MEBX_SAMPLE_BYTES)
        f.seek(mdat_start)
        if mdat_hdr == 8:
            if new_mdat_size > 0xFFFFFFFF:
                raise OverflowError("mdat exceeded 4 GiB with 32-bit header")
            f.write(struct.pack(">I", new_mdat_size))
        else:
            f.seek(mdat_start + 8)
            f.write(struct.pack(">Q", new_mdat_size))

        # 2) Write updated meta box in-place
        f.seek(meta_start)
        f.write(new_meta_box)

        # 3) Bump mvhd next_track_id
        f.seek(mvhd_info[1] + next_tid_off)
        f.write(struct.pack(">I", next_tid + 1))

        # 4) Append mebx trak at moov_end, write shrunk free header, grow moov size
        f.seek(moov_end)
        f.write(mebx_trak)
        f.write(struct.pack(">I4s", new_free_size, b"free"))
        new_moov_size = (moov_end - moov_start) + len(mebx_trak)
        f.seek(moov_start)
        f.write(struct.pack(">I", new_moov_size))
        f.flush()

    return {
        "mode": "s9_inplace",
        "mebx_track_id": next_tid,
        "mebx_trak_bytes": len(mebx_trak),
        "sample_offset": sample_offset,
        "new_post_moov_free_bytes": new_free_size,
    }


def patch_mov_rebuild(
    src_mov: str,
    dst_mov: str,
    asset_uuid: str,
    still_time_sec: float = 1.5,
    creation_date: Optional[str] = None,
) -> dict:
    """
    Canonical Apple Live Photo MOV builder matching IMG_0915.MOV box order:
      ftyp ('qt  ' 20B) + wide (8B) + mdat (original media + 9B mebx sample) + moov (traks + mebx + meta)
    """
    with open(src_mov, "rb") as f:
        top = parse_top_boxes_file(f)
        moov_box = next((b for b in top if b[0] == b"moov"), None)
        mdat_box = next((b for b in top if b[0] == b"mdat"), None)
        if moov_box is None or mdat_box is None:
            raise ValueError("Source video missing moov or mdat")
        f.seek(moov_box[1])
        moov_raw = f.read(moov_box[3] - moov_box[1])

    # Exact 20-byte ftyp + 8-byte wide from IMG_0915.MOV
    ftyp = make_box(b"ftyp", b"qt  \x00\x00\x00\x00qt  ")
    wide = make_box(b"wide", b"")

    mdat_orig_data_start = mdat_box[1] + mdat_box[2]
    mdat_orig_data_len = mdat_box[3] - mdat_orig_data_start
    new_mdat_data_len = mdat_orig_data_len + len(MEBX_SAMPLE_BYTES)
    new_mdat_hdr_len = 8 if (8 + new_mdat_data_len) <= 0xFFFFFFFF else 16
    new_mdat_start = len(ftyp) + len(wide)
    new_mdat_data_start = new_mdat_start + new_mdat_hdr_len
    sample_offset = new_mdat_data_start + mdat_orig_data_len
    offset_delta = new_mdat_data_start - mdat_orig_data_start

    moov_children = parse_boxes_mem(moov_raw, 8, len(moov_raw))
    mvhd_start, mvhd_hdr, ts, dur, next_tid, ctime = _read_mvhd_info(moov_raw)
    vid_tid = _find_video_track_id(moov_raw)

    existing_meta_payload = None
    kept_children = []
    for typ, bstart, bhdr, bend in moov_children:
        if typ == b"meta":
            existing_meta_payload = moov_raw[bstart + bhdr : bend]
        else:
            kept_children.append(moov_raw[bstart:bend])

    new_meta = build_qt_meta_with_live_tags(
        existing_meta_payload, asset_uuid, creation_date=creation_date, target_total_size=None
    )
    mebx_trak = build_mebx_still_image_track(
        track_id=next_tid,
        video_track_id=vid_tid,
        movie_timescale=ts,
        movie_duration=dur,
        sample_file_offset=sample_offset,
        still_time_sec=still_time_sec,
        creation_time=ctime,
        modification_time=ctime,
    )

    base_moov = bytearray(make_box(b"moov", b"".join(kept_children)))
    mvhd_s2, mvhd_h2, *_ = _read_mvhd_info(bytes(base_moov))
    _update_mvhd_next_track_id(base_moov, mvhd_s2, mvhd_h2, next_tid + 1)
    _shift_chunk_offsets_in_moov(base_moov, offset_delta)

    # Order matches IMG_0915.MOV: existing boxes + mebx trak + meta
    final_moov = make_box(b"moov", bytes(base_moov[8:]) + mebx_trak + new_meta)

    with open(src_mov, "rb") as src, open(dst_mov, "wb") as dst:
        dst.write(ftyp)
        dst.write(wide)
        if new_mdat_hdr_len == 8:
            dst.write(struct.pack(">I4s", 8 + new_mdat_data_len, b"mdat"))
        else:
            dst.write(struct.pack(">I4sQ", 1, b"mdat", 16 + new_mdat_data_len))
        src.seek(mdat_orig_data_start)
        remaining = mdat_orig_data_len
        while remaining > 0:
            chunk = src.read(min(1 << 20, remaining))
            if not chunk:
                break
            dst.write(chunk)
            remaining -= len(chunk)
        dst.write(MEBX_SAMPLE_BYTES)
        dst.write(final_moov)

    return {
        "mode": "rebuild",
        "mebx_track_id": next_tid,
        "video_track_id": vid_tid,
        "sample_offset": sample_offset,
        "offset_delta": offset_delta,
        "output_size": os.path.getsize(dst_mov),
    }


def verify_livephoto_pair(jpg_path: str, mov_path: str) -> dict:
    jpg_uuid = extract_jpeg_content_id(jpg_path)
    if not jpg_uuid:
        raise AssertionError(f"JPG missing Apple MakerNote 0x0011 ContentIdentifier: {jpg_path}")

    mov_uuid = None
    live_auto = None
    mebx_found = False
    mebx_key_ok = False
    mebx_dtyp_ok = False
    mebx_gmhd_ok = False
    mebx_tref_ok = False
    mebx_sample_hex = None

    with open(mov_path, "rb") as f:
        top = parse_top_boxes_file(f)
        moov_box = next((b for b in top if b[0] == b"moov"), None)
        mdat_box = next((b for b in top if b[0] == b"mdat"), None)
        assert moov_box and mdat_box
        f.seek(moov_box[1])
        moov = f.read(moov_box[3] - moov_box[1])

        for typ, bstart, bhdr, bend in parse_boxes_mem(moov, 8, len(moov)):
            if typ == b"meta":
                mp = moov[bstart + bhdr : bend]
                cstart = 0 if mp[4:8] in (b"hdlr", b"keys", b"ilst", b"free") else 4
                keys = []
                ilst_map = {}
                for mt, ms, mh, me in parse_boxes_mem(mp, cstart, len(mp)):
                    mb = mp[ms + mh : me]
                    if mt == b"keys":
                        cnt = struct.unpack_from(">I", mb, 4)[0]
                        kp = 8
                        for _ in range(cnt):
                            ksz = struct.unpack_from(">I", mb, kp)[0]
                            keys.append((mb[kp + 4 : kp + 8], mb[kp + 8 : kp + ksz]))
                            kp += ksz
                    elif mt == b"ilst":
                        ip = 0
                        while ip + 8 <= len(mb):
                            isz, idx = struct.unpack_from(">II", mb, ip)
                            for dt, ds, dh, de in parse_boxes_mem(mb, ip + 8, ip + isz):
                                if dt == b"data":
                                    ilst_map[idx] = mb[ds + dh + 8 : de]
                            ip += isz
                for idx, (ns, kname) in enumerate(keys, start=1):
                    if ns == b"mdta" and kname == KEY_CONTENT_ID and idx in ilst_map:
                        mov_uuid = ilst_map[idx].decode("ascii")
                    elif ns == b"mdta" and kname == KEY_LIVE_AUTO and idx in ilst_map:
                        live_auto = ilst_map[idx].hex()
            elif typ == b"trak":
                trak_has_tref = False
                trak_has_gmhd = False
                trak_is_mebx = False
                sample_off = None
                sample_sz = None
                for t2, s2, h2, e2 in parse_boxes_mem(moov, bstart + bhdr, bend):
                    if t2 == b"tref":
                        trak_has_tref = b"cdsc" in moov[s2 + h2 : e2]
                    elif t2 == b"mdia":
                        for t3, s3, h3, e3 in parse_boxes_mem(moov, s2 + h2, e2):
                            if t3 != b"minf":
                                continue
                            for t4, s4, h4, e4 in parse_boxes_mem(moov, s3 + h3, e3):
                                if t4 == b"gmhd":
                                    trak_has_gmhd = True
                                elif t4 == b"stbl":
                                    for t5, s5, h5, e5 in parse_boxes_mem(moov, s4 + h4, e4):
                                        b5 = moov[s5 + h5 : e5]
                                        if t5 == b"stsd":
                                            for st_t, st_s, st_h, st_e in parse_boxes_mem(b5, 8, len(b5)):
                                                if st_t == b"mebx":
                                                    trak_is_mebx = True
                                                    mebx_body = b5[st_s + st_h : st_e]
                                                    for kt, ks, kh, ke in parse_boxes_mem(mebx_body, 8, len(mebx_body)):
                                                        if kt == b"keys":
                                                            kb = mebx_body[ks + kh : ke]
                                                            for lt, ls, lh, le in parse_boxes_mem(kb, 0, len(kb)):
                                                                if lt == b"\x00\x00\x00\x01":
                                                                    for sub_t, sub_s, sub_h, sub_e in parse_boxes_mem(kb, ls + lh, le):
                                                                        sb = kb[sub_s + sub_h : sub_e]
                                                                        if sub_t == b"keyd" and sb == b"mdta" + KEY_STILL_IMAGE_TIME:
                                                                            mebx_key_ok = True
                                                                        elif sub_t == b"dtyp" and sb == struct.pack(">II", 0, 0x41):
                                                                            mebx_dtyp_ok = True
                                        elif t5 == b"co64":
                                            sample_off = struct.unpack_from(">Q", b5, 8)[0]
                                        elif t5 == b"stco":
                                            sample_off = struct.unpack_from(">I", b5, 8)[0]
                                        elif t5 == b"stsz":
                                            const_sz, cnt = struct.unpack_from(">II", b5, 4)
                                            if const_sz != 0:
                                                sample_sz = const_sz
                                            else:
                                                sizes = [struct.unpack_from(">I", b5, 12 + 4 * i)[0] for i in range(cnt)]
                                                sample_sz = sizes[0] if sizes else 0
                if trak_is_mebx:
                    mebx_found = True
                    mebx_gmhd_ok = trak_has_gmhd
                    mebx_tref_ok = trak_has_tref
                    assert sample_off is not None and sample_sz == len(MEBX_SAMPLE_BYTES)
                    assert mdat_box[1] + mdat_box[2] <= sample_off and sample_off + sample_sz <= mdat_box[3]
                    f.seek(sample_off)
                    mebx_sample_hex = f.read(sample_sz).hex()

    assert mov_uuid == jpg_uuid, f"UUID mismatch: jpg={jpg_uuid} mov={mov_uuid}"
    assert live_auto == "01", f"Missing live-photo.auto=01: {live_auto}"
    assert mebx_found and mebx_key_ok and mebx_dtyp_ok and mebx_gmhd_ok and mebx_tref_ok, (
        f"mebx invalid: found={mebx_found}, key={mebx_key_ok}, dtyp={mebx_dtyp_ok}, gmhd={mebx_gmhd_ok}, tref={mebx_tref_ok}"
    )
    assert mebx_sample_hex == MEBX_SAMPLE_BYTES.hex(), f"Unexpected mebx sample: {mebx_sample_hex}"

    return {
        "ok": True,
        "uuid": jpg_uuid,
        "live_auto": live_auto,
        "mebx_sample_hex": mebx_sample_hex,
        "jpg_bytes": os.path.getsize(jpg_path),
        "mov_bytes": os.path.getsize(mov_path),
    }


def main():
    ap = argparse.ArgumentParser(description="Zero-reencode Apple Live Photo packager for Panasonic LUMIX S9")
    ap.add_argument("--jpg", required=True, help="Source JPEG file")
    ap.add_argument("--mov", required=True, help="Source MOV/MP4 file")
    ap.add_argument("--out-dir", required=True, help="Output directory (e.g. DCIM/100_PANA)")
    ap.add_argument("--stem", required=True, help="Output filename stem (e.g. P1000531 or IMG_0531)")
    ap.add_argument("--uuid", default=None, help="Optional explicit 36-char uppercase UUID")
    ap.add_argument("--still-time", type=float, default=1.5, help="Still image timestamp in seconds (default 1.5)")
    ap.add_argument("--creation-date", default="2026-10-05T17:27:10+0800", help="com.apple.quicktime.creationdate")
    ap.add_argument("--spoof-apple-make", action="store_true", help="Replace EXIF Make Panasonic->Apple for testing")
    ap.add_argument("--force-rebuild", action="store_true", help="Force canonical MOV rebuild")
    args = ap.parse_args()

    asset_uuid = (args.uuid or str(uuid.uuid4())).upper()
    os.makedirs(args.out_dir, exist_ok=True)
    out_jpg = os.path.join(args.out_dir, f"{args.stem}.JPG")
    out_mov = os.path.join(args.out_dir, f"{args.stem}.MOV")

    shutil.copy2(args.jpg, out_jpg)
    jres = patch_jpeg_inplace(out_jpg, asset_uuid, spoof_apple_make=args.spoof_apple_make)

    if not args.force_rebuild:
        try:
            shutil.copy2(args.mov, out_mov)
            mres = patch_mov_inplace_s9(
                out_mov, asset_uuid, still_time_sec=args.still_time, creation_date=args.creation_date
            )
        except Exception as exc:
            print(f"[info] S9 in-place fast path unavailable ({exc}); falling back to canonical rebuild...")
            mres = patch_mov_rebuild(
                args.mov, out_mov, asset_uuid, still_time_sec=args.still_time, creation_date=args.creation_date
            )
    else:
        mres = patch_mov_rebuild(
            args.mov, out_mov, asset_uuid, still_time_sec=args.still_time, creation_date=args.creation_date
        )

    vres = verify_livephoto_pair(out_jpg, out_mov)
    print(f"[OK] {out_jpg} + {out_mov}")
    print(f"     UUID: {asset_uuid}")
    print(f"     JPG : {jres}")
    print(f"     MOV : {mres}")
    print(f"     VER : {vres}")


if __name__ == "__main__":
    main()
