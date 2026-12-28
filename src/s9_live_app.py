#!/usr/bin/env python3
"""
s9_live_app.py — VividGate Lite (a-Shell mini 客户端 · v1.0-rc1)

Zero external Python dependencies (stdlib + iOS native PhotoKit via ctypes).
Runs inside free, open-source App Store app `a-Shell mini` (BSD 3-Clause):
  - Auto-discovers Panasonic LUMIX DC-S9 (:8989 server) on Hotspot & 5GHz AP
  - Exact Live Photo pairing: Centered-3 (Past+24MP+Future), Past-only, Future-only
  - Zero-reencode ffmpeg tail/head trim + Apple MakerNote & mebx still-image-time
  - Native iOS PHAssetCreationRequest (.photo + .pairedVideo) direct 24MP Live Photo save
  - Real-time GET /api/events SSE push auto-sync
  - Full-screen dark gallery UI inside a-Shell mini's built-in `internalbrowser`
"""
from __future__ import annotations

import argparse
import ctypes
import faulthandler
import hashlib
import http.client
import json
import os
import re
import runpy
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zlib
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional, Tuple

APP_VERSION = "1.0-rc1"
LOCAL_PORT = 8888
DEFAULT_UPDATE_URL = "https://vividgate.netlify.app/payload/client.dat"
BACKUP_UPDATE_URL = "https://xiaosuhuai.github.io/vividgate/payload/client.dat"
DOCS_DIR = os.path.expanduser("~/Documents")
STATE_PATH = os.path.join(DOCS_DIR, ".s9_live_state.json")
LOG_PATH = os.path.join(DOCS_DIR, ".vividgate_last.log")
FH_LOG_PATH = os.path.join(DOCS_DIR, ".vividgate_fh.log")
PROFILE_PATH = os.path.join(DOCS_DIR, ".profile")
AUTOSTART_LINE = "python3 ~/Documents/s9.py --autostart"
if not os.path.isdir(DOCS_DIR):
    STATE_PATH = os.path.join(tempfile.gettempdir(), "s9_live_state.json")
    LOG_PATH = os.path.join(tempfile.gettempdir(), "vividgate_last.log")
    FH_LOG_PATH = os.path.join(tempfile.gettempdir(), "vividgate_fh.log")
    PROFILE_PATH = os.path.join(tempfile.gettempdir(), "s9_live_profile_test")


def _compute_self_sha8() -> str:
    try:
        with open(os.path.abspath(__file__), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:8]
    except Exception:
        return "unknown"


BUILD_HASH = _compute_self_sha8()

KEY_CONTENT_ID = b"com.apple.quicktime.content.identifier"
KEY_LIVE_AUTO = b"com.apple.quicktime.live-photo.auto"
KEY_CREATION_DATE = b"com.apple.quicktime.creationdate"
KEY_STILL_IMAGE_TIME = b"com.apple.quicktime.still-image-time"
MEBX_SAMPLE_BYTES = struct.pack(">IIb", 9, 1, -1)


# ===========================================================================
# 1. Byte-Exact Apple Live Photo Packager (Zero-Reencode, iPhone Verified)
# ===========================================================================

def _make_box(box_type: bytes, payload: bytes) -> bytes:
    size = 8 + len(payload)
    if size <= 0xFFFFFFFF:
        return struct.pack(">I4s", size, box_type) + payload
    return struct.pack(">I4sQ", 1, box_type, size + 8) + payload


def _make_full_box(box_type: bytes, version: int, flags: int, payload: bytes) -> bytes:
    vf = ((version & 0xFF) << 24) | (flags & 0xFFFFFF)
    return _make_box(box_type, struct.pack(">I", vf) + payload)


def _parse_boxes_mem(buf: bytes, start: int = 0, end: Optional[int] = None) -> List[Tuple[bytes, int, int, int]]:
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
            raise ValueError(f"Malformed box {typ!r} at {pos}: sz={sz}")
        out.append((typ, pos, hdr, pos + sz))
        pos += sz
    return out


def _parse_top_boxes_file(f) -> List[Tuple[bytes, int, int, int]]:
    f.seek(0, os.SEEK_END)
    file_size = f.tell()
    out = []
    pos = 0
    while pos + 8 <= file_size:
        f.seek(pos)
        hb = f.read(8)
        if len(hb) < 8:
            break
        sz, typ = struct.unpack(">I4s", hb)
        hdr = 8
        if sz == 1:
            sz = struct.unpack(">Q", f.read(8))[0]
            hdr = 16
        elif sz == 0:
            sz = file_size - pos
        if sz < hdr or pos + sz > file_size:
            raise ValueError(f"Malformed top box {typ!r} at {pos}")
        out.append((typ, pos, hdr, pos + sz))
        pos += sz
    return out


def build_apple_makernote(asset_uuid: str) -> bytes:
    ub = asset_uuid.encode("ascii") + b"\x00"
    if len(ub) != 37:
        raise ValueError(f"Bad UUID: {asset_uuid}")
    return (
        b"Apple iOS\x00\x00\x01MM"
        + struct.pack(">H", 2)
        + struct.pack(">HHII", 0x0001, 9, 1, 17)
        + struct.pack(">HHII", 0x0011, 2, 37, 44)
        + struct.pack(">I", 0)
        + ub
    )


def patch_jpeg_inplace(jpg_path: str, asset_uuid: str) -> None:
    apple_mn = build_apple_makernote(asset_uuid)
    with open(jpg_path, "r+b") as f:
        head = f.read(131072)
        if len(head) < 4 or head[:2] != b"\xFF\xD8":
            raise ValueError("Not a JPEG")
        pos = 2
        exif_start = None
        exif_len = 0
        while pos + 4 <= len(head):
            if head[pos] != 0xFF:
                raise ValueError(f"Bad JPEG marker at {pos}")
            marker = head[pos + 1]
            if marker == 0xDA:
                break
            slen = struct.unpack_from(">H", head, pos + 2)[0]
            if marker == 0xE1 and head[pos + 4 : pos + 10] == b"Exif\x00\x00":
                exif_start = pos
                exif_len = slen
                break
            pos += 2 + slen
        if exif_start is None:
            raise ValueError("No APP1 Exif segment")
        tiff = exif_start + 10
        bo = head[tiff : tiff + 2]
        e = "<" if bo == b"II" else ">" if bo == b"MM" else None
        if not e:
            raise ValueError("Unknown TIFF byte order")
        ifd0 = struct.unpack_from(e + "I", head, tiff + 4)[0]
        n0 = struct.unpack_from(e + "H", head, tiff + ifd0)[0]
        exif_off = None
        for i in range(n0):
            tag, _, _, val = struct.unpack_from(e + "HHII", head, tiff + ifd0 + 2 + i * 12)
            if tag == 0x8769:
                exif_off = val
                break
        if exif_off is None:
            raise ValueError("No ExifIFD")
        ne = struct.unpack_from(e + "H", head, tiff + exif_off)[0]
        mn_pos = None
        mn_cnt = 0
        mn_val = 0
        for i in range(ne):
            eo = tiff + exif_off + 2 + i * 12
            tag, _, cnt, val = struct.unpack_from(e + "HHII", head, eo)
            if tag == 0x927C:
                mn_pos, mn_cnt, mn_val = eo, cnt, val
                break
        if mn_pos is None or mn_cnt < len(apple_mn):
            raise ValueError(f"MakerNote missing or too small ({mn_cnt}B)")
        mn_off = tiff + mn_val
        if mn_off + len(apple_mn) > exif_start + 2 + exif_len:
            raise ValueError("MakerNote out of APP1 bounds")
        f.seek(mn_off)
        f.write(apple_mn)
        f.seek(mn_pos)
        f.write(struct.pack(e + "HHII", 0x927C, 7, len(apple_mn), mn_val))
        f.flush()


def _build_qt_meta(
    existing_payload: Optional[bytes],
    asset_uuid: str,
    creation_date: Optional[str] = None,
) -> bytes:
    hdlr_box = None
    keys: List[bytes] = []
    ilst: Dict[int, bytes] = {}

    if existing_payload:
        cstart = 0
        if len(existing_payload) >= 8 and existing_payload[4:8] not in (b"hdlr", b"keys", b"ilst", b"free"):
            cstart = 4
        p_hdlr = None
        is_mdta = False
        p_keys: List[bytes] = []
        p_ilst: Dict[int, bytes] = {}
        try:
            for typ, bs, bh, be in _parse_boxes_mem(existing_payload, cstart, len(existing_payload)):
                body = existing_payload[bs + bh : be]
                if typ == b"hdlr":
                    p_hdlr = existing_payload[bs:be]
                    if len(body) >= 12 and body[8:12] == b"mdta":
                        is_mdta = True
                elif typ == b"keys" and len(body) >= 8:
                    cnt = struct.unpack_from(">I", body, 4)[0]
                    kp = 8
                    for _ in range(cnt):
                        if kp + 4 > len(body):
                            break
                        ksz = struct.unpack_from(">I", body, kp)[0]
                        if ksz < 8 or kp + ksz > len(body):
                            break
                        p_keys.append(body[kp : kp + ksz])
                        kp += ksz
                elif typ == b"ilst":
                    ip = 0
                    while ip + 8 <= len(body):
                        isz, idx = struct.unpack_from(">II", body, ip)
                        if isz < 8 or ip + isz > len(body):
                            break
                        p_ilst[idx] = body[ip + 8 : ip + isz]
                        ip += isz
            if is_mdta:
                hdlr_box, keys, ilst = p_hdlr, p_keys, p_ilst
        except Exception:
            pass

    if hdlr_box is None:
        hdlr_box = _make_box(b"hdlr", struct.pack(">I4s4sIII", 0, b"\x00\x00\x00\x00", b"mdta", 0, 0, 0) + b"\x00\x00")

    def upsert(kname: bytes, dtype: int, val: bytes) -> None:
        dbox = _make_box(b"data", struct.pack(">II", dtype, 0) + val)
        for i, k in enumerate(keys, start=1):
            if k[4:8] == b"mdta" and k[8:] == kname:
                ilst[i] = dbox
                return
        keys.append(struct.pack(">I4s", 8 + len(kname), b"mdta") + kname)
        ilst[len(keys)] = dbox

    upsert(KEY_LIVE_AUTO, 0x16, b"\x01")
    upsert(KEY_CONTENT_ID, 0x01, asset_uuid.encode("ascii"))
    if creation_date:
        upsert(KEY_CREATION_DATE, 0x01, creation_date.encode("ascii"))

    keys_box = _make_box(b"keys", struct.pack(">II", 0, len(keys)) + b"".join(keys))
    ilst_box = _make_box(
        b"ilst",
        b"".join(struct.pack(">II", 8 + len(ilst[i]), i) + ilst[i] for i in sorted(ilst)),
    )
    return _make_box(b"meta", hdlr_box + keys_box + ilst_box)


def _build_mebx_track(
    track_id: int,
    video_track_id: int,
    movie_ts: int,
    movie_dur: int,
    sample_offset: int,
    still_sec: float,
    ctime: int,
    mtime: int,
) -> bytes:
    meta_ts = 600
    one_tick = max(1, int(round(movie_ts / float(meta_ts))))
    still_off = int(round(still_sec * movie_ts))
    still_off = max(0, min(still_off, max(0, movie_dur - one_tick)))
    tkhd_dur = min(0xFFFFFFFF, still_off + one_tick)

    unity = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
    tkhd = _make_full_box(
        b"tkhd", 0, 0x00000F,
        struct.pack(">IIIIII", ctime & 0xFFFFFFFF, mtime & 0xFFFFFFFF, track_id, 0, tkhd_dur, 0)
        + struct.pack(">IIhhhh", 0, 0, 0, 0, 0, 0)
        + unity
        + struct.pack(">II", 0, 0),
    )
    if still_off > 0:
        elst_body = (
            struct.pack(">I", 2)
            + struct.pack(">IiI", still_off, -1, 0x00010000)
            + struct.pack(">IiI", one_tick, 0, 0x00010000)
        )
    else:
        elst_body = struct.pack(">I", 1) + struct.pack(">IiI", one_tick, 0, 0x00010000)
    edts = _make_box(b"edts", _make_full_box(b"elst", 0, 0, elst_body))
    tref = _make_box(b"tref", _make_box(b"cdsc", struct.pack(">I", video_track_id)))
    mdhd = _make_full_box(
        b"mdhd", 0, 0,
        struct.pack(">IIIIHH", ctime & 0xFFFFFFFF, mtime & 0xFFFFFFFF, meta_ts, 1, 0x55C4, 0),
    )
    hdlr_mdia = _make_full_box(
        b"hdlr", 0, 0,
        struct.pack(">4s4s4sII", b"mhlr", b"meta", b"appl", 1, 0) + b"\x13Core Media Metadata",
    )
    gmhd = _make_box(
        b"gmhd",
        _make_full_box(b"gmin", 0, 0, struct.pack(">HHHHHH", 0x0040, 0x8000, 0x8000, 0x8000, 0, 0)),
    )
    hdlr_minf = _make_full_box(
        b"hdlr", 0, 0,
        struct.pack(">4s4s4sII", b"dhlr", b"alis", b"appl", 0, 0) + b"\x17Core Media Data Handler",
    )
    dinf = _make_box(
        b"dinf",
        _make_full_box(b"dref", 0, 0, struct.pack(">I", 1) + _make_full_box(b"alis", 0, 1, b"")),
    )
    keyd = _make_box(b"keyd", b"mdta" + KEY_STILL_IMAGE_TIME)
    dtyp = _make_box(b"dtyp", struct.pack(">II", 0, 0x41))
    lkey1 = struct.pack(">II", 8 + len(keyd) + len(dtyp), 1) + keyd + dtyp
    mebx = _make_box(b"mebx", b"\x00" * 6 + struct.pack(">H", 1) + _make_box(b"keys", lkey1))
    stsd = _make_full_box(b"stsd", 0, 0, struct.pack(">I", 1) + mebx)
    stts = _make_full_box(b"stts", 0, 0, struct.pack(">III", 1, 1, 1))
    stsc = _make_full_box(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, 1, 1))
    stsz = _make_full_box(b"stsz", 0, 0, struct.pack(">II", len(MEBX_SAMPLE_BYTES), 1))
    if sample_offset <= 0xFFFFFFFF:
        coff = _make_full_box(b"stco", 0, 0, struct.pack(">II", 1, sample_offset))
    else:
        coff = _make_full_box(b"co64", 0, 0, struct.pack(">IQ", 1, sample_offset))
    stbl = _make_box(b"stbl", stsd + stts + stsc + stsz + coff)
    minf = _make_box(b"minf", gmhd + hdlr_minf + dinf + stbl)
    mdia = _make_box(b"mdia", mdhd + hdlr_mdia + minf)
    return _make_box(b"trak", tkhd + edts + tref + mdia)


def _read_mvhd(moov: bytes) -> Tuple[int, int, int, int, int, int]:
    for typ, bs, bh, _ in _parse_boxes_mem(moov, 8, len(moov)):
        if typ == b"mvhd":
            ver = moov[bs + bh]
            if ver == 0:
                ct, _, ts, dur = struct.unpack_from(">IIII", moov, bs + bh + 4)
                ntid = struct.unpack_from(">I", moov, bs + bh + 96)[0]
            else:
                ct, _, ts, dur = struct.unpack_from(">QQIQ", moov, bs + bh + 4)
                ntid = struct.unpack_from(">I", moov, bs + bh + 108)[0]
            return bs, bh, ts, dur, ntid, ct
    raise ValueError("mvhd missing")


def _find_video_tid(moov: bytes) -> int:
    for typ, bs, bh, be in _parse_boxes_mem(moov, 8, len(moov)):
        if typ != b"trak":
            continue
        tid = None
        is_v = False
        for t2, s2, h2, e2 in _parse_boxes_mem(moov, bs + bh, be):
            if t2 == b"tkhd":
                ver = moov[s2 + h2]
                tid = struct.unpack_from(">I", moov, s2 + h2 + (12 if ver == 0 else 20))[0]
            elif t2 == b"mdia":
                for t3, s3, h3, _ in _parse_boxes_mem(moov, s2 + h2, e2):
                    if t3 == b"hdlr" and moov[s3 + h3 + 8 : s3 + h3 + 12] == b"vide":
                        is_v = True
        if is_v and tid is not None:
            return tid
    return 1


def _shift_chunk_offsets(moov_buf: bytearray, delta: int) -> None:
    CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl"}

    def walk(s: int, e: int) -> None:
        for typ, bs, bh, be in _parse_boxes_mem(bytes(moov_buf), s, e):
            if typ in CONTAINERS:
                walk(bs + bh, be)
            elif typ == b"stco":
                cnt = struct.unpack_from(">I", moov_buf, bs + bh + 4)[0]
                for i in range(cnt):
                    p = bs + bh + 8 + i * 4
                    nv = struct.unpack_from(">I", moov_buf, p)[0] + delta
                    if nv < 0 or nv > 0xFFFFFFFF:
                        raise OverflowError("stco overflow")
                    struct.pack_into(">I", moov_buf, p, nv)
            elif typ == b"co64":
                cnt = struct.unpack_from(">I", moov_buf, bs + bh + 4)[0]
                for i in range(cnt):
                    p = bs + bh + 8 + i * 8
                    nv = struct.unpack_from(">Q", moov_buf, p)[0] + delta
                    struct.pack_into(">Q", moov_buf, p, nv)

    walk(8, len(moov_buf))


def get_mov_duration_sec(path: str) -> float:
    try:
        with open(path, "rb") as f:
            top = _parse_top_boxes_file(f)
            mb = next((b for b in top if b[0] == b"moov"), None)
            if not mb:
                return 0.0
            f.seek(mb[1])
            moov = f.read(mb[3] - mb[1])
        _, _, ts, dur, _, _ = _read_mvhd(moov)
        return (dur / float(ts)) if ts > 0 else 0.0
    except Exception:
        return 0.0


def build_live_mov(
    src_mov: str,
    dst_mov: str,
    asset_uuid: str,
    still_sec: float,
    creation_date: Optional[str] = None,
) -> float:
    with open(src_mov, "rb") as f:
        top = _parse_top_boxes_file(f)
        moov_b = next((b for b in top if b[0] == b"moov"), None)
        mdat_b = next((b for b in top if b[0] == b"mdat"), None)
        if not moov_b or not mdat_b:
            raise ValueError("Source video missing moov/mdat")
        f.seek(moov_b[1])
        moov_raw = f.read(moov_b[3] - moov_b[1])

    ftyp = _make_box(b"ftyp", b"qt  \x00\x00\x00\x00qt  ")
    wide = _make_box(b"wide", b"")

    mdat_data_s = mdat_b[1] + mdat_b[2]
    mdat_data_len = mdat_b[3] - mdat_data_s
    new_mdat_len = mdat_data_len + len(MEBX_SAMPLE_BYTES)
    new_mdat_hdr = 8 if (8 + new_mdat_len) <= 0xFFFFFFFF else 16
    new_mdat_data_s = len(ftyp) + len(wide) + new_mdat_hdr
    sample_off = new_mdat_data_s + mdat_data_len
    delta = new_mdat_data_s - mdat_data_s

    children = _parse_boxes_mem(moov_raw, 8, len(moov_raw))
    _, _, ts, dur, ntid, ctime = _read_mvhd(moov_raw)
    vid_tid = _find_video_tid(moov_raw)
    dur_sec = (dur / float(ts)) if ts > 0 else 3.0
    safe_still = max(0.0, min(still_sec, max(0.0, dur_sec - 0.06)))

    old_meta = None
    kept = []
    for typ, bs, bh, be in children:
        if typ == b"meta":
            old_meta = moov_raw[bs + bh : be]
        else:
            kept.append(moov_raw[bs:be])

    new_meta = _build_qt_meta(old_meta, asset_uuid, creation_date=creation_date)
    mebx = _build_mebx_track(ntid, vid_tid, ts, dur, sample_off, safe_still, ctime, ctime)

    base = bytearray(_make_box(b"moov", b"".join(kept)))
    ms2, mh2, *_ = _read_mvhd(bytes(base))
    ver = base[ms2 + mh2]
    struct.pack_into(">I", base, ms2 + mh2 + (96 if ver == 0 else 108), ntid + 1)
    _shift_chunk_offsets(base, delta)
    final_moov = _make_box(b"moov", bytes(base[8:]) + mebx + new_meta)

    with open(src_mov, "rb") as src, open(dst_mov, "wb") as dst:
        dst.write(ftyp)
        dst.write(wide)
        if new_mdat_hdr == 8:
            dst.write(struct.pack(">I4s", 8 + new_mdat_len, b"mdat"))
        else:
            dst.write(struct.pack(">I4sQ", 1, b"mdat", 16 + new_mdat_len))
        src.seek(mdat_data_s)
        rem = mdat_data_len
        while rem > 0:
            chunk = src.read(min(1 << 20, rem))
            if not chunk:
                break
            dst.write(chunk)
            rem -= len(chunk)
        dst.write(MEBX_SAMPLE_BYTES)
        dst.write(final_moov)

    return dur_sec


# ===========================================================================
# 2. Pure-Python Zero-Subprocess MP4/MOV GOP Trimmer (Zero Crash on iOS!)
# ===========================================================================

_FFMPEG_CACHE: Optional[str] = None
_FFMPEG_CHECKED = False


def is_ios_ashell() -> bool:
    return sys.platform in ("ios", "darwin") and "/Containers/Data/Application/" in os.path.expanduser("~")


def _safe_cleanup_dir(dirpath: str) -> None:
    """Flat, zero-dir_fd, zero-scandir(fd) temp cleanup (avoids Python 3.13 shutil.rmtree GIL hang on iOS a-Shell mini)."""
    if not dirpath:
        return
    try:
        names = os.listdir(dirpath)
    except Exception:
        return
    for name in names:
        p = os.path.join(dirpath, name)
        try:
            if os.path.isdir(p) and not os.path.islink(p):
                _safe_cleanup_dir(p)
            else:
                os.unlink(p)
        except Exception:
            pass
    try:
        os.rmdir(dirpath)
    except Exception:
        pass


def get_ffmpeg_cmd() -> Optional[str]:
    global _FFMPEG_CACHE, _FFMPEG_CHECKED
    if _FFMPEG_CHECKED:
        return _FFMPEG_CACHE
    _FFMPEG_CHECKED = True
    # NEVER invoke in-process ios_system ffmpeg via subprocess inside a-Shell mini (causes native thread freezes/crashes).
    # Pure-Python GOP trimmer handles all S9 H.264/HEVC MP4 & MOV clips cleanly in ~20ms with zero subprocesses!
    if is_ios_ashell():
        _FFMPEG_CACHE = None
        return None
    w = shutil.which("ffmpeg")
    if w:
        _FFMPEG_CACHE = w
        return _FFMPEG_CACHE
    _FFMPEG_CACHE = None
    return None


def _rle_encode_u32(vals: List[int]) -> bytes:
    if not vals:
        return struct.pack(">I", 0)
    runs: List[Tuple[int, int]] = []
    cur = vals[0]
    cnt = 1
    for v in vals[1:]:
        if v == cur:
            cnt += 1
        else:
            runs.append((cnt, cur))
            cur = v
            cnt = 1
    runs.append((cnt, cur))
    return struct.pack(">I", len(runs)) + b"".join(struct.pack(">II", c, v) for c, v in runs)


def _rle_encode_ctts(ver: int, vals: List[int]) -> bytes:
    if not vals:
        return struct.pack(">I", 0)
    fmt = ">Ii" if ver == 1 else ">II"
    runs: List[Tuple[int, int]] = []
    cur = vals[0]
    cnt = 1
    for v in vals[1:]:
        if v == cur:
            cnt += 1
        else:
            runs.append((cnt, cur))
            cur = v
            cnt = 1
    runs.append((cnt, cur))
    return struct.pack(">I", len(runs)) + b"".join(struct.pack(fmt, c, v) for c, v in runs)


