#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""s9_a64.py — Pure-Python zero-dependency ARM64 assembler, disassembler & binary CPU emulator.

Designed for DC-S9 (FW 0210) RAM-only trampolines and read-only probe stubs:
  - Encodes exact AArch64 machine words (cross-verified against real S9CORE.BIN / bt_flash words)
  - Disassembles emitted machine words back to human-readable AArch64
  - Executes raw 32-bit machine words directly (catches any encoding bug immediately!)
"""
from __future__ import annotations

import struct
from typing import Dict, List, Optional, Tuple

CONDS = ["eq", "ne", "cs", "cc", "mi", "pl", "vs", "vc", "hi", "ls", "ge", "lt", "gt", "le", "al", "nv"]
COND_MAP = {c: i for i, c in enumerate(CONDS)}
COND_MAP["hs"] = COND_MAP["cs"]
COND_MAP["lo"] = COND_MAP["cc"]


def sext(val: int, bits: int) -> int:
    return val - (1 << bits) if (val & (1 << (bits - 1))) else val


def enc_bl(pc: int, target: int) -> int:
    diff = target - pc
    assert diff % 4 == 0 and -(1 << 27) <= diff < (1 << 27), f"BL out of range: {diff:#x}"
    return 0x94000000 | ((diff >> 2) & 0x03FFFFFF)


def enc_b(pc: int, target: int) -> int:
    diff = target - pc
    assert diff % 4 == 0 and -(1 << 27) <= diff < (1 << 27), f"B out of range: {diff:#x}"
    return 0x14000000 | ((diff >> 2) & 0x03FFFFFF)


class Asm:
    """Two-pass pure-Python ARM64 assembler with label resolution."""

    def __init__(self, base: int = 0):
        self.base = base
        self.words: List[int] = []
        self.labels: Dict[str, int] = {}
        self.fixups: List[Tuple[int, str, str, Tuple]] = []

    def pc(self) -> int:
        return self.base + len(self.words) * 4

    def label(self, name: str):
        assert name not in self.labels, f"Duplicate label: {name}"
        self.labels[name] = len(self.words)

    def emit(self, word: int):
        self.words.append(word & 0xFFFFFFFF)

    # --- Data movement ---
    def movz(self, rd: int, imm16: int, hw: int = 0, w: bool = False):
        assert 0 <= rd <= 31 and 0 <= hw <= 3 and 0 <= imm16 <= 0xFFFF
        base = 0x52800000 if w else 0xD2800000
        self.emit(base | (hw << 21) | (imm16 << 5) | rd)

    def movk(self, rd: int, imm16: int, hw: int = 0, w: bool = False):
        assert 0 <= rd <= 31 and 0 <= hw <= 3 and 0 <= imm16 <= 0xFFFF
        base = 0x72800000 if w else 0xF2800000
        self.emit(base | (hw << 21) | (imm16 << 5) | rd)

    def mov_imm64(self, rd: int, val: int):
        val &= 0xFFFFFFFFFFFFFFFF
        self.movz(rd, val & 0xFFFF, hw=0, w=False)
        for hw in (1, 2, 3):
            part = (val >> (hw * 16)) & 0xFFFF
            if part:
                self.movk(rd, part, hw=hw, w=False)

    def mov_imm32(self, rd: int, val: int):
        val &= 0xFFFFFFFF
        self.movz(rd, val & 0xFFFF, hw=0, w=True)
        hi = (val >> 16) & 0xFFFF
        if hi:
            self.movk(rd, hi, hw=1, w=True)

    def mov_r(self, rd: int, rm: int, w: bool = False):
        self.orr_r(rd, 31, rm, w=w)

    # --- Arithmetic ---
    def add_i(self, rd: int, rn: int, imm12: int, sh12: int = 0, w: bool = False):
        assert 0 <= imm12 <= 0xFFF and sh12 in (0, 1)
        base = 0x11000000 if w else 0x91000000
        self.emit(base | (sh12 << 22) | (imm12 << 10) | (rn << 5) | rd)

    def sub_i(self, rd: int, rn: int, imm12: int, sh12: int = 0, w: bool = False):
        assert 0 <= imm12 <= 0xFFF and sh12 in (0, 1)
        base = 0x51000000 if w else 0xD1000000
        self.emit(base | (sh12 << 22) | (imm12 << 10) | (rn << 5) | rd)

    def cmp_i(self, rn: int, imm12: int, sh12: int = 0, w: bool = True):
        assert 0 <= imm12 <= 0xFFF and sh12 in (0, 1)
        base = 0x71000000 if w else 0xF1000000
        self.emit(base | (sh12 << 22) | (imm12 << 10) | (rn << 5) | 31)

    def add_r(self, rd: int, rn: int, rm: int, lsl: int = 0, w: bool = False):
        assert 0 <= lsl <= (31 if w else 63)
        base = 0x0B000000 if w else 0x8B000000
        self.emit(base | (rm << 16) | (lsl << 10) | (rn << 5) | rd)

    def sub_r(self, rd: int, rn: int, rm: int, lsl: int = 0, w: bool = False):
        assert 0 <= lsl <= (31 if w else 63)
        base = 0x4B000000 if w else 0xCB000000
        self.emit(base | (rm << 16) | (lsl << 10) | (rn << 5) | rd)

    def cmp_r(self, rn: int, rm: int, w: bool = True):
        base = 0x6B000000 if w else 0xEB000000
        self.emit(base | (rm << 16) | (rn << 5) | 31)

    # --- Logical shifted register ---
    def and_r(self, rd: int, rn: int, rm: int, w: bool = True):
        base = 0x0A000000 if w else 0x8A000000
        self.emit(base | (rm << 16) | (rn << 5) | rd)

    def bic_r(self, rd: int, rn: int, rm: int, w: bool = True):
        base = 0x0A200000 if w else 0x8A200000
        self.emit(base | (rm << 16) | (rn << 5) | rd)

    def orr_r(self, rd: int, rn: int, rm: int, w: bool = True):
        base = 0x2A000000 if w else 0xAA000000
        self.emit(base | (rm << 16) | (rn << 5) | rd)

    def eor_r(self, rd: int, rn: int, rm: int, w: bool = True):
        base = 0x4A000000 if w else 0xCA000000
        self.emit(base | (rm << 16) | (rn << 5) | rd)

    def tst_r(self, rn: int, rm: int, w: bool = True):
        base = 0x6A000000 if w else 0xEA000000
        self.emit(base | (rm << 16) | (rn << 5) | 31)

    # --- Load / Store unsigned offset ---
    def ldr_w(self, rt: int, rn: int, off: int = 0):
        assert off % 4 == 0 and 0 <= (off >> 2) <= 0xFFF
        self.emit(0xB9400000 | ((off >> 2) << 10) | (rn << 5) | rt)

    def str_w(self, rt: int, rn: int, off: int = 0):
        assert off % 4 == 0 and 0 <= (off >> 2) <= 0xFFF
        self.emit(0xB9000000 | ((off >> 2) << 10) | (rn << 5) | rt)

    def ldr_x(self, rt: int, rn: int, off: int = 0):
        assert off % 8 == 0 and 0 <= (off >> 3) <= 0xFFF
        self.emit(0xF9400000 | ((off >> 3) << 10) | (rn << 5) | rt)

    def str_x(self, rt: int, rn: int, off: int = 0):
        assert off % 8 == 0 and 0 <= (off >> 3) <= 0xFFF
        self.emit(0xF9000000 | ((off >> 3) << 10) | (rn << 5) | rt)

    def ldr_b(self, rt: int, rn: int, off: int = 0):
        assert 0 <= off <= 0xFFF
        self.emit(0x39400000 | (off << 10) | (rn << 5) | rt)

    def str_b(self, rt: int, rn: int, off: int = 0):
        assert 0 <= off <= 0xFFF
        self.emit(0x39000000 | (off << 10) | (rn << 5) | rt)

    def ldr_x_reg(self, rt: int, rn: int, rm: int):
        """ldr Xt, [Xn, Xm] (unscaled)."""
        self.emit(0xF8606800 | (rm << 16) | (rn << 5) | rt)

    def str_x_reg(self, rt: int, rn: int, rm: int):
        """str Xt, [Xn, Xm] (unscaled)."""
        self.emit(0xF8206800 | (rm << 16) | (rn << 5) | rt)

    # --- Branches ---
    def b(self, label: str):
        self.fixups.append((len(self.words), "b", label, ()))
        self.emit(0)

    def bl_label(self, label: str):
        self.fixups.append((len(self.words), "bl", label, ()))
        self.emit(0)

    def bl_abs(self, target: int):
        self.emit(enc_bl(self.pc(), target))

    def b_abs(self, target: int):
        self.emit(enc_b(self.pc(), target))

    def stp_pre(self, rt: int, rt2: int, rn: int, imm_bytes: int):
        assert imm_bytes % 8 == 0 and -512 <= imm_bytes <= 504
        imm7 = (imm_bytes // 8) & 0x7F
        self.emit(0xA9800000 | (imm7 << 15) | (rt2 << 10) | (rn << 5) | rt)

    def ldp_post(self, rt: int, rt2: int, rn: int, imm_bytes: int):
        assert imm_bytes % 8 == 0 and -512 <= imm_bytes <= 504
        imm7 = (imm_bytes // 8) & 0x7F
        self.emit(0xA8C00000 | (imm7 << 15) | (rt2 << 10) | (rn << 5) | rt)

    def stp_off(self, rt: int, rt2: int, rn: int, imm_bytes: int):
        assert imm_bytes % 8 == 0 and -512 <= imm_bytes <= 504
        imm7 = (imm_bytes // 8) & 0x7F
        self.emit(0xA9000000 | (imm7 << 15) | (rt2 << 10) | (rn << 5) | rt)

    def ldp_off(self, rt: int, rt2: int, rn: int, imm_bytes: int):
        assert imm_bytes % 8 == 0 and -512 <= imm_bytes <= 504
        imm7 = (imm_bytes // 8) & 0x7F
        self.emit(0xA9400000 | (imm7 << 15) | (rt2 << 10) | (rn << 5) | rt)

    def b_cond(self, cond: str, label: str):
        assert cond in COND_MAP, f"Unknown cond {cond}"
        self.fixups.append((len(self.words), "b.cond", label, (COND_MAP[cond],)))
        self.emit(0)

    def cbz(self, rt: int, label: str, w: bool = True):
        self.fixups.append((len(self.words), "cbz", label, (rt, w)))
        self.emit(0)

    def cbnz(self, rt: int, label: str, w: bool = True):
        self.fixups.append((len(self.words), "cbnz", label, (rt, w)))
        self.emit(0)

    def tbz(self, rt: int, bit: int, label: str):
        assert 0 <= bit <= 63
        self.fixups.append((len(self.words), "tbz", label, (rt, bit)))
        self.emit(0)

    def tbnz(self, rt: int, bit: int, label: str):
        assert 0 <= bit <= 63
        self.fixups.append((len(self.words), "tbnz", label, (rt, bit)))
        self.emit(0)

    def br(self, rn: int):
        self.emit(0xD61F0000 | (rn << 5))

    def blr(self, rn: int):
        self.emit(0xD63F0000 | (rn << 5))

    def ret(self):
        self.emit(0xD65F03C0)

    # --- Cache & Barriers ---
    def dc_civac(self, rn: int):
        self.emit(0xD50B7E20 | rn)

    def dc_cvac(self, rn: int):
        self.emit(0xD50B7A20 | rn)

    def dc_cvau(self, rn: int):
        self.emit(0xD50B7B20 | rn)

    def ic_ivau(self, rn: int):
        self.emit(0xD50B7520 | rn)

    def dsb_sy(self):
        self.emit(0xD5033F9F)

    def dsb_ish(self):
        self.emit(0xD5033B9F)

    def isb(self):
        self.emit(0xD5033FDF)

    def nop(self):
        self.emit(0xD503201F)

    def finish(self) -> bytes:
        for idx, kind, label, extra in self.fixups:
            assert label in self.labels, f"Undefined label: {label}"
            delta = self.labels[label] - idx  # in instructions (words)
            if kind == "b":
                assert -(1 << 25) <= delta < (1 << 25)
                self.words[idx] = 0x14000000 | (delta & 0x3FFFFFF)
            elif kind == "bl":
                assert -(1 << 25) <= delta < (1 << 25)
                self.words[idx] = 0x94000000 | (delta & 0x3FFFFFF)
            elif kind == "b.cond":
                assert -(1 << 18) <= delta < (1 << 18)
                self.words[idx] = 0x54000000 | ((delta & 0x7FFFF) << 5) | extra[0]
            elif kind in ("cbz", "cbnz"):
                assert -(1 << 18) <= delta < (1 << 18)
                rt, w = extra
                op = (0x34000000 if w else 0xB4000000) | (0x01000000 if kind == "cbnz" else 0)
                self.words[idx] = op | ((delta & 0x7FFFF) << 5) | rt
            elif kind in ("tbz", "tbnz"):
                assert -(1 << 13) <= delta < (1 << 13)
                rt, bit = extra
                b5 = (bit >> 5) & 1
                b40 = bit & 31
                op = (b5 << 31) | (0x37000000 if kind == "tbnz" else 0x36000000)
                self.words[idx] = op | (b40 << 19) | ((delta & 0x3FFF) << 5) | rt
            else:
                raise ValueError(f"Unknown fixup kind: {kind}")
        return b"".join(struct.pack("<I", w) for w in self.words)


def _rname(r: int, w: bool = False, sp: bool = False) -> str:
    if r == 31:
        return ("wsp" if w else "sp") if sp else ("wzr" if w else "xzr")
    return f"{'w' if w else 'x'}{r}"


def dis1(pc: int, w: int) -> str:
    if w == 0xD503201F: return "nop"
    if w == 0xD65F03C0: return "ret"
    if w == 0xD5033F9F: return "dsb sy"
    if w == 0xD5033B9F: return "dsb ish"
    if w == 0xD5033FDF: return "isb"
    if (w & 0xFFFFFFE0) == 0xD50B7E20: return f"dc civac, x{w & 31}"
    if (w & 0xFFFFFFE0) == 0xD50B7A20: return f"dc cvac, x{w & 31}"
    if (w & 0xFFFFFFE0) == 0xD50B7B20: return f"dc cvau, x{w & 31}"
    if (w & 0xFFFFFFE0) == 0xD50B7520: return f"ic ivau, x{w & 31}"
    if (w & 0xFFFFFC1F) == 0xD61F0000: return f"br x{(w >> 5) & 31}"
    if (w & 0xFFFFFC1F) == 0xD63F0000: return f"blr x{(w >> 5) & 31}"
    if (w & 0xFC000000) == 0x14000000: return f"b 0x{pc + sext(w & 0x3FFFFFF, 26) * 4:x}"
    if (w & 0xFC000000) == 0x94000000: return f"bl 0x{pc + sext(w & 0x3FFFFFF, 26) * 4:x}"
    if (w & 0xFF000010) == 0x54000000:
        return f"b.{CONDS[w & 15]} 0x{pc + sext((w >> 5) & 0x7FFFF, 19) * 4:x}"
    if (w & 0x7E000000) == 0x34000000:
        sf = (w >> 31) & 1; nz = (w >> 24) & 1
        return f"{'cbnz' if nz else 'cbz'} {_rname(w & 31, not sf)}, 0x{pc + sext((w >> 5) & 0x7FFFF, 19) * 4:x}"
    if (w & 0x7E000000) == 0x36000000:
        b5 = (w >> 31) & 1; bit = (b5 << 5) | ((w >> 19) & 31); nz = (w >> 24) & 1
        return f"{'tbnz' if nz else 'tbz'} {_rname(w & 31, not b5)}, #{bit}, 0x{pc + sext((w >> 5) & 0x3FFF, 14) * 4:x}"
    if (w & 0x7F800000) in (0x52800000, 0x72800000, 0x12800000):
        sf = (w >> 31) & 1; opc = (w >> 29) & 3; hw = (w >> 21) & 3; imm16 = (w >> 5) & 0xFFFF
        mn = {0: "movn", 2: "movz", 3: "movk"}[opc]
        sh = f", lsl #{hw * 16}" if hw else ""
        return f"{mn} {_rname(w & 31, not sf)}, #0x{imm16:x}{sh}"
    if (w & 0x1F000000) == 0x11000000:
        sf = (w >> 31) & 1; op = (w >> 30) & 1; S = (w >> 29) & 1; sh = (w >> 22) & 1
        imm12 = ((w >> 10) & 0xFFF) << (12 if sh else 0)
        d, n = w & 31, (w >> 5) & 31
        if S and d == 31 and op: return f"cmp {_rname(n, not sf, True)}, #0x{imm12:x}"
        mn = ("subs" if S else "sub") if op else ("adds" if S else "add")
        return f"{mn} {_rname(d, not sf, not S)}, {_rname(n, not sf, True)}, #0x{imm12:x}"
    if (w & 0x1F200000) == 0x0B000000:
        sf = (w >> 31) & 1; op = (w >> 30) & 1; S = (w >> 29) & 1
        d, n, m = w & 31, (w >> 5) & 31, (w >> 16) & 31; imm6 = (w >> 10) & 63
        if S and d == 31 and op: return f"cmp {_rname(n, not sf)}, {_rname(m, not sf)}"
        mn = ("subs" if S else "sub") if op else ("adds" if S else "add")
        return f"{mn} {_rname(d, not sf)}, {_rname(n, not sf)}, {_rname(m, not sf)}" + (f", lsl #{imm6}" if imm6 else "")
    if (w & 0x1F000000) == 0x0A000000:
        sf = (w >> 31) & 1; opc = (w >> 29) & 3; N = (w >> 21) & 1
        d, n, m = w & 31, (w >> 5) & 31, (w >> 16) & 31
        if opc == 1 and N == 0 and n == 31: return f"mov {_rname(d, not sf)}, {_rname(m, not sf)}"
        if opc == 3 and N == 0 and d == 31: return f"tst {_rname(n, not sf)}, {_rname(m, not sf)}"
        mn = [("and", "bic"), ("orr", "orn"), ("eor", "eon"), ("ands", "bics")][opc][N]
        return f"{mn} {_rname(d, not sf)}, {_rname(n, not sf)}, {_rname(m, not sf)}"
    if (w & 0x3B000000) == 0x39000000:
        size = (w >> 30) & 3; opc = (w >> 22) & 3; imm12 = ((w >> 10) & 0xFFF) << size
        t, n = w & 31, (w >> 5) & 31
        mn = {0: "str", 1: "ldr"}.get(opc, f"ls{opc}") + ["b", "h", "", ""][size]
        return f"{mn} {_rname(t, size < 3)}, [{_rname(n, False, True)}, #0x{imm12:x}]"
    if (w & 0xFFE0FC00) == 0xF8606800:
        return f"ldr x{w & 31}, [x{(w >> 5) & 31}, x{(w >> 16) & 31}]"
    if (w & 0xFFE0FC00) == 0xF8206800:
        return f"str x{w & 31}, [x{(w >> 5) & 31}, x{(w >> 16) & 31}]"
    if (w & 0x3A000000) == 0x28000000:
        sf = (w >> 31) & 1; L = (w >> 22) & 1; imm7 = sext((w >> 15) & 0x7F, 7) * (8 if sf else 4)
        t, n, t2 = w & 31, (w >> 5) & 31, (w >> 10) & 31; mode = (w >> 23) & 3
        mn = "ldp" if L else "stp"
        if mode == 1: return f"{mn} {_rname(t, not sf)}, {_rname(t2, not sf)}, [{_rname(n, False, True)}], #{imm7}"
        if mode == 3: return f"{mn} {_rname(t, not sf)}, {_rname(t2, not sf)}, [{_rname(n, False, True)}, #{imm7}]!"
        return f"{mn} {_rname(t, not sf)}, {_rname(t2, not sf)}, [{_rname(n, False, True)}, #{imm7}]"
    if (w & 0x9F000000) == 0x90000000:
        immlo = (w >> 29) & 3; immhi = (w >> 5) & 0x7FFFF
        target = (pc & ~0xFFF) + (sext((immhi << 2) | immlo, 21) << 12)
        return f"adrp x{w & 31}, 0x{target:x}"
    if (w & 0x9F000000) == 0x10000000:
        immlo = (w >> 29) & 3; immhi = (w >> 5) & 0x7FFFF
        return f"adr x{w & 31}, 0x{pc + sext((immhi << 2) | immlo, 21):x}"
    return f".word 0x{w:08x}"


def disassemble(code: bytes, base: int = 0) -> List[str]:
    out = []
    for off in range(0, len(code), 4):
        w = struct.unpack_from("<I", code, off)[0]
        out.append(f"0x{base + off:09x}: {w:08x}  {dis1(base + off, w)}")
    return out


class BinSim:
    """Direct raw-machine-word AArch64 binary emulator for offline verification."""

    def __init__(self):
        self.x = [0] * 32   # x[0..30], x[31]=SP
        self.pc = 0
        self.N = self.Z = self.C = self.V = 0
        self.mem: Dict[int, int] = {}  # byte-addressed sparse memory
        self.dc_ops: List[Tuple[str, int]] = []
        self.dsb_count = 0

    def write_bytes(self, addr: int, data: bytes):
        for i, b in enumerate(data):
            self.mem[addr + i] = b

    def read_bytes(self, addr: int, n: int) -> bytes:
        return bytes(self.mem.get(addr + i, 0) for i in range(n))

    def read_u(self, addr: int, size: int) -> int:
        v = 0
        for i in range(size):
            v |= self.mem.get(addr + i, 0) << (8 * i)
        return v

    def write_u(self, addr: int, size: int, val: int):
        for i in range(size):
            self.mem[addr + i] = (val >> (8 * i)) & 0xFF

    def _get(self, r: int, sf: int, sp_ok: bool = False) -> int:
        if r == 31:
            v = self.x[31] if sp_ok else 0
        else:
            v = self.x[r]
        return v & (0xFFFFFFFFFFFFFFFF if sf else 0xFFFFFFFF)

    def _set(self, r: int, val: int, sf: int, sp_ok: bool = False):
        if r == 31 and not sp_ok:
            return
        self.x[r] = val & (0xFFFFFFFFFFFFFFFF if sf else 0xFFFFFFFF)

    def _set_sub_flags(self, a: int, b: int, sf: int):
        bits = 64 if sf else 32
        mask = (1 << bits) - 1
        a &= mask; b &= mask
        res = (a - b) & mask
        self.N = (res >> (bits - 1)) & 1
        self.Z = 1 if res == 0 else 0
        self.C = 1 if a >= b else 0
        sa = (a >> (bits - 1)) & 1
        sb = (b >> (bits - 1)) & 1
        sr = self.N
        self.V = 1 if (sa != sb and sr != sa) else 0

    def _set_logic_flags(self, res: int, sf: int):
        bits = 64 if sf else 32
        res &= (1 << bits) - 1
        self.N = (res >> (bits - 1)) & 1
        self.Z = 1 if res == 0 else 0
        self.C = 0; self.V = 0

    def _cond(self, c: int) -> bool:
        base = c >> 1
        if base == 0: res = (self.Z == 1)                # eq/ne
        elif base == 1: res = (self.C == 1)              # cs/cc
        elif base == 2: res = (self.N == 1)              # mi/pl
        elif base == 3: res = (self.V == 1)              # vs/vc
        elif base == 4: res = (self.C == 1 and self.Z == 0)  # hi/ls
        elif base == 5: res = (self.N == self.V)         # ge/lt
        elif base == 6: res = (self.Z == 0 and self.N == self.V)  # gt/le
        else: res = True
        return (not res) if (c & 1) else res

    def run(self, start_pc: int, stop_pcs: set, max_steps: int = 2000) -> int:
        self.pc = start_pc
        for _ in range(max_steps):
            if self.pc in stop_pcs:
                return self.pc
            w = self.read_u(self.pc, 4)
            nxt = self.pc + 4
            if w == 0xD503201F:  # nop
                pass
            elif w in (0xD5033F9F, 0xD5033B9F, 0xD5033FDF):  # dsb sy / dsb ish / isb
                self.dsb_count += 1
            elif (w & 0xFFFFFFE0) == 0xD50B7E20:  # dc civac
                self.dc_ops.append(("civac", self._get(w & 31, 1)))
            elif (w & 0xFFFFFFE0) == 0xD50B7A20:  # dc cvac
                self.dc_ops.append(("cvac", self._get(w & 31, 1)))
            elif (w & 0xFFFFFFE0) == 0xD50B7B20:  # dc cvau
                self.dc_ops.append(("cvau", self._get(w & 31, 1)))
            elif (w & 0xFFFFFFE0) == 0xD50B7520:  # ic ivau
                self.dc_ops.append(("ivau", self._get(w & 31, 1)))
            elif w == 0xD65F03C0:  # ret
                nxt = self.x[30]
            elif (w & 0xFFFFFC1F) == 0xD61F0000:  # br
                nxt = self._get((w >> 5) & 31, 1)
            elif (w & 0xFFFFFC1F) == 0xD63F0000:  # blr
                self.x[30] = nxt
                nxt = self._get((w >> 5) & 31, 1)
            elif (w & 0xFC000000) == 0x14000000:  # b
                nxt = self.pc + sext(w & 0x3FFFFFF, 26) * 4
            elif (w & 0xFC000000) == 0x94000000:  # bl
                self.x[30] = nxt
                nxt = self.pc + sext(w & 0x3FFFFFF, 26) * 4
            elif (w & 0xFF000010) == 0x54000000:  # b.cond
                if self._cond(w & 15):
                    nxt = self.pc + sext((w >> 5) & 0x7FFFF, 19) * 4
            elif (w & 0x7E000000) == 0x34000000:  # cbz/cbnz
                sf = (w >> 31) & 1; nz = (w >> 24) & 1
                v = self._get(w & 31, sf)
                if (v != 0) if nz else (v == 0):
                    nxt = self.pc + sext((w >> 5) & 0x7FFFF, 19) * 4
            elif (w & 0x7E000000) == 0x36000000:  # tbz/tbnz
                b5 = (w >> 31) & 1; bit = (b5 << 5) | ((w >> 19) & 31); nz = (w >> 24) & 1
                v = (self._get(w & 31, 1) >> bit) & 1
                if (v != 0) if nz else (v == 0):
                    nxt = self.pc + sext((w >> 5) & 0x3FFF, 14) * 4
            elif (w & 0x7F800000) in (0x52800000, 0x72800000):  # movz/movk
                sf = (w >> 31) & 1; opc = (w >> 29) & 3; hw = (w >> 21) & 3
                imm16 = (w >> 5) & 0xFFFF; rd = w & 31
                if opc == 2:
                    self._set(rd, imm16 << (hw * 16), sf)
                else:
                    cur = self._get(rd, sf)
                    cur = (cur & ~(0xFFFF << (hw * 16))) | (imm16 << (hw * 16))
                    self._set(rd, cur, sf)
            elif (w & 0x1F000000) == 0x11000000:  # add/sub imm
                sf = (w >> 31) & 1; op = (w >> 30) & 1; S = (w >> 29) & 1; sh = (w >> 22) & 1
                imm = ((w >> 10) & 0xFFF) << (12 if sh else 0)
                rd, rn = w & 31, (w >> 5) & 31
                a = self._get(rn, sf, sp_ok=True)
                res = (a - imm) if op else (a + imm)
                if S:
                    assert op == 1
                    self._set_sub_flags(a, imm, sf)
                self._set(rd, res, sf, sp_ok=not S)
            elif (w & 0x1F200000) == 0x0B000000:  # add/sub shifted reg
                sf = (w >> 31) & 1; op = (w >> 30) & 1; S = (w >> 29) & 1
                rd, rn, rm = w & 31, (w >> 5) & 31, (w >> 16) & 31
                imm6 = (w >> 10) & 63
                a = self._get(rn, sf); b = (self._get(rm, sf) << imm6)
                res = (a - b) if op else (a + b)
                if S:
                    assert op == 1
                    self._set_sub_flags(a, b, sf)
                self._set(rd, res, sf)
            elif (w & 0x1F000000) == 0x0A000000:  # logical shifted reg
                sf = (w >> 31) & 1; opc = (w >> 29) & 3; N = (w >> 21) & 1
                rd, rn, rm = w & 31, (w >> 5) & 31, (w >> 16) & 31
                mask = 0xFFFFFFFFFFFFFFFF if sf else 0xFFFFFFFF
                a = self._get(rn, sf); b = self._get(rm, sf)
                if N: b = (~b) & mask
                if opc == 0: res = a & b
                elif opc == 1: res = a | b
                elif opc == 2: res = a ^ b
                else: res = a & b; self._set_logic_flags(res, sf)
                self._set(rd, res, sf)
            elif (w & 0x3B000000) == 0x39000000:  # ldr/str unsigned offset
                size = (w >> 30) & 3; opc = (w >> 22) & 3; nbytes = 1 << size
                off = ((w >> 10) & 0xFFF) << size
                rt, rn = w & 31, (w >> 5) & 31
                addr = self._get(rn, 1, sp_ok=True) + off
                if opc == 1:
                    self._set(rt, self.read_u(addr, nbytes), 1 if size == 3 else 0)
                elif opc == 0:
                    self.write_u(addr, nbytes, self._get(rt, 1 if size == 3 else 0))
                else:
                    raise RuntimeError(f"Unsupported ldr/str opc={opc} at 0x{self.pc:x}")
            elif (w & 0xFFE0FC00) == 0xF8606800:  # ldr Xt, [Xn, Xm]
                rt, rn, rm = w & 31, (w >> 5) & 31, (w >> 16) & 31
                self._set(rt, self.read_u(self._get(rn, 1) + self._get(rm, 1), 8), 1)
            elif (w & 0xFFE0FC00) == 0xF8206800:  # str Xt, [Xn, Xm]
                rt, rn, rm = w & 31, (w >> 5) & 31, (w >> 16) & 31
                self.write_u(self._get(rn, 1) + self._get(rm, 1), 8, self._get(rt, 1))
            elif (w & 0x3A000000) == 0x28000000:  # stp/ldp (64-bit)
                sf = (w >> 31) & 1; L = (w >> 22) & 1; mode = (w >> 23) & 3
                assert sf == 1, "BinSim only supports 64-bit stp/ldp"
                imm = sext((w >> 15) & 0x7F, 7) * 8
                rt, rn, rt2 = w & 31, (w >> 5) & 31, (w >> 10) & 31
                base = self._get(rn, 1, sp_ok=True)
                addr = base if mode == 1 else (base + imm)
                if L:
                    self._set(rt, self.read_u(addr, 8), 1)
                    self._set(rt2, self.read_u(addr + 8, 8), 1)
                else:
                    self.write_u(addr, 8, self._get(rt, 1))
                    self.write_u(addr + 8, 8, self._get(rt2, 1))
                if mode in (1, 3):
                    self._set(rn, base + imm, 1, sp_ok=True)
            else:
                raise RuntimeError(f"Unsupported insn 0x{w:08x} ({dis1(self.pc, w)}) at 0x{self.pc:x}")
            self.pc = nxt
        raise RuntimeError(f"Exceeded max_steps ({max_steps}) at pc=0x{self.pc:x}")


def selftest_isa():
    """Cross-verify emitted machine words bit-for-bit against verified S9CORE.BIN & bt_flash words."""
    a = Asm(0x4650)
    a.movz(2, 0x8A60, hw=0, w=False)         # 0xd2914c02
    a.movk(2, 0x1C91, hw=1, w=False)         # 0xf2a39222
    a.movk(2, 0x0001, hw=2, w=False)         # 0xf2c00022
    a.br(2)                                  # 0xd61f0040
    a.ldr_w(9, 8, 0x350)                     # 0xb9435109
    a.add_i(9, 9, 1, w=True)                 # 0x11000529
    a.str_w(9, 8, 0x350)                     # 0xb9035109
    a.str_w(31, 8, 0x344)                    # 0xb903451f
    a.bic_r(9, 9, 12, w=True)                # 0x0a2c0129
    a.orr_r(10, 10, 11, w=True)              # 0x2a0b014a
    a.tst_r(10, 12, w=True)                  # 0x6a0c015f
    a.cmp_i(9, 1, w=True)                    # 0x7100053f
    a.cmp_r(13, 12, w=True)                  # 0x6b0c01bf
    a.dc_civac(9)                            # 0xd50b7e29
    a.dc_cvac(11)                            # 0xd50b7a2b
    a.dsb_sy()                               # 0xd5033f9f
    a.ret()                                  # 0xd65f03c0
    a.stp_pre(29, 30, 31, -16)               # 0xa9bf7bfd
    a.ldp_post(29, 30, 31, 16)               # 0xa8c17bfd
    raw = a.finish()
    got = list(struct.unpack(f"<{len(raw)//4}I", raw))
    want = [
        0xD2914C02, 0xF2A39222, 0xF2C00022, 0xD61F0040,
        0xB9435109, 0x11000529, 0xB9035109, 0xB903451F,
        0x0A2C0129, 0x2A0B014A, 0x6A0C015F, 0x7100053F,
        0x6B0C01BF, 0xD50B7E29, 0xD50B7A2B, 0xD5033F9F,
        0xD65F03C0, 0xA9BF7BFD, 0xA8C17BFD,
    ]
    assert got == want, f"ISA mismatch:\n got ={[hex(x) for x in got]}\n want={[hex(x) for x in want]}"
    assert enc_bl(0x11C9E6D90, 0x11C918A60) == 0x97FCC734
    print(f"[s9_a64] ISA cross-check PASS ({len(want)} real S9 machine words + BL 0x97FCC734 bit-exact!)")


if __name__ == "__main__":
    selftest_isa()
