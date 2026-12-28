#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""[DEPRECATED — DO NOT USE] s9_live_past.py (legacy S9P4 prototype @ 0x11E5B7E40).

Superseded by tools/s9_live_trigger.py (unified S9L8 Tri-Mode engine @ 0x11E5B7F00,
integrated with s9_osd_menu.c, s9_fs_worker.c, and web_activator).
Kept read-only for historical reference; running this script would conflict with S9L8!
"""
from __future__ import annotations

import argparse
import pathlib
import struct
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "upstream" / "lumix-s9-mod" / "tools"))

import s9_a64 as a64  # noqa: E402
import s9_live_trigger as v3  # noqa: E402

# Reuse verified FW 0210 addresses & 2 KB scratch cave (0x11E5B7800..0x11E5B7FFF)
KEY_HOOK_VA    = v3.KEY_HOOK_VA
KEY_STOCK_INSN = v3.KEY_STOCK_INSN
KEY_SCAN_FN    = v3.KEY_SCAN_FN
GLOBAL_PKT_VA  = v3.GLOBAL_PKT_VA
TICK_HOOK_VA   = v3.TICK_HOOK_VA
TICK_STOCK_INSN = v3.TICK_STOCK_INSN
UI_POLL_FN     = v3.UI_POLL_FN

FN_GET_TICK_10MS = v3.FN_GET_TICK_10MS
REC_STRUCT_VA    = v3.REC_STRUCT_VA        # +0x06=u16 PHOTO_BUSY, +0x13=u8 b28e3, +0x30=u32 IS_REC
PHOTO_BUSY_VA    = v3.PHOTO_BUSY_VA
IS_REC_VA        = v3.IS_REC_VA
B28E3_VA         = REC_STRUCT_VA + 0x13
FN_MEDIA_IDLE    = v3.FN_MEDIA_IDLE
STILL_BUSY_VA    = v3.STILL_BUSY_VA
STILL_Q_VA       = v3.STILL_Q_VA
FN_REC_DIRECT    = v3.FN_REC_DIRECT
CONC_PATCHES     = v3.CONC_PATCHES

KEY_TRAMP_VA   = 0x11E5B7800   # 416 B budget: 0x800..0x99F
TICK_TRAMP_VA  = 0x11E5B79A0   # 1184 B budget: 0x9A0..0xE3F
STATE_VA       = 0x11E5B7E40   # 128 B budget: 0xE40..0xEBF (100% inside verified 2KB cave!)
SYNTH_PKT_VA   = 0x11E5B7EC0   #  96 B budget: 0xEC0..0xF1F
FLUSH_STUB_VA  = 0x11E5B7F20   # 224 B budget: 0xF20..0xFFF
MAILBOX_VA     = v3.MAILBOX_VA

BIT_PLAY         = v3.BIT_PLAY
BIT_BACK         = v3.BIT_BACK
BIT_SHUTTER_HALF = v3.BIT_SHUTTER_HALF
BIT_SHUTTER_FULL = v3.BIT_SHUTTER_FULL
BIT_REC          = v3.BIT_REC
BIT_AFON_B2      = v3.BIT_AFON_B2
DEFAULT_ABORT    = BIT_REC | BIT_BACK | BIT_PLAY
CLOCK_HZ         = 100

STATE_MAGIC = 0x53395034  # "S9P4" (v4.0 Past + Center + Future)
STATE_SIZE  = 0x80

# Compact 32-word STATE_VA layout (0x00..0x7F):
# States: 0=IDLE, 1=WAIT_REC_START(next=2|6), 2=PRE_ACTIVE, 3=STOP_REC(next=0|4),
#         4=INJ_PHOTO, 5=WAIT_PHOTO_CONC, 6=WAIT_POST_DUR
OFF_MAGIC         = 0x00
OFF_ENABLED       = 0x04
OFF_STATE         = 0x08
OFF_SUB           = 0x0C  # sub-phase / retry count / settle timestamp
OFF_NEXT_STATE    = 0x10  # target state after WAIT_REC_START (2 or 6) or STOP_REC (0 or 4)
OFF_PRE_DELAY     = 0x14  # 10ms half-shutter hold before starting past pre-rec (default 35 = 0.35s)
OFF_PRE_MAX       = 0x18  # 10ms max past pre-rec safety cap (default 800 = 8.0s)
OFF_POST_REC      = 0x1C  # 10ms future rec after past+photo (default 230 = 2.30s -> ~1.5s actual; 0=past-only)
OFF_FALLBACK_REC  = 0x20  # 10ms rec on quick snap (<0.35s) fallback (default 380 = 3.80s -> ~3.0s actual)
OFF_WAIT_PHOTO    = 0x24  # 10ms concurrent settle after photo (default 20 = 0.20s)
OFF_IS_PAST_MODE  = 0x28  # 1=used past pre-rec, 0=quick-snap fallback
OFF_START_TS      = 0x2C
OFF_HALF_TS       = 0x30
OFF_LAST_NOW_TS   = 0x34
OFF_PREV_B0_HELD  = 0x38
OFF_PREV_B2_HELD  = 0x3C
OFF_TOGGLE_LAST   = 0x40
OFF_TOGGLE_COUNT  = 0x44
OFF_UI_TICKS      = 0x48
OFF_PAST_SHOTS    = 0x4C
OFF_QUICK_SHOTS   = 0x50
OFF_PRE_CANCELS   = 0x54
OFF_ABORTS        = 0x58
OFF_SYNTH_ACTIONS = 0x5C
OFF_LAST_PAST_MS  = 0x60  # 10ms actual past pre-rec duration
OFF_LAST_STOP_MS  = 0x64  # 10ms exact latency from SHUTTER_FULL to PHOTO_SNAP start!
OFF_LAST_POST_MS  = 0x68  # 10ms actual post-rec duration
OFF_CMD           = 0x6C  # 1=test synthetic 24MP snap now

STATE_NAMES = {
    0: "IDLE",
    1: "WAIT_REC_START",
    2: "PRE_ACTIVE",
    3: "STOP_REC",
    4: "INJ_PHOTO",
    5: "WAIT_PHOTO_CONC",
    6: "WAIT_POST_DUR",
}


def build_state_init(
    enabled: int = 1,
    pre_delay_s: float = 0.35,
    pre_max_s: float = 8.0,
    post_rec_s: float = 2.30,
    fallback_rec_s: float = 3.80,
    wait_photo_s: float = 0.20,
) -> bytes:
    buf = bytearray(STATE_SIZE)
    vals = {
        OFF_MAGIC:        STATE_MAGIC,
        OFF_ENABLED:      enabled,
        OFF_PRE_DELAY:    max(10, int(round(pre_delay_s * CLOCK_HZ))),
        OFF_PRE_MAX:      max(200, int(round(pre_max_s * CLOCK_HZ))),
        OFF_POST_REC:     0 if post_rec_s <= 0 else max(100, int(round(post_rec_s * CLOCK_HZ))),
        OFF_FALLBACK_REC: max(100, int(round(fallback_rec_s * CLOCK_HZ))),
        OFF_WAIT_PHOTO:   max(10, int(round(wait_photo_s * CLOCK_HZ))),
    }
    for off, val in vals.items():
        struct.pack_into("<I", buf, off, val & 0xFFFFFFFF)
    return bytes(buf)


def build_key_trampoline() -> bytes:
    """Hook A @ 0x11E5B7800: AF-ON double-press toggle, half-shutter arm, & full-shutter capture."""
    a = a64.Asm(KEY_TRAMP_VA)
    a.mov_imm64(9, STATE_VA)
    a.cbnz(0, "tail_call", w=True)
    a.cbz(1, "tail_call", w=False)

    # b0_held (w10), b0_edge (w11), prev_b0 (w12), b2_held (w16)
    a.ldr_w(10, 1, 0x00)
    a.ldr_w(11, 1, 0x04)
    a.ldr_w(12, 9, OFF_PREV_B0_HELD)
    a.str_w(10, 9, OFF_PREV_B0_HELD)
    a.ldr_w(16, 1, 0x20)
    a.bic_r(14, 10, 12, w=True)
    a.orr_r(13, 11, 14, w=True)             # w13 = b0 rising edge

    # Quick double-press AF-ON (Bank 2 bit 22 = 0x00400000, <= 500ms) toggle
    a.ldr_w(11, 1, 0x24)
    a.orr_r(14, 16, 11, w=True)
    a.ldr_w(11, 9, OFF_PREV_B2_HELD)
    a.str_w(16, 9, OFF_PREV_B2_HELD)
    a.bic_r(14, 14, 11, w=True)
    a.tbz(14, 22, "after_tog")
    a.ldr_w(14, 9, OFF_LAST_NOW_TS)
    a.cbz(14, "after_tog", w=True)
    a.ldr_w(11, 9, OFF_TOGGLE_LAST)
    a.cbz(11, "tog_arm", w=True)
    a.sub_r(17, 14, 11, w=True)
    a.cmp_i(17, 5, w=True); a.b_cond("lo", "after_tog")
    a.cmp_i(17, 50, w=True); a.b_cond("hi", "tog_arm")
    a.str_w(31, 9, OFF_TOGGLE_LAST)
    a.ldr_w(11, 9, OFF_ENABLED)
    a.movz(17, 0, w=True)
    a.cbnz(11, "tog_st", w=True)
    a.movz(17, 1, w=True)
    a.label("tog_st")
    a.str_w(17, 9, OFF_ENABLED)
    a.ldr_w(11, 9, OFF_TOGGLE_COUNT); a.add_i(11, 11, 1, w=True); a.str_w(11, 9, OFF_TOGGLE_COUNT)
    a.b("after_tog")
    a.label("tog_arm")
    a.str_w(14, 9, OFF_TOGGLE_LAST)

    a.label("after_tog")
    a.ldr_w(14, 9, OFF_ENABLED); a.cbz(14, "tail_call", w=True)
    a.ldr_w(14, 9, OFF_STATE)
    a.cbz(14, "st_idle", w=True)
    a.cmp_i(14, 2, w=True); a.b_cond("ls", "st_pre")
    # States 5..6 (post-rec): manual abort on REC/BACK/PLAY
    a.cmp_i(14, 5, w=True); a.b_cond("lo", "tail_call")
    a.movz(17, DEFAULT_ABORT, w=True)
    a.tst_r(13, 17, w=True); a.b_cond("eq", "tail_call")
    a.str_w(31, 9, OFF_STATE); a.str_w(31, 9, OFF_SUB)
    a.ldr_w(14, 9, OFF_ABORTS); a.add_i(14, 14, 1, w=True); a.str_w(14, 9, OFF_ABORTS)
    a.b("tail_call")

    # ---- IDLE ----
    a.label("st_idle")
    # Quick SHUTTER_FULL (<0.35s before pre-rec starts) -> instant v3.6 fallback!
    a.tbz(13, 9, "idle_half")
    a.str_w(31, 9, OFF_HALF_TS)
    a.str_w(31, 9, OFF_IS_PAST_MODE)
    a.movz(14, 5, w=True); a.str_w(14, 9, OFF_STATE)    # WAIT_PHOTO_CONC
    a.str_w(31, 9, OFF_START_TS); a.str_w(31, 9, OFF_SUB)
    a.b("tail_call")

    a.label("idle_half")
    a.tbz(10, 8, "clr_half")
    a.ldr_w(14, 9, OFF_HALF_TS); a.cbnz(14, "tail_call", w=True)
    a.ldr_w(14, 9, OFF_LAST_NOW_TS); a.str_w(14, 9, OFF_HALF_TS)
    a.b("tail_call")
    a.label("clr_half")
    a.str_w(31, 9, OFF_HALF_TS)
    a.b("tail_call")

    # ---- PRE_REC (state 1 with next==2, or state 2) ----
    a.label("st_pre")
    a.ldr_w(15, 9, OFF_NEXT_STATE)
    a.cmp_i(14, 1, w=True); a.b_cond("ne", "pre_ok")
    a.cmp_i(15, 2, w=True); a.b_cond("ne", "tail_call")
    a.label("pre_ok")
    a.tbz(13, 9, "pre_abort")
    # SHUTTER_FULL pressed while recording PAST -> stop PAST (state=3, next=4=INJ_PHOTO)!
    a.movz(14, 1, w=True); a.str_w(14, 9, OFF_IS_PAST_MODE)
    a.movz(14, 3, w=True); a.str_w(14, 9, OFF_STATE)
    a.movz(14, 4, w=True); a.str_w(14, 9, OFF_NEXT_STATE)
    a.str_w(31, 9, OFF_SUB); a.str_w(31, 9, OFF_HALF_TS)
    a.ldr_w(14, 9, OFF_LAST_NOW_TS)
    a.ldr_w(15, 9, OFF_START_TS)
    a.sub_r(15, 14, 15, w=True); a.str_w(15, 9, OFF_LAST_PAST_MS)
    a.str_w(14, 9, OFF_START_TS)
    a.b("tail_call")

    a.label("pre_abort")
    a.movz(17, DEFAULT_ABORT, w=True)
    a.tst_r(13, 17, w=True); a.b_cond("eq", "tail_call")
    a.str_w(31, 9, OFF_STATE); a.str_w(31, 9, OFF_HALF_TS)
    a.ldr_w(14, 9, OFF_ABORTS); a.add_i(14, 14, 1, w=True); a.str_w(14, 9, OFF_ABORTS)

    a.label("tail_call")
    a.mov_imm64(16, KEY_SCAN_FN)
    a.br(16)

    code = a.finish()
    assert len(code) <= 0x1A0, f"v4 KeyTramp too large: {len(code)} B"
    assert KEY_TRAMP_VA + len(code) <= TICK_TRAMP_VA
    return code


def build_tick_trampoline() -> bytes:
    """Hook B @ 0x11E5B79A0: Compact unified 7-state Past + 24MP Center + Future Live Photo Engine."""
    a = a64.Asm(TICK_TRAMP_VA)
    a.stp_pre(29, 30, 31, -48)
    a.stp_off(19, 20, 31, 16)
    a.stp_off(21, 22, 31, 32)

    a.bl_abs(UI_POLL_FN)
    a.mov_r(19, 0, w=False)
    a.mov_imm64(20, STATE_VA)
    a.mov_imm64(22, REC_STRUCT_VA)          # +0x06=u16 PHOTO_BUSY, +0x13=u8 b28e3, +0x30=u32 IS_REC

    a.bl_abs(FN_GET_TICK_10MS)
    a.mov_r(21, 0, w=True)                  # w21 = now_10ms
    a.str_w(21, 20, OFF_LAST_NOW_TS)

    a.ldr_w(10, 20, OFF_STATE)
    a.cbz(10, "st_idle", w=True)
    a.cmp_i(10, 1, w=True); a.b_cond("eq", "st_wait_rec_start")
    a.cmp_i(10, 2, w=True); a.b_cond("eq", "st_pre_active")
    a.cmp_i(10, 3, w=True); a.b_cond("eq", "st_stop_rec")
    a.cmp_i(10, 4, w=True); a.b_cond("eq", "st_inj_photo")
    a.cmp_i(10, 5, w=True); a.b_cond("eq", "st_wait_photo_conc")
    a.cmp_i(10, 6, w=True); a.b_cond("eq", "st_wait_post_dur")
    a.str_w(31, 20, OFF_STATE)
    a.b("tick_ret")

    # ---- STATE 0: IDLE (SHUTTER_HALF held >= pre_delay -> start PAST pre-rec!) ----
    a.label("st_idle")
    a.ldr_w(11, 20, OFF_ENABLED); a.cbz(11, "tick_ret", w=True)
    a.ldr_w(11, 20, OFF_HALF_TS); a.cbz(11, "tick_ret", w=True)
    a.ldr_w(12, 20, OFF_PREV_B0_HELD); a.tbz(12, 8, "clr_half_ret")
    a.sub_r(12, 21, 11, w=True)
    a.ldr_w(13, 20, OFF_PRE_DELAY); a.cmp_r(12, 13, w=True); a.b_cond("lo", "tick_ret")
    a.ldr_w(14, 22, 0x30); a.cbnz(14, "tick_ret", w=True)
    a.bl_label("check_conc_ready"); a.cbz(0, "tick_ret", w=True)
    a.bl_abs(FN_REC_DIRECT); a.cbz(0, "tick_ret", w=True)
    a.movz(11, 1, w=True); a.str_w(11, 20, OFF_STATE)
    a.movz(11, 2, w=True); a.str_w(11, 20, OFF_NEXT_STATE)       # next = PRE_ACTIVE(2)
    a.str_w(21, 20, OFF_START_TS); a.str_w(31, 20, OFF_SUB)
    a.b("tick_ret")
    a.label("clr_half_ret")
    a.str_w(31, 20, OFF_HALF_TS)
    a.b("tick_ret")

    # ---- STATE 1: WAIT_REC_START (unified for PAST next=2 and FUTURE next=6!) ----
    a.label("st_wait_rec_start")
    a.ldr_w(14, 22, 0x30); a.cbnz(14, "rec_started", w=True)
    a.ldr_w(15, 20, OFF_NEXT_STATE)
    a.cmp_i(15, 2, w=True); a.b_cond("ne", "wrs_retry")
    # For PAST start: if user released half-shutter before REC even started -> IDLE
    a.ldr_w(12, 20, OFF_PREV_B0_HELD); a.tbz(12, 8, "abort_idle")
    a.label("wrs_retry")
    a.ldr_w(11, 20, OFF_START_TS); a.sub_r(12, 21, 11, w=True)
    a.cmp_i(12, 25, w=True); a.b_cond("lo", "tick_ret")
    a.ldr_w(13, 20, OFF_SUB); a.add_i(13, 13, 1, w=True); a.str_w(13, 20, OFF_SUB)
    a.str_w(21, 20, OFF_START_TS)
    a.cmp_i(13, 16, w=True); a.b_cond("hs", "abort_idle")
    a.bl_abs(FN_REC_DIRECT)
    a.b("tick_ret")
    a.label("rec_started")
    a.ldr_w(11, 20, OFF_NEXT_STATE); a.str_w(11, 20, OFF_STATE)
    a.str_w(21, 20, OFF_START_TS); a.str_w(31, 20, OFF_SUB)
    a.b("tick_ret")

    # ---- STATE 2: PRE_ACTIVE (recording PAST while half-shutter held) ----
    a.label("st_pre_active")
    a.ldr_w(14, 22, 0x30); a.cbz(14, "abort_idle", w=True)
    a.ldr_w(12, 20, OFF_PREV_B0_HELD); a.tbz(12, 8, "pre_cancel")
    a.ldr_w(11, 20, OFF_START_TS); a.sub_r(12, 21, 11, w=True)
    a.ldr_w(13, 20, OFF_PRE_MAX); a.cmp_r(12, 13, w=True); a.b_cond("lo", "tick_ret")
    a.label("pre_cancel")
    a.str_w(31, 20, OFF_HALF_TS)
    a.movz(11, 3, w=True); a.str_w(11, 20, OFF_STATE)            # STOP_REC(next=0=IDLE)
    a.str_w(31, 20, OFF_NEXT_STATE); a.str_w(31, 20, OFF_SUB)
    a.str_w(21, 20, OFF_START_TS)
    a.b("tick_ret")

    # ---- STATE 3: STOP_REC (unified: sub=0 press REC, sub=1 release REC, sub>=2 wait IS_REC==0+settle -> NEXT_STATE!) ----
    a.label("st_stop_rec")
    a.ldr_w(16, 20, OFF_SUB)
    a.cbz(16, "sr_press", w=True)
    a.cmp_i(16, 1, w=True); a.b_cond("eq", "sr_rel")
    # sub >= 2: wait IS_REC==0 && b28e3==0 && PHOTO_BUSY==0
    a.ldr_w(14, 22, 0x30); a.cbnz(14, "sr_busy", w=True)
    a.ldr_b(14, 22, 0x13); a.cbnz(14, "sr_busy", w=True)
    a.ldr_b(14, 22, 6); a.ldr_b(15, 22, 7); a.orr_r(14, 14, 15, w=True); a.cbnz(14, "sr_busy", w=True)
    a.cmp_i(16, 2, w=True); a.b_cond("ne", "sr_settle")
    a.str_w(21, 20, OFF_SUB)                                     # latch settle ts (always > 2!)
    a.b("tick_ret")
    a.label("sr_settle")
    a.sub_r(12, 21, 16, w=True)
    a.cmp_i(12, 10, w=True); a.b_cond("lo", "tick_ret")          # 100ms clean settle
    a.ldr_w(15, 20, OFF_NEXT_STATE)
    a.cmp_i(15, 4, w=True); a.b_cond("ne", "sr_to_next")
    # Record exact stop-to-photo latency before entering INJ_PHOTO(4)!
    a.ldr_w(11, 20, OFF_START_TS); a.sub_r(12, 21, 11, w=True); a.str_w(12, 20, OFF_LAST_STOP_MS)
    a.label("sr_to_next")
    a.str_w(15, 20, OFF_STATE); a.str_w(31, 20, OFF_SUB); a.str_w(21, 20, OFF_START_TS)
    a.b("tick_ret")
    a.label("sr_busy")
    a.movz(11, 2, w=True); a.str_w(11, 20, OFF_SUB)
    a.ldr_w(11, 20, OFF_START_TS); a.sub_r(12, 21, 11, w=True)
    a.cmp_i(12, 400, w=True); a.b_cond("lo", "tick_ret")
    a.b("abort_idle")
    a.label("sr_press")
    a.movz(0, BIT_REC, w=True); a.movz(1, BIT_REC, w=True); a.movz(2, 0, w=True)
    a.bl_label("send_synth_b0")
    a.movz(11, 1, w=True); a.str_w(11, 20, OFF_SUB)
    a.b("tick_ret")
    a.label("sr_rel")
    a.ldr_w(11, 20, OFF_START_TS); a.sub_r(12, 21, 11, w=True)
    a.cmp_i(12, 10, w=True); a.b_cond("lo", "tick_ret")
    a.movz(0, 0, w=True); a.movz(1, 0, w=True); a.movz(2, BIT_REC, w=True)
    a.bl_label("send_synth_b0")
    a.movz(11, 2, w=True); a.str_w(11, 20, OFF_SUB)
    a.b("tick_ret")

    # ---- STATE 4: INJ_PHOTO (HALF -> 80ms -> FULL -> 120ms -> RELEASE) ----
    a.label("st_inj_photo")
    a.ldr_w(16, 20, OFF_SUB)
    a.cbz(16, "ip_half", w=True)
    a.ldr_w(11, 20, OFF_START_TS); a.sub_r(12, 21, 11, w=True)
    a.cmp_i(16, 1, w=True); a.b_cond("eq", "ip_full")
    a.cmp_i(12, 12, w=True); a.b_cond("lo", "tick_ret")
    a.movz(0, 0, w=True); a.movz(1, 0, w=True); a.movz(2, 0x300, w=True)
    a.bl_label("send_synth_b0")
    a.ldr_w(13, 20, OFF_POST_REC); a.cbz(13, "ip_done_only", w=True)
    a.movz(11, 5, w=True); a.str_w(11, 20, OFF_STATE)            # WAIT_PHOTO_CONC -> FUTURE clip!
    a.str_w(31, 20, OFF_START_TS); a.str_w(31, 20, OFF_SUB)
    a.b("tick_ret")
    a.label("ip_done_only")
    a.ldr_w(14, 20, OFF_PAST_SHOTS); a.add_i(14, 14, 1, w=True); a.str_w(14, 20, OFF_PAST_SHOTS)
    a.str_w(31, 20, OFF_STATE); a.str_w(31, 20, OFF_SUB)
    a.b("tick_ret")
    a.label("ip_half")
    a.movz(0, BIT_SHUTTER_HALF, w=True); a.movz(1, BIT_SHUTTER_HALF, w=True); a.movz(2, 0, w=True)
    a.b("ip_adv")
    a.label("ip_full")
    a.cmp_i(12, 8, w=True); a.b_cond("lo", "tick_ret")
    a.movz(0, 0x300, w=True); a.movz(1, BIT_SHUTTER_FULL, w=True); a.movz(2, 0, w=True)
    a.label("ip_adv")
    a.bl_label("send_synth_b0")
    a.ldr_w(11, 20, OFF_SUB); a.add_i(11, 11, 1, w=True); a.str_w(11, 20, OFF_SUB)
    a.str_w(21, 20, OFF_START_TS)
    a.b("tick_ret")

    # ---- STATE 5: WAIT_PHOTO_CONC (0.20s concurrent launch for FUTURE clip!) ----
    a.label("st_wait_photo_conc")
    a.ldr_w(11, 20, OFF_START_TS)
    a.cbnz(11, "wpc_chk", w=True)
    a.str_w(21, 20, OFF_START_TS)
    a.b("tick_ret")
    a.label("wpc_chk")
    a.sub_r(12, 21, 11, w=True)
    a.cmp_i(12, 600, w=True); a.b_cond("hs", "abort_idle")
    a.ldr_w(13, 20, OFF_WAIT_PHOTO); a.cmp_r(12, 13, w=True); a.b_cond("lo", "tick_ret")
    a.bl_label("check_conc_ready"); a.cbz(0, "tick_ret", w=True)
    a.ldr_w(11, 20, OFF_PREV_B0_HELD); a.tbnz(11, 9, "tick_ret")
    a.bl_abs(FN_REC_DIRECT)
    a.movz(11, 1, w=True); a.str_w(11, 20, OFF_STATE)            # WAIT_REC_START(next=6=WAIT_POST_DUR)
    a.movz(11, 6, w=True); a.str_w(11, 20, OFF_NEXT_STATE)
    a.str_w(31, 20, OFF_SUB); a.str_w(21, 20, OFF_START_TS)
    a.b("tick_ret")

    # ---- STATE 6: WAIT_POST_DUR ----
    a.label("st_wait_post_dur")
    a.ldr_w(14, 22, 0x30); a.cbz(14, "abort_idle", w=True)
    a.ldr_w(11, 20, OFF_START_TS); a.sub_r(12, 21, 11, w=True)
    a.ldr_w(14, 20, OFF_IS_PAST_MODE)
    a.cbnz(14, "dur_past", w=True)
    a.ldr_w(13, 20, OFF_FALLBACK_REC); a.b("dur_cmp")
    a.label("dur_past")
    a.ldr_w(13, 20, OFF_POST_REC)
    a.label("dur_cmp")
    a.cmp_r(12, 13, w=True); a.b_cond("lo", "tick_ret")
    a.str_w(12, 20, OFF_LAST_POST_MS)
    a.ldr_w(14, 20, OFF_PAST_SHOTS); a.add_i(14, 14, 1, w=True); a.str_w(14, 20, OFF_PAST_SHOTS)
    a.movz(11, 3, w=True); a.str_w(11, 20, OFF_STATE)            # STOP_REC(next=0=IDLE)
    a.str_w(31, 20, OFF_NEXT_STATE); a.str_w(31, 20, OFF_SUB); a.str_w(21, 20, OFF_START_TS)
    a.b("tick_ret")

    a.label("abort_idle")
    a.str_w(31, 20, OFF_STATE); a.str_w(31, 20, OFF_SUB); a.str_w(31, 20, OFF_HALF_TS)
    a.ldr_w(14, 20, OFF_ABORTS); a.add_i(14, 14, 1, w=True); a.str_w(14, 20, OFF_ABORTS)

    a.label("tick_ret")
    a.mov_r(0, 19, w=False)
    a.ldp_off(21, 22, 31, 32)
    a.ldp_off(19, 20, 31, 16)
    a.ldp_post(29, 30, 31, 48)
    a.ret()

    # ---- Helper 1: check_conc_ready() -> w0 = 1 if PHOTO_BUSY==0 && still_busy==0 && still_q<8 && MEDIA_IDLE!=0 ----
    a.label("check_conc_ready")
    a.stp_pre(29, 30, 31, -16)
    a.ldr_b(14, 22, 6); a.ldr_b(15, 22, 7); a.orr_r(14, 14, 15, w=True); a.cbnz(14, "ccr_no", w=True)
    a.mov_imm64(15, STILL_BUSY_VA)
    a.ldr_w(14, 15, 0); a.cbnz(14, "ccr_no", w=True)
    a.ldr_w(14, 15, 0x500); a.cmp_i(14, 8, w=True); a.b_cond("hs", "ccr_no")
    a.bl_abs(FN_MEDIA_IDLE)
    a.ldp_post(29, 30, 31, 16); a.ret()
    a.label("ccr_no")
    a.movz(0, 0, w=True); a.ldp_post(29, 30, 31, 16); a.ret()

    # ---- Helper 2: send_synth_b0(w0=b0_held, w1=b0_edge, w2=b0_rel) ----
    a.label("send_synth_b0")
    a.stp_pre(29, 30, 31, -16)
    a.mov_r(10, 0, w=True); a.mov_r(11, 1, w=True); a.mov_r(12, 2, w=True)
    a.mov_imm64(1, SYNTH_PKT_VA)
    a.mov_imm64(15, GLOBAL_PKT_VA)
    for zoff in (0x00, 0x10, 0x20):
        a.stp_off(31, 31, 1, zoff)
    # Compact copy +0x30..+0x57 (40 B = 5 x 8B) via loop
    a.movz(13, 0x30, w=True)
    a.label("cp_lp")
    a.add_r(16, 15, 13, w=False); a.ldr_x(14, 16, 0)
    a.add_r(16, 1, 13, w=False);  a.str_x(14, 16, 0)
    a.add_i(13, 13, 8, w=True); a.cmp_i(13, 0x58, w=True); a.b_cond("lo", "cp_lp")
    a.str_w(10, 1, 0x00); a.str_w(11, 1, 0x04); a.str_w(12, 1, 0x0C)
    a.movz(0, 1, w=True)
    a.bl_abs(KEY_SCAN_FN)
    a.ldp_post(29, 30, 31, 16)
    a.ret()

    code = a.finish()
    assert len(code) <= 0x4A0, f"v4 TickTramp too large: {len(code)} B"
    assert TICK_TRAMP_VA + len(code) <= STATE_VA
    return code


def run_selftest():
    a64.selftest_isa()
    kcode = build_key_trampoline()
    tcode = build_tick_trampoline()
    print(f"v4 KeyTramp : {len(kcode)} B @ 0x{KEY_TRAMP_VA:09x} (<= {0x1A0} B)")
    print(f"v4 TickTramp: {len(tcode)} B @ 0x{TICK_TRAMP_VA:09x} (<= {0x4A0} B)")

    PKT_VA = 0x120000100
    RET_VA = 0x120001800
    SP_INIT = 0x12000F000
    MOCK_LOG_VA = 0x120002000
    MOCK_CLK_VA = 0x120001F00
    MOCK_IDLE_VA = 0x120001F08

    ui_m = a64.Asm(UI_POLL_FN); ui_m.movz(0, 0xBEEF, w=True); ui_m.ret()
    clk_m = a64.Asm(FN_GET_TICK_10MS); clk_m.mov_imm64(9, MOCK_CLK_VA); clk_m.ldr_w(0, 9, 0); clk_m.ret()
    idle_m = a64.Asm(FN_MEDIA_IDLE); idle_m.mov_imm64(9, MOCK_IDLE_VA); idle_m.ldr_w(0, 9, 0); idle_m.ret()
    rec_m = a64.Asm(FN_REC_DIRECT); rec_m.mov_imm64(9, IS_REC_VA); rec_m.movz(0, 1, w=True); rec_m.str_w(0, 9, 0); rec_m.ret()

    ks = a64.Asm(KEY_SCAN_FN)
    ks.mov_imm64(9, MOCK_LOG_VA); ks.ldr_w(10, 9, 0)
    ks.add_i(11, 9, 16, w=False); ks.add_r(11, 11, 10, lsl=4, w=False)
    ks.str_w(0, 11, 0)
    ks.ldr_w(12, 1, 0x00); ks.str_w(12, 11, 4)
    ks.ldr_w(12, 1, 0x04); ks.str_w(12, 11, 8)
    ks.ldr_w(13, 1, 0x0C); ks.str_w(13, 11, 12)
    ks.add_i(10, 10, 1, w=True); ks.str_w(10, 9, 0)
    ks.tbz(12, 11, "ks_done")
    ks.mov_imm64(9, IS_REC_VA); ks.str_w(31, 9, 0)
    ks.label("ks_done"); ks.ret()

    def make_sim(post_rec_s=2.30):
        sim = a64.BinSim()
        sim.write_bytes(KEY_TRAMP_VA, kcode)
        sim.write_bytes(TICK_TRAMP_VA, tcode)
        sim.write_bytes(UI_POLL_FN, ui_m.finish())
        sim.write_bytes(FN_GET_TICK_10MS, clk_m.finish())
        sim.write_bytes(FN_MEDIA_IDLE, idle_m.finish())
        sim.write_bytes(FN_REC_DIRECT, rec_m.finish())
        sim.write_bytes(KEY_SCAN_FN, ks.finish())
        sim.write_bytes(STATE_VA, build_state_init(post_rec_s=post_rec_s))
        sim.write_u(MOCK_CLK_VA, 4, 10000)
        sim.write_u(MOCK_IDLE_VA, 4, 1)
        sim.write_bytes(GLOBAL_PKT_VA, b"\x00" * 0x58)
        sim.write_u(GLOBAL_PKT_VA + 0x30, 4, 0x10000127)
        sim.write_u(PHOTO_BUSY_VA, 2, 0)
        sim.write_u(B28E3_VA, 1, 0)
        sim.write_u(IS_REC_VA, 4, 0)
        sim.write_u(STILL_BUSY_VA, 4, 0)
        sim.write_u(STILL_Q_VA, 4, 0)
        return sim

    def key_ev(sim, b0_held=0, b0_edge=0, b2_held=0, b2_edge=0):
        sim.write_bytes(PKT_VA, b"\x00" * 0x58)
        sim.write_u(PKT_VA + 0x00, 4, b0_held)
        sim.write_u(PKT_VA + 0x04, 4, b0_edge)
        sim.write_u(PKT_VA + 0x20, 4, b2_held)
        sim.write_u(PKT_VA + 0x24, 4, b2_edge)
        sim.x[0] = 0; sim.x[1] = PKT_VA; sim.x[30] = RET_VA; sim.x[31] = SP_INIT
        assert sim.run(KEY_TRAMP_VA, {KEY_SCAN_FN}, max_steps=500) == KEY_SCAN_FN

    def tick(sim, dt=5):
        sim.write_u(MOCK_CLK_VA, 4, sim.read_u(MOCK_CLK_VA, 4) + dt)
        sim.x[30] = RET_VA; sim.x[31] = SP_INIT
        assert sim.run(TICK_TRAMP_VA, {RET_VA}, max_steps=900) == RET_VA
        assert sim.x[0] == 0xBEEF

    def get_calls(sim):
        n = sim.read_u(MOCK_LOG_VA, 4)
        return [tuple(sim.read_u(MOCK_LOG_VA + 16 + i * 16 + j * 4, 4) for j in range(4)) for i in range(n)]

    # Test 1: Full PAST -> STOP -> 24MP SNAP -> FUTURE 2.30s -> IDLE!
    sim = make_sim(post_rec_s=2.30)
    tick(sim, 5)
    key_ev(sim, b0_held=0x100, b0_edge=0x100)
    for _ in range(10): tick(sim, 5)
    assert sim.read_u(STATE_VA + OFF_STATE, 4) == 2
    assert sim.read_u(IS_REC_VA, 4) == 1
    for _ in range(30): tick(sim, 5)
    key_ev(sim, b0_held=0x300, b0_edge=0x200)
    key_ev(sim, b0_held=0, b0_edge=0)
    assert sim.read_u(STATE_VA + OFF_STATE, 4) == 3
    for _ in range(25): tick(sim, 4)
    assert sim.read_u(STATE_VA + OFF_STATE, 4) in (1, 5, 6)
    for _ in range(80): tick(sim, 5)
    assert sim.read_u(STATE_VA + OFF_STATE, 4) == 0
    assert sim.read_u(STATE_VA + OFF_PAST_SHOTS, 4) == 1
    calls = get_calls(sim)
    assert calls == [
        (1, 0x800, 0x800, 0x000),
        (1, 0x000, 0x000, 0x800),
        (1, 0x100, 0x100, 0x000),
        (1, 0x300, 0x200, 0x000),
        (1, 0x000, 0x000, 0x300),
        (1, 0x800, 0x800, 0x000),
        (1, 0x000, 0x000, 0x800),
    ], f"unexpected calls: {calls}"
    print("  [PASS 1/4] Full Centered Live Photo (PAST -> STOP -> 24MP SNAP -> FUTURE -> STOP)!")

    # Test 2: Half-shutter pre-rec canceled -> cleanly stops!
    sim = make_sim()
    tick(sim, 5)
    key_ev(sim, b0_held=0x100, b0_edge=0x100)
    for _ in range(12): tick(sim, 5)
    assert sim.read_u(STATE_VA + OFF_STATE, 4) == 2
    key_ev(sim, b0_held=0, b0_edge=0)
    for _ in range(15): tick(sim, 5)
    assert sim.read_u(STATE_VA + OFF_STATE, 4) == 0
    assert sim.read_u(IS_REC_VA, 4) == 0
    print("  [PASS 2/4] Half-shutter cancel cleanly stops pre-rec -> IDLE!")

    # Test 3: Quick snap (<0.35s) -> 0.00s lag v3.6 fallback (3.80s future clip)!
    sim = make_sim()
    tick(sim, 5)
    key_ev(sim, b0_held=0x100, b0_edge=0x100)
    tick(sim, 5)
    key_ev(sim, b0_held=0x300, b0_edge=0x200)
    key_ev(sim, b0_held=0, b0_edge=0)
    assert sim.read_u(STATE_VA + OFF_STATE, 4) == 5
    for _ in range(110): tick(sim, 5)
    assert sim.read_u(STATE_VA + OFF_STATE, 4) == 0
    assert sim.read_u(STATE_VA + OFF_PAST_SHOTS, 4) == 1
    assert sim.read_u(STATE_VA + OFF_LAST_POST_MS, 4) >= 380
    print("  [PASS 3/4] Quick snap (<0.35s) gracefully falls back to 0.00s lag 3.80s future clip!")

    # Test 4: Past-Only mode (--post-rec 0) -> snaps 24MP and finishes immediately!
    sim = make_sim(post_rec_s=0)
    tick(sim, 5)
    key_ev(sim, b0_held=0x100, b0_edge=0x100)
    for _ in range(12): tick(sim, 5)
    key_ev(sim, b0_held=0x300, b0_edge=0x200)
    key_ev(sim, b0_held=0, b0_edge=0)
    for _ in range(30): tick(sim, 4)
    assert sim.read_u(STATE_VA + OFF_STATE, 4) == 0
    assert sim.read_u(STATE_VA + OFF_PAST_SHOTS, 4) == 1
    assert len(get_calls(sim)) == 5
    print("  [PASS 4/4] Past-Only mode (--post-rec 0) stops cleanly right after 24MP snap!")

    v3.build_flush_stub([(KEY_TRAMP_VA, TICK_TRAMP_VA + len(tcode)), (CONC_PATCHES[0][0], CONC_PATCHES[-1][0] + 4)], [MAILBOX_VA])
    print("\nALL 4 V4.0 PAST-RECORDING ARM64 SIMULATION TESTS PASSED 100%!")


def print_status(con):
    kh = v3.dq_u32(con, KEY_HOOK_VA)
    th = v3.dq_u32(con, TICK_HOOK_VA)
    raw = v3.read_bytes(con, STATE_VA, STATE_SIZE)
    u = struct.unpack_from("<32I", raw, 0)
    conc_ok = all(v3.dq_u32(con, va) == patch for va, _, patch in CONC_PATCHES)
    is_rec = v3.dq_u32(con, IS_REC_VA)
    print(f"=== DC-S9 Live Photo v4.0 PAST+CENTER+FUTURE (KeyHook=0x{kh:08x}, TickHook=0x{th:08x}) ===")
    print(f"  magic=0x{u[0]:08x}  LIVE_MODE={'ON' if u[1] else 'OFF'}  CONCURRENT={'ON(512MiB)' if conc_ok else 'OFF'}  toggles={u[17]}  state={u[2]}({STATE_NAMES.get(u[2],'?')})  IS_REC={is_rec}")
    print(f"  cfg: pre_delay={u[5]/100:.2f}s  pre_max={u[6]/100:.1f}s  post_rec={u[7]/100:.2f}s  fallback_rec={u[8]/100:.2f}s  wait_photo={u[9]/100:.2f}s")
    print(f"  stats: past_shots={u[19]}  quick_shots={u[20]}  pre_cancels={u[21]}  aborts={u[22]}  synth={u[23]}  ui_ticks={u[18]}")
    print(f"  timing: last_past={u[24]/100:.2f}s  stop_to_snap={u[25]/100:.2f}s  last_post={u[26]/100:.2f}s")


def main():
    ap = argparse.ArgumentParser(description="DC-S9 FW 0210 v4.0 Past+Center+Future Live Photo Engine")
    ap.add_argument("--port", default="COM3")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--restore", action="store_true")
    ap.add_argument("--test-snap", action="store_true")
    ap.add_argument("--pre-delay", type=float, default=0.35)
    ap.add_argument("--post-rec", type=float, default=2.30)
    ap.add_argument("--fallback-rec", type=float, default=3.80)
    args = ap.parse_args()

    if args.test:
        run_selftest()
        return

    import mlconsole
    kcode = build_key_trampoline()
    tcode = build_tick_trampoline()
    k_new = a64.enc_bl(KEY_HOOK_VA, KEY_TRAMP_VA)
    t_new = a64.enc_bl(TICK_HOOK_VA, TICK_TRAMP_VA)

    con = mlconsole.Console(args.port, trace=False)
    try:
        con.command("", timeout=0.5, idle=0.1)
        ver = con.command("version", timeout=1.0, idle=0.15).decode("utf-8", "replace")
        assert "DC-S9" in ver and "0210" in ver, f"Unexpected firmware: {ver!r}"

        if args.status:
            print_status(con)
            return

        if args.test_snap:
            v3.eq_u32(con, STATE_VA + OFF_CMD, 1)
            time.sleep(0.8)
            print_status(con)
            return

        kh = v3.dq_u32(con, KEY_HOOK_VA)
        th = v3.dq_u32(con, TICK_HOOK_VA)
        def _is_ours(pc, insn):
            if (insn & 0xFC000000) != 0x94000000:
                return False
            tgt = pc + a64.sext(insn & 0x3FFFFFF, 26) * 4
            return 0x11E5B7800 <= tgt < 0x11E5B7E40
        assert kh == KEY_STOCK_INSN or _is_ours(KEY_HOOK_VA, kh), f"Unknown KeyHook 0x{kh:08x}"
        assert th == TICK_STOCK_INSN or _is_ours(TICK_HOOK_VA, th), f"Unknown TickHook 0x{th:08x}"
        for va, stock, patch in CONC_PATCHES:
            assert v3.dq_u32(con, va) in (stock, patch), f"Unexpected insn @ 0x{va:09x}"

        if args.restore:
            v3.eq_u32(con, KEY_HOOK_VA, KEY_STOCK_INSN)
            v3.eq_u32(con, TICK_HOOK_VA, TICK_STOCK_INSN)
            for va, stock, _ in CONC_PATCHES:
                v3.eq_u32(con, va, stock)
            v3.flush_code_ranges(con, [(KEY_HOOK_VA, KEY_HOOK_VA + 4), (TICK_HOOK_VA, TICK_HOOK_VA + 4)])
            v3.flush_code_ranges(con, [(CONC_PATCHES[0][0], CONC_PATCHES[-1][0] + 4)])
            print("[RESTORED] 100% stock!")
            return

        if kh != KEY_STOCK_INSN:
            v3.eq_u32(con, KEY_HOOK_VA, KEY_STOCK_INSN)
        if th != TICK_STOCK_INSN:
            v3.eq_u32(con, TICK_HOOK_VA, TICK_STOCK_INSN)
        if kh != KEY_STOCK_INSN or th != TICK_STOCK_INSN:
            v3.flush_code_ranges(con, [(KEY_HOOK_VA, KEY_HOOK_VA + 4), (TICK_HOOK_VA, TICK_HOOK_VA + 4)])
            time.sleep(0.15)

        st = build_state_init(
            pre_delay_s=args.pre_delay,
            post_rec_s=args.post_rec,
            fallback_rec_s=args.fallback_rec,
        )
        print(f"[1/4] Writing v4.0 state @ 0x{STATE_VA:09x} ({len(st)} B)...")
        v3.write_bytes(con, STATE_VA, st)
        v3.write_bytes(con, SYNTH_PKT_VA, b"\x00" * 0x58)

        print(f"[2/4] Writing KeyTramp ({len(kcode)} B) & TickTramp ({len(tcode)} B) + 512MiB concurrent floor...")
        v3.write_bytes(con, KEY_TRAMP_VA, kcode)
        v3.write_bytes(con, TICK_TRAMP_VA, tcode)
        for va, _, patch in CONC_PATCHES:
            v3.eq_u32(con, va, patch)
        assert v3.read_bytes(con, KEY_TRAMP_VA, len(kcode)) == kcode
        assert v3.read_bytes(con, TICK_TRAMP_VA, len(tcode)) == tcode
        v3.flush_code_ranges(con, [
            (KEY_TRAMP_VA, TICK_TRAMP_VA + len(tcode)),
            (CONC_PATCHES[0][0], CONC_PATCHES[-1][0] + 4),
        ])

        print(f"[3/4] Installing Dual Hooks (KeyHook -> 0x{KEY_TRAMP_VA:x}, TickHook -> 0x{TICK_TRAMP_VA:x})...")
        v3.eq_u32(con, KEY_HOOK_VA, k_new)
        v3.eq_u32(con, TICK_HOOK_VA, t_new)
        v3.flush_code_ranges(con, [(KEY_HOOK_VA, KEY_HOOK_VA + 4), (TICK_HOOK_VA, TICK_HOOK_VA + 4)])
        time.sleep(0.3)

        print("[4/4] v4.0 PAST+CENTER+FUTURE LIVE!")
        print_status(con)
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit("[DEPRECATED] s9_live_past.py (S9P4) conflicts with S9L8; use tools/s9_live_trigger.py instead.")