def _parse_trak_for_trim(trak_bytes: bytes) -> Optional[Dict[str, Any]]:
    tkhd_raw = None
    mdhd_raw = None
    hdlr_type = None
    minf_boxes: Dict[bytes, bytes] = {}
    stbl_boxes: Dict[bytes, bytes] = {}
    for typ, bs, bh, be in _parse_boxes_mem(trak_bytes, 8, len(trak_bytes)):
        if typ == b"tkhd":
            tkhd_raw = trak_bytes[bs:be]
        elif typ == b"mdia":
            for t2, s2, h2, e2 in _parse_boxes_mem(trak_bytes, bs + bh, be):
                if t2 == b"mdhd":
                    mdhd_raw = trak_bytes[s2:e2]
                elif t2 == b"hdlr":
                    hdlr_type = trak_bytes[s2 + h2 + 8 : s2 + h2 + 12]
                    minf_boxes[b"mdia_hdlr"] = trak_bytes[s2:e2]
                elif t2 == b"minf":
                    for t3, s3, h3, e3 in _parse_boxes_mem(trak_bytes, s2 + h2, e2):
                        if t3 == b"stbl":
                            for t4, s4, h4, e4 in _parse_boxes_mem(trak_bytes, s3 + h3, e3):
                                stbl_boxes[t4] = trak_bytes[s4:e4]
                        else:
                            minf_boxes[t3] = trak_bytes[s3:e3]
    if hdlr_type not in (b"vide", b"soun") or not tkhd_raw or not mdhd_raw:
        return None
    if b"stsd" not in stbl_boxes or b"stts" not in stbl_boxes or b"stsc" not in stbl_boxes or b"stsz" not in stbl_boxes:
        return None
    if b"stco" not in stbl_boxes and b"co64" not in stbl_boxes:
        return None

    mver = mdhd_raw[8]
    if mver == 0:
        mts, mdur = struct.unpack_from(">II", mdhd_raw, 20)
    else:
        mts, mdur = struct.unpack_from(">IQ", mdhd_raw, 28)
    if mts == 0:
        return None

    # Parse stts
    stts_b = stbl_boxes[b"stts"]
    stts_cnt = struct.unpack_from(">I", stts_b, 12)[0]
    stts = [struct.unpack_from(">II", stts_b, 16 + i * 8) for i in range(stts_cnt)]

    # Parse stsc
    stsc_b = stbl_boxes[b"stsc"]
    stsc_cnt = struct.unpack_from(">I", stsc_b, 12)[0]
    stsc = [struct.unpack_from(">III", stsc_b, 16 + i * 12) for i in range(stsc_cnt)]

    # Parse stsz
    stsz_b = stbl_boxes[b"stsz"]
    sample_size, sample_count = struct.unpack_from(">II", stsz_b, 12)
    sizes = (
        [struct.unpack_from(">I", stsz_b, 20 + i * 4)[0] for i in range(sample_count)]
        if sample_size == 0
        else []
    )

    # Parse stco / co64
    if b"co64" in stbl_boxes:
        cb = stbl_boxes[b"co64"]
        cc = struct.unpack_from(">I", cb, 12)[0]
        chunk_offs = [struct.unpack_from(">Q", cb, 16 + i * 8)[0] for i in range(cc)]
    else:
        cb = stbl_boxes[b"stco"]
        cc = struct.unpack_from(">I", cb, 12)[0]
        chunk_offs = [struct.unpack_from(">I", cb, 16 + i * 4)[0] for i in range(cc)]

    # Parse optional stss (1-based -> 0-based)
    stss: Optional[List[int]] = None
    if b"stss" in stbl_boxes:
        sb = stbl_boxes[b"stss"]
        sc_k = struct.unpack_from(">I", sb, 12)[0]
        stss = [struct.unpack_from(">I", sb, 16 + i * 4)[0] - 1 for i in range(sc_k)]

    # Parse optional ctts
    ctts_ver = 0
    ctts: Optional[List[Tuple[int, int]]] = None
    if b"ctts" in stbl_boxes:
        ctb = stbl_boxes[b"ctts"]
        ctts_ver = ctb[8]
        ctc = struct.unpack_from(">I", ctb, 12)[0]
        fmt = ">Ii" if ctts_ver == 1 else ">II"
        ctts = [struct.unpack_from(fmt, ctb, 16 + i * 8) for i in range(ctc)]

    # Expand per-chunk sample counts from stsc
    nchunks = len(chunk_offs)
    chunk_spcs: List[int] = [0] * nchunks
    for idx, (fc, spc, _sdi) in enumerate(stsc):
        nxt_fc = stsc[idx + 1][0] if idx + 1 < len(stsc) else (nchunks + 1)
        for ci in range(max(0, fc - 1), min(nchunks, nxt_fc - 1)):
            chunk_spcs[ci] = spc

    return {
        "kind": hdlr_type,
        "tkhd": tkhd_raw,
        "mdhd": mdhd_raw,
        "ts": mts,
        "dur": mdur,
        "minf_boxes": minf_boxes,
        "stsd": stbl_boxes[b"stsd"],
        "stts": stts,
        "stss": stss,
        "ctts_ver": ctts_ver,
        "ctts": ctts,
        "sample_size": sample_size,
        "sample_count": sample_count,
        "sizes": sizes,
        "chunk_offs": chunk_offs,
        "chunk_spcs": chunk_spcs,
    }


def _merge_spans(spans: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    if not spans:
        return []
    out = [spans[0]]
    for off, ln in spans[1:]:
        po, pl = out[-1]
        if po + pl == off:
            out[-1] = (po, pl + ln)
        else:
            out.append((off, ln))
    return out


def _build_trimmed_trak(
    tr: Dict[str, Any],
    movie_ts: int,
    new_tid: int,
    data_off: int,
    kept_dur_media: int,
    stts_payload: bytes,
    ctts_box: bytes,
    stss_box: bytes,
    stsz_payload: bytes,
    kept_samples: int,
    elst_media_time: int,
) -> bytes:
    # Patch tkhd track_id and duration (movie timescale)
    tk = bytearray(tr["tkhd"])
    tver = tk[8]
    tk_dur = max(1, int(round(kept_dur_media * float(movie_ts) / float(tr["ts"]))))
    if tver == 0:
        struct.pack_into(">I", tk, 20, new_tid)
        struct.pack_into(">I", tk, 28, min(0xFFFFFFFF, tk_dur))
    else:
        struct.pack_into(">I", tk, 28, new_tid)
        struct.pack_into(">Q", tk, 36, tk_dur)

    # Patch mdhd duration (media timescale)
    md = bytearray(tr["mdhd"])
    mver = md[8]
    if mver == 0:
        struct.pack_into(">I", md, 24, min(0xFFFFFFFF, kept_dur_media))
    else:
        struct.pack_into(">Q", md, 32, kept_dur_media)

    elst_box = _make_full_box(
        b"elst", 0, 0,
        struct.pack(">IIiI", 1, min(0xFFFFFFFF, tk_dur), elst_media_time, 0x00010000),
    )
    edts_box = _make_box(b"edts", elst_box)

    stsc_box = _make_full_box(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, kept_samples, 1))
    if data_off <= 0xFFFFFFFF:
        coff_box = _make_full_box(b"stco", 0, 0, struct.pack(">II", 1, data_off))
    else:
        coff_box = _make_full_box(b"co64", 0, 0, struct.pack(">IQ", 1, data_off))

    stbl_inner = (
        tr["stsd"]
        + _make_full_box(b"stts", 0, 0, stts_payload)
        + ctts_box
        + stss_box
        + stsc_box
        + _make_full_box(b"stsz", 0, 0, stsz_payload)
        + coff_box
    )
    stbl_box = _make_box(b"stbl", stbl_inner)

    mb = tr["minf_boxes"]
    minf_inner = b""
    for k in (b"vmhd", b"smhd", b"hdlr", b"dinf"):
        if k in mb:
            minf_inner += mb[k]
    minf_box = _make_box(b"minf", minf_inner + stbl_box)
    mdia_box = _make_box(b"mdia", bytes(md) + mb[b"mdia_hdlr"] + minf_box)
    return _make_box(b"trak", bytes(tk) + edts_box + mdia_box)


def trim_mov_pure_python(
    src_mov: str,
    dst_mov: str,
    keep_tail_sec: Optional[float] = None,
    keep_head_sec: Optional[float] = None,
    asset_uuid: Optional[str] = None,
    creation_date: Optional[str] = None,
) -> Optional[float]:
    """
    100% pure-Python zero-reencode MP4/MOV GOP trimmer (supports H.264/HEVC + AAC/LPCM, ctts B-frames, stco/co64).
    When asset_uuid is given, fuses Apple Live Photo mebx + meta into ONE SINGLE PASS (50% less disk I/O!).
    Returns trimmed duration in seconds, or None if no trimming needed or unsupported layout.
    """
    try:
        with open(src_mov, "rb") as f:
            top = _parse_top_boxes_file(f)
            moov_b = next((b for b in top if b[0] == b"moov"), None)
            if not moov_b:
                return None
            f.seek(moov_b[1])
            moov_raw = f.read(moov_b[3] - moov_b[1])

        _, _, movie_ts, _, _, ctime = _read_mvhd(moov_raw)
        if movie_ts <= 0:
            return None

        v_tr = None
        a_tr = None
        for typ, bs, bh, be in _parse_boxes_mem(moov_raw, 8, len(moov_raw)):
            if typ != b"trak":
                continue
            tr = _parse_trak_for_trim(moov_raw[bs:be])
            if not tr:
                continue
            if tr["kind"] == b"vide" and v_tr is None:
                v_tr = tr
            elif tr["kind"] == b"soun" and a_tr is None:
                a_tr = tr
        if not v_tr or v_tr["sample_size"] != 0 or v_tr["sample_count"] < 2:
            return None

        # Expand video sample durations, DTS, offsets, and optional ctts
        nv = v_tr["sample_count"]
        v_durs: List[int] = []
        for c, d in v_tr["stts"]:
            v_durs.extend([d] * c)
        if len(v_durs) < nv:
            return None
        v_durs = v_durs[:nv]

        v_dts = [0] * (nv + 1)
        acc = 0
        for i, d in enumerate(v_durs):
            acc += d
            v_dts[i + 1] = acc
        v_ts = v_tr["ts"]
        v_tot_sec = acc / float(v_ts)

        v_offs: List[int] = []
        si = 0
        for coff, spc in zip(v_tr["chunk_offs"], v_tr["chunk_spcs"]):
            o = coff
            for _ in range(spc):
                if si >= nv:
                    break
                v_offs.append(o)
                o += v_tr["sizes"][si]
                si += 1
        if len(v_offs) != nv:
            return None

        v_ctos: Optional[List[int]] = None
        if v_tr["ctts"] is not None:
            v_ctos = []
            for c, off in v_tr["ctts"]:
                v_ctos.extend([off] * c)
            if len(v_ctos) < nv:
                return None
            v_ctos = v_ctos[:nv]

        syncs = v_tr["stss"] if v_tr["stss"] else list(range(nv))
        if not syncs:
            return None

        # Pick IDR-aligned slice [v_s, v_e)
        if keep_tail_sec is not None:
            t_cut = max(0.0, v_tot_sec - keep_tail_sec)
            v_s = 0
            for k in syncs:
                if 0 <= k < nv and (v_dts[k] / float(v_ts)) <= t_cut + 0.02:
                    v_s = k
                else:
                    break
            v_e = nv
            if v_s == 0:
                return None  # Already short enough (starts at frame 0)
        elif keep_head_sec is not None:
            v_s = 0
            v_e = nv
            for k in syncs:
                if k > 0 and (v_dts[k] / float(v_ts)) >= keep_head_sec:
                    v_e = k
                    break
            if v_e >= nv:
                return None  # Already short enough
        else:
            return None

        if v_e <= v_s:
            return None

        t_start_sec = v_dts[v_s] / float(v_ts)
        t_end_sec = v_dts[v_e] / float(v_ts)
        v_kept_dur = v_dts[v_e] - v_dts[v_s]
        v_spans = _merge_spans([(v_offs[i], v_tr["sizes"][i]) for i in range(v_s, v_e)])
        v_bytes = sum(ln for _, ln in v_spans)

        # Slice optional audio track to match [t_start_sec, t_end_sec)
        a_plan = None
        a_bytes = 0
        if a_tr is not None:
            a_ts = a_tr["ts"]
            if a_tr["sample_size"] > 0 and len(a_tr["stts"]) == 1:
                # LPCM constant-size samples: chunk-level exact slicing!
                ss = a_tr["sample_size"]
                a_delta = a_tr["stts"][0][1]
                sc_a = a_tr["sample_count"]
                s0 = max(0, min(sc_a, int(round(t_start_sec * a_ts / float(max(1, a_delta))))))
                s1 = max(s0, min(sc_a, int(round(t_end_sec * a_ts / float(max(1, a_delta))))))
                if s1 > s0:
                    a_spans_raw: List[Tuple[int, int]] = []
                    cur_s = 0
                    for coff, spc in zip(a_tr["chunk_offs"], a_tr["chunk_spcs"]):
                        c_end = cur_s + spc
                        if c_end > s0 and cur_s < s1:
                            ov0 = max(cur_s, s0)
                            ov1 = min(c_end, s1)
                            a_spans_raw.append((coff + (ov0 - cur_s) * ss, (ov1 - ov0) * ss))
                        cur_s = c_end
                    a_spans = _merge_spans(a_spans_raw)
                    kept_a = s1 - s0
                    a_bytes = sum(ln for _, ln in a_spans)
                    if a_bytes == kept_a * ss:
                        a_plan = {
                            "spans": a_spans,
                            "kept_samples": kept_a,
                            "kept_dur": kept_a * a_delta,
                            "stts": struct.pack(">III", 1, kept_a, a_delta),
                            "stsz": struct.pack(">II", ss, kept_a),
                        }
            elif a_tr["sample_size"] == 0 and a_tr["sample_count"] > 0:
                # AAC variable-size audio frames
                na = a_tr["sample_count"]
                a_durs: List[int] = []
                for c, d in a_tr["stts"]:
                    a_durs.extend([d] * c)
                if len(a_durs) >= na:
                    a_durs = a_durs[:na]
                    a_dts = [0] * (na + 1)
                    aa = 0
                    for i, d in enumerate(a_durs):
                        aa += d
                        a_dts[i + 1] = aa
                    a_offs: List[int] = []
                    si = 0
                    for coff, spc in zip(a_tr["chunk_offs"], a_tr["chunk_spcs"]):
                        o = coff
                        for _ in range(spc):
                            if si >= na:
                                break
                            a_offs.append(o)
                            o += a_tr["sizes"][si]
                            si += 1
                    if len(a_offs) == na:
                        a_s = 0
                        for i in range(na):
                            if a_dts[i] / float(a_ts) >= t_start_sec - 0.015:
                                a_s = i
                                break
                        a_e = na
                        for i in range(a_s + 1, na):
                            if a_dts[i] / float(a_ts) >= t_end_sec + 0.015:
                                a_e = i
                                break
                        if a_e > a_s:
                            a_spans = _merge_spans([(a_offs[i], a_tr["sizes"][i]) for i in range(a_s, a_e)])
                            a_bytes = sum(ln for _, ln in a_spans)
                            kept_a = a_e - a_s
                            a_plan = {
                                "spans": a_spans,
                                "kept_samples": kept_a,
                                "kept_dur": a_dts[a_e] - a_dts[a_s],
                                "stts": _rle_encode_u32(a_durs[a_s:a_e]),
                                "stsz": struct.pack(">II", 0, kept_a) + b"".join(struct.pack(">I", sz) for sz in a_tr["sizes"][a_s:a_e]),
                            }

        ftyp = _make_box(b"ftyp", b"qt  \x00\x00\x00\x00qt  ")
        wide = _make_box(b"wide", b"")
        mebx_len = len(MEBX_SAMPLE_BYTES) if asset_uuid else 0
        mdat_payload_len = v_bytes + a_bytes + mebx_len
        mdat_hdr_len = 8 if (8 + mdat_payload_len) <= 0xFFFFFFFF else 16
        v_data_off = len(ftyp) + len(wide) + mdat_hdr_len
        a_data_off = v_data_off + v_bytes
        mebx_off = a_data_off + a_bytes

        # Build rebuilt video & audio traks
        v_ctts_box = b""
        v_elst_mt = 0
        if v_ctos is not None:
            v_ctts_box = _make_full_box(b"ctts", v_tr["ctts_ver"], 0, _rle_encode_ctts(v_tr["ctts_ver"], v_ctos[v_s:v_e]))
            v_elst_mt = max(0, v_ctos[v_s])
        v_syncs_new = [k - v_s + 1 for k in syncs if v_s <= k < v_e]
        v_stss_box = (
            _make_full_box(b"stss", 0, 0, struct.pack(">I", len(v_syncs_new)) + b"".join(struct.pack(">I", k) for k in v_syncs_new))
            if v_tr["stss"] is not None
            else b""
        )
        v_kept_n = v_e - v_s
        v_stsz = struct.pack(">II", 0, v_kept_n) + b"".join(struct.pack(">I", sz) for sz in v_tr["sizes"][v_s:v_e])
        v_trak = _build_trimmed_trak(
            v_tr, movie_ts, 1, v_data_off, v_kept_dur,
            _rle_encode_u32(v_durs[v_s:v_e]), v_ctts_box, v_stss_box, v_stsz, v_kept_n, v_elst_mt,
        )

        traks = v_trak
        next_tid = 2
        if a_plan is not None and a_tr is not None:
            traks += _build_trimmed_trak(
                a_tr, movie_ts, 2, a_data_off, a_plan["kept_dur"],
                a_plan["stts"], b"", b"", a_plan["stsz"], a_plan["kept_samples"], 0,
            )
            next_tid = 3

        new_movie_dur = max(1, int(round(v_kept_dur * float(movie_ts) / float(v_ts))))
        kept_sec = v_kept_dur / float(v_ts)
        extra_moov = b""
        if asset_uuid:
            safe_still = max(0.0, kept_sec - 0.08) if keep_tail_sec is not None else 0.0
            mebx_trak = _build_mebx_track(next_tid, 1, movie_ts, new_movie_dur, mebx_off, safe_still, ctime, ctime)
            new_meta = _build_qt_meta(None, asset_uuid, creation_date=creation_date)
            next_tid += 1
            extra_moov = mebx_trak + new_meta

        unity = struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)
        mvhd_body = (
            struct.pack(">IIII", ctime & 0xFFFFFFFF, ctime & 0xFFFFFFFF, movie_ts, min(0xFFFFFFFF, new_movie_dur))
            + struct.pack(">IH", 0x00010000, 0x0100)
            + b"\x00" * 10
            + unity
            + b"\x00" * 24
            + struct.pack(">I", next_tid)
        )
        mvhd_box = _make_full_box(b"mvhd", 0, 0, mvhd_body)
        moov_box = _make_box(b"moov", mvhd_box + traks + extra_moov)

        def _copy_spans(src_f, dst_f, spans):
            for off, ln in spans:
                src_f.seek(off)
                rem = ln
                while rem > 0:
                    buf = src_f.read(min(1 << 20, rem))
                    if not buf:
                        raise IOError("Unexpected EOF during pure-Python trim")
                    dst_f.write(buf)
                    rem -= len(buf)

        with open(src_mov, "rb") as sf, open(dst_mov, "wb") as df:
            df.write(ftyp)
            df.write(wide)
            if mdat_hdr_len == 8:
                df.write(struct.pack(">I4s", 8 + mdat_payload_len, b"mdat"))
            else:
                df.write(struct.pack(">I4sQ", 1, b"mdat", 16 + mdat_payload_len))
            _copy_spans(sf, df, v_spans)
            if a_plan is not None:
                _copy_spans(sf, df, a_plan["spans"])
            if asset_uuid:
                df.write(MEBX_SAMPLE_BYTES)
            df.write(moov_box)

        return kept_sec
    except Exception:
        return None


def _autostart_line() -> str:
    try:
        p = os.path.abspath(__file__)
        if p.startswith(DOCS_DIR):
            rel = os.path.relpath(p, DOCS_DIR).replace("\\", "/")
            return f"python3 ~/Documents/{rel} --autostart"
    except Exception:
        pass
    return AUTOSTART_LINE


def is_autostart_enabled(profile_path: str = PROFILE_PATH) -> bool:
    try:
        with open(profile_path, "r", encoding="utf-8") as f:
            return any(("s9.py" in line or ".s9_lite.py" in line or ".vividgate_lite.py" in line) and not line.strip().startswith("#") for line in f)
    except Exception:
        return False


def set_autostart_enabled(enable: bool, profile_path: str = PROFILE_PATH) -> bool:
    lines: List[str] = []
    try:
        with open(profile_path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    cleaned = [ln for ln in lines if ("s9.py" not in ln and ".s9_lite.py" not in ln and ".vividgate_lite.py" not in ln)]
    if enable:
        cleaned.append(_autostart_line())
    os.makedirs(os.path.dirname(profile_path), exist_ok=True)
    with open(profile_path, "w", encoding="utf-8") as f:
        f.write("\n".join(cleaned) + ("\n" if cleaned else ""))
    return is_autostart_enabled(profile_path)


def trim_or_stitch_clips(
    past_path: Optional[str],
    future_path: Optional[str],
    work_dir: str,
    past_max: float = 3.0,
    centered_half: float = 1.5,
    future_max: float = 3.0,
    log_fn=None,
) -> Tuple[str, float]:
    """
    Returns (mov_path, still_time_sec).
    Uses 100% pure-Python zero-reencode GOP trimmer first (ZERO subprocess/ffmpeg crashes on iOS a-Shell mini!);
    only uses desktop ffmpeg for Centered-3 two-file concat when running outside iOS.
    """
    ffmpeg = get_ffmpeg_cmd()

    def _run_ff(cmd: List[str]) -> bool:
        try:
            full_cmd = [cmd[0], "-nostdin", "-loglevel", "error"] + cmd[1:]
            r = subprocess.run(
                full_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=25,
            )
            return r.returncode == 0
        except Exception:
            return False

    # Case 1: Centered-3 (Past + 24MP Still + Future)
    if past_path and future_path:
        if ffmpeg:
            p_trim = os.path.join(work_dir, "p_trim.mov")
            f_trim = os.path.join(work_dir, "f_trim.mov")
            lst = os.path.join(work_dir, "concat.txt")
            out = os.path.join(work_dir, "stitched.mov")
            ok_p = _run_ff([ffmpeg, "-y", "-sseof", f"-{centered_half:.2f}", "-i", past_path, "-c", "copy", "-map", "0:v:0", "-map", "0:a?", "-f", "mov", p_trim])
            ok_f = _run_ff([ffmpeg, "-y", "-i", future_path, "-t", f"{centered_half:.2f}", "-c", "copy", "-map", "0:v:0", "-map", "0:a?", "-f", "mov", f_trim])
            if ok_p and ok_f and os.path.exists(p_trim) and os.path.exists(f_trim):
                p_dur = get_mov_duration_sec(p_trim)
                with open(lst, "w", encoding="utf-8") as lf:
                    lf.write(f"file '{p_trim}'\nfile '{f_trim}'\n")
                if _run_ff([ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", "-f", "mov", out]) and os.path.exists(out):
                    if log_fn:
                        log_fn(f"居中裁剪拼合完成 (前 {p_dur:.2f}s + 后)")
                    return out, max(0.0, p_dur)
        # On iOS (zero-subprocess safe mode): trim past clip in pure Python
        out_p = os.path.join(work_dir, "past_trim.mov")
        td = trim_mov_pure_python(past_path, out_p, keep_tail_sec=past_max)
        if td and td > 0.3 and os.path.exists(out_p):
            return out_p, max(0.0, td - 0.08)
        d = get_mov_duration_sec(past_path)
        return past_path, max(0.0, d - 0.08)

    # Case 2: Past-only (Mode B/C: take last ~3.0s before shutter in 100% pure Python, zero ffmpeg!)
    if past_path:
        raw_dur = get_mov_duration_sec(past_path)
        if raw_dur > past_max + 0.4:
            out = os.path.join(work_dir, "past_trim.mov")
            td = trim_mov_pure_python(past_path, out, keep_tail_sec=past_max)
            if td and td > 0.3 and os.path.exists(out):
                if log_fn:
                    log_fn(f"✂️ 纯Py裁剪快门前 {td:.2f}s (原长 {raw_dur:.1f}s)")
                return out, max(0.0, td - 0.08)
        return past_path, max(0.0, raw_dur - 0.08)

    # Case 3: Future-only (Mode A: take first ~3.0s after shutter in 100% pure Python, zero ffmpeg!)
    assert future_path is not None
    raw_dur = get_mov_duration_sec(future_path)
    if raw_dur > future_max + 0.5:
        out = os.path.join(work_dir, "fut_trim.mov")
        td = trim_mov_pure_python(future_path, out, keep_head_sec=future_max)
        if td and td > 0.3 and os.path.exists(out):
            if log_fn:
                log_fn(f"✂️ 纯Py裁剪拍后 {td:.2f}s (原长 {raw_dur:.1f}s)")
            return out, 0.0
    return future_path, 0.0


# ===========================================================================
# 3. Native iOS PhotoKit Saver via Pure ctypes (Real-iPhone Verified!)
# ===========================================================================

class _BlockDesc(ctypes.Structure):
    _fields_ = [("reserved", ctypes.c_ulong), ("size", ctypes.c_ulong)]


class _BlockLit(ctypes.Structure):
    _fields_ = [
        ("isa", ctypes.c_void_p),
        ("flags", ctypes.c_int),
        ("reserved", ctypes.c_int),
        ("invoke", ctypes.c_void_p),
        ("descriptor", ctypes.POINTER(_BlockDesc)),
    ]


class IOSPhotoSaver:
    """Thread-safe native PhotoKit bridge for a-Shell mini (mocks cleanly on desktop)."""

    def __init__(self, mock: bool = False):
        self.lock = threading.Lock()
        self.keepalive: List[Any] = []
        # Note: Python 3.13+ on iOS (PEP 730) sets sys.platform == "ios" (older builds used "darwin"),
        # and /usr/lib/libobjc.A.dylib is in dyld shared cache (os.path.exists is False).
        self.mock = bool(mock or sys.platform not in ("ios", "darwin"))
        self.init_error: Optional[str] = None
        self._ready = False
        if not self.mock:
            try:
                self._init_runtime()
            except Exception as e:
                self.init_error = str(e)
                if not is_ios_ashell():
                    self.mock = True

    def _init_runtime(self) -> None:
        self.libobjc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        self.libsystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        for fw in (
            "/System/Library/Frameworks/Foundation.framework/Foundation",
            "/System/Library/Frameworks/Photos.framework/Photos",
        ):
            try:
                ctypes.CDLL(fw)
            except Exception:
                pass

        self.objc_getClass = self.libobjc.objc_getClass
        self.objc_getClass.argtypes = [ctypes.c_char_p]
        self.objc_getClass.restype = ctypes.c_void_p

        self.sel_reg = self.libobjc.sel_registerName
        self.sel_reg.argtypes = [ctypes.c_char_p]
        self.sel_reg.restype = ctypes.c_void_p

        self.objc_retain = self.libobjc.objc_retain
        self.objc_retain.argtypes = [ctypes.c_void_p]
        self.objc_retain.restype = ctypes.c_void_p

        self.objc_release = self.libobjc.objc_release
        self.objc_release.argtypes = [ctypes.c_void_p]
        self.objc_release.restype = None

        self.pool_push = self.libobjc.objc_autoreleasePoolPush
        self.pool_push.argtypes = []
        self.pool_push.restype = ctypes.c_void_p

        self.pool_pop = self.libobjc.objc_autoreleasePoolPop
        self.pool_pop.argtypes = [ctypes.c_void_p]
        self.pool_pop.restype = None

        self._msg_ptr = ctypes.cast(self.libobjc.objc_msgSend, ctypes.c_void_p).value
        gb_sym = ctypes.c_void_p.in_dll(self.libsystem, "_NSConcreteGlobalBlock")
        self.gb_isa = ctypes.addressof(gb_sym)

        self.NSString = self.objc_getClass(b"NSString")
        self.NSURL = self.objc_getClass(b"NSURL")
        self.NSDate = self.objc_getClass(b"NSDate")
        self.NSThread = self.objc_getClass(b"NSThread")
        self.PHPhotoLibrary = self.objc_getClass(b"PHPhotoLibrary")
        self.PHAssetCreationRequest = self.objc_getClass(b"PHAssetCreationRequest")
        if not self.PHPhotoLibrary or not self.PHAssetCreationRequest:
            raise RuntimeError("Photos.framework unavailable")

        self.sel_str = self.sel_reg(b"stringWithUTF8String:")
        self.sel_fileURL = self.sel_reg(b"fileURLWithPath:")
        self.sel_dateTs = self.sel_reg(b"dateWithTimeIntervalSince1970:")
        self.sel_setCDate = self.sel_reg(b"setCreationDate:")
        self.sel_isMain = self.sel_reg(b"isMainThread")
        self.sel_utf8 = self.sel_reg(b"UTF8String")
        self.sel_desc = self.sel_reg(b"localizedDescription")
        self.sel_authStatus = self.sel_reg(b"authorizationStatusForAccessLevel:")
        self.sel_reqAuth = self.sel_reg(b"requestAuthorizationForAccessLevel:handler:")
        self.sel_shared = self.sel_reg(b"sharedPhotoLibrary")
        self.sel_performWait = self.sel_reg(b"performChangesAndWait:error:")
        self.sel_performAsync = self.sel_reg(b"performChanges:completionHandler:")
        self.sel_createReq = self.sel_reg(b"creationRequestForAsset")
        self.sel_addRes = self.sel_reg(b"addResourceWithType:fileURL:options:")

        self.msg_id = self._msg(ctypes.c_void_p)
        self.msg_bool = self._msg(ctypes.c_bool)
        self.msg_id_cstr = self._msg(ctypes.c_void_p, ctypes.c_char_p)
        self.msg_id_id = self._msg(ctypes.c_void_p, ctypes.c_void_p)
        self.msg_id_dbl = self._msg(ctypes.c_void_p, ctypes.c_double)
        self.msg_void_id = self._msg(None, ctypes.c_void_p)
        self.msg_cstr = self._msg(ctypes.c_char_p)
        self.msg_long_long = self._msg(ctypes.c_long, ctypes.c_long)
        self.msg_void_long_ptr = self._msg(None, ctypes.c_long, ctypes.c_void_p)
        self.msg_addRes = self._msg(None, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)
        self.msg_performWait = self._msg(ctypes.c_bool, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
        self.msg_performAsync = self._msg(None, ctypes.c_void_p, ctypes.c_void_p)
        self._ready = True

    def _msg(self, restype, *argtypes):
        return ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)(self._msg_ptr)

    def _make_block(self, cfunctype, fn) -> _BlockLit:
        cb = cfunctype(fn)
        desc = _BlockDesc(0, ctypes.sizeof(_BlockLit))
        blk = _BlockLit(
            self.gb_isa,
            1 << 28,  # BLOCK_IS_GLOBAL
            0,
            ctypes.cast(cb, ctypes.c_void_p).value,
            ctypes.pointer(desc),
        )
        self.keepalive.extend([cb, desc, blk])
        if len(self.keepalive) > 300:
            self.keepalive = self.keepalive[-150:]
        return blk

    def _ensure_auth(self) -> None:
        st = self.msg_long_long(self.PHPhotoLibrary, self.sel_authStatus, 1)  # PHAccessLevelAddOnly = 1
        if st == 0:
            done = ctypes.c_int(0)

            def on_auth(_b, _st):
                done.value = 1

            blk = self._make_block(ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_long), on_auth)
            self.msg_void_long_ptr(self.PHPhotoLibrary, self.sel_reqAuth, 1, ctypes.byref(blk))
            for _ in range(300):
                if done.value:
                    break
                time.sleep(0.1)
            st = self.msg_long_long(self.PHPhotoLibrary, self.sel_authStatus, 1)
        if st not in (3, 4):
            raise PermissionError("相册写入权限未开启，请在 iPhone 设置 → a-Shell mini 中允许添加照片")

    def _save_resources(
        self,
        resources: List[Tuple[int, str]],
        creation_ts: Optional[float] = None,
        log_fn=None,
        stage_fn=None,
    ) -> Dict[str, Any]:
        if self.init_error and not self.mock:
            raise RuntimeError(f"PhotoKit 初始化失败: {self.init_error}")
        if self.mock:
            for rtype, path in resources:
                if not os.path.exists(path) or os.path.getsize(path) == 0:
                    raise FileNotFoundError(path)
            return {"step": 5, "same_tid": True, "blk_ms": 0}

        pk_state: Dict[str, Any] = {
            "step": 0,
            "auth1": -1,
            "auth2": -1,
            "is_main": -1,
            "caller_tid": 0,
            "blk_tid": 0,
            "t_start": time.monotonic(),
            "t_call": 0.0,
            "t_in": 0.0,
            "t_out": 0.0,
            "t_ret": 0.0,
            "change_err": "",
            "exc": None,
        }
        done_ev = threading.Event()
        file_info = [(rt, os.path.basename(p), os.path.getsize(p) if os.path.exists(p) else -1) for rt, p in resources]

        def _pk_worker():
            pool = self.pool_push()
            retained: List[int] = []
            try:
                pk_state["caller_tid"] = threading.get_native_id()
                if self.NSThread:
                    pk_state["is_main"] = int(bool(self.msg_bool(self.NSThread, self.sel_isMain)))
                pk_state["auth1"] = int(self.msg_long_long(self.PHPhotoLibrary, self.sel_authStatus, 1))
                pk_state["auth2"] = int(self.msg_long_long(self.PHPhotoLibrary, self.sel_authStatus, 2))
                pk_state["step"] = 1
                self._ensure_auth()
                pk_state["auth1"] = int(self.msg_long_long(self.PHPhotoLibrary, self.sel_authStatus, 1))

                url_pairs: List[Tuple[int, int]] = []
                for rtype, path in resources:
                    ns = self.msg_id_cstr(self.NSString, self.sel_str, os.path.abspath(path).encode("utf-8"))
                    u = self.objc_retain(self.msg_id_id(self.NSURL, self.sel_fileURL, ns))
                    retained.append(u)
                    url_pairs.append((rtype, u))

                ns_date = None
                if creation_ts and creation_ts > 946684800:  # > year 2000
                    ns_date = self.objc_retain(self.msg_id_dbl(self.NSDate, self.sel_dateTs, float(creation_ts)))
                    retained.append(ns_date)

                lib = self.msg_id(self.PHPhotoLibrary, self.sel_shared)

                def change_fn(_blk):
                    pk_state["step"] = 3
                    pk_state["blk_tid"] = threading.get_native_id()
                    pk_state["t_in"] = time.monotonic()
                    try:
                        req = self.msg_id(self.PHAssetCreationRequest, self.sel_createReq)
                        if ns_date:
                            self.msg_void_id(req, self.sel_setCDate, ns_date)
                        for rtype, u in url_pairs:
                            self.msg_addRes(req, self.sel_addRes, rtype, u, None)
                        pk_state["step"] = 4
                    except Exception as exc:
                        pk_state["change_err"] = str(exc)
                        pk_state["step"] = -4
                    pk_state["t_out"] = time.monotonic()

                blk = self._make_block(ctypes.CFUNCTYPE(None, ctypes.c_void_p), change_fn)
                err_ptr = ctypes.c_void_p(0)
                pk_state["step"] = 2
                pk_state["t_call"] = time.monotonic()
                ok = self.msg_performWait(lib, self.sel_performWait, ctypes.byref(blk), ctypes.byref(err_ptr))
                pk_state["t_ret"] = time.monotonic()
                pk_state["step"] = 5
                if not ok:
                    emsg = pk_state["change_err"] or "unknown PhotoKit error"
                    if err_ptr.value:
                        dn = self.msg_id(err_ptr.value, self.sel_desc)
                        if dn:
                            raw_msg = self.msg_cstr(dn, self.sel_utf8)
                            if raw_msg:
                                emsg = raw_msg.decode("utf-8", errors="replace")
                    pk_state["exc"] = RuntimeError(f"写入相册失败: {emsg}")
            except Exception as exc:
                pk_state["exc"] = exc
            finally:
                for obj in retained:
                    try:
                        self.objc_release(obj)
                    except Exception:
                        pass
                try:
                    self.pool_pop(pool)
                except Exception:
                    pass
                done_ev.set()

        t_pk = threading.Thread(target=_pk_worker, daemon=True)
        t_pk.start()

        warned_3s = False
        warned_8s = False
        t0 = time.monotonic()
        while not done_ev.wait(timeout=0.5):
            el = time.monotonic() - t0
            st_cur = pk_state["step"]
            if el >= 3.0 and not warned_3s:
                warned_3s = True
                if stage_fn:
                    stage_fn(f"写入相册等待中 ({int(el)}s · step={st_cur})...")
                if log_fn:
                    log_fn(
                        f"🔬 PK等待 {el:.1f}s: step={st_cur} auth=({pk_state['auth1']},{pk_state['auth2']}) "
                        f"main={pk_state['is_main']} tid={pk_state['caller_tid']} blk_tid={pk_state['blk_tid']} "
                        f"files={file_info}"
                    )
            elif el >= 8.0 and not warned_8s:
                warned_8s = True
                if stage_fn:
                    stage_fn(f"写入相册缓慢 ({int(el)}s · step={st_cur})...")
                if log_fn:
                    log_fn(
                        f"🔬 PK等待 {el:.1f}s: step={st_cur} blk_tid={pk_state['blk_tid']} "
                        f"err={pk_state['change_err'] or 'none'}"
                    )
            if el >= 15.0:
                diag = (
                    f"step={st_cur} auth=({pk_state['auth1']},{pk_state['auth2']}) "
                    f"main={pk_state['is_main']} caller={pk_state['caller_tid']} blk={pk_state['blk_tid']} "
                    f"same_tid={pk_state['caller_tid'] == pk_state['blk_tid']} "
                    f"files={file_info} err={pk_state['change_err'] or 'none'}"
                )
                if log_fn:
                    log_fn(f"⏱️ PhotoKit 15s 超时诊断: {diag}")
                err = TimeoutError(f"相册写入响应超时 15s (step={st_cur})")
                err.pk_step = st_cur  # type: ignore[attr-defined]
                raise err

        if pk_state["exc"] is not None:
            raise pk_state["exc"]

        blk_ms = int(round((pk_state["t_out"] - pk_state["t_in"]) * 1000)) if pk_state["t_out"] >= pk_state["t_in"] > 0 else -1
        return {
            "step": pk_state["step"],
            "same_tid": pk_state["caller_tid"] == pk_state["blk_tid"],
            "blk_ms": blk_ms,
            "auth": (pk_state["auth1"], pk_state["auth2"]),
        }

    def save_live_photo(self, jpg_path: str, mov_path: str, creation_ts: Optional[float] = None, log_fn=None, stage_fn=None) -> Dict[str, Any]:
        return self._save_resources([(1, jpg_path), (9, mov_path)], creation_ts=creation_ts, log_fn=log_fn, stage_fn=stage_fn)

    def save_photo(self, jpg_path: str, creation_ts: Optional[float] = None, log_fn=None, stage_fn=None) -> Dict[str, Any]:
        return self._save_resources([(1, jpg_path)], creation_ts=creation_ts, log_fn=log_fn, stage_fn=stage_fn)

    def save_video(self, vid_path: str, creation_ts: Optional[float] = None, log_fn=None, stage_fn=None) -> Dict[str, Any]:
        return self._save_resources([(2, vid_path)], creation_ts=creation_ts, log_fn=log_fn, stage_fn=stage_fn)


# ===========================================================================
# 4. S9 Camera Client, Live Photo Auto-Pairing & SSE Auto-Sync Engine
# ===========================================================================

def _seq_num(name: str) -> int:
    m = re.findall(r"\d+", os.path.splitext(name)[0])
    return int(m[-1]) if m else 0


def _stem(name: str) -> str:
    return os.path.splitext(name)[0].upper()


def _ext(name: str) -> str:
    return os.path.splitext(name)[1].lstrip(".").upper()


def _fmt_size(sz: int) -> str:
    if sz >= 1024 * 1024 * 1024:
        return f"{sz / (1024**3):.2f} GB"
    if sz >= 1024 * 1024:
        return f"{sz / (1024**2):.1f} MB"
    if sz >= 1024:
        return f"{sz / 1024:.0f} KB"
    return f"{sz} B"


def _is_next_seq(a: int, b: int) -> bool:
    """True if b immediately follows a, including Panasonic DCIM folder rollover (e.g. 1010999 -> 1020001)."""
    if a <= 0 or b <= 0:
        return False
    if b - a == 1:
        return True
    return (a % 10000 == 999) and (b % 10000 == 1) and ((b // 10000) - (a // 10000) == 1)


def build_gallery_entries(
    raw_files: List[Dict[str, Any]],
    ledger: Optional[List[Dict[str, Any]]] = None,
    live_cfg: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Authoritative-first Live Photo pairing + fixed historical heuristic fallback:
      - Pass 0: Camera CPU0 RAM Live Ledger (100% exact Past / Future / Centered-3, zero red-REC false merges!)
      - Pass 1: Exact stem match
      - Pass 2: Historical fallback (reserves past videos without blocking Centered-3 + supports 0999->0001 rollover)
    """
    tz_off = datetime.now().astimezone().utcoffset()
    tz_sec = tz_off.total_seconds() if tz_off else 0.0

    items = []
    for f in raw_files:
        name = f.get("n", "")
        path = f.get("p", "")
        ext = _ext(name)
        if ext in ("JPG", "JPEG", "HEIC", "HIF"):
            kind = "photo"
        elif ext in ("MOV", "MP4", "M4V"):
            kind = "video"
        else:
            continue
        t_raw = int(f.get("t", 0) or 0)
        ts = (t_raw - tz_sec) if t_raw > 0 else 0.0
        iso = datetime.fromtimestamp(ts).astimezone().isoformat() if ts > 0 else ""
        items.append({
            "id": path,
            "p": path,
            "n": name,
            "stem": _stem(name),
            "ext": ext,
            "kind": kind,
            "s": int(f.get("s", 0) or 0),
            "ts": ts,
            "iso": iso,
            "seq": _seq_num(name),
        })

    photos = [x for x in items if x["kind"] == "photo"]
    # Candidate live videos (< 400 MB)
    videos = [x for x in items if x["kind"] == "video" and x["s"] <= 400_000_000]
    used_p = set()
    used_v = set()
    pairs = []

    # Pass 0: Authoritative camera-side RAM Live Ledger (zero ambiguity for shots taken this session!)
    ledger_list = ledger or []
    cfg = live_cfg or {}
    if ledger_list:
        p_by_seq: Dict[int, Dict[str, Any]] = {p["seq"]: p for p in photos if p["seq"] > 0}
        v_by_seq: Dict[int, Dict[str, Any]] = {v["seq"]: v for v in videos if v["seq"] > 0}
        for rec in ledger_list:
            p_seq = int(rec.get("p", 0) or 0)
            pv_seq = int(rec.get("pv", 0) or 0)
            fv_seq = int(rec.get("fv", 0) or 0)
            p = p_by_seq.get(p_seq)
            if not p or p["id"] in used_p:
                continue
            pv = v_by_seq.get(pv_seq) if pv_seq else None
            fv = v_by_seq.get(fv_seq) if fv_seq else None
            if pv and pv["id"] in used_v:
                pv = None
            if fv and fv["id"] in used_v:
                fv = None
            if pv and fv and pv["id"] == fv["id"]:
                fv = None
            if not pv and not fv:
                continue
            used_p.add(p["id"])
            if pv:
                used_v.add(pv["id"])
            if fv:
                used_v.add(fv["id"])
            if pv and fv:
                pairs.append({"photo": p, "past": pv, "future": fv, "mode": "centered3", "badge": "居中实况"})
            elif pv:
                pairs.append({"photo": p, "past": pv, "future": None, "mode": "pastOnly", "badge": "记录过去"})
            else:
                pairs.append({"photo": p, "past": None, "future": fv, "mode": "futureOnly", "badge": "拍后实况"})

    # Pass 1: exact stem match
    v_by_stem: Dict[str, List[Dict[str, Any]]] = {}
    for v in videos:
        if v["id"] not in used_v:
            v_by_stem.setdefault(v["stem"], []).append(v)
    for p in photos:
        if p["id"] in used_p:
            continue
        for v in v_by_stem.get(p["stem"], []):
            if v["id"] not in used_v:
                used_p.add(p["id"])
                used_v.add(v["id"])
                pairs.append({"photo": p, "past": None, "future": v, "mode": "futureOnly", "badge": "同名实况"})
                break

    # Determine authoritative ledger window (ALWAYS active when ready & missed==0 — even while pend==1,
    # so earlier manual Red-REC + normal photo NEVER falsely merge during a new shot's pending commit!)
    auth_cutoff: Optional[int] = None
    if cfg.get("ready") and int(cfg.get("missed", 0) or 0) == 0:
        if len(ledger_list) < 32:
            auth_cutoff = int(cfg.get("base_seq", 0) or 0)
        else:
            p_seqs = [int(r.get("p", 0) or 0) for r in ledger_list if int(r.get("p", 0) or 0) > 0]
            if p_seqs:
                auth_cutoff = min(p_seqs) - 1

    def _in_auth_window(it: Dict[str, Any]) -> bool:
        return auth_cutoff is not None and it["seq"] > auth_cutoff

    s_photos = sorted([p for p in photos if p["id"] not in used_p and not _in_auth_window(p)], key=lambda x: x["seq"])
    s_videos = sorted([v for v in videos if v["id"] not in used_v and not _in_auth_window(v)], key=lambda x: x["seq"])

    def is_past(v, p) -> bool:
        if p["seq"] > 0 and v["seq"] > 0:
            if not _is_next_seq(v["seq"], p["seq"]):
                return False
            if p["ts"] > 0 and v["ts"] > 0:
                dt = p["ts"] - v["ts"]
                return -2.0 <= dt <= 12.0
            return True
        if p["ts"] > 0 and v["ts"] > 0:
            return -2.0 <= (p["ts"] - v["ts"]) <= 12.0
        return False

    def is_future(v, p) -> bool:
        if v["s"] > 180_000_000:
            return False
        if p["seq"] > 0 and v["seq"] > 0:
            if not _is_next_seq(p["seq"], v["seq"]):
                return False
            if p["ts"] > 0 and v["ts"] > 0:
                dt = v["ts"] - p["ts"]
                return -1.0 <= dt <= 9.0
            return True
        if p["ts"] > 0 and v["ts"] > 0:
            return 0.0 <= (v["ts"] - p["ts"]) <= 9.0
        return False

    # Pass 2A: Reserve every (V_past, P) match FIRST so consecutive Past-only shots (V1, P1, V2, P2)
    # never steal V2 as a fake future clip for P1 — while keeping P eligible for a genuine unreserved V_future!
    past_of: Dict[str, Dict[str, Any]] = {}
    reserved_past_v = set()
    for p in s_photos:
        cands = [v for v in s_videos if v["id"] not in reserved_past_v and is_past(v, p)]
        if cands:
            pv = max(cands, key=lambda v: v["seq"])
            past_of[p["id"]] = pv
            reserved_past_v.add(pv["id"])

    # Pass 2B: Jointly pair Centered-3 (Past+P+Future), Past-only (Past+P), and Future-only (P+Future).
    # In heuristic fallback (no ledger), only allow Centered-3 when camera post-rec (post>0) is active;
    # otherwise a Past-only photo stays pastOnly so a Red-REC video shot seconds later stays standalone!
    allow_heur_centered3 = int(cfg.get("post", 0) or 0) > 0
    for p in s_photos:
        pv = past_of.get(p["id"])
        fv = None
        if (not pv) or allow_heur_centered3:
            fv = next(
                (v for v in s_videos if v["id"] not in used_v and v["id"] not in reserved_past_v and is_future(v, p)),
                None,
            )
        if pv and fv:
            used_p.add(p["id"])
            used_v.add(pv["id"])
            used_v.add(fv["id"])
            pairs.append({"photo": p, "past": pv, "future": fv, "mode": "centered3", "badge": "居中实况"})
        elif pv:
            used_p.add(p["id"])
            used_v.add(pv["id"])
            pairs.append({"photo": p, "past": pv, "future": None, "mode": "pastOnly", "badge": "记录过去"})
        elif fv:
            used_p.add(p["id"])
            used_v.add(fv["id"])
            pairs.append({"photo": p, "past": None, "future": fv, "mode": "futureOnly", "badge": "拍后实况"})

    consumed = set(used_p) | set(used_v)
    entries = []
    for pr in pairs:
        p = pr["photo"]
        pv = pr["past"]
        fv = pr["future"]
        prim_v = fv or pv
        if pv and fv:
            eid = f"live3:{pv['stem']}:{p['stem']}:{fv['stem']}"
            title = f"{pv['stem']} + {p['stem']} + {fv['stem']}"
            total_sz = p["s"] + pv["s"] + fv["s"]
        else:
            eid = f"live:{p['stem']}:{prim_v['stem']}"
            title = p["stem"] if p["stem"] == prim_v["stem"] else f"{p['stem']} + {prim_v['stem']}"
            total_sz = p["s"] + prim_v["s"]
        entries.append({
            "id": eid,
            "kind": "live",
            "mode": pr["mode"],
            "badge": pr["badge"],
            "name": p["stem"],
            "title": title,
            "thumb_p": p["p"],
            "photo": p,
            "past": pv,
            "future": fv,
            "size": total_sz,
            "size_text": _fmt_size(total_sz),
            "sort_seq": max(p["seq"], prim_v["seq"]),
            "ts": p["ts"] or prim_v["ts"],
            "time_text": datetime.fromtimestamp(p["ts"]).strftime("%m-%d %H:%M:%S") if p["ts"] > 0 else "",
        })

    for it in items:
        if it["id"] in consumed:
            continue
        if it["kind"] == "video":
            entries.append({
                "id": f"vid:{it['stem']}.{it['ext']}",
                "kind": "video",
                "mode": "video",
                "badge": it["ext"],
                "name": it["n"],
                "title": it["n"],
                "thumb_p": it["p"],
                "video": it,
                "size": it["s"],
                "size_text": _fmt_size(it["s"]),
                "sort_seq": it["seq"],
                "ts": it["ts"],
                "time_text": datetime.fromtimestamp(it["ts"]).strftime("%m-%d %H:%M:%S") if it["ts"] > 0 else "",
            })
        elif it["kind"] == "photo":
            entries.append({
                "id": f"img:{it['stem']}.{it['ext']}",
                "kind": "photo",
                "mode": "photo",
                "badge": "24MP",
                "name": it["n"],
                "title": it["n"],
                "thumb_p": it["p"],
                "photo": it,
                "size": it["s"],
                "size_text": _fmt_size(it["s"]),
                "sort_seq": it["seq"],
                "ts": it["ts"],
                "time_text": datetime.fromtimestamp(it["ts"]).strftime("%m-%d %H:%M:%S") if it["ts"] > 0 else "",
            })

    entries.sort(key=lambda e: (e["sort_seq"], e["ts"], e["id"]), reverse=True)
    return entries


class S9Controller:
    def __init__(self, saver: IOSPhotoSaver, initial_host: Optional[str] = None, initial_source: Optional[str] = None):
        self.saver = saver
        self.lock = threading.RLock()
        self.host: str = ""
        self.port: int = 8989
        self.connected: bool = False
        self.ping_info: Dict[str, Any] = {}
        self.entries: List[Dict[str, Any]] = []
        self.entry_map: Dict[str, Dict[str, Any]] = {}
        self.imported: set = set()
        self.logs: List[str] = []

        # Transfer queue & active job
        self.queue: List[Tuple[str, bool, str]] = []  # (entry_id, force, save_mode)
        self.active_id: Optional[str] = None
        self.active_title: str = ""
        self.active_stage: str = ""
        self.active_progress: float = 0.0
        self.active_mbps: float = 0.0
        self.synced_count: int = 0
        self.last_banner: str = ""
        self.last_banner_err: bool = False

        # Auto-sync SSE state
        self.auto_sync: bool = False
        self.policy: str = "fromNow"  # fromNow | all
        self.anchor_seq: int = 0
        self.sync_live: bool = True
        self.sync_photo: bool = True
        self.sync_video: bool = True
        self.sse_connected: bool = False
        self.first_seen_standalone: Dict[str, float] = {}

        # Dedicated Keep-Alive HTTP pools: /api/list (_ka_conn), /api/thumb (_thumb_conn + LRU cache), /api/file (_dl_conn)
        self._ka_lock = threading.Lock()
        self._ka_conn: Optional[http.client.HTTPConnection] = None
        self._ka_target: Tuple[str, int] = ("", 0)
        self._thumb_cache_lock = threading.Lock()
        self._thumb_conn: Optional[http.client.HTTPConnection] = None
        self._thumb_target: Tuple[str, int] = ("", 0)
        self._thumb_cache: OrderedDict[str, Tuple[bytes, str]] = OrderedDict()
        self._thumb_q: List[str] = []
        self._thumb_q_set: set = set()
        self._thumb_ev = threading.Event()
        self._dl_lock = threading.Lock()
        self._dl_conn: Optional[http.client.HTTPConnection] = None
        self._dl_target: Tuple[str, int] = ("", 0)
        self.live_cfg: Dict[str, Any] = {}
        self._last_refresh_busy: bool = False
        self._autostart_cached: bool = is_autostart_enabled()
        self.update_url: str = DEFAULT_UPDATE_URL
        self._update_lock = threading.Lock()
        self._restart_requested: bool = False
        self._restart_timer: Optional[threading.Timer] = None
        self.boot_id: str = uuid.uuid4().hex[:8]
        self.local_port: int = LOCAL_PORT
        self._http_req_count: int = 0
        self._force_rebind_cb = None
        self._fh_file = None
        self._fh_armed: bool = False
        self._sse_sock: Optional[socket.socket] = None
        self.prev_logs: List[str] = []
        self._log_file_lock = threading.Lock()
        self._init_disk_log()

        self._load_state()
        if initial_host:
            self._set_target(initial_host)
        if initial_source:
            src = initial_source.strip()
            if src.startswith(("http://", "https://")):
                self.update_url = src
                self._save_state()

        self._stop = threading.Event()
        self._queue_ev = threading.Event()
        self._refresh_ev = threading.Event()
        self._burst_until: float = 0.0
        self._last_entry_ids: set = set()
        self._worker_t = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker_t.start()
        self._sse_t = threading.Thread(target=self._sse_loop, daemon=True)
        self._sse_t.start()
        self._poll_t = threading.Thread(target=self._auto_refresh_loop, daemon=True)
        self._poll_t.start()
        self._thumb_t = threading.Thread(target=self._thumb_worker_loop, daemon=True)
        self._thumb_t.start()

    def _set_target(self, host_str: str) -> None:
        host_str = host_str.strip().replace("http://", "").replace("https://", "").split("/")[0]
        if ":" in host_str:
            h, p = host_str.rsplit(":", 1)
            self.host, self.port = h, int(p)
        else:
            self.host, self.port = host_str, 8989

    def _load_state(self) -> None:
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                st = json.load(f)
            if st.get("host"):
                self._set_target(st["host"])
            self.imported = set(st.get("imported", [])[-2000:])
            self.sync_live = bool(st.get("sync_live", True))
            self.sync_photo = bool(st.get("sync_photo", True))
            self.sync_video = bool(st.get("sync_video", True))
            u = str(st.get("update_url", "") or "").strip()
            if u.startswith(("http://", "https://")):
                self.update_url = u
        except Exception:
            pass

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
            with open(STATE_PATH, "w", encoding="utf-8") as f:
                json.dump({
                    "host": f"{self.host}:{self.port}" if self.host else "",
                    "imported": list(self.imported)[-2000:],
                    "sync_live": self.sync_live,
                    "sync_photo": self.sync_photo,
                    "sync_video": self.sync_video,
                    "update_url": self.update_url,
                }, f)
        except Exception:
            pass

    def shutdown(self) -> None:
        self._disarm_fh_watchdog()
        if self._fh_file is not None:
            try:
                self._fh_file.close()
            except Exception:
                pass
            self._fh_file = None
        self._stop.set()
        self._queue_ev.set()
        self._refresh_ev.set()
        self._thumb_ev.set()
        sock = self._sse_sock
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        for conn_attr in ("_ka_conn", "_thumb_conn", "_dl_conn"):
            c = getattr(self, conn_attr, None)
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass

    def request_restart(self) -> None:
        if self._stop.is_set():
            return
        self._restart_requested = True
        self.shutdown()

    def request_quit(self) -> None:
        tm = self._restart_timer
        if tm is not None:
            try:
                tm.cancel()
            except Exception:
                pass
            self._restart_timer = None
        self._restart_requested = False
        self.shutdown()

    def set_update_url(self, url: str) -> Dict[str, Any]:
        u = (url or "").strip()
        if not u or u.lower() == "default":
            u = DEFAULT_UPDATE_URL
        if not u.startswith(("http://", "https://")):
            return {"ok": False, "error": "更新源必须以 http:// 或 https:// 开头"}
        self.update_url = u
        self._save_state()
        self.log(f"🔧 更新源已设为: {u}")
        return {"ok": True, "update_url": self.update_url}

    def check_and_update(
        self,
        source_url: Optional[str] = None,
        target_path: Optional[str] = None,
        auto_restart: bool = True,
    ) -> Dict[str, Any]:
        with self._update_lock:
            with self.lock:
                if self.active_id:
                    return {"ok": False, "error": "当前正在传输/写入相册，请等待当前任务完成后再更新"}

            primary = (source_url or self.update_url or DEFAULT_UPDATE_URL).strip()
            if not primary.startswith(("http://", "https://")):
                return {"ok": False, "error": "更新源地址无效，请检查高级设置中的更新源"}

            target = os.path.abspath(target_path or __file__)
            if not os.path.isfile(target):
                return {"ok": False, "error": f"找不到本地客户端文件: {target}"}

            candidates = [primary]
            if primary == DEFAULT_UPDATE_URL:
                candidates.append(BACKUP_UPDATE_URL)
            elif primary == BACKUP_UPDATE_URL:
                candidates.append(DEFAULT_UPDATE_URL)

            new_bytes: Optional[bytes] = None
            used_url = primary
            last_err = ""
            for u in candidates:
                sep = "&" if "?" in u else "?"
                fetch_url = f"{u}{sep}_t={int(time.time())}"
                try:
                    req = urllib.request.Request(
                        fetch_url,
                        headers={
                            "User-Agent": "VividGateLite/1.0",
                            "Cache-Control": "no-cache",
                        },
                    )
                    with urllib.request.urlopen(req, timeout=10.0) as resp:
                        raw_comp = resp.read(4 * 1024 * 1024)
                    if not raw_comp:
                        raise ValueError("空响应")
                    try:
                        dec = zlib.decompress(raw_comp)
                    except zlib.error as ze:
                        raise ValueError(f"更新包解压失败: {ze}")
                    if len(dec) < 20000:
                        raise ValueError(f"更新包体积异常 ({len(dec)} B)")
                    code_str = dec.decode("utf-8")
                    if "VividGate Lite" not in code_str or "def main(" not in code_str:
                        raise ValueError("更新包特征校验未通过")
                    compile(code_str, target, "exec")
                    new_bytes = dec
                    used_url = u
                    break
                except Exception as e:
                    last_err = str(e)

            if new_bytes is None:
                host = urllib.parse.urlsplit(primary).hostname or ""
                is_lan = host in ("localhost", "127.0.0.1") or host.startswith(("192.168.", "10.", "172."))
                if is_lan:
                    msg = f"无法连接局域网更新源 ({host})，请确认手机与电脑在同一 Wi-Fi 且本地预览服务已开启（或在高级中切回官方源）"
                else:
                    msg = "无法连接更新服务器，请先断开相机 Wi-Fi，切回普通 Wi-Fi 或蜂窝网络后重试"
                self.log(f"⚠️ 检查更新失败 ({primary}): {last_err}")
                return {"ok": False, "error": msg, "detail": last_err}

            with open(target, "rb") as f:
                old_bytes = f.read()
            old_hash = hashlib.sha256(old_bytes).hexdigest()
            new_hash = hashlib.sha256(new_bytes).hexdigest()

            if old_hash == new_hash:
                self.log(f"✅ 客户端已是最新版本 (v{APP_VERSION} · {old_hash[:8]})")
                return {
                    "ok": True,
                    "up_to_date": True,
                    "updated": False,
                    "hash": old_hash[:8],
                    "url": used_url,
                }

            tmp_path = target + ".ota.tmp"
            try:
                with open(tmp_path, "wb") as f:
                    f.write(new_bytes)
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except Exception:
                        pass
                os.replace(tmp_path, target)
            except Exception as e:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except Exception:
                    pass
                return {"ok": False, "error": f"写入更新文件失败: {e}"}

            if target_path is None and source_url and source_url.strip().startswith(("http://", "https://")):
                self.update_url = source_url.strip()
                self._save_state()

            self.log(f"⬆️ 客户端已更新 ({old_hash[:8]} → {new_hash[:8]})，即将自动热重启...")
            if auto_restart:
                tm = threading.Timer(0.35, self.request_restart)
                self._restart_timer = tm
                tm.start()
            return {
                "ok": True,
                "up_to_date": False,
                "updated": True,
                "old_hash": old_hash[:8],
                "new_hash": new_hash[:8],
                "url": used_url,
            }

    def _init_disk_log(self) -> None:
        try:
            prev: List[str] = []
            if os.path.exists(LOG_PATH):
                with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                    lines = [ln.rstrip("\r\n") for ln in f.readlines() if ln.strip()]
                prev.extend(lines[-25:])
            if os.path.exists(FH_LOG_PATH):
                with open(FH_LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                    fh_lines = [ln.rstrip("\r\n") for ln in f.readlines() if ln.strip()]
                if fh_lines:
                    prev.append("--- C级全线程栈快照 (faulthandler) ---")
                    prev.extend(fh_lines[:150])
            self.prev_logs = prev
            os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
            with open(LOG_PATH, "w", encoding="utf-8") as f:
                f.write("")
            with open(FH_LOG_PATH, "w", encoding="utf-8") as f:
                f.write("")
        except Exception:
            pass

    def _arm_fh_watchdog(self, seconds: float = 6.0) -> None:
        """Pure-C faulthandler watchdog (runs WITHOUT Python GIL!) to dump every thread stack if Python freezes."""
        try:
            if self._fh_file is None:
                os.makedirs(os.path.dirname(FH_LOG_PATH), exist_ok=True)
                self._fh_file = open(FH_LOG_PATH, "w", encoding="utf-8")
            else:
                self._fh_file.seek(0)
                self._fh_file.truncate()
                self._fh_file.flush()
            self._fh_armed = True
            faulthandler.dump_traceback_later(seconds, repeat=False, file=self._fh_file)
        except Exception:
            pass

    def _disarm_fh_watchdog(self) -> None:
        if not self._fh_armed:
            return
        self._fh_armed = False
        try:
            faulthandler.cancel_dump_traceback_later()
        except Exception:
            pass

    def log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self.lock:
            self.logs.append(line)
            if len(self.logs) > 120:
                self.logs = self.logs[-120:]
        with self._log_file_lock:
            try:
                with open(LOG_PATH, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
                    f.flush()
            except Exception:
                pass
        # Avoid spamming a-Shell mini's hidden terminal stdout bridge from background threads while internalbrowser is open
        if not is_ios_ashell():
            print(line, flush=True)

    def banner(self, msg: str, err: bool = False) -> None:
        with self.lock:
            self.last_banner = msg
            self.last_banner_err = err

    def _ka_get(self, path: str, timeout: float = 4.5) -> Tuple[int, bytes, str]:
        with self._ka_lock:
            target = (self.host, self.port)
            for attempt in range(2):
                reused = (self._ka_conn is not None and self._ka_target == target)
                t0 = time.monotonic()
                try:
                    if not reused:
                        if self._ka_conn:
                            try:
                                self._ka_conn.close()
                            except Exception:
                                pass
                        self._ka_conn = http.client.HTTPConnection(target[0], target[1], timeout=timeout)
                        self._ka_target = target
                    self._ka_conn.request("GET", path, headers={"Connection": "keep-alive", "User-Agent": "VividGateLite/1.0"})
                    resp = self._ka_conn.getresponse()
                    data = resp.read()
                    ctype = resp.getheader("Content-Type", "application/octet-stream")
                    if resp.getheader("Connection", "").lower() == "close":
                        self._ka_conn.close()
                        self._ka_conn = None
                    return resp.status, data, ctype
                except Exception:
                    if self._ka_conn:
                        try:
                            self._ka_conn.close()
                        except Exception:
                            pass
                        self._ka_conn = None
                    # Only retry immediately when a previously-reused Keep-Alive socket closed cleanly (<0.8s);
                    # never double-wait on a full read timeout!
                    if attempt == 0 and reused and (time.monotonic() - t0) < 0.8:
                        continue
                    raise
            raise RuntimeError("HTTP request failed")

    def fetch_cam_log(self, clear: bool = False) -> str:
        if not self.host:
            return "(未连接相机)"
        conn = None
        try:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=3.0)
            path = "/api/log?clear=1" if clear else "/api/log"
            conn.request("GET", path, headers={"Connection": "close", "User-Agent": "VividGateLite/1.0"})
            resp = conn.getresponse()
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status != 200:
                return f"(机身未返回日志 HTTP {resp.status} — 请确认机身已重新加载最新固件)"
            return body
        except Exception as e:
            return f"(读取机身日志失败: {e})"
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

    def _download_to_file(self, cam_rel_path: str, dst_path: str, prog_base: float, prog_span: float) -> int:
        enc = urllib.parse.quote(cam_rel_path, safe="/")
        req_path = f"/api/file?p={enc}"
        with self._dl_lock:
            target = (self.host, self.port)
            busy_retries = 0
            resume_retries = 0
            net_retries = 0
            written = 0
            expected_total = 0
            t0 = time.monotonic()
            while True:
                try:
                    if self._dl_conn is None or self._dl_target != target:
                        if self._dl_conn:
                            try:
                                self._dl_conn.close()
                            except Exception:
                                pass
                        self._dl_conn = http.client.HTTPConnection(target[0], target[1], timeout=20.0)
                        self._dl_target = target
                    hdrs = {"Connection": "keep-alive", "User-Agent": "VividGateLite/1.0"}
                    if written > 0:
                        hdrs["Range"] = f"bytes={written}-"
                    self._dl_conn.request("GET", req_path, headers=hdrs)
                    resp = self._dl_conn.getresponse()
                    if resp.status == 503:
                        resp.read()
                        if resp.getheader("Connection", "").lower() == "close":
                            self._dl_conn.close()
                            self._dl_conn = None
                        busy_retries += 1
                        if busy_retries <= 45:  # Up to 27s (covers full 15s pre-rec + 6K flush + resume!)
                            with self.lock:
                                self.active_stage = "相机正在拍摄写卡，自动避让中..."
                            time.sleep(0.6)
                            continue
                        raise RuntimeError(f"相机持续忙碌 (HTTP 503): {cam_rel_path}")
                    if resp.status not in (200, 206):
                        resp.read()
                        if resp.getheader("Connection", "").lower() == "close":
                            self._dl_conn.close()
                            self._dl_conn = None
                        raise RuntimeError(f"HTTP {resp.status} 下载 {cam_rel_path} 失败")
                    clen = int(resp.getheader("Content-Length", "0") or 0)
                    if resp.status == 206:
                        cr = resp.getheader("Content-Range", "")
                        if "/" in cr:
                            try:
                                expected_total = int(cr.rsplit("/", 1)[1].strip())
                            except Exception:
                                pass
                        if expected_total <= 0 and clen > 0:
                            expected_total = written + clen
                        open_mode = "ab"
                    else:
                        written = 0
                        expected_total = clen
                        open_mode = "wb"
                        t0 = time.monotonic()
                    got_this_round = 0
                    with open(dst_path, open_mode) as f:
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            f.write(chunk)
                            written += len(chunk)
                            got_this_round += len(chunk)
                            dt = max(0.05, time.monotonic() - t0)
                            with self.lock:
                                self.active_mbps = (written / 1048576.0) / dt
                                if expected_total > 0:
                                    self.active_progress = prog_base + prog_span * min(1.0, written / float(expected_total))
                    if got_this_round > 0:
                        busy_retries = 0
                        net_retries = 0
                    if resp.getheader("Connection", "").lower() == "close" or (expected_total > 0 and written != expected_total):
                        self._dl_conn.close()
                        self._dl_conn = None
                    if expected_total > 0 and written < expected_total:
                        # Camera cleanly yielded mid-transfer for a new capture (FILE YIELD) -> Range-resume!
                        resume_retries += 1
                        if resume_retries <= 20:
                            with self.lock:
                                self.active_stage = "相机新拍优先，拍完自动断点续传..."
                            time.sleep(0.75)
                            continue
                        raise RuntimeError(f"下载不完整 ({written}/{expected_total} B): {cam_rel_path}")
                    return written
                except RuntimeError:
                    raise
                except Exception:
                    if self._dl_conn:
                        try:
                            self._dl_conn.close()
                        except Exception:
                            pass
                        self._dl_conn = None
                    net_retries += 1
                    if net_retries >= 4:
                        raise
                    time.sleep(0.45)

    def probe_host(self, ip: str, port: int = 8989, timeout: float = 1.2) -> Optional[Dict[str, Any]]:
        try:
            conn = http.client.HTTPConnection(ip, port, timeout=timeout)
            try:
                conn.request("GET", "/api/ping", headers={"Connection": "close"})
                resp = conn.getresponse()
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if data.get("ok"):
                        return data
            finally:
                conn.close()
        except Exception:
            return None
        return None

    def discover_and_connect(self, explicit_host: Optional[str] = None) -> Dict[str, Any]:
        if explicit_host:
            self._set_target(explicit_host)
            info = self.probe_host(self.host, self.port, timeout=2.5)
            if not info:
                with self.lock:
                    self.connected = False
                self.log(f"连接 {self.host}:{self.port} 失败")
                return {"ok": False, "error": f"无法连接 {self.host}:{self.port}（请确认相机已开启 Wi-Fi 且已激活 :8989 服务）"}
            return self._finish_connect(self.host, self.port, info)

        candidates: List[Tuple[str, int]] = []
        if self.host:
            candidates.append((self.host, self.port))
        # Direct 5GHz SoftAP + iPhone Hotspot most common camera IPs first
        for ip in [
            "192.168.54.1",
            "172.20.10.4", "172.20.10.2", "172.20.10.3", "172.20.10.5",
            "172.20.10.6", "172.20.10.7", "172.20.10.8", "172.20.10.9",
            "172.20.10.10", "172.20.10.11", "172.20.10.12", "172.20.10.13",
            "192.168.54.10",
        ]:
            if (ip, 8989) not in candidates:
                candidates.append((ip, 8989))

        self.log(f"并发扫描 {len(candidates)} 个地址 (热点 + 相机直连)...")
        hit = None
        with ThreadPoolExecutor(max_workers=len(candidates)) as ex:
            futs = {ex.submit(self.probe_host, ip, pt, 1.3): (ip, pt) for ip, pt in candidates}
            for fut in as_completed(futs):
                res = fut.result()
                if res:
                    hit = (*futs[fut], res)
                    break

        if not hit:
            with self.lock:
                self.connected = False
            self.log("未扫描到 S9 :8989 服务")
            return {"ok": False, "error": "未找到 S9 相机（请确认已连相机 5G Wi-Fi 或个人热点，且已激活 :8989）"}

        return self._finish_connect(hit[0], hit[1], hit[2])

    def _finish_connect(self, ip: str, port: int, info: Dict[str, Any]) -> Dict[str, Any]:
        with self.lock:
            self.host = ip
            self.port = port
            self.connected = True
            self.ping_info = info
        self._save_state()
        self.log(f"✅ 已连 S9 ({ip}:{port}) ver={info.get('ver', '?')} wifi={info.get('wifi_mhz', 0)}MHz/{info.get('wifi_mbps', 0)}Mbps")
        self.refresh_list()
        return {"ok": True, "host": f"{ip}:{port}", "ping": info}

    def refresh_list(self, silent: bool = False) -> bool:
        if not self.host:
            self._last_refresh_busy = False
            return False
        self._last_refresh_busy = False
        try:
            st, data, _ = self._ka_get("/api/list", timeout=3.5 if silent else 4.5)
            if st == 503:
                self._last_refresh_busy = True
                # When SSE is connected, SSE wakes us at 0ms when capture finishes — don't hammer at 0.85s!
                if not self.sse_connected:
                    self._burst_until = max(self._burst_until, time.monotonic() + 2.0)
                return False  # Camera actively capturing/recording -> yield cleanly!
            if st != 200:
                raise RuntimeError(f"HTTP {st}")
            parsed = json.loads(data.decode("utf-8", errors="replace"))
            if not parsed.get("ok"):
                if parsed.get("busy"):
                    self._last_refresh_busy = True
                    if not self.sse_connected:
                        self._burst_until = max(self._burst_until, time.monotonic() + 2.0)
                    return False
                raise RuntimeError("list ok=false")
            if parsed.get("busy") or int(parsed.get("dir_errs", 0) or 0) > 0:
                self._last_refresh_busy = True
                self._burst_until = max(self._burst_until, time.monotonic() + 1.5)
                return False  # Partial scan interrupted by capture -> preserve previous complete gallery!
            raw_files = parsed.get("files", [])
            ledger = parsed.get("ledger")
            live_cfg = parsed.get("live_cfg") or {}
            entries = build_gallery_entries(raw_files, ledger=ledger, live_cfg=live_cfg)
            cur_ids = {e["id"] for e in entries}
            with self.lock:
                prev_ids = self._last_entry_ids
                changed = (cur_ids != prev_ids)
                self._last_entry_ids = cur_ids
                self.connected = True
                self.live_cfg = live_cfg
                self.entries = entries
                self.entry_map = {e["id"]: e for e in entries}
            # Pre-warm top 18 thumbnails in background so grid renders in <1ms without blocking WKWebView!
            with self._thumb_cache_lock:
                queued_any = False
                for e in entries[:18]:
                    tp = e["thumb_p"]
                    if tp not in self._thumb_cache and tp not in self._thumb_q_set and len(self._thumb_q) < 48:
                        self._thumb_q.append(tp)
                        self._thumb_q_set.add(tp)
                        queued_any = True
                if queued_any:
                    self._thumb_ev.set()
            if live_cfg.get("pend"):
                self._burst_until = max(self._burst_until, time.monotonic() + 3.0)
            if not silent or (changed and prev_ids):
                n_live = sum(1 for e in entries if e["kind"] == "live")
                n_vid = sum(1 for e in entries if e["kind"] == "video")
                n_img = sum(1 for e in entries if e["kind"] == "photo")
                prefix = "自动发现更新" if silent else "目录更新"
                self.log(f"{prefix}: {len(raw_files)} 原文件 → {len(entries)} 展项 ({n_live}实况, {n_vid}视频, {n_img}照片)")
            if self.auto_sync:
                self._enqueue_auto_candidates()
            return True
        except Exception as e:
            if not silent:
                self.log(f"读取目录失败: {e}")
            return False

    def get_thumb(self, cam_rel_path: str) -> Tuple[int, bytes, str]:
        # 100% NON-BLOCKING (<1ms!): instant RAM LRU hit, or enqueue onto background _thumb_worker_loop & return 503.
        # Guarantees WKWebView's 6-connection pool to 127.0.0.1:8888 NEVER stalls!
        with self._thumb_cache_lock:
            cached = self._thumb_cache.get(cam_rel_path)
            if cached is not None:
                self._thumb_cache.move_to_end(cam_rel_path)
                return 200, cached[0], cached[1]
            if self.host and cam_rel_path not in self._thumb_q_set and len(self._thumb_q) < 48:
                self._thumb_q.append(cam_rel_path)
                self._thumb_q_set.add(cam_rel_path)
                self._thumb_ev.set()
        return 503, b"", "text/plain"

    def _thumb_worker_loop(self) -> None:
        """Single dedicated background thread fetching thumbnails into RAM cache whenever camera is idle."""
        while not self._stop.is_set():
            self._thumb_ev.wait(timeout=1.0)
            while not self._stop.is_set():
                if not self.host or self._dl_lock.locked() or self._ka_lock.locked():
                    time.sleep(0.15)
                    continue
                with self._thumb_cache_lock:
                    if not self._thumb_q:
                        self._thumb_ev.clear()
                        break
                    rel = self._thumb_q.pop(0)
                    self._thumb_q_set.discard(rel)
                    if rel in self._thumb_cache:
                        continue
                target = (self.host, self.port)
                enc = urllib.parse.quote(rel, safe="/")
                path = f"/api/thumb?p={enc}"
                for attempt in range(2):
                    reused = (self._thumb_conn is not None and self._thumb_target == target)
                    t0 = time.monotonic()
                    try:
                        if not reused:
                            if self._thumb_conn:
                                try:
                                    self._thumb_conn.close()
                                except Exception:
                                    pass
                            self._thumb_conn = http.client.HTTPConnection(target[0], target[1], timeout=2.5)
                            self._thumb_target = target
                        self._thumb_conn.request("GET", path, headers={"Connection": "keep-alive", "User-Agent": "VividGateLite/1.0"})
                        resp = self._thumb_conn.getresponse()
                        data = resp.read()
                        ctype = resp.getheader("Content-Type", "image/jpeg")
                        if resp.getheader("Connection", "").lower() == "close":
                            self._thumb_conn.close()
                            self._thumb_conn = None
                        if resp.status == 200 and len(data) > 64:
                            with self._thumb_cache_lock:
                                self._thumb_cache[rel] = (data, ctype)
                                if len(self._thumb_cache) > 120:
                                    self._thumb_cache.popitem(last=False)
                        break
                    except Exception:
                        if self._thumb_conn:
                            try:
                                self._thumb_conn.close()
                            except Exception:
                                pass
                            self._thumb_conn = None
                        if attempt == 0 and reused and (time.monotonic() - t0) < 0.6:
                            continue
                        break

    def enqueue(self, entry_ids: List[str], force: bool = True, save_mode: str = "auto") -> int:
        added = 0
        with self.lock:
            existing = {(x[0], x[2]) for x in self.queue}
            if self.active_id:
                existing.add((self.active_id, save_mode))
            # Chronological order for batches
            valid = [self.entry_map[eid] for eid in entry_ids if eid in self.entry_map]
            valid.sort(key=lambda e: (e["sort_seq"], e["ts"]))
            for e in valid:
                if not force and e["id"] in self.imported:
                    continue
                if (e["id"], save_mode) in existing:
                    continue
                self.queue.append((e["id"], force, save_mode))
                existing.add((e["id"], save_mode))
                added += 1
        if added:
            self._queue_ev.set()
        return added

    def set_sync_prefs(self, sync_live: Optional[bool] = None, sync_photo: Optional[bool] = None, sync_video: Optional[bool] = None) -> None:
        with self.lock:
            if sync_live is not None:
                self.sync_live = bool(sync_live)
            if sync_photo is not None:
                self.sync_photo = bool(sync_photo)
            if sync_video is not None:
                self.sync_video = bool(sync_video)
        self._save_state()
        if self.auto_sync:
            self._enqueue_auto_candidates()

    def toggle_auto_sync(self, enable: bool, policy: Optional[str] = None, anchor_seq: Optional[int] = None) -> None:
        with self.lock:
            if policy:
                self.policy = policy
            self.auto_sync = enable
            if enable:
                if anchor_seq is not None and anchor_seq > 0:
                    self.anchor_seq = anchor_seq
                elif self.policy == "fromNow":
                    max_seq = max((e["sort_seq"] for e in self.entries), default=0)
                    self.anchor_seq = max_seq + 1 if max_seq > 0 else 0
                self.log(f"⚡ 自动传输已开启 [策略={self.policy}, 起点=#{self.anchor_seq}]")
            else:
                self.log("自动传输已关闭")
        if enable:
            self._enqueue_auto_candidates()

    def _enqueue_auto_candidates(self) -> None:
        now = time.monotonic()
        to_add: List[str] = []
        with self.lock:
            if not self.auto_sync or not self.connected:
                return
            recent_ids = {e["id"] for e in self.entries[:2]}
            for e in self.entries:
                if e["kind"] in ("photo", "video") and e["id"] not in self.first_seen_standalone:
                    self.first_seen_standalone[e["id"]] = now
            for e in reversed(self.entries):  # oldest first
                if e["id"] in self.imported:
                    continue
                if e["kind"] == "live" and not self.sync_live:
                    continue
                if e["kind"] == "photo" and not self.sync_photo:
                    continue
                if e["kind"] == "video" and not self.sync_video:
                    continue
                if self.policy == "fromNow" and self.anchor_seq > 0 and e["sort_seq"] < self.anchor_seq:
                    continue
                # Dynamic grace window: 0.0s for standalone photos when camera future/post clip is OFF & ledger idle!
                if e["id"] in recent_ids and e["kind"] in ("photo", "video") and e["size"] < 140_000_000:
                    cfg = self.live_cfg
                    no_future_clip = bool(cfg.get("ready")) and int(cfg.get("fut", 0) or 0) == 0 and int(cfg.get("post", 0) or 0) == 0 and not cfg.get("pend")
                    grace_s = 0.0 if (e["kind"] == "photo" and no_future_clip) else (4.0 if e["kind"] == "video" else 4.5)
                    if grace_s > 0.0 and (now - self.first_seen_standalone.get(e["id"], now)) < grace_s:
                        continue
                to_add.append(e["id"])
        if to_add:
            n = self.enqueue(to_add, force=False)
            if n:
                self.log(f"⚡ 自动传输发现 {n} 项新素材，加入队列")

    def trigger_shot_burst(self, seconds: float = 5.5) -> None:
        self._burst_until = max(self._burst_until, time.monotonic() + seconds)
        self._refresh_ev.set()

    def _auto_refresh_loop(self) -> None:
        """Low-latency SSE-driven refresh (80ms on shot push; calm 6.0s idle fallback when SSE is live)."""
        while not self._stop.is_set():
            in_burst = time.monotonic() < self._burst_until
            if self._last_refresh_busy:
                wait_s = 1.8 if self.sse_connected else 1.2
            elif in_burst:
                wait_s = 1.0
            else:
                wait_s = 6.0 if self.sse_connected else 2.2
            woke = self._refresh_ev.wait(timeout=wait_s)
            if self._stop.is_set():
                return
            if woke:
                self._refresh_ev.clear()
                # Camera SSE fires AFTER SD write & ledger commit are complete -> 80ms settle is plenty!
                time.sleep(0.08)
            with self.lock:
                can_poll = bool(self.connected and self.host and not self.active_id)
            if can_poll:
                self.refresh_list(silent=True)

    def _sse_loop(self) -> None:
        """Subscribes to S9 GET /api/events for low-latency new-shot push."""
        while not self._stop.is_set():
            if not (self.connected and self.host):
                time.sleep(1.0)
                continue
            sock = None
            try:
                sock = socket.create_connection((self.host, self.port), timeout=5.0)
                self._sse_sock = sock
                sock.settimeout(20.0)
                req = (
                    f"GET /api/events HTTP/1.1\r\n"
                    f"Host: {self.host}:{self.port}\r\n"
                    f"Accept: text/event-stream\r\n"
                    f"Connection: keep-alive\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req)
                buf = b""
                header_done = False
                while not self._stop.is_set():
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    if not header_done:
                        idx = buf.find(b"\r\n\r\n")
                        if idx < 0:
                            continue
                        hdr = buf[:idx].decode("ascii", errors="replace")
                        if "200" not in hdr.splitlines()[0]:
                            break
                        header_done = True
                        with self.lock:
                            self.sse_connected = True
                        buf = buf[idx + 4 :]
                    while b"\n\n" in buf:
                        ev_raw, buf = buf.split(b"\n\n", 1)
                        txt = ev_raw.decode("utf-8", errors="replace")
                        if "event: shot" in txt or ('"seq"' in txt and "event: hello" not in txt):
                            self.log("📡 收到相机新拍推送，跟进刷新目录...")
                            self.trigger_shot_burst(5.5)
            except Exception:
                pass
            finally:
                with self.lock:
                    self.sse_connected = False
                self._sse_sock = None
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
            if self._stop.wait(timeout=3.0):
                return

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            self._queue_ev.wait(timeout=1.0)
            while not self._stop.is_set():
                with self.lock:
                    if not self.queue:
                        self._queue_ev.clear()
                        self.active_id = None
                        self.active_title = ""
                        self.active_stage = ""
                        self.active_progress = 0.0
                        self.active_mbps = 0.0
                        break
                    eid, force, save_mode = self.queue.pop(0)
                    entry = self.entry_map.get(eid)
                    if not entry or (not force and eid in self.imported):
                        continue
                    self.active_id = eid
                    self.active_title = entry["title"]
                    self.active_stage = "准备传输..."
                    self.active_progress = 0.02
                    self.active_mbps = 0.0
                self._execute_entry(entry, save_mode=save_mode)
                # Always trigger a fresh poll after finishing an item so shots taken during download appear immediately!
                self._refresh_ev.set()

    def _execute_entry(self, entry: Dict[str, Any], save_mode: str = "auto") -> None:
        work = tempfile.mkdtemp(prefix="s9live_")
        delay_cleanup = False
        self.log(f"📥 开始传输: {entry['title']} ({entry['size_text']})")
        try:
            kind = entry["kind"]
            if kind == "live" and save_mode == "photo_only":
                self._run_photo({"photo": entry["photo"]}, work)
                label = "24MP 照片"
            elif kind == "live" and save_mode == "video_only":
                vid_item = entry.get("past") or entry.get("future")
                if not vid_item:
                    raise RuntimeError("未找到配对视频文件")
                self._run_video({"video": vid_item}, work)
                label = f"{vid_item['ext']} 视频"
            elif kind == "live":
                self._run_live(entry, work)
                label = entry["badge"]
            elif kind == "photo":
                self._run_photo(entry, work)
                label = "24MP 照片"
            elif kind == "video":
                self._run_video(entry, work)
                label = f"{entry['video']['ext']} 视频"
            else:
                raise RuntimeError(f"不支持的类型: {kind}")

            with self.lock:
                if save_mode == "auto":
                    self.imported.add(entry["id"])
                self.synced_count += 1
                self.active_progress = 1.0
                if not self.queue:
                    self.active_id = None
                    self.active_title = ""
                    self.active_stage = ""
                    self.active_progress = 0.0
                    self.active_mbps = 0.0
            self.banner(f"已存入相册 · {entry['name']} ({label})", err=False)
            self._save_state()
        except Exception as e:
            if isinstance(e, TimeoutError) and getattr(e, "pk_step", 0) >= 2:
                delay_cleanup = True
            self.log(f"❌ 传输失败 {entry['title']}: {e}")
            self.banner(f"传输失败 · {entry['name']}: {e}", err=True)
        finally:
            with self.lock:
                if not self.queue:
                    self.active_id = None
                    self.active_title = ""
                    self.active_stage = ""
                    self.active_progress = 0.0
                    self.active_mbps = 0.0
            if delay_cleanup:
                threading.Timer(90.0, lambda p=work: _safe_cleanup_dir(p)).start()
            else:
                _safe_cleanup_dir(work)

    def _spawn_post_save_probe(self) -> None:
        """Arms silent C-level faulthandler watchdog (disarmed automatically once UI polls completion)."""
        self._arm_fh_watchdog(8.0)

    def _run_live(self, entry: Dict[str, Any], work: str) -> None:
        p = entry["photo"]
        pv = entry.get("past")
        fv = entry.get("future")

        asset_uuid = str(uuid.uuid4()).upper()
        out_jpg = os.path.join(work, f"S9_{asset_uuid[:8]}.JPG")
        out_mov = os.path.join(work, f"S9_{asset_uuid[:8]}.MOV")
        t_dl0 = time.monotonic()
        with self.lock:
            self.active_stage = "下载 24MP 原图..."
        self._download_to_file(p["p"], out_jpg, 0.02, 0.25)

        past_local = None
        fut_local = None
        if pv and fv:
            past_local = os.path.join(work, f"past.{pv['ext']}")
            with self.lock:
                self.active_stage = "下载前段(过去)视频..."
            self._download_to_file(pv["p"], past_local, 0.27, 0.28)
            fut_local = os.path.join(work, f"future.{fv['ext']}")
            with self.lock:
                self.active_stage = "下载后段(未来)视频..."
            self._download_to_file(fv["p"], fut_local, 0.55, 0.27)
        elif pv:
            past_local = os.path.join(work, f"past.{pv['ext']}")
            with self.lock:
                self.active_stage = "下载记录过去视频..."
            self._download_to_file(pv["p"], past_local, 0.27, 0.55)
        elif fv:
            fut_local = os.path.join(work, f"future.{fv['ext']}")
            with self.lock:
                self.active_stage = "下载拍后实况视频..."
            self._download_to_file(fv["p"], fut_local, 0.27, 0.55)
        t_mux0 = time.monotonic()

        with self.lock:
            self.active_stage = "零重编码裁剪 & 注入实况元数据..."
            self.active_progress = 0.85
        patch_jpeg_inplace(out_jpg, asset_uuid)

        # Single-pass fused PyGOP trim + Apple Live Photo mux (cuts local disk I/O in HALF!)
        fused_ok = False
        still_sec = 0.0
        cdate = p.get("iso") or None
        if past_local and not fut_local:
            raw_dur = get_mov_duration_sec(past_local)
            if raw_dur > 3.4:
                td = trim_mov_pure_python(past_local, out_mov, keep_tail_sec=3.0, asset_uuid=asset_uuid, creation_date=cdate)
                if td and td > 0.3 and os.path.exists(out_mov):
                    still_sec = max(0.0, td - 0.08)
                    fused_ok = True
                    self.log(f"✂️ 单遍封装快门前 {td:.2f}s (原长 {raw_dur:.1f}s)")
        elif fut_local and not past_local:
            raw_dur = get_mov_duration_sec(fut_local)
            if raw_dur > 3.5:
                td = trim_mov_pure_python(fut_local, out_mov, keep_head_sec=3.0, asset_uuid=asset_uuid, creation_date=cdate)
                if td and td > 0.3 and os.path.exists(out_mov):
                    still_sec = 0.0
                    fused_ok = True
                    self.log(f"✂️ 单遍封装拍后 {td:.2f}s (原长 {raw_dur:.1f}s)")
        if not fused_ok:
            vid_src, still_sec = trim_or_stitch_clips(past_local, fut_local, work, log_fn=self.log)
            build_live_mov(vid_src, out_mov, asset_uuid, still_sec, creation_date=cdate)
        t_pk0 = time.monotonic()

        with self.lock:
            self.active_stage = "写入 iPhone 相册 (24MP LIVE)..."
            self.active_progress = 0.95
        self.log(f"⏳ 开始写入相册: {entry['title']} (dl={t_mux0-t_dl0:.2f}s mux={t_pk0-t_mux0:.2f}s)")
        self._spawn_post_save_probe()
        def _set_stage(msg: str):
            with self.lock:
                self.active_stage = msg
        pk_info = self.saver.save_live_photo(
            out_jpg, out_mov, creation_ts=p.get("ts") or None, log_fn=self.log, stage_fn=_set_stage
        )
        t_end = time.monotonic()
        self.log(
            f"✅ 24MP 实况入库: {entry['title']} [{entry['badge']}, still={still_sec:.2f}s | "
            f"dl={t_mux0-t_dl0:.2f}s mux={t_pk0-t_mux0:.2f}s pk={t_end-t_pk0:.2f}s "
            f"same_tid={pk_info.get('same_tid')} blk={pk_info.get('blk_ms')}ms]"
        )

    def _run_photo(self, entry: Dict[str, Any], work: str) -> None:
        p = entry["photo"]
        dst = os.path.join(work, p["n"])
        t0 = time.monotonic()
        with self.lock:
            self.active_stage = "下载 24MP 原图..."
        self._download_to_file(p["p"], dst, 0.02, 0.90)
        t_pk0 = time.monotonic()
        with self.lock:
            self.active_stage = "写入 iPhone 相册..."
            self.active_progress = 0.95
        self.log(f"⏳ 开始写入原图: {p['n']} (dl={t_pk0-t0:.2f}s)")
        self._spawn_post_save_probe()
        def _set_stage(msg: str):
            with self.lock:
                self.active_stage = msg
        pk_info = self.saver.save_photo(dst, creation_ts=p.get("ts") or None, log_fn=self.log, stage_fn=_set_stage)
        t_end = time.monotonic()
        self.log(
            f"✅ 原图入库: {p['n']} [dl={t_pk0-t0:.2f}s pk={t_end-t_pk0:.2f}s "
            f"same_tid={pk_info.get('same_tid')} blk={pk_info.get('blk_ms')}ms]"
        )

    def _run_video(self, entry: Dict[str, Any], work: str) -> None:
        v = entry["video"]
        dst = os.path.join(work, v["n"])
        t0 = time.monotonic()
        with self.lock:
            self.active_stage = f"下载 {v['ext']} 视频..."
        self._download_to_file(v["p"], dst, 0.02, 0.90)
        t_pk0 = time.monotonic()
        with self.lock:
            self.active_stage = "写入 iPhone 相册..."
            self.active_progress = 0.95
        self.log(f"⏳ 开始写入视频: {v['n']} (dl={t_pk0-t0:.2f}s)")
        self._spawn_post_save_probe()
        def _set_stage(msg: str):
            with self.lock:
                self.active_stage = msg
        pk_info = self.saver.save_video(dst, creation_ts=v.get("ts") or None, log_fn=self.log, stage_fn=_set_stage)
        t_end = time.monotonic()
        self.log(
            f"✅ 视频入库: {v['n']} [dl={t_pk0-t0:.2f}s pk={t_end-t_pk0:.2f}s "
            f"same_tid={pk_info.get('same_tid')} blk={pk_info.get('blk_ms')}ms]"
        )

    def snapshot_state(self) -> Dict[str, Any]:
        with self.lock:
            entries_view = [
                {
                    "id": e["id"],
                    "kind": e["kind"],
                    "mode": e["mode"],
                    "badge": e["badge"],
                    "name": e["name"],
                    "title": e["title"],
                    "thumb_p": e["thumb_p"],
                    "size_text": e["size_text"],
                    "time_text": e["time_text"],
                    "sort_seq": e["sort_seq"],
                    "imported": e["id"] in self.imported,
                }
                for e in self.entries
            ]
            return {
                "ver": APP_VERSION,
                "build_hash": BUILD_HASH,
                "boot_id": self.boot_id,
                "server_time": datetime.now().strftime("%H:%M:%S"),
                "update_url": self.update_url,
                "connected": self.connected,
                "host": f"{self.host}:{self.port}" if self.host else "",
                "ping": self.ping_info,
                "sse": self.sse_connected,
                "ffmpeg": bool(get_ffmpeg_cmd()),
                "mock_photos": self.saver.mock,
                "autostart": self._autostart_cached,
                "auto_sync": self.auto_sync,
                "sync_live": self.sync_live,
                "sync_photo": self.sync_photo,
                "sync_video": self.sync_video,
                "policy": self.policy,
                "anchor_seq": self.anchor_seq,
                "active": {
                    "id": self.active_id,
                    "title": self.active_title,
                    "stage": self.active_stage,
                    "progress": round(self.active_progress, 3),
                    "mbps": round(self.active_mbps, 1),
                    "queued": len(self.queue),
                },
                "synced_count": self.synced_count,
                "banner": self.last_banner,
                "banner_err": self.last_banner_err,
                "entries": entries_view,
                "logs": ((["--- 上次退出前日志 ---"] + self.prev_logs + ["--- 当前会话日志 ---"]) if self.prev_logs else []) + self.logs[-40:],
            }


# ===========================================================================
# 5. Full-Screen Native-Style Dark UI (No External CDN, Local Offline UI)
# ===========================================================================

UI_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover">
<title>VividGate Lite</title>
<style>
:root{
  --bg:#090a0e; --bg2:#11131a; --card:#171923; --card2:#212432;
  --line:rgba(255,255,255,.09); --line2:rgba(255,255,255,.15);
  --txt:#f5f7fb; --sub:#8f98ab; --acc:#f5c542; --acc2:#ffd86b;
  --green:#2fd16b; --red:#ff5f63; --blue:#4da3ff;
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent;user-select:none}
html,body{
  margin:0;padding:0;min-height:100%;
  background:radial-gradient(120% 55% at 50% 0%,rgba(245,197,66,.07),transparent 55%),var(--bg);
  color:var(--txt);
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","PingFang SC",sans-serif;
  overscroll-behavior:none;
}
.top{
  position:sticky;top:0;z-index:20;
  background:rgba(9,10,14,.86);
  backdrop-filter:blur(22px);-webkit-backdrop-filter:blur(22px);
  border-bottom:1px solid var(--line);
  padding:calc(env(safe-area-inset-top) + 10px) 14px 10px;
}
.row{display:flex;align-items:center;justify-content:space-between;gap:8px;min-width:0}
.brand{display:flex;align-items:center;gap:7px;font-size:17px;font-weight:700;letter-spacing:-.2px;white-space:nowrap;flex:none}
.dot{width:8px;height:8px;border-radius:50%;background:#565d70;flex:none;transition:.25s}
.dot.on{background:var(--green);box-shadow:0 0 10px rgba(47,209,107,.75)}
.status-row{display:flex;align-items:center;gap:6px;margin-top:8px;overflow-x:auto;scrollbar-width:none}
.status-row::-webkit-scrollbar{display:none}
.pill{
  font-size:11px;font-weight:600;padding:3px 9px;border-radius:99px;
  background:rgba(255,255,255,.06);color:var(--sub);
  border:1px solid var(--line);white-space:nowrap;flex:none;
}
.pill.live{color:#111;background:linear-gradient(135deg,var(--acc2),var(--acc));border-color:transparent;font-weight:700}
.pill.sse{color:var(--green);border-color:rgba(47,209,107,.35);background:rgba(47,209,107,.12)}
.pill.ip{color:#cfd6e6}
.actions{display:flex;align-items:center;gap:6px;flex:none}
.btn{
  border:none;border-radius:11px;padding:7px 11px;font-size:13px;font-weight:600;
  background:var(--card2);color:var(--txt);cursor:pointer;white-space:nowrap;flex:none;
  border:1px solid var(--line);display:inline-flex;align-items:center;justify-content:center;gap:5px;
  transition:transform .12s,opacity .12s,background .15s;
}
.btn:active{transform:scale(.95);opacity:.82}
.btn.pri{background:linear-gradient(135deg,var(--acc2),var(--acc));color:#111;border-color:transparent;font-weight:700}
.btn.ok{background:linear-gradient(135deg,#3fe07b,#25bc5e);color:#061f10;border-color:transparent;font-weight:700}
.btn.blue{background:var(--blue);color:#fff;border-color:transparent}
.btn.ghost{background:rgba(255,255,255,.05);color:var(--sub)}
.btn.sm{padding:6px 10px;font-size:12px;border-radius:9px}
.ctrl{margin-top:9px;display:flex;align-items:center;justify-content:space-between;gap:8px}
.tabs{
  display:flex;gap:3px;padding:3px;border-radius:12px;
  background:rgba(255,255,255,.05);border:1px solid var(--line);
  overflow-x:auto;scrollbar-width:none;min-width:0;
}
.tabs::-webkit-scrollbar{display:none}
.tab{
  padding:5px 10px;border-radius:9px;font-size:12px;font-weight:600;
  background:transparent;color:var(--sub);border:none;white-space:nowrap;flex:none;
}
.tab.act{background:var(--txt);color:#101218;box-shadow:0 2px 8px rgba(0,0,0,.35)}
.switch-wrap{
  display:flex;align-items:center;gap:6px;font-size:12px;font-weight:600;color:#d6dce8;
  background:rgba(255,255,255,.05);padding:5px 8px 5px 10px;border-radius:12px;
  border:1px solid var(--line);white-space:nowrap;flex:none;
}
.sw{width:36px;height:21px;border-radius:99px;background:#363b4e;position:relative;transition:.2s;flex:none}
.sw.on{background:var(--green)}
.sw::after{content:"";position:absolute;top:2px;left:2px;width:17px;height:17px;border-radius:50%;background:#fff;transition:.2s;box-shadow:0 1px 4px rgba(0,0,0,.35)}
.sw.on::after{left:17px}
.pref-strip{
  margin-top:8px;display:none;align-items:center;gap:6px;overflow-x:auto;scrollbar-width:none;
}
.pref-strip.show{display:flex}
.chip{
  font-size:11px;font-weight:600;padding:5px 10px;border-radius:99px;
  background:rgba(255,255,255,.04);color:var(--sub);border:1px solid var(--line);
  white-space:nowrap;flex:none;display:inline-flex;align-items:center;gap:4px;
}
.chip.on{background:rgba(47,209,107,.14);color:#7ff0a6;border-color:rgba(47,209,107,.4)}
.banner{
  margin:10px 14px 0;padding:10px 13px;border-radius:13px;
  background:rgba(47,209,107,.1);border:1px solid rgba(47,209,107,.32);
  color:#bff7d3;font-size:13px;font-weight:500;display:none;
}
.banner.show{display:flex;align-items:center;justify-content:space-between;gap:8px}
.banner.err{background:rgba(255,95,99,.12);border-color:rgba(255,95,99,.4);color:#ffb3b5}
.prog{
  margin:10px 14px 0;padding:12px 14px;border-radius:15px;
  background:linear-gradient(135deg,#1b1f2c,#141722);
  border:1px solid rgba(245,197,66,.38);box-shadow:0 8px 24px rgba(0,0,0,.35);display:none;
}
.prog.show{display:block}
.pbar{height:6px;border-radius:99px;background:rgba(255,255,255,.1);overflow:hidden;margin-top:9px}
.pfill{height:100%;background:linear-gradient(90deg,var(--acc),var(--green));width:0%;transition:width .18s}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;padding:10px 10px 124px}
.cell{
  position:relative;aspect-ratio:3/2;background:var(--card);border-radius:10px;
  overflow:hidden;border:1px solid var(--line);box-shadow:0 4px 12px rgba(0,0,0,.28);
}
.cell img{width:100%;height:100%;object-fit:cover;display:block;transition:transform .2s}
.cell:active img{transform:scale(.97)}
.badge{
  position:absolute;top:5px;left:5px;font-size:9.5px;font-weight:700;
  padding:2px 6px;border-radius:6px;background:rgba(10,12,18,.74);color:#eef2fa;
  backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);letter-spacing:.1px;
}
.badge.live{background:rgba(245,197,66,.94);color:#111}
.done{
  position:absolute;top:5px;right:5px;width:19px;height:19px;border-radius:50%;
  background:var(--green);color:#062110;font-size:11px;font-weight:900;
  display:flex;align-items:center;justify-content:center;box-shadow:0 2px 6px rgba(0,0,0,.45);
}
.selbox{
  position:absolute;top:5px;right:5px;width:22px;height:22px;border-radius:50%;
  border:2px solid #fff;background:rgba(0,0,0,.45);
  display:flex;align-items:center;justify-content:center;font-size:12px;font-weight:800;
}
.selbox.on{background:var(--blue);border-color:var(--blue);color:#fff}
.meta{
  position:absolute;left:0;right:0;bottom:0;padding:16px 6px 5px;
  background:linear-gradient(transparent,rgba(0,0,0,.84));
  font-size:9.5px;font-weight:600;display:flex;justify-content:space-between;color:#e8edf6;
}
.empty{
  grid-column:1/-1;text-align:center;padding:64px 24px;color:var(--sub);line-height:1.9;
}
.empty-ico{font-size:38px;margin-bottom:8px;opacity:.9}
.dock{
  position:fixed;left:14px;right:14px;bottom:calc(env(safe-area-inset-bottom) + 14px);z-index:30;
  background:rgba(23,25,35,.94);backdrop-filter:blur(20px);-webkit-backdrop-filter:blur(20px);
  border:1px solid var(--line2);border-radius:18px;padding:10px 12px;
  display:none;align-items:center;justify-content:space-between;gap:8px;
  box-shadow:0 16px 36px rgba(0,0,0,.55);
}
.dock.show{display:flex}
.modal{
  position:fixed;inset:0;z-index:50;background:rgba(0,0,0,.78);
  backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);
  display:none;flex-direction:column;justify-content:flex-end;
}
.modal.show{display:flex}
.sheet{
  background:linear-gradient(180deg,#1a1d28,#13151e);
  border-top-left-radius:24px;border-top-right-radius:24px;
  padding:10px 16px calc(env(safe-area-inset-bottom) + 20px);
  border-top:1px solid var(--line2);max-height:90vh;overflow:auto;
}
.grab{width:38px;height:4px;border-radius:99px;background:rgba(255,255,255,.22);margin:0 auto 12px}
.preview-wrap{position:relative;border-radius:14px;overflow:hidden;background:#07080c;border:1px solid var(--line)}
.preview-img{width:100%;max-height:44vh;object-fit:contain;display:block}
.hd-btn{
  position:absolute;right:8px;bottom:8px;font-size:11px;font-weight:600;
  padding:5px 10px;border-radius:99px;border:1px solid rgba(255,255,255,.2);
  background:rgba(12,14,20,.78);color:#fff;backdrop-filter:blur(8px);
}
.sec-title{font-size:12px;font-weight:700;color:var(--sub);margin:14px 0 8px;letter-spacing:.3px}
.card-box{background:rgba(255,255,255,.04);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.item-row{display:flex;align-items:center;justify-content:space-between;padding:12px 13px;gap:10px}
.item-row+.item-row{border-top:1px solid var(--line)}
.item-title{font-size:14px;font-weight:600}
.item-sub{font-size:11px;color:var(--sub);margin-top:2px}
.inp{
  width:100%;padding:11px 13px;border-radius:12px;border:1px solid var(--line2);
  background:#0d0f16;color:var(--txt);font-size:15px;margin:10px 0;outline:none;
  user-select:text;-webkit-user-select:text;
}
.inp:focus{border-color:var(--acc)}
.logs{
  font-family:ui-monospace,Menlo,monospace;font-size:11px;line-height:1.5;color:#a7b2c7;
  background:#090a0f;padding:10px;border-radius:11px;max-height:34vh;overflow:auto;
  white-space:pre-wrap;word-break:break-all;border:1px solid var(--line);margin-top:8px;
}
</style>
</head>
<body>
<div class="top">
  <div class="row">
    <div class="brand">
      <span id="dot" class="dot"></span>
      <span>VividGate Lite</span>
    </div>
    <div class="actions">
      <button class="btn sm" onclick="openSettings()">设置</button>
      <button class="btn sm" onclick="openIpModal()">IP</button>
      <button class="btn sm pri" id="btnScan" onclick="connectCam()">扫描</button>
    </div>
  </div>
  <div class="status-row">
    <span id="camBadge" class="pill ip">未连接相机</span>
    <span id="wifiBadge" class="pill" style="display:none"></span>
    <span id="sseBadge" class="pill sse" style="display:none">● 实时推送</span>
    <span id="countBadge" class="pill" style="display:none"></span>
  </div>
  <div class="ctrl">
    <div class="tabs">
      <button class="tab act" data-f="all" onclick="setFilter('all',this)">全部</button>
      <button class="tab" data-f="live" onclick="setFilter('live',this)">实况</button>
      <button class="tab" data-f="video" onclick="setFilter('video',this)">视频</button>
      <button class="tab" data-f="photo" onclick="setFilter('photo',this)">照片</button>
    </div>
    <div class="actions">
      <button class="btn sm" id="btnMulti" onclick="toggleMulti()">多选</button>
      <div class="switch-wrap" onclick="toggleAuto()">
        <span>自动传</span>
        <div id="autoSw" class="sw"></div>
      </div>
    </div>
  </div>
  <div id="prefStrip" class="pref-strip">
    <span style="font-size:11px;color:var(--sub);white-space:nowrap">自动传:</span>
    <button id="chLive" class="chip" onclick="togglePref('sync_live')">◎ 实况</button>
    <button id="chPhoto" class="chip" onclick="togglePref('sync_photo')">📷 照片</button>
    <button id="chVideo" class="chip" onclick="togglePref('sync_video')">🎬 视频</button>
  </div>
</div>

<div id="banner" class="banner" onclick="if(this.classList.contains('err') && pollFailCount>=3){location.reload();}else{this.classList.remove('show');}"></div>
<div id="prog" class="prog">
  <div class="row">
    <strong id="pTitle" style="font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">传输中...</strong>
    <span id="pSpeed" class="pill live">0%</span>
  </div>
  <div id="pStage" style="font-size:12px;color:var(--sub);margin-top:4px"></div>
  <div class="pbar"><div id="pFill" class="pfill"></div></div>
</div>

<div id="grid" class="grid">
  <div class="empty">
    <div class="empty-ico">📷</div>
    <div>连接松下 S9 相机后点击右上角 <b>扫描</b></div>
    <div style="font-size:12px;opacity:.78">支持传输 24MP Live Photo、独立照片与视频至系统相册</div>
  </div>
</div>

<div id="dock" class="dock">
  <span id="selCount" style="font-size:13px;font-weight:700">已选 0 项</span>
  <div class="actions">
    <button class="btn sm" onclick="selectUnimported()">选未传</button>
    <button class="btn sm ok" onclick="saveSelected()">存入相册</button>
  </div>
</div>

<div id="detailModal" class="modal" onclick="if(event.target===this)closeModal('detailModal')">
  <div class="sheet">
    <div class="grab"></div>
    <div class="preview-wrap">
      <img id="dImg" class="preview-img" src="">
      <button id="btnHD" class="hd-btn" style="display:none" onclick="loadFullPreview()">查看 24MP 原图</button>
    </div>
    <div class="row" style="margin-top:13px">
      <div style="min-width:0">
        <div id="dTitle" style="font-size:16px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"></div>
        <div id="dMeta" style="font-size:12px;color:var(--sub);margin-top:3px"></div>
      </div>
      <span id="dBadge" class="pill live"></span>
    </div>
    <div id="dActions" style="margin-top:14px;display:flex;flex-direction:column;gap:8px"></div>
  </div>
</div>

<div id="ipModal" class="modal" onclick="if(event.target===this)closeModal('ipModal')">
  <div class="sheet">
    <div class="grab"></div>
    <div style="font-size:16px;font-weight:700">连接相机地址</div>
    <div style="font-size:12px;color:var(--sub);margin-top:4px">相机 5GHz 热点默认 192.168.54.1，个人热点一般为 172.20.10.4</div>
    <input id="ipInput" class="inp" placeholder="192.168.54.1 或 172.20.10.4">
    <div class="row" style="margin-top:6px">
      <button class="btn" style="flex:1" onclick="closeModal('ipModal')">取消</button>
      <button class="btn pri" style="flex:1" onclick="connectManualIp()">立即连接</button>
    </div>
  </div>
</div>

<div id="settingsModal" class="modal" onclick="if(event.target===this)closeModal('settingsModal')">
  <div class="sheet">
    <div style="position:sticky;top:-10px;z-index:6;background:linear-gradient(180deg,#1a1d28 85%,rgba(26,29,40,0));padding:10px 0 10px;margin:-10px 0 2px">
      <div class="grab"></div>
      <div class="row">
        <strong style="font-size:17px">设置</strong>
        <button class="btn sm pri" onclick="closeModal('settingsModal')">返回相册</button>
      </div>
    </div>

    <div class="sec-title">自动传输内容选择</div>
    <div class="card-box">
      <div class="item-row" onclick="togglePref('sync_live')">
        <div>
          <div class="item-title">实况 Live Photo</div>
          <div class="item-sub">将 24MP 静态照片与配对视频合成写入系统相册</div>
        </div>
        <div id="swLive" class="sw"></div>
      </div>
      <div class="item-row" onclick="togglePref('sync_photo')">
        <div>
          <div class="item-title">独立照片 (24MP JPG)</div>
          <div class="item-sub">直接保存未配对的单张原图</div>
        </div>
        <div id="swPhoto" class="sw"></div>
      </div>
      <div class="item-row" onclick="togglePref('sync_video')">
        <div>
          <div class="item-title">独立视频 (MOV / MP4)</div>
          <div class="item-sub">直接保存单独录制的视频原片</div>
        </div>
        <div id="swVideo" class="sw"></div>
      </div>
    </div>

    <div class="sec-title">通用与连接</div>
    <div class="card-box">
      <div class="item-row" onclick="toggleAutostart()">
        <div>
          <div class="item-title">启动自动进入相册</div>
          <div class="item-sub">打开应用时自动直达相册界面</div>
        </div>
        <div id="autoStartSw" class="sw"></div>
      </div>
      <div class="item-row">
        <div>
          <div class="item-title">客户端在线更新</div>
          <div class="item-sub" id="updSub">当前版本 v1.0-rc1（需连普通 Wi-Fi 或蜂窝网）</div>
        </div>
        <button id="btnUpdate" class="btn sm pri" onclick="runInAppUpdate()">检查更新</button>
      </div>
      <div class="item-row">
        <div>
          <div class="item-title">已传标记管理</div>
          <div class="item-sub">清空本地已入库记录，方便重新批量传输</div>
        </div>
        <button class="btn sm" onclick="resetHistory()">清空标记</button>
      </div>
    </div>

    <div class="sec-title">高级</div>
    <div class="card-box">
      <div class="item-row" onclick="toggleAdvLogs()">
        <div>
          <div class="item-title">运行状态与日志</div>
          <div class="item-sub" id="verSub">VividGate Lite</div>
        </div>
        <span id="advArrow" style="color:var(--sub);font-size:12px">展开 ▾</span>
      </div>
    </div>
    <div id="advBox" style="display:none">
      <div class="row" style="margin-bottom:8px;gap:6px">
        <button id="tabAppLog" class="btn sm acc" style="flex:1" onclick="setLogTab('app')">手机日志</button>
        <button id="tabCamLog" class="btn sm" style="flex:1" onclick="setLogTab('cam')">机身日志</button>
        <button id="btnCopyLog" class="btn sm ghost" onclick="copyCurrentLog()">复制</button>
      </div>
      <div id="hbSub" style="font-size:11px;color:var(--sub);margin-bottom:4px"></div>
      <div id="logBox" class="logs"></div>
      <div class="row" style="margin-top:10px">
        <button class="btn sm" style="flex:1" onclick="refreshLogsNow()">刷新日志</button>
        <button class="btn sm" style="flex:1" onclick="refreshList()">刷新目录</button>
        <button class="btn sm" style="flex:1;color:#ff9b9b" onclick="quitToTerm()">退出服务</button>
      </div>
      <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--line)">
        <div style="font-size:11px;color:var(--sub);margin-bottom:4px">更新源地址（自动记忆安装来源，可切换局域网/官方源）</div>
        <input id="updUrlInput" class="inp" style="margin:4px 0 6px;font-size:12px;padding:8px 10px" placeholder="https://vividgate.netlify.app/payload/client.dat">
        <div class="row" style="gap:6px">
          <button class="btn sm" style="flex:1" onclick="saveUpdateUrl()">保存更新源</button>
          <button class="btn sm ghost" style="flex:1" onclick="resetUpdateUrl()">恢复官方源</button>
        </div>
      </div>
      <button class="btn" style="width:100%;margin-top:12px" onclick="closeModal('settingsModal')">返回相册</button>
    </div>
  </div>
</div>

<script>
let S = {entries:[], auto_sync:false, sync_live:true, sync_photo:true, sync_video:true, connected:false};
let filter = 'all';
let multi = false;
let selected = new Set();
let curDetail = null;
let lastEntriesKey = '';
let pollBusy = false;
let pollStartTs = 0;
let pollFailCount = 0;
let lastPollOkTs = 0;
let lastBannerShown = '';
let logTab = 'app';
let lastCamLog = '(点击刷新读取机身日志)';
let otaRestarting = false;
let updatingApp = false;

async function api(path, body, timeoutMs = 4500){
  const ctrl = (typeof AbortController !== 'undefined') ? new AbortController() : null;
  let tid1 = null, tid2 = null;
  try{
    const sep = path.includes('?') ? '&' : '?';
    const url = body ? path : (path + sep + '_t=' + Date.now());
    const opt = body
      ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), cache:'no-store'}
      : {cache:'no-store'};
    if(ctrl) opt.signal = ctrl.signal;
    // Double safety: AbortController + Promise.race hard deadline (never hangs forever in iOS WKWebView!)
    const fetchP = fetch(url, opt).then(r => r.json());
    const hardP = new Promise((_, rej) => {
      tid1 = setTimeout(() => { try{ if(ctrl) ctrl.abort(); }catch(e){} }, timeoutMs);
      tid2 = setTimeout(() => rej(new Error('timeout')), timeoutMs + 500);
    });
    return await Promise.race([fetchP, hardP]);
  } finally {
    if(tid1) clearTimeout(tid1);
    if(tid2) clearTimeout(tid2);
  }
}

function setFilter(f, el){
  filter = f;
  document.querySelectorAll('.tab').forEach(b=>b.classList.remove('act'));
  el.classList.add('act');
  renderGrid(true);
}

function toggleMulti(){
  multi = !multi;
  selected.clear();
  document.getElementById('btnMulti').className = multi ? 'btn sm blue' : 'btn sm';
  document.getElementById('btnMulti').textContent = multi ? '完成' : '多选';
  document.getElementById('dock').classList.toggle('show', multi);
  updateSelCount();
  renderGrid(true);
}

function updateSelCount(){
  document.getElementById('selCount').textContent = '已选 ' + selected.size + ' 项';
}

function selectUnimported(){
  filteredEntries().forEach(e=>{ if(!e.imported) selected.add(e.id); });
  updateSelCount();
  renderGrid(true);
}

async function saveSelected(){
  if(!selected.size) return;
  const ids = Array.from(selected);
  await api('/local/save', {ids, force:true, save_mode:'auto'});
  toggleMulti();
  pollState(true);
}

function filteredEntries(){
  if(filter === 'all') return S.entries || [];
  return (S.entries || []).filter(e => e.kind === filter);
}

let lastIdsKey = '';
function renderGrid(force){
  const list = filteredEntries();
  const idsKey = filter + '|' + (S.connected?'1':'0') + '|' + list.map(e=>e.id).join(',');
  const fullKey = idsKey + '|' + multi + '|' + list.map(e=>(e.imported?'1':'0')+(selected.has(e.id)?'s':'')).join('');
  if(!force && fullKey === lastEntriesKey) return;
  lastEntriesKey = fullKey;
  const g = document.getElementById('grid');
  if(!list.length){
    lastIdsKey = '';
    g.innerHTML = S.connected
      ? '<div class="empty"><div class="empty-ico">🗂️</div><div>当前分类下暂无素材</div></div>'
      : '<div class="empty"><div class="empty-ico">📷</div><div>连接松下 S9 相机后点击右上角 <b>扫描</b></div><div style="font-size:12px;opacity:.78">支持传输 24MP Live Photo、独立照片与视频至系统相册</div></div>';
    return;
  }
  // Fast in-place badge update when list items haven't changed (NEVER destroys/reloads <img> thumbnails!)
  if(idsKey === lastIdsKey && g.children.length === list.length){
    for(let i = 0; i < list.length; i++){
      const e = list[i], cell = g.children[i];
      const sel = selected.has(e.id);
      const slot = cell.querySelector('.corner-slot');
      if(slot){
        slot.innerHTML = multi
          ? `<div class="selbox ${sel?'on':''}">${sel?'✓':''}</div>`
          : (e.imported ? '<div class="done">✓</div>' : '');
      }
    }
    return;
  }
  lastIdsKey = idsKey;
  g.innerHTML = list.map(e => {
    const isLive = e.kind === 'live';
    const sel = selected.has(e.id);
    const thumb = '/proxy/thumb?p=' + encodeURIComponent(e.thumb_p);
    const badgeTxt = isLive ? ('◎ ' + e.badge) : e.badge;
    const corner = multi
      ? `<div class="selbox ${sel?'on':''}">${sel?'✓':''}</div>`
      : (e.imported ? '<div class="done">✓</div>' : '');
    return `<div class="cell" onclick="onCell('${encodeURIComponent(e.id)}')">
      <img loading="lazy" src="${thumb}" data-base="${thumb}" data-try="0" onerror="retryThumb(this)" alt="">
      <div class="badge ${isLive?'live':''}">${badgeTxt}</div>
      <div class="corner-slot">${corner}</div>
      <div class="meta"><span>${e.name}</span><span>${e.size_text}</span></div>
    </div>`;
  }).join('');
}

function retryThumb(img){
  const n = parseInt(img.dataset.try || '0', 10);
  if(n >= 8) return;
  img.dataset.try = String(n + 1);
  const base = img.dataset.base || img.src.split('&_r=')[0];
  const delay = n === 0 ? 250 : (500 + n * 750);
  setTimeout(() => { img.src = base + '&_r=' + (n + 1) + '_' + Date.now(); }, delay);
}

function onCell(encId){
  const id = decodeURIComponent(encId);
  if(multi){
    if(selected.has(id)) selected.delete(id); else selected.add(id);
    updateSelCount();
    renderGrid(true);
    return;
  }
  const e = (S.entries||[]).find(x=>x.id===id);
  if(!e) return;
  curDetail = e;
  document.getElementById('dImg').src = '/proxy/thumb?p=' + encodeURIComponent(e.thumb_p);
  const btnHD = document.getElementById('btnHD');
  btnHD.style.display = (e.kind === 'live' || e.kind === 'photo') ? '' : 'none';
  btnHD.textContent = '查看高清原图';
  document.getElementById('dTitle').textContent = e.title;
  document.getElementById('dMeta').textContent = `${e.size_text}${e.time_text ? ' · ' + e.time_text : ''}${e.imported ? ' · 已入库' : ''}`;
  document.getElementById('dBadge').textContent = e.kind === 'live' ? ('◎ ' + e.badge) : e.badge;

  const act = document.getElementById('dActions');
  if(e.kind === 'live'){
    act.innerHTML = `
      <button class="btn ok" style="width:100%;padding:12px" onclick="saveDetail('auto')">◎ 存为 24MP 实况 Live Photo</button>
      <div class="row">
        <button class="btn" style="flex:1;padding:10px" onclick="saveDetail('photo_only')">仅存 24MP 照片</button>
        <button class="btn" style="flex:1;padding:10px" onclick="saveDetail('video_only')">仅存原视频</button>
      </div>
      <button class="btn ghost sm" style="width:100%" onclick="setAnchorFromDetail()">设为自动同步起点</button>
    `;
  } else if(e.kind === 'photo'){
    act.innerHTML = `
      <button class="btn ok" style="width:100%;padding:12px" onclick="saveDetail('auto')">存入相册 (24MP 原图)</button>
      <button class="btn ghost sm" style="width:100%" onclick="setAnchorFromDetail()">设为自动同步起点</button>
    `;
  } else {
    act.innerHTML = `
      <button class="btn ok" style="width:100%;padding:12px" onclick="saveDetail('auto')">存入相册 (原片视频)</button>
      <button class="btn ghost sm" style="width:100%" onclick="setAnchorFromDetail()">设为自动同步起点</button>
    `;
  }
  document.getElementById('detailModal').classList.add('show');
}

function loadFullPreview(){
  if(!curDetail) return;
  const b = document.getElementById('btnHD');
  b.textContent = '加载中...';
  const img = document.getElementById('dImg');
  img.onload = () => { b.style.display = 'none'; img.onload = null; };
  img.src = '/proxy/file?p=' + encodeURIComponent(curDetail.thumb_p);
}

async function saveDetail(mode){
  if(!curDetail) return;
  closeModal('detailModal');
  try{
    await api('/local/save', {ids:[curDetail.id], force:true, save_mode:mode || 'auto'});
  } catch(e){
    showLocalBanner('提交保存任务失败，请重试', true);
  }
  pollState(true);
}

async function setAnchorFromDetail(){
  if(!curDetail) return;
  closeModal('detailModal');
  await api('/local/autosync', {enable:true, policy:'fromNow', anchor_seq:curDetail.sort_seq});
  pollState(true);
}

function openIpModal(){
  document.getElementById('ipInput').value = S.host || '192.168.54.1';
  document.getElementById('ipModal').classList.add('show');
}
function renderLogBox(){
  document.getElementById('logBox').textContent = (logTab === 'cam') ? lastCamLog : (S.logs||[]).join('\n');
}
function setLogTab(t){
  logTab = t;
  document.getElementById('tabAppLog').className = 'btn sm' + (t==='app' ? ' acc' : '');
  document.getElementById('tabCamLog').className = 'btn sm' + (t==='cam' ? ' acc' : '');
  renderLogBox();
  if(t === 'cam') fetchCamLog();
}
async function fetchCamLog(){
  document.getElementById('logBox').textContent = '正在读取机身日志...';
  try{
    const r = await api('/local/cam_log', null, 4500);
    lastCamLog = (r && r.log) ? r.log : '(无机身日志)';
  } catch(e){
    lastCamLog = '(读取机身日志超时: ' + (e && e.message ? e.message : e) + ')';
  }
  renderLogBox();
}
function refreshLogsNow(){
  if(logTab === 'cam') fetchCamLog();
  else pollState(true);
}
function copyCurrentLog(){
  const txt = document.getElementById('logBox').textContent || '';
  const btn = document.getElementById('btnCopyLog');
  const markOk = () => {
    if(btn){ btn.textContent = '✅ 已复制'; setTimeout(()=>{ btn.textContent = '复制'; }, 1800); }
    showLocalBanner('已复制当前日志', false);
  };
  const fallbackCopy = () => {
    try{
      const ta = document.createElement('textarea');
      ta.value = txt;
      ta.style.cssText = 'position:fixed;left:-9999px;top:0';
      document.body.appendChild(ta);
      ta.focus(); ta.select();
      const ok = document.execCommand && document.execCommand('copy');
      document.body.removeChild(ta);
      if(ok) markOk();
    } catch(e){}
  };
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(txt).then(markOk).catch(fallbackCopy);
  } else {
    fallbackCopy();
  }
}
function openSettings(){
  const bh = S.build_hash ? ` · ${S.build_hash}` : '';
  document.getElementById('verSub').textContent = `VividGate Lite v${S.ver || '1.0-rc1'}${bh}`;
  if(!updatingApp){
    document.getElementById('updSub').textContent = `当前版本 v${S.ver || '1.0-rc1'}${bh}（需连普通 Wi-Fi 或蜂窝网）`;
  }
  const ui = document.getElementById('updUrlInput');
  if(ui && document.activeElement !== ui){
    ui.value = S.update_url || '';
  }
  renderLogBox();
  document.getElementById('settingsModal').classList.add('show');
}
async function runInAppUpdate(){
  if(updatingApp) return;
  updatingApp = true;
  const btn = document.getElementById('btnUpdate');
  const sub = document.getElementById('updSub');
  btn.textContent = '检查中...';
  sub.textContent = '正在连接更新源并校验签名...';
  try{
    const r = await api('/local/update', {}, 15000);
    if(!r.ok){
      const msg = r.error || '更新失败';
      sub.textContent = '❌ ' + msg;
      showLocalBanner(msg, true);
      return;
    }
    if(r.up_to_date){
      const txt = `✅ 已是最新版本 (v${S.ver || '1.0-rc1'} · ${r.hash})`;
      sub.textContent = txt;
      showLocalBanner(txt, false);
      return;
    }
    if(r.updated){
      otaRestarting = true;
      const txt = `✅ 已更新 (${r.old_hash} → ${r.new_hash})，正在热重启...`;
      sub.textContent = txt;
      btn.textContent = '重启中...';
      showLocalBanner(txt, false);
      const targetHash = r.new_hash;
      const prevBoot = S.boot_id || '';
      setTimeout(async () => {
        for(let i = 0; i < 32; i++){
          try{
            const st = await api('/local/state', null, 1200);
            if(st && st.build_hash === targetHash && (!prevBoot || st.boot_id !== prevBoot)){
              window.location.replace('/?_v=' + encodeURIComponent(st.build_hash));
              return;
            }
          } catch(e){}
          await new Promise(res => setTimeout(res, 350));
        }
        window.location.replace('/?_v=' + Date.now());
      }, 650);
      return;
    }
  } catch(e){
    const msg = '检查更新超时，请确认手机已切回普通 Wi-Fi 或蜂窝网';
    sub.textContent = '❌ ' + msg;
    showLocalBanner(msg, true);
  } finally {
    if(!otaRestarting){
      updatingApp = false;
      btn.textContent = '检查更新';
    }
  }
}
async function saveUpdateUrl(){
  const inp = document.getElementById('updUrlInput');
  const u = (inp ? inp.value : '').trim();
  const r = await api('/local/update_url', {url: u});
  if(r.ok){
    showLocalBanner('已保存更新源地址', false);
    pollState(true);
  } else {
    showLocalBanner(r.error || '更新源无效', true);
  }
}
async function resetUpdateUrl(){
  const r = await api('/local/update_url', {url: 'default'});
  if(r.ok){
    const inp = document.getElementById('updUrlInput');
    if(inp) inp.value = r.update_url || '';
    showLocalBanner('已恢复官方更新源', false);
    pollState(true);
  }
}
function toggleAdvLogs(){
  const b = document.getElementById('advBox');
  const open = b.style.display === 'none';
  b.style.display = open ? 'block' : 'none';
  document.getElementById('advArrow').textContent = open ? '收起 ▴' : '展开 ▾';
  if(open){
    renderLogBox();
    if(logTab === 'cam') fetchCamLog();
  }
}
function closeModal(id){ document.getElementById(id).classList.remove('show'); }

let connecting = false;
async function connectCam(){
  if(connecting) return;
  connecting = true;
  const b = document.getElementById('btnScan');
  b.textContent = S.connected ? '刷新中' : '扫描中';
  try{
    if(S.connected){
      const r = await api('/local/refresh', {}, 8000);
      if(r.busy){
        showLocalBanner('相机正在拍摄写卡，稍后自动刷新', false);
      } else if(r.ok){
        const el = document.getElementById('banner');
        if(el && el.classList.contains('err')) el.classList.remove('show');
      } else {
        const r2 = await api('/local/connect', {}, 8000);
        if(!r2.ok && r2.error) showLocalBanner(r2.error, true);
      }
    } else {
      const r = await api('/local/connect', {}, 8000);
      if(!r.ok && r.error) showLocalBanner(r.error, true);
    }
  } catch(e){
    showLocalBanner(S.connected ? '相机忙碌中，稍后自动重试' : '连接超时，请检查相机 Wi-Fi 后重试', !S.connected);
  } finally {
    connecting = false;
    b.textContent = S.connected ? '刷新' : '扫描';
    pollState(true);
  }
}

async function connectManualIp(){
  const ip = document.getElementById('ipInput').value.trim();
  closeModal('ipModal');
  if(!ip) return;
  const r = await api('/local/connect', {host:ip}, 8000);
  if(!r.ok && r.error) showLocalBanner(r.error, true);
  pollState(true);
}

async function refreshList(){
  await api('/local/refresh', {}, 12000);
  pollState(true);
}

async function resetHistory(){
  await api('/local/reset_history', {});
  pollState(true);
}

async function toggleAutostart(){
  const r = await api('/local/autostart', {enable:!S.autostart});
  if(r.ok){
    showLocalBanner(r.autostart ? '已开启：下次打开应用自动直达相册' : '已关闭自动进入相册', false);
  }
  pollState(true);
}

async function togglePref(key){
  const body = {};
  body[key] = !S[key];
  await api('/local/prefs', body);
  pollState(true);
}

async function quitToTerm(){
  try { await api('/local/quit', {}); } catch(e){}
  showLocalBanner('已安全退出服务', false);
  closeModal('settingsModal');
}

async function toggleAuto(){
  await api('/local/autosync', {enable:!S.auto_sync, policy:'fromNow'});
  pollState(true);
}

function showLocalBanner(txt, err){
  const el = document.getElementById('banner');
  el.textContent = txt;
  el.className = 'banner show' + (err ? ' err' : '');
}

async function pollState(force){
  const nowMs = Date.now();
  if(pollBusy && !force && (nowMs - pollStartTs < 5000)) return;
  pollBusy = true;
  pollStartTs = nowMs;
  try{
    S = await api('/local/state', null, 3500);
    lastPollOkTs = Date.now();
    if(pollFailCount >= 3){
      const el = document.getElementById('banner');
      if(el && el.classList.contains('err')) el.classList.remove('show');
    }
    pollFailCount = 0;
    document.getElementById('dot').className = 'dot' + (S.connected ? ' on' : '');
    const cb = document.getElementById('camBadge');
    cb.textContent = S.connected ? `DC-S9 · ${S.host.split(':')[0]}` : '未连接相机';

    const wb = document.getElementById('wifiBadge');
    const mhz = S.ping && S.ping.wifi_mhz;
    if(S.connected && mhz){
      wb.style.display = '';
      wb.textContent = (mhz >= 5000 ? '5GHz' : '2.4GHz') + (S.ping.wifi_mbps ? ` · ${S.ping.wifi_mbps}M` : '');
    } else {
      wb.style.display = 'none';
    }

    document.getElementById('sseBadge').style.display = (S.connected && S.sse) ? '' : 'none';

    const cnt = document.getElementById('countBadge');
    const es = S.entries || [];
    if(S.connected){
      const nl = es.filter(x=>x.kind==='live').length;
      const nv = es.filter(x=>x.kind==='video').length;
      const np = es.filter(x=>x.kind==='photo').length;
      cnt.style.display = '';
      cnt.textContent = `${nl}实况 · ${nv}视频 · ${np}照片`;
    } else {
      cnt.style.display = 'none';
    }

    if(!connecting) document.getElementById('btnScan').textContent = S.connected ? '刷新' : '扫描';
    document.getElementById('autoSw').className = 'sw' + (S.auto_sync ? ' on' : '');
    document.getElementById('prefStrip').classList.toggle('show', !!S.auto_sync);
    document.getElementById('chLive').className = 'chip' + (S.sync_live ? ' on' : '');
    document.getElementById('chPhoto').className = 'chip' + (S.sync_photo ? ' on' : '');
    document.getElementById('chVideo').className = 'chip' + (S.sync_video ? ' on' : '');
    document.getElementById('swLive').className = 'sw' + (S.sync_live ? ' on' : '');
    document.getElementById('swPhoto').className = 'sw' + (S.sync_photo ? ' on' : '');
    document.getElementById('swVideo').className = 'sw' + (S.sync_video ? ' on' : '');
    document.getElementById('autoStartSw').className = 'sw' + (S.autostart ? ' on' : '');

    if(S.banner && S.banner !== lastBannerShown){
      lastBannerShown = S.banner;
      showLocalBanner(S.banner, S.banner_err);
    }

    const a = S.active || {};
    const pr = document.getElementById('prog');
    if(a.id){
      pr.classList.add('show');
      document.getElementById('pTitle').textContent = a.title + (a.queued ? ` (+${a.queued})` : '');
      document.getElementById('pStage').textContent = a.stage;
      const pct = Math.round((a.progress || 0) * 100);
      document.getElementById('pSpeed').textContent = a.mbps > 0 ? `${a.mbps} MB/s · ${pct}%` : `${pct}%`;
      document.getElementById('pFill').style.width = pct + '%';
    } else {
      pr.classList.remove('show');
    }

    if(document.getElementById('settingsModal').classList.contains('show') && document.getElementById('advBox').style.display !== 'none'){
      const hb = document.getElementById('hbSub');
      if(hb) hb.textContent = `本地服务心跳正常 · ${S.server_time || ''} · v${S.ver || '1'} (${S.build_hash || ''})`;
      if(logTab === 'app'){
        document.getElementById('logBox').textContent = (S.logs||[]).join('\n');
      }
    }
    renderGrid(false);
  } catch(e){
    if(otaRestarting) return;
    pollFailCount++;
    const em = (e && (e.name || e.message)) ? `${e.name||''}:${e.message||''}`.slice(0, 40) : 'err';
    const hb = document.getElementById('hbSub');
    if(hb) hb.textContent = `⚠️ 本地服务暂未响应 (第 ${pollFailCount} 次 · ${em})`;
    if(pollFailCount >= 3){
      showLocalBanner(`本地服务无响应 (连续 ${pollFailCount} 次 · ${em})，点此刷新`, true);
    }
  } finally {
    pollBusy = false;
  }
}

let lastResumeRefresh = 0;
function onResume(){
  pollState(true);
  const now = Date.now();
  if(S.connected && !(S.active && S.active.id) && now - lastResumeRefresh > 2000){
    lastResumeRefresh = now;
    api('/local/refresh', {}, 6000).then(()=>pollState(true)).catch(()=>{});
  }
}
document.addEventListener('visibilitychange', () => { if(!document.hidden) onResume(); });
window.addEventListener('pageshow', onResume);
window.addEventListener('focus', onResume);

pollState(true).then(()=>{ if(!S.connected) connectCam(); });
(function schedulePoll(){
  const active = !!(S && S.active && S.active.id);
  setTimeout(() => { pollState(false).finally(schedulePoll); }, active ? 350 : 1200);
})();
// Independent watchdog: if WKWebView ever stalls a poll promise, force-recover within 5s!
setInterval(() => {
  if(otaRestarting) return;
  const nowMs = Date.now();
  if(pollBusy && (nowMs - pollStartTs > 5000)){
    pollBusy = false;
    pollState(true);
  } else if(lastPollOkTs > 0 && (nowMs - lastPollOkTs > 6000) && !pollBusy){
    pollState(true);
  }
}, 2500);
</script>
</body>
</html>
"""


class ResilientHTTPServer(HTTPServer):
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address, RequestHandlerClass):
        self._need_rebind = False
        self._pool = ThreadPoolExecutor(max_workers=16)
        self._socks_lock = threading.Lock()
        self._active_socks: set = set()
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address):
        # Pooled HTTP/1.1 Keep-Alive workers: WKWebView reuses 1-2 sockets with zero TCP churn or thread storms!
        self._pool.submit(self._handle_pooled, request, client_address)

    def _handle_pooled(self, request, client_address):
        with self._socks_lock:
            self._active_socks.add(request)
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            with self._socks_lock:
                self._active_socks.discard(request)
            self.shutdown_request(request)

    def server_close(self):
        with self._socks_lock:
            socks = list(self._active_socks)
            self._active_socks.clear()
        for s in socks:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                s.close()
            except Exception:
                pass
        try:
            self._pool.shutdown(wait=False)
        except Exception:
            pass
        super().server_close()

    def get_request(self):
        try:
            return super().get_request()
        except OSError as e:
            if e.errno in (9, 22, 53, 54, 57):  # EBADF/EINVAL/ECONNABORTED/ECONNRESET/ENOTCONN on iOS suspend
                self._need_rebind = True
                self._BaseServer__shutdown_request = True
            raise

    def service_actions(self):
        # Detect iOS XNU SO_DEFUNCT listening socket revocation even if selector never wakes
        try:
            err = self.socket.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            self.socket.getsockname()
            if err != 0:
                raise OSError(err, "socket error")
        except OSError:
            self._need_rebind = True
            self._BaseServer__shutdown_request = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        if isinstance(exc, OSError) and exc.errno in (9, 22, 32, 53, 54, 57, 60, 104):
            return
        super().handle_error(request, client_address)


def make_handler(ctrl: S9Controller):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 12.0

        def setup(self):
            super().setup()
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass
            self._ka_reqs = 0

        def handle(self):
            try:
                super().handle()
            except (TimeoutError, socket.timeout, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except OSError as e:
                if e.errno not in (9, 22, 32, 53, 54, 57, 60, 104):
                    raise

        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, ctype: str, body: bytes, close: bool = False, cache_ctl: str = "no-store"):
            self._ka_reqs = getattr(self, "_ka_reqs", 0) + 1
            want_close = bool(close or self.close_connection or self._ka_reqs >= 200)
            if want_close:
                self.close_connection = True
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close" if want_close else "keep-alive")
            if not want_close:
                self.send_header("Keep-Alive", "timeout=12, max=200")
            self.send_header("Cache-Control", cache_ctl)
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def _send_json(self, obj: Any, code: int = 200, close: bool = False):
            self._send(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"), close=close)

        def do_GET(self):
            ctrl._http_req_count += 1
            u = urllib.parse.urlsplit(self.path)
            if u.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", UI_HTML.encode("utf-8"))
                return
            if u.path == "/local/ping":
                self._send_json({"ok": True})
                return
            if u.path == "/local/state":
                st = ctrl.snapshot_state()
                if ctrl._fh_armed and not st["active"]["id"]:
                    ctrl._disarm_fh_watchdog()
                self._send_json(st)
                return
            if u.path == "/local/cam_log":
                qs = urllib.parse.parse_qs(u.query)
                clr = (qs.get("clear") or ["0"])[0] == "1"
                self._send_json({"ok": True, "log": ctrl.fetch_cam_log(clear=clr)})
                return
            if u.path == "/proxy/thumb":
                qs = urllib.parse.parse_qs(u.query)
                p = (qs.get("p") or [""])[0]
                if not p:
                    self._send(400, "text/plain", b"missing p")
                    return
                try:
                    st, data, ctype = ctrl.get_thumb(p)
                    self._send(st, ctype, data, cache_ctl=("public, max-age=300" if st == 200 else "no-store"))
                except Exception as e:
                    self._send(502, "text/plain", str(e).encode("utf-8"))
                return
            if u.path == "/proxy/file":
                qs = urllib.parse.parse_qs(u.query)
                p = (qs.get("p") or [""])[0]
                if not p:
                    self._send(400, "text/plain", b"missing p")
                    return
                self.close_connection = True
                try:
                    enc = urllib.parse.quote(p, safe="/")
                    conn = http.client.HTTPConnection(ctrl.host, ctrl.port, timeout=15.0)
                    try:
                        conn.request("GET", f"/api/file?p={enc}", headers={"Connection": "close"})
                        resp = conn.getresponse()
                        clen = resp.getheader("Content-Length")
                        ctype = resp.getheader("Content-Type", "image/jpeg")
                        self.send_response(resp.status)
                        self.send_header("Content-Type", ctype)
                        if clen:
                            self.send_header("Content-Length", clen)
                        self.send_header("Connection", "close")
                        self.end_headers()
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                    finally:
                        conn.close()
                except Exception as e:
                    try:
                        self._send(502, "text/plain", str(e).encode("utf-8"), close=True)
                    except Exception:
                        pass
                return
            self._send(404, "text/plain", b"not found")

        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(ln) if ln > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                body = {}
            u = urllib.parse.urlsplit(self.path)
            if u.path == "/local/connect":
                res = ctrl.discover_and_connect(body.get("host") or None)
                self._send_json(res)
                return
            if u.path == "/local/refresh":
                if ctrl._ka_lock.locked():
                    self._send_json({"ok": True, "busy": True})
                    return
                ok = ctrl.refresh_list()
                if not ok and ctrl._last_refresh_busy:
                    self._send_json({"ok": True, "busy": True})
                else:
                    self._send_json({"ok": ok, "busy": False})
                return
            if u.path == "/local/save":
                ids = body.get("ids") or []
                force = bool(body.get("force", True))
                save_mode = str(body.get("save_mode", "auto"))
                n = ctrl.enqueue(ids, force=force, save_mode=save_mode)
                self._send_json({"ok": True, "added": n})
                return
            if u.path == "/local/prefs":
                ctrl.set_sync_prefs(
                    sync_live=body.get("sync_live"),
                    sync_photo=body.get("sync_photo"),
                    sync_video=body.get("sync_video"),
                )
                self._send_json({"ok": True})
                return
            if u.path == "/local/autosync":
                ctrl.toggle_auto_sync(
                    bool(body.get("enable", False)),
                    policy=body.get("policy"),
                    anchor_seq=body.get("anchor_seq"),
                )
                self._send_json({"ok": True})
                return
            if u.path == "/local/reset_history":
                with ctrl.lock:
                    ctrl.imported.clear()
                    ctrl.first_seen_standalone.clear()
                ctrl._save_state()
                ctrl.banner("已清空已传输标记", err=False)
                self._send_json({"ok": True})
                return
            if u.path == "/local/autostart":
                en = bool(body.get("enable", False))
                now_on = set_autostart_enabled(en)
                ctrl._autostart_cached = now_on
                self._send_json({"ok": True, "autostart": now_on})
                return
            if u.path == "/local/update":
                res = ctrl.check_and_update(source_url=body.get("url") or None)
                self._send_json(res, close=bool(res.get("updated")))
                return
            if u.path == "/local/update_url":
                res = ctrl.set_update_url(str(body.get("url") or ""))
                self._send_json(res)
                return
            if u.path == "/local/quit":
                self._send_json({"ok": True}, close=True)
                threading.Timer(0.15, ctrl.request_quit).start()
                return
            self._send(404, "text/plain", b"not found")

    return Handler


def run_selftest() -> int:
    print("=== VividGate Lite App Self-Test ===")
    sample = [
        # Two consecutive Past-only Live Photos 4s apart -> MUST stay two pastOnly (never fake centered3!)
        {"p": "101_PANA/P1010726.MP4", "n": "P1010726.MP4", "s": 22_800_000, "t": 1766640000},
        {"p": "101_PANA/P1010727.JPG", "n": "P1010727.JPG", "s": 9_300_000, "t": 1766640003},
        {"p": "101_PANA/P1010728.MP4", "n": "P1010728.MP4", "s": 22_100_000, "t": 1766640005},
        {"p": "101_PANA/P1010729.JPG", "n": "P1010729.JPG", "s": 9_400_000, "t": 1766640008},
        # Past-only Live Photo followed 3s later by red-button video -> video MUST stay standalone!
        {"p": "101_PANA/P1010733.MP4", "n": "P1010733.MP4", "s": 31_200_000, "t": 1766640100},
        {"p": "101_PANA/P1010734.JPG", "n": "P1010734.JPG", "s": 9_400_000, "t": 1766640103},
        {"p": "101_PANA/P1010735.MP4", "n": "P1010735.MP4", "s": 40_000_000, "t": 1766640106},
        # Standalone photo followed 3s later by Past-only Live Photo -> photo stays standalone!
        {"p": "101_PANA/P1010737.JPG", "n": "P1010737.JPG", "s": 9_200_000, "t": 1766640150},
        {"p": "101_PANA/P1010738.MP4", "n": "P1010738.MP4", "s": 20_000_000, "t": 1766640153},
        {"p": "101_PANA/P1010739.JPG", "n": "P1010739.JPG", "s": 9_100_000, "t": 1766640156},
        # Quick-press Future-only Live Photo
        {"p": "101_PANA/P1010740.JPG", "n": "P1010740.JPG", "s": 10_100_000, "t": 1766640200},
        {"p": "101_PANA/P1010741.MP4", "n": "P1010741.MP4", "s": 19_000_000, "t": 1766640203},
        # Standalone JPG & MOV
        {"p": "101_PANA/P1010750.JPG", "n": "P1010750.JPG", "s": 9_500_000, "t": 1766640300},
        {"p": "101_PANA/P1010760.MOV", "n": "P1010760.MOV", "s": 64_000_000, "t": 1766640400},
    ]
    g = build_gallery_entries(sample)
    modes = {e["name"]: (e["kind"], e["mode"]) for e in g}
    assert modes["P1010727"] == ("live", "pastOnly"), f"Expected pastOnly #1: {modes}"
    assert modes["P1010729"] == ("live", "pastOnly"), f"Expected pastOnly #2: {modes}"
    assert modes["P1010734"] == ("live", "pastOnly"), f"Expected pastOnly #3: {modes}"
    assert modes["P1010735.MP4"] == ("video", "video"), f"Expected standalone video after live: {modes}"
    assert modes["P1010737.JPG"] == ("photo", "photo"), f"Expected standalone photo before live: {modes}"
    assert modes["P1010739"] == ("live", "pastOnly"), f"Expected pastOnly #4: {modes}"
    assert modes["P1010740"] == ("live", "futureOnly"), f"Expected futureOnly: {modes}"
    assert modes["P1010750.JPG"] == ("photo", "photo"), f"Expected standalone photo: {modes}"
    assert modes["P1010760.MOV"] == ("video", "video"), f"Expected standalone video: {modes}"
    assert len(g) == 9, f"Expected 9 gallery items, got {len(g)}"
    print("  [PASS] Live Photo pairing (Back-to-Back Past-only, Red-Button Video isolation, Future-only, Standalone JPG/MOV)")

    # Authoritative Ledger + pend=1 Red-REC isolation + missed=1 fallback + Centered-3 + 999->0001 rollover + custom prefix
    assert _seq_num("S9A00879.JPG") == 879 and _seq_num("P1010999.MP4") == 1010999
    assert _is_next_seq(1010999, 1020001) and not _is_next_seq(1010999, 1020002)
    sess_files = [
        {"p": "101_PANA/P1010901.MP4", "n": "P1010901.MP4", "s": 25_000_000, "t": 1766641000},
        {"p": "101_PANA/P1010902.JPG", "n": "P1010902.JPG", "s": 9_200_000, "t": 1766641004},
        {"p": "101_PANA/P1010910.MP4", "n": "P1010910.MP4", "s": 18_000_000, "t": 1766641100},
        {"p": "101_PANA/P1010911.JPG", "n": "P1010911.JPG", "s": 9_500_000, "t": 1766641102},
        {"p": "101_PANA/P1010912.MP4", "n": "P1010912.MP4", "s": 15_000_000, "t": 1766641104},
        {"p": "101_PANA/P1010999.MP4", "n": "P1010999.MP4", "s": 20_000_000, "t": 1766641200},
        {"p": "102_PANA/P1020001.JPG", "n": "P1020001.JPG", "s": 9_300_000, "t": 1766641202},
    ]
    # Case A: pend=1 & missed=0 -> Red-REC 901 + Photo 902 MUST stay separate; Ledger 910+911+912 -> centered3!
    led_a = [{"m": 3, "p": 1010911, "pv": 1010910, "fv": 1010912}]
    cfg_a = {"en": 1, "fut": 0, "post": 0, "ready": 1, "pend": 1, "missed": 0, "base_seq": 1010900}
    ga = {e["name"]: (e["kind"], e["mode"]) for e in build_gallery_entries(sess_files[:5], ledger=led_a, live_cfg=cfg_a)}
    assert ga["P1010901.MP4"] == ("video", "video") and ga["P1010902.JPG"] == ("photo", "photo"), f"pend=1 leaked Red-REC merge: {ga}"
    assert ga["P1010911"] == ("live", "centered3"), f"Ledger centered3 failed: {ga}"
    # Case B: missed=1 fallback + cross-folder 999->0001 rollover + post>0 heuristic centered3
    cfg_b = {"en": 1, "fut": 0, "post": 150, "ready": 1, "pend": 0, "missed": 1, "base_seq": 1010900}
    gb = {e["name"]: (e["kind"], e["mode"]) for e in build_gallery_entries(sess_files[2:], ledger=[], live_cfg=cfg_b)}
    assert gb["P1010911"] == ("live", "centered3"), f"Heuristic post>0 centered3 failed: {gb}"
    assert gb["P1020001"] == ("live", "pastOnly"), f"Cross-folder 999->0001 rollover failed: {gb}"
    print("  [PASS] Ledger authority, pend=1 Red-REC isolation, missed=1 fallback, Centered-3 & 999->0001 rollover")

    mn = build_apple_makernote("12345678-1234-5678-1234-567812345678")
    assert len(mn) == 81 and mn.startswith(b"Apple iOS\x00\x00\x01MM")
    print("  [PASS] 81-byte Apple MakerNote builder")

    # Verify flat zero-dir_fd temp dir cleanup (replaces shutil.rmtree)
    tmp_d = tempfile.mkdtemp(prefix="s9live_test_")
    open(os.path.join(tmp_d, "a.jpg"), "wb").write(b"123")
    open(os.path.join(tmp_d, "b.mov"), "wb").write(b"456")
    _safe_cleanup_dir(tmp_d)
    assert not os.path.exists(tmp_d), "Temp cleanup failed!"
    print("  [PASS] Safe zero-dir_fd temp cleanup (_safe_cleanup_dir)")

    saver = IOSPhotoSaver(mock=True)
    ctrl = S9Controller(saver)
    srv = ResilientHTTPServer(("127.0.0.1", 0), make_handler(ctrl))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        conn.request("GET", "/")
        r = conn.getresponse()
        html = r.read().decode("utf-8")
        assert r.status == 200 and "VividGate Lite" in html
        conn.request("GET", "/local/state")
        r2 = conn.getresponse()
        st = json.loads(r2.read().decode("utf-8"))
        assert r2.status == 200 and st["ver"] == APP_VERSION and len(st.get("build_hash", "")) == 8
        conn.close()
        print(f"  [PASS] Local UI HTTP server (port={port}, HTML={len(html)} B, hash={st['build_hash']})")

        # In-app OTA update test (up_to_date, atomic update, and bad-payload rejection)
        with tempfile.TemporaryDirectory() as td:
            tgt = os.path.join(td, "s9_ota_test.py")
            with open(os.path.abspath(__file__), "rb") as sf:
                orig_bytes = sf.read()
            with open(tgt, "wb") as tf:
                tf.write(orig_bytes)

            payload_holder = [zlib.compress(orig_bytes, 6)]

            class _OtaSrv(BaseHTTPRequestHandler):
                def log_message(self, fmt, *a):
                    pass

                def do_GET(self):
                    data = payload_holder[0]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            osrv = HTTPServer(("127.0.0.1", 0), _OtaSrv)
            oport = osrv.server_address[1]
            ot = threading.Thread(target=osrv.serve_forever, daemon=True)
            ot.start()
            try:
                url_ota = f"http://127.0.0.1:{oport}/payload/client.dat"
                r_same = ctrl.check_and_update(source_url=url_ota, target_path=tgt, auto_restart=False)
                assert r_same["ok"] and r_same["up_to_date"] and not r_same["updated"], f"Expected up_to_date: {r_same}"

                mod_bytes = orig_bytes + b"\n# ota-selftest-marker\n"
                payload_holder[0] = zlib.compress(mod_bytes, 6)
                r_upd = ctrl.check_and_update(source_url=url_ota, target_path=tgt, auto_restart=False)
                assert r_upd["ok"] and r_upd["updated"] and r_upd["new_hash"] != r_upd["old_hash"], f"Expected updated: {r_upd}"
                with open(tgt, "rb") as tf:
                    assert tf.read() == mod_bytes, "Target file bytes mismatch after OTA!"

                # Corrupted / syntax-error payload must be rejected without touching target file
                bad_src = (orig_bytes.decode("utf-8") + "\ndef broken(:\n").encode("utf-8")
                payload_holder[0] = zlib.compress(bad_src, 6)
                r_bad = ctrl.check_and_update(source_url=url_ota, target_path=tgt, auto_restart=False)
                assert not r_bad["ok"], f"Expected rejection of syntax-error OTA: {r_bad}"
                with open(tgt, "rb") as tf:
                    assert tf.read() == mod_bytes, "Target file was modified on bad OTA!"
                print(f"  [PASS] In-app OTA updater (up_to_date + atomic update {r_upd['old_hash']}->{r_upd['new_hash']} + bad-payload guard)")

                # Capture-first FILE YIELD + HTTP 503 + HTTP 206 Range-resume download test
                blob = bytes((i * 73 + 19) & 0xFF for i in range(180000))
                req_n = [0]

                class _YieldSrv(BaseHTTPRequestHandler):
                    protocol_version = "HTTP/1.1"
                    def log_message(self, fmt, *a):
                        pass
                    def do_GET(self):
                        req_n[0] += 1
                        rng = self.headers.get("Range", "")
                        if req_n[0] == 1:
                            # Simulate mid-stream FILE YIELD (send first 65536 B of 180000 B then close!)
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(blob)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(blob[:65536])
                            self.wfile.flush()
                            self.close_connection = True
                        elif req_n[0] == 2:
                            # Simulate camera still shooting 6K -> 503 Service Unavailable
                            body = b"camera busy"
                            self.send_response(503)
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                        else:
                            assert rng.startswith("bytes="), f"Expected Range header, got {rng!r}"
                            start = int(rng.split("=", 1)[1].split("-", 1)[0])
                            tail = blob[start:]
                            self.send_response(206)
                            self.send_header("Content-Range", f"bytes {start}-{len(blob)-1}/{len(blob)}")
                            self.send_header("Content-Length", str(len(tail)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(tail)
                            self.close_connection = True

                ysrv = HTTPServer(("127.0.0.1", 0), _YieldSrv)
                yport = ysrv.server_address[1]
                yt = threading.Thread(target=ysrv.serve_forever, daemon=True)
                yt.start()
                try:
                    ctrl.host, ctrl.port = "127.0.0.1", yport
                    out_p = os.path.join(td, "yield_resume.mov")
                    n_got = ctrl._download_to_file("101_PANA/P1019999.MOV", out_p, 0.0, 1.0)
                    if ctrl._dl_conn:
                        ctrl._dl_conn.close()
                        ctrl._dl_conn = None
                    assert n_got == len(blob), f"Expected {len(blob)}, got {n_got}"
                    with open(out_p, "rb") as yf:
                        assert yf.read() == blob, "Resumed file byte mismatch!"
                    assert req_n[0] == 3, f"Expected 3 requests (200-yield -> 503 -> 206), got {req_n[0]}"
                    print(f"  [PASS] Capture-first FILE YIELD -> 503 -> HTTP 206 Range-resume ({len(blob)} B byte-exact)")
                finally:
                    ysrv.shutdown()
                    ysrv.server_close()
            finally:
                osrv.shutdown()
                osrv.server_close()
    finally:
        srv.shutdown()
        ctrl.shutdown()
    print("=== ALL SELFTESTS PASSED ===")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="VividGate Lite a-Shell mini App")
    ap.add_argument("--host", default=None, help="Explicit S9 host or host:port")
    ap.add_argument("--port", type=int, default=LOCAL_PORT, help="Local UI HTTP port (default 8888)")
    ap.add_argument("--source", default=None, help="OTA update source URL (client.dat)")
    ap.add_argument("--no-browser", action="store_true", help="Do not launch a-Shell internalbrowser")
    ap.add_argument("--autostart", action="store_true", help="Launched from ~/.profile on a-Shell startup")
    ap.add_argument("--setup", action="store_true", help="First-time QR install: enable autostart and open UI")
    ap.add_argument("--selftest", action="store_true", help="Run automated self-tests")
    args = ap.parse_args()

    if args.selftest:
        return run_selftest()

    if args.setup:
        try:
            set_autostart_enabled(True)
        except Exception:
            pass

    # Single-instance guard:
    # - Normal launch: if already running on args.port, just re-open internalbrowser.
    # - --setup install/re-install: gracefully stop the old running instance so the freshly downloaded code takes over!
    try:
        c = http.client.HTTPConnection("127.0.0.1", args.port, timeout=0.5)
        c.request("GET", "/local/state")
        if c.getresponse().status == 200:
            c.close()
            if args.setup:
                try:
                    q = http.client.HTTPConnection("127.0.0.1", args.port, timeout=0.8)
                    q.request("POST", "/local/quit", body=b"{}", headers={"Content-Type": "application/json", "Content-Length": "2"})
                    q.getresponse().read()
                    q.close()
                except Exception:
                    pass
                for _ in range(25):
                    time.sleep(0.1)
                    try:
                        pchk = http.client.HTTPConnection("127.0.0.1", args.port, timeout=0.2)
                        pchk.request("GET", "/local/state")
                        pchk.getresponse().read()
                        pchk.close()
                    except Exception:
                        break
            else:
                if not args.no_browser and (is_ios_ashell() or shutil.which("internalbrowser")):
                    os.system(f"internalbrowser http://127.0.0.1:{args.port}/")
                return 0
    except Exception:
        pass

    # Sweep any stale s9live_* temp directories left over from earlier force-quits (safe flat cleanup!)
    try:
        tdir = tempfile.gettempdir()
        for nm in os.listdir(tdir):
            if nm.startswith("s9live_"):
                _safe_cleanup_dir(os.path.join(tdir, nm))
    except Exception:
        pass

    saver = IOSPhotoSaver(mock=False)
    ctrl = S9Controller(saver, initial_host=args.host, initial_source=args.source)

    # Bind local UI server with automatic EBADF recovery after iOS background suspension
    def bind_server(preferred_port: int) -> Tuple[ResilientHTTPServer, int]:
        for p in range(preferred_port, preferred_port + 10):
            try:
                return ResilientHTTPServer(("127.0.0.1", p), make_handler(ctrl)), p
            except OSError:
                continue
        raise OSError("Could not bind local UI port")

    try:
        srv, port = bind_server(args.port)
    except OSError as e:
        print(f"ERROR: {e}")
        return 1
    ctrl.local_port = port

    url = f"http://127.0.0.1:{port}/"
    pk_mode = "MOCK" if saver.mock else ("ERR:" + saver.init_error if saver.init_error else "LIVE")
    trim_mode = "PyGOP" if is_ios_ashell() else ("PyGOP+FF" if get_ffmpeg_cmd() else "PyGOP")
    extra_caps = []
    for mod_name in ("rubicon.objc", "pyrubicon.objc"):
        try:
            __import__(mod_name)
            extra_caps.append(mod_name)
        except Exception:
            pass
    if shutil.which("photos"):
        extra_caps.append("cmd:photos")
    cap_str = ("," + "+".join(extra_caps)) if extra_caps else ""
    ctrl.log(f"🚀 VividGate Lite v{APP_VERSION} ({BUILD_HASH}) 启动: {url} (plat={sys.platform}, PhotoKit={pk_mode}, trim={trim_mode}{cap_str})")

    srv_holder = [srv]

    def _force_rebind():
        s0 = srv_holder[0]
        s0._need_rebind = True
        s0._BaseServer__shutdown_request = True
        ctrl.log("🔄 自检触发本地界面服务热重建...")

    ctrl._force_rebind_cb = _force_rebind

    def serve_resilient():
        while not ctrl._stop.is_set():
            try:
                srv_holder[0].serve_forever(poll_interval=0.2)
            except Exception as e:
                if not ctrl._stop.is_set():
                    ctrl.log(f"⚠️ 本地界面服务波动，自动重建中: {e}")
                    srv_holder[0]._need_rebind = True
            if ctrl._stop.is_set():
                break
            if not srv_holder[0]._need_rebind:
                break
            try:
                srv_holder[0].server_close()
            except Exception:
                pass
            time.sleep(0.2)
            while not ctrl._stop.is_set():
                try:
                    srv_holder[0] = ResilientHTTPServer(("127.0.0.1", port), make_handler(ctrl))
                    ctrl.log("🔄 本地界面服务已自动恢复")
                    break
                except OSError:
                    time.sleep(0.5)

    t = threading.Thread(target=serve_resilient, daemon=True)
    t.start()

    if not args.no_browser and (is_ios_ashell() or shutil.which("internalbrowser")):
        time.sleep(0.65 if args.autostart else 0.2)
        try:
            os.system(f"internalbrowser {url}")
        except Exception as e:
            print(f"internalbrowser launch note: {e}; open {url}", flush=True)
    else:
        print(f"Open in browser: {url}", flush=True)

    restart_req = False
    try:
        while not ctrl._stop.is_set():
            ctrl._stop.wait(timeout=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        restart_req = bool(ctrl._restart_requested)
        ctrl.shutdown()
        try:
            srv_holder[0].shutdown()
            srv_holder[0].server_close()
        except Exception:
            pass
        t.join(timeout=2.0)
        for bg in (ctrl._worker_t, ctrl._sse_t, ctrl._poll_t, ctrl._thumb_t):
            try:
                bg.join(timeout=1.0)
            except Exception:
                pass

    if restart_req:
        script_path = os.path.abspath(__file__)
        next_argv = [script_path, "--port", str(port), "--no-browser"]
        if args.host:
            next_argv.extend(["--host", args.host])
        print(f"[VividGate] 🔄 正在热重载新版客户端: {script_path}", flush=True)
        del srv_holder, srv, ctrl, saver
        time.sleep(0.15)
        sys.argv = next_argv
        try:
            runpy.run_path(script_path, run_name="__main__")
            return 0
        except SystemExit as se:
            return int(se.code) if isinstance(se.code, int) else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
