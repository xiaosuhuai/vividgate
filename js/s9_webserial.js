/*
 * s9_webserial.js — Panasonic LUMIX DC-S9 (FW 0210) RAM-Only WebSerial Loader
 *
 * Browser port of tools/s9_sd_speed_fix.py + s9_live_trigger.py + s9_transfer_deploy.py:
 *   - Strict DC-S9 FW 0210 version & memory fingerprint validation
 *   - Hard EEPROM fence: ALL CPU3 Linux DDR writes strictly in [0x100000000, 0x10F7FFFF8]
 *   - Pipelined eq streaming (pipe=4 with automatic 1-line fallback) + CPU0 hardware FNV-1a verification
 *   - RAM-only loading (no Flash / eMMC writes); power-cycling camera reloads stock firmware
 */
(function (global) {
  "use strict";

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const B = (hex) => BigInt(hex);
  const hex64 = (v) => v.toString(16).padStart(16, "0");
  const hexAddr = (v) => v.toString(16);

  function b64ToBytes(b64) {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  function lz4DecodeRaw(comp, rawLen) {
    const out = new Uint8Array(rawLen);
    let ip = 0, op = 0;
    const n = comp.length;
    while (ip < n) {
      const tok = comp[ip++];
      let ll = tok >>> 4;
      if (ll === 15) {
        let b;
        do { b = comp[ip++]; ll += b; } while (b === 255);
      }
      out.set(comp.subarray(ip, ip + ll), op);
      ip += ll; op += ll;
      if (ip >= n) break;
      const off = comp[ip] | (comp[ip + 1] << 8);
      ip += 2;
      let ml = (tok & 15) + 4;
      if ((tok & 15) === 15) {
        let b;
        do { b = comp[ip++]; ml += b; } while (b === 255);
      }
      let ref = op - off;
      for (let i = 0; i < ml; i++) out[op++] = out[ref++];
    }
    if (op !== rawLen) throw new Error(`LZ4 decode len mismatch: ${op} != ${rawLen}`);
    return out;
  }

  function fnv1a32(bytes) {
    let h = 0x811c9dc5 >>> 0;
    for (let i = 0; i < bytes.length; i++) {
      h = Math.imul((h ^ bytes[i]) >>> 0, 0x01000193) >>> 0;
    }
    return h >>> 0;
  }

  function u64LE(bytes, off) {
    let v = 0n;
    for (let i = 7; i >= 0; i--) {
      const b = off + i < bytes.length ? BigInt(bytes[off + i]) : 0n;
      v = (v << 8n) | b;
    }
    return v;
  }

  function packU32LE(arr) {
    const out = new Uint8Array(arr.length * 4);
    const dv = new DataView(out.buffer);
    for (let i = 0; i < arr.length; i++) dv.setUint32(i * 4, arr[i] >>> 0, true);
    return out;
  }

  function packU64LE(arr) {
    const out = new Uint8Array(arr.length * 8);
    const dv = new DataView(out.buffer);
    for (let i = 0; i < arr.length; i++) dv.setBigUint64(i * 8, arr[i], true);
    return out;
  }

  // Matches HJ Shell `dq` output: "11c9e6d90: 97fcc734... ..."
  const DUMP_RE = /([0-9a-fA-F]{8,16})\s*:\s*([0-9a-fA-F]{16})\s+([0-9a-fA-F]{16})/;

  class HJSerialConsole {
    constructor(port) {
      this.port = port;
      this.reader = null;
      this.writer = null;
      this.rxBuf = "";
      this.rxWaiters = [];
      this.reading = false;
      this.decoder = new TextDecoder("utf-8", { fatal: false });
      this.encoder = new TextEncoder();
    }

    async open() {
      await this.port.open({ baudRate: 115200, bufferSize: 16384 });
      this.writer = this.port.writable.getWriter();
      this.reader = this.port.readable.getReader();
      this.reading = true;
      this._pumpRx();
    }

    async _pumpRx() {
      try {
        while (this.reading) {
          const { value, done } = await this.reader.read();
          if (done) break;
          if (value && value.length) {
            this.rxBuf += this.decoder.decode(value, { stream: true });
            this._notifyWaiters();
          }
        }
      } catch (_) {
      } finally {
        this.reading = false;
        this._notifyWaiters();
      }
    }

    _notifyWaiters() {
      const ws = this.rxWaiters;
      this.rxWaiters = [];
      for (const fn of ws) fn();
    }

    _waitMore(timeoutMs) {
      return new Promise((resolve) => {
        let done = false;
        const finish = () => {
          if (!done) {
            done = true;
            clearTimeout(t);
            resolve();
          }
        };
        const t = setTimeout(finish, timeoutMs);
        this.rxWaiters.push(finish);
      });
    }

    clearRx() {
      this.rxBuf = "";
    }

    async writeRaw(str) {
      await this.writer.write(this.encoder.encode(str));
    }

    async writeBytes(u8) {
      await this.writer.write(u8);
    }

    async command(cmd, timeoutMs = 1800) {
      this.clearRx();
      await this.writeRaw(cmd + "\r");
      const deadline = performance.now() + timeoutMs;
      while (performance.now() < deadline) {
        const idx = this.rxBuf.indexOf(">");
        if (idx >= 0) {
          const out = this.rxBuf.slice(0, idx + 1);
          this.rxBuf = this.rxBuf.slice(idx + 1);
          return out;
        }
        await this._waitMore(Math.min(100, Math.max(5, deadline - performance.now())));
      }
      const out = this.rxBuf;
      this.rxBuf = "";
      return out;
    }

    async takeUntil(needle, timeoutMs = 3500) {
      const deadline = performance.now() + timeoutMs;
      while (true) {
        const idx = this.rxBuf.indexOf(needle);
        if (idx >= 0) {
          const end = idx + needle.length;
          const out = this.rxBuf.slice(0, end);
          this.rxBuf = this.rxBuf.slice(end);
          return out;
        }
        const errIdx = this.rxBuf.indexOf("RXERR ");
        if (errIdx >= 0) {
          const nl = this.rxBuf.indexOf("\n", errIdx);
          if (nl >= 0) {
            const msg = this.rxBuf.slice(errIdx, nl).trim();
            this.rxBuf = this.rxBuf.slice(nl + 1);
            throw new Error(`相机二进制接收器报错: ${msg}`);
          }
        }
        if (performance.now() >= deadline) {
          throw new Error(`等待 ${JSON.stringify(needle)} 超时 (已收: ${JSON.stringify(this.rxBuf.slice(0, 80))})`);
        }
        await this._waitMore(Math.min(60, Math.max(4, deadline - performance.now())));
      }
    }

    async waitForToken(token, timeoutMs = 4500) {
      const deadline = performance.now() + timeoutMs;
      while (performance.now() < deadline) {
        if (this.rxBuf.includes(token)) {
          const out = this.rxBuf;
          this.rxBuf = "";
          return out;
        }
        await this._waitMore(Math.min(150, Math.max(15, deadline - performance.now())));
      }
      return this.rxBuf;
    }

    async eqBatch(lines, timeoutMs = 700) {
      this.clearRx();
      await this.writeRaw(lines.join("\r") + "\r");
      const want = lines.length;
      const deadline = performance.now() + timeoutMs;
      while (performance.now() < deadline) {
        let cnt = 0;
        for (let i = 0; i < this.rxBuf.length; i++) if (this.rxBuf.charCodeAt(i) === 62) cnt++;
        if (cnt >= want) {
          this.rxBuf = "";
          return true;
        }
        await this._waitMore(Math.min(40, Math.max(5, deadline - performance.now())));
      }
      return false;
    }

    async close() {
      this.reading = false;
      try { if (this.reader) await this.reader.cancel(); } catch (_) {}
      try { if (this.reader) this.reader.releaseLock(); } catch (_) {}
      try { if (this.writer) this.writer.releaseLock(); } catch (_) {}
      try { await this.port.close(); } catch (_) {}
    }
  }

  class S9Activator {
    constructor(bundle, callbacks = {}) {
      this.b = bundle;
      this.C = {};
      for (const [k, v] of Object.entries(bundle.constants)) {
        this.C[k] = typeof v === "string" && v.startsWith("0x") ? B(v) : v;
      }
      this.L = {};
      for (const [k, v] of Object.entries(bundle.live || bundle.live_v82)) {
        this.L[k] = typeof v === "string" && v.startsWith("0x") ? B(v) : v;
      }
      this.onLog = callbacks.onLog || (() => {});
      this.onStep = callbacks.onStep || (() => {});
      this.onProgress = callbacks.onProgress || (() => {});
      this.stubLoaded = null;
      this.rxLoaderReady = false;
    }

    checkLinuxQword(c0va) {
      if ((c0va & 7n) !== 0n) return false;
      if (c0va < this.C.CPU0_DDR_BASE) return false;
      return (c0va - this.C.CPU0_DDR_BASE) <= (this.C.LINUX_DDR_SIZE - 8n);
    }

    paToC0(pa) {
      if (pa < this.C.DDR_PA_BASE) return null;
      const off = pa - this.C.DDR_PA_BASE;
      if (off >= this.C.LINUX_DDR_SIZE) return null;
      return this.C.CPU0_DDR_BASE + off;
    }

    linToC0(kva) {
      if (kva < this.C.LINUX_LINEAR_BASE) return null;
      const off = kva - this.C.LINUX_LINEAR_BASE;
      if (off >= this.C.LINUX_DDR_SIZE) return null;
      return this.C.CPU0_DDR_BASE + off;
    }

    async dq16(con, a16) {
      for (let attempt = 0; attempt < 4; attempt++) {
        if (attempt > 0) await con.command("", 400);
        const out = await con.command(`dq ${hexAddr(a16)} `, 1500);
        const m = DUMP_RE.exec(out);
        if (m) return [BigInt("0x" + m[2]), BigInt("0x" + m[3])];
      }
      throw new Error(`读取内存 dq 0x${hexAddr(a16)} 失败，请检查 USB 线连接`);
    }

    async dq(con, va) {
      const a16 = va & ~0xfn;
      const [lo, hi] = await this.dq16(con, a16);
      return (va & 8n) ? hi : lo;
    }

    async dqU32(con, va) {
      const q = await this.dq(con, va & ~7n);
      return Number((va & 4n) ? ((q >> 32n) & 0xffffffffn) : (q & 0xffffffffn)) >>> 0;
    }

    async eq64(con, va, val, isLinuxDdr = false) {
      if (isLinuxDdr && !this.checkLinuxQword(va)) {
        throw new Error(`安全围栏拦截越界写入: 0x${hexAddr(va)}`);
      }
      const line = `eq ${hexAddr(va)} ${hex64(val)}`;
      if (!(await con.eqBatch([line], 1000))) {
        await con.command("", 300);
        if (!(await con.eqBatch([line], 1800))) {
          throw new Error(`写入内存失败: ${line}`);
        }
      }
    }

    async eqU32(con, va, val32) {
      const a8 = va & ~7n;
      let q = await this.dq(con, a8);
      const v = BigInt(val32 >>> 0);
      if (va & 4n) {
        q = (q & 0xffffffffn) | (v << 32n);
      } else {
        q = (q & 0xffffffff00000000n) | v;
      }
      await this.eq64(con, a8, q, false);
    }

    async writeSmallBytes(con, baseVa, bytes) {
      const nq = Math.ceil(bytes.length / 8);
      for (let i = 0; i < nq; i++) {
        await this.eq64(con, baseVa + BigInt(i * 8), u64LE(bytes, i * 8), false);
      }
    }

    async runStub(con, stubKey, stubBytes) {
      const curWait = await this.dq(con, this.C.WAIT_FNPTR);
      if (curWait !== this.C.WAIT_STOCK) {
        throw new Error(`WAIT_FNPTR 非原厂值 (0x${hex64(curWait)})，请重启相机后再试`);
      }
      if (this.stubLoaded !== stubKey) {
        await this.writeSmallBytes(con, this.C.STUB_VA, stubBytes);
        this.stubLoaded = stubKey;
      }
      await this.eq64(con, this.C.WAIT_FNPTR, this.C.STUB_VA, false);
      try {
        await con.command("wait", 5000);
      } finally {
        await this.eq64(con, this.C.WAIT_FNPTR, this.C.WAIT_STOCK, false);
      }
    }

    async verifyAndFlush(con, startVa, nbytes, flushIc = true) {
      const params = packU64LE([startVa, BigInt(nbytes), flushIc ? 1n : 0n]);
      await this.writeSmallBytes(con, this.C.PARAM_VA, params);
      const stub = b64ToBytes(this.b.stubs.fnv_flush_b64);
      await this.runStub(con, "fnv_flush", stub);
      return await this.dqU32(con, this.C.HASH_OUT_VA);
    }

    async sdSyncLines(con, lineAddrs, callPreup = 0) {
      const uniq = [];
      const seen = new Set();
      for (const a of lineAddrs) {
        const cl = a & ~63n;
        const k = cl.toString();
        if (!seen.has(k)) { seen.add(k); uniq.push(cl); }
      }
      if (uniq.length > 0) {
        await this.writeSmallBytes(con, this.C.FLUSH_TABLE_VA, packU64LE(uniq));
      }
      const modeVal = callPreup === true ? 1n : (callPreup === false ? 0n : BigInt(callPreup));
      await this.writeSmallBytes(con, this.C.PARAM_VA, packU64LE([BigInt(uniq.length), modeVal]));
      const stub = b64ToBytes(this.b.stubs.sd_sync_b64);
      await this.runStub(con, "sd_sync", stub);
    }

    async fastWriteBlob(con, baseVa, bytes, { isLinuxDdr = false, label = "blob", skipZeros = false, progStart = 0, progSpan = 0 } = {}) {
      const wantHash = fnv1a32(bytes);
      const preHash = await this.verifyAndFlush(con, baseVa, bytes.length, true);
      if (preHash === wantHash) {
        this.onLog(`  [${label}] 已就绪且 FNV-1a 校验一致 (0x${wantHash.toString(16).padStart(8, "0")})，跳过重复上传`);
        if (progSpan) this.onProgress(progStart + progSpan, `${label} 已校验`);
        return;
      }

      const nq = Math.ceil(bytes.length / 8);
      const todo = [];
      for (let i = 0; i < nq; i++) {
        const q = u64LE(bytes, i * 8);
        if (skipZeros && q === 0n) continue;
        const va = baseVa + BigInt(i * 8);
        if (isLinuxDdr && !this.checkLinuxQword(va)) {
          throw new Error(`EEPROM 安全围栏拦截: 0x${hexAddr(va)}`);
        }
        todo.push(`eq ${hexAddr(va)} ${hex64(q)}`);
      }

      const t0 = performance.now();
      let idx = 0;
      let pipe = 8;
      let nextLog = 512;
      while (idx < todo.length) {
        const chunk = todo.slice(idx, idx + pipe);
        if (chunk.length > 1) {
          if (await con.eqBatch(chunk, 750)) {
            idx += chunk.length;
          } else {
            pipe = pipe > 4 ? 4 : 1;
            await con.command("", 300);
            continue;
          }
        } else {
          if (!(await con.eqBatch(chunk, 1200))) {
            await con.command("", 300);
            if (!(await con.eqBatch(chunk, 2000))) throw new Error(`上传失败: ${chunk[0]}`);
          }
          idx += 1;
        }
        const frac = idx / Math.max(1, todo.length);
        const dt = Math.max(0.05, (performance.now() - t0) / 1000);
        const bps = Math.round((bytes.length * frac) / dt);
        if (progSpan) {
          this.onProgress(progStart + progSpan * frac, `上传 ${label} · ${Math.round(frac * 100)}% (${bps} B/s)`);
        }
        if (idx >= nextLog || idx === todo.length) {
          this.onLog(`  [${label}] ${idx}/${todo.length} qwords (pipe=${pipe}, ${bps} B/s)`);
          nextLog += 512;
        }
      }

      const gotHash = await this.verifyAndFlush(con, baseVa, bytes.length, true);
      if (gotHash !== wantHash) {
        throw new Error(`[${label}] FNV-1a 校验不匹配! got=0x${gotHash.toString(16)}, want=0x${wantHash.toString(16)}`);
      }
      const sec = ((performance.now() - t0) / 1000).toFixed(1);
      this.onLog(`  ✅ [${label}] FNV-1a 校验通过 (0x${gotHash.toString(16).padStart(8, "0")}, ${bytes.length} B, ${sec}s)`);
    }

    async ensureRxLoader(con, progStart = 0.08, progSpan = 0.14) {
      if (this.rxLoaderReady) return true;
      const spec = this.b.blobs && this.b.blobs.s9_rx_loader;
      if (!spec || !this.C.RX_LOADER_VA) return false;
      try {
        const loaderBytes = b64ToBytes(spec.b64);
        await this.fastWriteBlob(con, this.C.RX_LOADER_VA, loaderBytes, {
          label: "USB-CDC 高速接收器",
          progStart,
          progSpan,
        });
        this.rxLoaderReady = true;
        return true;
      } catch (e) {
        this.onLog(`  [提示] 二进制接收器引导失败，自动回退兼容模式: ${e.message}`);
        this.rxLoaderReady = false;
        return false;
      }
    }

    async rxUploadPacked(con, baseVa, spec, { isLinuxDdr = false, label = "blob", skipZeros = false, progStart = 0, progSpan = 0 } = {}) {
      const wire = b64ToBytes(spec.b64);
      const rawLen = spec.len;
      const wantFnv = spec.fnv >>> 0;
      const useLz4 = Boolean(spec.lz4);

      if (isLinuxDdr) {
        if (baseVa < this.C.CPU0_DDR_BASE || (baseVa + BigInt(rawLen)) > (this.C.CPU0_DDR_BASE + this.C.LINUX_DDR_SIZE)) {
          throw new Error(`EEPROM 安全围栏拦截: 0x${hexAddr(baseVa)} + ${rawLen}`);
        }
      }

      const preHash = await this.verifyAndFlush(con, baseVa, rawLen, true);
      if (preHash === wantFnv) {
        this.onLog(`  [${label}] 已就绪且 FNV-1a 校验一致 (0x${wantFnv.toString(16).padStart(8, "0")})，跳过重复上传`);
        if (progSpan) this.onProgress(progStart + progSpan, `${label} 已校验`);
        return;
      }

      if (this.rxLoaderReady) {
        const chunkSz = 512;
        const flags = (useLz4 ? 1 : 0) | 2 | (isLinuxDdr ? 4 : 0);
        const hdr = new Uint8Array(32);
        const dv = new DataView(hdr.buffer);
        dv.setUint32(0, 0x58523953, true); // "S9RX"
        dv.setUint32(4, flags >>> 0, true);
        dv.setBigUint64(8, baseVa, true);
        dv.setUint32(16, rawLen >>> 0, true);
        dv.setUint32(20, wire.length >>> 0, true);
        dv.setUint32(24, wantFnv >>> 0, true);
        dv.setUint32(28, chunkSz >>> 0, true);

        const t0 = performance.now();
        try {
          const curWait = await this.dq(con, this.C.WAIT_FNPTR);
          if (curWait !== this.C.WAIT_STOCK) {
            throw new Error(`WAIT_FNPTR 非原厂值 (0x${hex64(curWait)})`);
          }
          await this.eq64(con, this.C.WAIT_FNPTR, this.C.RX_LOADER_VA, false);
          con.clearRx();
          await con.writeRaw("wait\r");
          await con.takeUntil("S9RX1\r\n", 3000);
          await con.writeBytes(hdr);
          await con.takeUntil("G", 3000);

          let off = 0;
          while (off < wire.length) {
            const end = Math.min(wire.length, off + chunkSz);
            await con.writeBytes(wire.subarray(off, end));
            await con.takeUntil("K", 3000);
            off = end;
            const frac = off / wire.length;
            const dt = Math.max(0.01, (performance.now() - t0) / 1000);
            const kbps = ((rawLen * frac) / dt / 1024).toFixed(0);
            if (progSpan) {
              this.onProgress(progStart + progSpan * frac, `高速直传 ${label} · ${Math.round(frac * 100)}% (${kbps} KB/s)`);
            }
          }
          const doneTxt = await con.takeUntil(">", 4000);
          const wantTag = `RXOK ${wantFnv.toString(16).padStart(8, "0")}`;
          if (!doneTxt.includes(wantTag)) {
            throw new Error(`校验响应异常: ${doneTxt.trim().slice(0, 80)}`);
          }
          const ms = Math.round(performance.now() - t0);
          const kbps = (rawLen / Math.max(1, ms) * 1000 / 1024).toFixed(1);
          this.onLog(`  ✅ [${label}] 二进制直传${useLz4 ? "+LZ4" : ""}校验通过 (0x${wantFnv.toString(16).padStart(8, "0")}, ${rawLen} B, ${ms}ms, ${kbps} KB/s)`);
          return;
        } catch (e) {
          this.onLog(`  [提示] ${label} 二进制直传回退 eq 兼容模式: ${e.message}`);
          this.rxLoaderReady = false;
          try {
            await con.command("", 500);
            await this.eq64(con, this.C.WAIT_FNPTR, this.C.WAIT_STOCK, false);
          } catch (_) {}
        }
      }

      const rawBytes = useLz4 ? lz4DecodeRaw(wire, rawLen) : wire;
      await this.fastWriteBlob(con, baseVa, rawBytes, { isLinuxDdr, label, skipZeros, progStart, progSpan });
    }

    async rxUploadRaw(con, baseVa, rawBytes, opts = {}) {
      const spec = {
        len: rawBytes.length,
        fnv: fnv1a32(rawBytes),
        lz4: false,
        b64: btoa(String.fromCharCode(...rawBytes)),
      };
      await this.rxUploadPacked(con, baseVa, spec, opts);
    }

    async locateLinuxSdState(con) {
      const cache = new Map();
      const readQ = async (va) => {
        const v8 = va & ~7n;
        const key = v8.toString();
        if (!cache.has(key)) {
          const a16 = va & ~0xfn;
          const [lo, hi] = await this.dq16(con, a16);
          cache.set(a16.toString(), lo);
          cache.set((a16 + 8n).toString(), hi);
        }
        return cache.get(key);
      };
      const readU32 = async (va) => {
        const q = await readQ(va & ~7n);
        return Number((va & 4n) ? ((q >> 32n) & 0xffffffffn) : (q & 0xffffffffn)) >>> 0;
      };
      const readU8 = async (va) => {
        const q = await readQ(va & ~7n);
        const sh = BigInt(Number(va & 7n) * 8);
        return Number((q >> sh) & 0xffn);
      };
      const walkPt = async (pgdPa, va) => {
        let tablePa = pgdPa;
        const oaMask = 0x0000fffffffff000n;
        for (const shift of [30n, 21n, 12n]) {
          const idx = (va >> shift) & 0x1ffn;
          const entryC0 = this.paToC0(tablePa + idx * 8n);
          if (entryC0 === null) return null;
          const desc = await readQ(entryC0);
          const kind = desc & 3n;
          if (shift === 12n) {
            if (kind !== 3n) return null;
            return this.paToC0((desc & oaMask) | (va & 0xfffn));
          }
          if (kind === 1n) {
            const blkMask = (1n << shift) - 1n;
            return this.paToC0((desc & oaMask & ~blkMask) | (va & blkMask));
          }
          if (kind !== 3n) return null;
          tablePa = desc & oaMask;
        }
        return null;
      };

      const magic = await readU32(this.C.LINUX_MAGIC_C0);
      const comm = await readQ(this.C.INIT_COMM_C0);
      if (BigInt(magic) !== this.C.LINUX_MAGIC_U32 || comm !== this.C.SWAPPER_COMM_U64) {
        throw new Error(`CPU3 Linux 内存指纹校验失败 (magic=0x${magic.toString(16)})`);
      }

      // Walk Linux modules -> sdd.ko
      let sddVa = null;
      let cur = await readQ(this.C.MODULES_HEAD_C0);
      for (let i = 0; i < 40; i++) {
        if (!cur || cur === this.C.MODULES_HEAD_VA) break;
        const nameC0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, cur + 0x10n);
        if (!nameC0) break;
        if (BigInt(await readU32(nameC0)) === this.C.SDD_COMM_U32) {
          const baseC0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, cur + 0x178n);
          if (!baseC0) throw new Error("无法解析 sdd.ko 基址");
          sddVa = await readQ(baseC0);
          break;
        }
        const nxtC0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, cur);
        if (!nxtC0) break;
        cur = await readQ(nxtC0);
      }
      if (!sddVa) throw new Error("未找到 sdd.ko 驱动模块");

      const chkC0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, sddVa + this.C.SDD_UHS2_CHECK_OFF);
      if (!chkC0 || BigInt(await readU32(chkC0)) !== this.C.SDD_UHS2_CHECK_INSN) {
        throw new Error("sdd.ko 锚点指令不匹配");
      }
      const sddSpec4C0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, sddVa + this.C.SDD_SPEC4_QOFF);
      if (!sddSpec4C0 || !this.checkLinuxQword(sddSpec4C0)) throw new Error("sdd_spec4_c0 越界");
      const sddSpec4Q = await readQ(sddSpec4C0);

      const ch0Va = sddVa + this.C.SDD_CH0_OFF;
      const ch0C0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, ch0Va);
      if (!ch0C0 || (await readQ(ch0C0)) !== this.C.SDD_CH0_MAGIC) throw new Error("sdd ch0 魔数不匹配");

      const ocrC0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, ch0Va + 0x188n);
      const vscC0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, ch0Va + 0x157n);
      const modeC0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, ch0Va + 0xfcn);
      const flagsC0 = await walkPt(this.C.SWAPPER_PG_DIR_PA, ch0Va + 0x190n);
      const ocrByte = await readU8(ocrC0);
      const vscVal = vscC0 ? await readU8(vscC0) : 0;
      const curMode = await readU8(modeC0);
      const cardFlags = await readU32(flagsC0);
      const isUhs2 = Boolean(ocrByte & 0x20) || vscVal >= 60;

      // Walk init_task.tasks BACKWARD (prev @ +8 = tail -> newest userspace procs first: s9_httpd, dfs!)
      // Stops immediately once dfs is found (~15-35 hops instead of 180+ kernel threads!).
      let dfsPgdPa = null;
      const procs = [];
      let tcur = await readQ(this.C.INIT_TASKS_C0 + 8n);
      const seen = new Set();
      for (let i = 0; i < 220; i++) {
        if (!tcur || seen.has(tcur.toString())) break;
        seen.add(tcur.toString());
        const tc0 = this.linToC0(tcur);
        if (!tc0) break;
        const mmKva = await readQ(tc0 + 0x50n);
        if (mmKva) {
          const w0 = await readQ(tc0 + 0x2e0n);
          const w1 = await readQ(tc0 + 0x2e8n);
          const cb = packU64LE([w0, w1]);
          let end = cb.indexOf(0);
          if (end < 0) end = cb.length;
          const pname = new TextDecoder().decode(cb.subarray(0, end));
          procs.push(pname);
          if (pname === "dfs" && !dfsPgdPa) {
            const mmC0 = this.linToC0(mmKva);
            const pgdC0 = mmC0 ? this.linToC0(await readQ(mmC0 + 0x40n)) : null;
            if (pgdC0) dfsPgdPa = this.C.DDR_PA_BASE + (pgdC0 - this.C.CPU0_DDR_BASE);
            break;
          }
        }
        tcur = await readQ(tc0 + 8n);
      }
      if (!dfsPgdPa) throw new Error("未找到 /usr/pvc/bin/dfs 进程");

      const dfsExitC0 = await walkPt(dfsPgdPa, this.C.DFS_EXIT_VA);
      if (!dfsExitC0 || !this.checkLinuxQword(dfsExitC0)) throw new Error("dfs_exit_c0 越界");
      const dfsExitQ = await readQ(dfsExitC0);
      const dfsCaveC0 = await walkPt(dfsPgdPa, this.C.DFS_CAVE_VA);
      const tierC0 = await walkPt(dfsPgdPa, this.C.DFS_TIER_REFCNT_VA);
      const dfsTier = tierC0 ? await readU8(tierC0) : -1;

      const ipcSig0 = BigInt(await this.dqU32(con, this.C.DFS_UHS2_IPC));
      const ipcSig20 = BigInt(await this.dqU32(con, this.C.DFS_UHS2_IPC + 0x20n));

      return {
        sddSpec4C0, sddSpec4Q, modeC0, tierC0, flagsC0, ocrByte, vscVal, curMode, cardFlags, isUhs2,
        dfsPgdPa, dfsExitC0, dfsExitQ, dfsCaveC0, dfsTier, procs,
        ipcOk: ipcSig0 === this.C.DFS_UHS2_IPC_SIG0 && ipcSig20 === this.C.DFS_UHS2_IPC_SIG20,
      };
    }

    async hasLinuxProc(con, targetName, maxHops = 32) {
      let tcur = await this.dq(con, this.C.INIT_TASKS_C0 + 8n);
      const seen = new Set();
      for (let i = 0; i < maxHops; i++) {
        if (!tcur || seen.has(tcur.toString())) break;
        seen.add(tcur.toString());
        const tc0 = this.linToC0(tcur);
        if (!tc0) break;
        const mmKva = await this.dq(con, tc0 + 0x50n);
        if (mmKva) {
          const [w0, w1] = await this.dq16(con, (tc0 + 0x2e0n) & ~0xfn);
          const cb = packU64LE([w0, w1]);
          let end = cb.indexOf(0);
          if (end < 0) end = cb.length;
          const pname = new TextDecoder().decode(cb.subarray(0, end));
          if (pname === targetName) return true;
        }
        tcur = await this.dq(con, tc0 + 8n);
      }
      return false;
    }

    async verifyCamera(con) {
      await con.command("", 500);
      const ver = await con.command("version", 1500);
      if (!ver.includes("DC-S9") || !ver.includes("0210")) {
        throw new Error(`固件版本不匹配！仅支持 LUMIX DC-S9 FW 0210（检测到: ${ver.trim().slice(0, 80)}）`);
      }
      this.onLog(`✅ 已识别相机: Panasonic LUMIX DC-S9 (FW 0210)`);
      return ver;
    }

    async inspectOnly(port) {
      const con = new HJSerialConsole(port);
      await con.open();
      try {
        await this.verifyCamera(con);
        const info = await this.locateLinuxSdState(con);
        const kh = await this.dqU32(con, this.L.KEY_HOOK_VA);
        const gate6k = await this.dqU32(con, this.C.PHOTO_6KOG_GATE_VA);
        const hasHttpd = info.procs.includes("s9_httpd");
        this.onLog(`  SD 卡: ${info.isUhs2 ? "UHS-II (V" + info.vscVal + ")" : "UHS-I (V" + info.vscVal + ")"} · mode=${info.curMode} · tier=${info.dfsTier}`);
        this.onLog(`  实况钩子: ${BigInt(kh) === this.L.KEY_NEW_INSN ? `已加载 v${this.b.version || "1.0-rc1"}` : BigInt(kh) === this.L.KEY_STOCK_INSN ? "原厂未加载" : "其他(0x" + kh.toString(16) + ")"}`);
        this.onLog(`  拍照档 6K OG: ${BigInt(gate6k) === this.C.PHOTO_6KOG_NOP ? "已解锁" : "原厂锁定"}`);
        this.onLog(`  CPU3 :8989 服务: ${hasHttpd ? "运行中" : "未启动"}`);
        return { info, kh, gate6k, hasHttpd };
      } finally {
        await con.close();
      }
    }

    async deployAll(port) {
      const tDeployStart = performance.now();
      const con = new HJSerialConsole(port);
      await con.open();
      try {
        this.onProgress(0.02, "正在校验 DC-S9 FW 0210 指纹...");
        await this.verifyCamera(con);

        // Bootstrap USB-CDC raw binary + LZ4 loader (~1.6 KB, enables ~100 KB/s upload for all steps!)
        await this.ensureRxLoader(con, 0.04, 0.14);

        // ===== STEP 1: V90 / UHS-II & UHS-I SD Speed Fix =====
        this.onStep(1, "active");
        this.onLog("=== [步骤 1/4] SD 卡速度策略适配 (UHS-II / UHS-I) ===");
        const info = await this.locateLinuxSdState(con);
        const modeLabel = (m) => ({ 0: "DS", 1: "HS", 2: "SDR12", 3: "SDR25", 4: "SDR50(50M)", 5: "SDR104(104M)", 6: "UHS-II(312M)" }[m] || `mode=${m}`);
        this.onLog(`  检测到 SD 卡: ${info.isUhs2 ? "UHS-II" : "UHS-I"} (V${info.vscVal || "?"}) · 原通道 ${modeLabel(info.curMode)} · tier=${info.dfsTier}`);
        const flushLines = [];
        if (!info.isUhs2 && info.sddSpec4Q === this.C.SDD_SPEC4_STOCK_Q) {
          await this.eq64(con, info.sddSpec4C0, this.C.SDD_SPEC4_PATCH_Q, true);
          flushLines.push(info.sddSpec4C0);
          this.onLog("  已修复 UHS-I V30 假 UHS-II 卡顿 bug");
        } else if (info.isUhs2 && info.sddSpec4Q === this.C.SDD_SPEC4_PATCH_Q) {
          await this.eq64(con, info.sddSpec4C0, this.C.SDD_SPEC4_STOCK_Q, true);
          flushLines.push(info.sddSpec4C0);
        }
        if (info.dfsExitQ === this.C.DFS_EXIT_STOCK_Q) {
          await this.eq64(con, info.dfsExitC0, this.C.DFS_EXIT_PATCH_Q, true);
          flushLines.push(info.dfsExitC0);
          this.onLog("  已启用 V60/V90 UHS-II tier=2 档位");
        }
        if (!this.checkLinuxQword(info.flagsC0 & ~7n)) throw new Error("flags_c0 越界");
        let curFlags = info.cardFlags;
        if (!info.isUhs2 && (curFlags & 0x4000)) {
          curFlags = (curFlags & ~0x4000) >>> 0;
          await this.eqU32(con, info.flagsC0, curFlags);
          flushLines.push(info.flagsC0);
        } else if (info.isUhs2 && !(curFlags & 0x4000)) {
          curFlags = (curFlags | 0x4000) >>> 0;
          await this.eqU32(con, info.flagsC0, curFlags);
          flushLines.push(info.flagsC0);
        }
        const readLiveMode = async () => {
          const qm = await this.dq(con, info.modeC0 & ~7n);
          return Number((qm >> BigInt(Number(info.modeC0 & 7n) * 8)) & 0xffn);
        };
        const waitForUhs2Mode6 = async (maxMs = 2400) => {
          const t0 = performance.now();
          let m = -1;
          while (performance.now() - t0 < maxMs) {
            m = await readLiveMode();
            if (m === 6) return { mode: 6, ms: Math.round(performance.now() - t0) };
            await sleep(150);
          }
          return { mode: m, ms: Math.round(performance.now() - t0) };
        };
        let didPreup = false;
        if (info.isUhs2 && info.curMode !== 6 && info.dfsTier === 2 && info.ipcOk) {
          // Parity with s9_sd_speed_fix.py: cycle tier 2 -> 1 -> 2 so sdd.ko probes UHS-II 2nd-row pins!
          this.onLog("  检测到 UHS-II 卡停留在 UHS-I 模式且 tier=2，执行 2→1→2 升档重探测...");
          await this.eq64(con, info.dfsExitC0, this.C.DFS_EXIT_STOCK_Q, true);
          await this.sdSyncLines(con, [...flushLines, info.dfsExitC0], 2);
          await sleep(450);
          await this.eq64(con, info.dfsExitC0, this.C.DFS_EXIT_PATCH_Q, true);
          await this.sdSyncLines(con, [info.dfsExitC0], 1);
          didPreup = true;
        } else {
          const needPreup = info.isUhs2 && (info.curMode !== 6 || info.dfsTier === 1) && info.ipcOk;
          if (flushLines.length > 0 || needPreup) {
            await this.sdSyncLines(con, flushLines, needPreup ? 1 : 0);
            if (needPreup) didPreup = true;
          }
        }
        if (didPreup && info.isUhs2 && info.modeC0) {
          // Wait up to 2.4s (sdd.ko power-off sleep alone is 500ms + UHS-II 2nd-row training!)
          const res = await waitForUhs2Mode6(2400);
          if (res.mode === 6) {
            this.onLog(`  ✅ UHS-II mode=6 满速通道已确认激活 (${res.ms}ms)`);
          } else {
            this.onLog(`  [提示] 等待 ${res.ms}ms 后卡模式为 ${modeLabel(res.mode)}（未进 UHS-II），自动清除 bit14 防止回放卡顿`);
            await this.eqU32(con, info.flagsC0, (curFlags & ~0x4000) >>> 0);
            await this.sdSyncLines(con, [info.flagsC0], 0);
          }
        }
        // Stash read-only physical addresses of mode_c0 & tier_c0 @ 0x10169FFC0 for /api/log live observability
        if (info.modeC0 && this.checkLinuxQword(info.modeC0 & ~7n)) {
          const modePa = this.C.DDR_PA_BASE + (info.modeC0 - this.C.CPU0_DDR_BASE);
          const tierPa = (info.tierC0 && this.checkLinuxQword(info.tierC0 & ~7n))
            ? (this.C.DDR_PA_BASE + (info.tierC0 - this.C.CPU0_DDR_BASE))
            : 0n;
          const metaVa = 0x10169ffc0n;
          await this.eq64(con, metaVa + 0n, modePa, true);
          await this.eq64(con, metaVa + 8n, tierPa, true);
          const vscMag = (BigInt(info.vscVal || 0) & 0xffffffffn) | (0x53445350n << 32n);
          await this.eq64(con, metaVa + 16n, vscMag, true);
          await this.sdSyncLines(con, [metaVa], 0);
        }
        this.onStep(1, "done");
        this.onProgress(0.24, "步骤 1 完成：SD 卡策略已适配");

        // ===== STEP 2: Dual-Trigger Live Photo Engine =====
        this.onStep(2, "active");
        this.onLog("=== [步骤 2/4] 加载双触发实况模块 ===");
        const kh = BigInt(await this.dqU32(con, this.L.KEY_HOOK_VA));
        const th = BigInt(await this.dqU32(con, this.L.TICK_HOOK_VA));
        if (kh !== this.L.KEY_STOCK_INSN) await this.eqU32(con, this.L.KEY_HOOK_VA, Number(this.L.KEY_STOCK_INSN));
        if (th !== this.L.TICK_STOCK_INSN) await this.eqU32(con, this.L.TICK_HOOK_VA, Number(this.L.TICK_STOCK_INSN));
        if (kh !== this.L.KEY_STOCK_INSN || th !== this.L.TICK_STOCK_INSN) {
          await this.sdSyncLines(con, [this.L.KEY_HOOK_VA, this.L.TICK_HOOK_VA], false);
          await sleep(120);
        }

        const initSt = b64ToBytes(this.L.init_state_b64);
        const kcode = b64ToBytes(this.L.key_tramp_b64);
        const bcode = b64ToBytes(this.L.osd_bridge_b64);
        const tcode = b64ToBytes(this.L.tick_tramp_b64);
        await this.writeSmallBytes(con, this.L.STATE_VA, initSt);
        await this.writeSmallBytes(con, this.L.SYNTH_PKT_VA, new Uint8Array(0x58));
        await this.writeSmallBytes(con, this.L.MAILBOX_VA, packU32LE([this.L.MAILBOX_MAGIC, 0, 0, 0, 0, 0, 0, 0]));

        await this.rxUploadRaw(con, this.L.KEY_TRAMP_VA, kcode, { label: "KeyTramp", progStart: 0.25, progSpan: 0.03 });
        await this.rxUploadRaw(con, this.L.OSD_BRIDGE_VA, bcode, { label: "OsdBridge", progStart: 0.28, progSpan: 0.02 });
        await this.rxUploadRaw(con, this.L.TICK_TRAMP_VA, tcode, { label: "TickTramp", progStart: 0.30, progSpan: 0.05 });

        const concLines = [];
        for (const p of this.L.CONC_PATCHES) {
          const va = B(p.va), st = Number(B(p.stock)), pa = Number(B(p.patch));
          const cur = await this.dqU32(con, va);
          if (cur !== st && cur !== pa) throw new Error(`并发内存补丁校验失败 @ ${p.va}: 0x${cur.toString(16)}`);
          if (cur !== pa) await this.eqU32(con, va, pa);
          concLines.push(va);
        }
        await this.sdSyncLines(con, concLines, false);

        await this.eqU32(con, this.L.KEY_HOOK_VA, Number(this.L.KEY_NEW_INSN));
        await this.eqU32(con, this.L.TICK_HOOK_VA, Number(this.L.TICK_NEW_INSN));
        await this.sdSyncLines(con, [this.L.KEY_HOOK_VA, this.L.TICK_HOOK_VA], false);
        this.onLog("  ✅ 双触发实况内核已激活 (默认按住 AF-ON 预录 / 菜单可切换半按快门)");
        this.onStep(2, "done");
        this.onProgress(0.38, "步骤 2 完成：实况引擎已就绪");

        // ===== STEP 3: Photo-Mode Native Full-Frame 6K Open Gate Unlock =====
        this.onStep(3, "active");
        this.onLog("=== [步骤 3/4] 启用拍照档 6K Open Gate 规格（保留原厂相位对焦） ===");
        const cur6k = BigInt(await this.dqU32(con, this.C.PHOTO_6KOG_GATE_VA));
        if (cur6k !== this.C.PHOTO_6KOG_STOCK && cur6k !== this.C.PHOTO_6KOG_NOP) {
          throw new Error(`6K OG 解锁点指纹异常: 0x${cur6k.toString(16)}`);
        }
        if (cur6k !== this.C.PHOTO_6KOG_NOP) {
          await this.eqU32(con, this.C.PHOTO_6KOG_GATE_VA, Number(this.C.PHOTO_6KOG_NOP));
          await this.sdSyncLines(con, [this.C.PHOTO_6KOG_GATE_VA], false);
          this.onLog("  ✅ 已解锁拍照档原生 6K Open Gate 30p (原厂 PDAF 相位对焦)");
        } else {
          this.onLog("  ✅ 拍照档 6K Open Gate 已处于解锁状态");
        }
        this.onStep(3, "done");
        this.onProgress(0.42, "步骤 3 完成：6K Open Gate 已就绪");

        // ===== STEP 4: CPU3 s9_httpd (:8989 SSE) + PIC OSD Menu + CPU0 s9_fs_worker =====
        this.onStep(4, "active");
        this.onLog("=== [步骤 4/4] 加载 :8989 传图服务、机内 OSD 菜单与读卡协程 ===");

        // 4A) CPU3 s9_httpd
        if (info.procs.includes("s9_httpd")) {
          this.onLog("  [CPU3] s9_httpd 已在运行中，跳过重复拉起");
          this.onProgress(0.62, "s9_httpd 已在线");
        } else {
          if (!info.dfsCaveC0 || !this.checkLinuxQword(info.dfsCaveC0)) {
            throw new Error("无法定位 dfs R-X 注入区");
          }
          await this.rxUploadPacked(con, info.dfsCaveC0, this.b.blobs.dfs_launcher, {
            isLinuxDdr: true, label: "dfs_launcher", progStart: 0.42, progSpan: 0.03,
          });
          const chunks = this.b.blobs.s9_httpd_chunks;
          await this.eq64(con, info.dfsExitC0, this.C.DFS_LAUNCH_Q, true);
          try {
            for (let ci = 0; ci < chunks.length; ci++) {
              await this.rxUploadPacked(con, this.C.STAGE_C0_VA, chunks[ci], {
                isLinuxDdr: true,
                label: `s9_httpd ${ci + 1}/${chunks.length}`,
                progStart: 0.45 + (0.17 * ci) / chunks.length,
                progSpan: 0.17 / chunks.length,
              });
              await this.sdSyncLines(con, [info.dfsExitC0], true);
              if (ci + 1 < chunks.length) await sleep(180);
            }
          } finally {
            await this.eq64(con, info.dfsExitC0, this.C.DFS_EXIT_PATCH_Q, true);
            await this.sdSyncLines(con, [info.dfsExitC0], false);
          }
          await sleep(450);
          await this.eq64(con, this.C.STAGE_C0_VA, 0n, true);
          if (!(await this.hasLinuxProc(con, "s9_httpd", 32))) {
            throw new Error("s9_httpd 未出现在 CPU3 进程列表中");
          }
          this.onLog("  ✅ CPU3 s9_httpd (:8989 Keep-Alive + SSE) 已上线");
        }

        // 4B) PIC s9_osd_menu.bin
        const osdSpec = this.b.blobs.s9_osd_menu;
        await this.eqU32(con, this.C.OSD_IPC_VA + 0x70n, 0);
        let modVa = await this.dq(con, this.C.OSD_IPC_VA + 0x60n);
        const modHandle = await this.dq(con, this.C.OSD_IPC_VA + 0x68n);
        let freshZeroed = false;
        if (!(modVa >= 0x100000000n && modVa < 0x200000000n && (modVa & 0xfffn) === 0n && modHandle !== 0n)) {
          this.onLog("  [OSD] 正在向 RTOS 申请 68 KiB 4KB 对齐可执行内存池...");
          await this.runStub(con, "osd_alloc", b64ToBytes(this.b.stubs.osd_alloc_b64));
          modVa = await this.dq(con, this.C.OSD_IPC_VA + 0x60n);
          if (!(modVa >= 0x100000000n && modVa < 0x200000000n && (modVa & 0xfffn) === 0n)) {
            throw new Error(`OSD 内存池申请失败 (va=0x${hexAddr(modVa)})`);
          }
          freshZeroed = true;
        }
        await this.rxUploadPacked(con, modVa, osdSpec, {
          label: "机内 OSD 菜单",
          skipZeros: freshZeroed,
          progStart: 0.64,
          progSpan: 0.22,
        });
        await this.eqU32(con, this.C.OSD_IPC_VA + 0x74n, osdSpec.len);
        await this.eqU32(con, this.C.OSD_IPC_VA + 0x70n, this.C.OSD_MOD_MAGIC);
        this.onLog(`  ✅ 机内触摸菜单已就绪 (按 LUT + AF-ON 呼出)`);

        // 4C) CPU0 s9_fs_worker.bin + selftest + launch loop
        await this.rxUploadPacked(con, this.C.WORKER_VA, this.b.blobs.s9_fs_worker, {
          label: "CPU0 读卡引擎",
          progStart: 0.87,
          progSpan: 0.08,
        });
        this.onProgress(0.96, "执行 SD 卡双核通道自检...");
        await this.eq64(con, this.C.WAIT_FNPTR, this.C.WORKER_VA, false);
        const stOut = await con.command("wait 1", 6000);
        if (!stOut.includes("S9FS_SELFTEST")) {
          throw new Error(`SD 卡自检失败: ${stOut.trim().slice(0, 120)}`);
        }
        this.onLog(`  ✅ SD 通道自检通过: ${stOut.trim().replace(/\r?\n/g, " ")}`);
        if (info.modeC0) {
          const finMode = await readLiveMode();
          this.onLog(`  SD 总线最终确认: ${modeLabel(finMode)}`);
        }

        this.onProgress(0.99, "启动后台读卡守护线程...");
        await this.eq64(con, this.C.WAIT_FNPTR, this.C.WORKER_VA, false);
        con.clearRx();
        await con.writeRaw("wait\r");
        const liveOut = await con.waitForToken("S9FS_WORKER_LIVE", 3500);
        if (!liveOut.includes("S9FS_WORKER_LIVE")) {
          throw new Error(`s9_fs_worker 启动超时: ${liveOut.trim().slice(0, 100)}`);
        }
        this.onLog("  ✅ S9FS_WORKER_LIVE 已常驻后台！");

        const totalSec = ((performance.now() - tDeployStart) / 1000).toFixed(1);
        this.onStep(4, "done");
        this.onProgress(1.0, `内存加载已完成 (${totalSec}s)，可以断开 USB 数据线`);
        this.onLog(`✅ VividGate Lite v${this.b.version || "1.0-rc1"} 已加载至内存（总耗时 ${totalSec}s）；正常断电重启后恢复原厂状态。`);
      } finally {
        await con.close();
      }
    }
  }

  // ===== Phase 1 Optional Helper: WebUSB 04DA:2370 -> RAM-Only 0x9340=1 -> 04DA:FFFE =====
  class S9UsbSerialEnabler {
    constructor(onLog = () => {}) {
      this.onLog = onLog;
    }

    static pktShort(cmd) {
      const b = new Uint8Array(16);
      b[0] = 0x08; b[1] = 0x00; b[2] = 0xff; b[3] = cmd & 0xff;
      let s = 0;
      for (let i = 1; i < 14; i++) s += b[i];
      b[14] = s & 0xff;
      return b;
    }

    static pktSelector(val) {
      if (val !== 0 && val !== 1) throw new Error("selector value must be 0 or 1");
      const b = S9UsbSerialEnabler.pktShort(0x34);
      b[4] = 0x40; b[5] = 0x93; // 0x9340 LE
      b[6] = val & 0xff; b[7] = (val >> 8) & 0xff;
      b[8] = 0x10;
      let s = 0;
      for (let i = 1; i < 14; i++) s += b[i];
      b[14] = s & 0xff;
      return b;
    }

    static pktCbw(len) {
      const b = new Uint8Array(31);
      b.set([0x55, 0x53, 0x42, 0x43, 0x00, 0x01, 0x02, 0x03], 0);
      b[8] = len & 0xff; b[9] = (len >> 8) & 0xff;
      b[10] = (len >> 16) & 0xff; b[11] = (len >> 24) & 0xff;
      b[12] = 0x80; b[14] = 0x0c; b[15] = 0xe5;
      return b;
    }

    static pktConfig(bank, live) {
      const b = S9UsbSerialEnabler.pktCbw(0x2000);
      b[17] = 0x3e; b[18] = bank;
      b[19] = 0x00; b[20] = 0x90; // 0x9000
      b[21] = 0x00; b[22] = 0x20; // 0x2000
      b[23] = live ? 0x02 : 0x00;
      return b;
    }

    static pktFwBlock() {
      const b = S9UsbSerialEnabler.pktCbw(0x18);
      b[17] = 0xa3;
      return b;
    }

    static sumOk(buf) {
      if (buf.length < 16 || buf[0] !== 0x08 || buf[1] !== 0x00 || buf[2] !== 0xff || buf[15] !== 0x00) return false;
      let s = 0;
      for (let i = 1; i < 14; i++) s += buf[i];
      return (s & 0xff) === buf[14];
    }

    static findVendorIf(dev) {
      const cfg = dev.configuration;
      if (!cfg) return null;
      for (const iface of cfg.interfaces) {
        for (const alt of iface.alternates) {
          if (alt.interfaceClass === 0xff && alt.interfaceSubclass === 0xa0 && alt.interfaceProtocol === 0xb0) {
            let epOut = null, epIn = null;
            for (const ep of alt.endpoints) {
              if (ep.type === "bulk" && ep.direction === "out") epOut = ep.endpointNumber;
              if (ep.type === "bulk" && ep.direction === "in") epIn = ep.endpointNumber;
            }
            if (epOut !== null && epIn !== null) {
              return { num: iface.interfaceNumber, alt: alt.alternateSetting, epOut, epIn };
            }
          }
        }
      }
      return null;
    }

    async ctrl(dev, wIndex) {
      await dev.controlTransferOut({
        requestType: "vendor",
        recipient: "device",
        request: 0,
        value: 0,
        index: wIndex,
      }, new Uint8Array(0));
    }

    async exchange(dev, epOut, epIn, pkt, expectedCmds) {
      await this.ctrl(dev, 0);
      await dev.transferOut(epOut, pkt);
      await sleep(100);
      await this.ctrl(dev, 1);
      let r = await dev.transferIn(epIn, 0x400);
      let resp = new Uint8Array(r.data.buffer, r.data.byteOffset, r.data.byteLength);
      if (resp.length === 1 && resp[0] === 0x08) {
        await this.ctrl(dev, 1);
        r = await dev.transferIn(epIn, 0x400);
        resp = new Uint8Array(r.data.buffer, r.data.byteOffset, r.data.byteLength);
      }
      if (!S9UsbSerialEnabler.sumOk(resp)) {
        throw new Error(`USB 短包校验失败 (len=${resp.length})`);
      }
      const allowed = Array.isArray(expectedCmds) ? expectedCmds : [expectedCmds];
      if (!allowed.includes(resp[3])) {
        throw new Error(`USB 命令回显异常: got=0x${resp[3].toString(16)}`);
      }
      return resp;
    }

    async readCbw(dev, epOut, epIn, cbw) {
      const expected = cbw[8] | (cbw[9] << 8) | (cbw[10] << 16) | (cbw[11] << 24);
      await dev.transferOut(epOut, cbw);
      await sleep(100);
      const r1 = await dev.transferIn(epIn, Math.max(expected, 0x400));
      const data = new Uint8Array(r1.data.buffer, r1.data.byteOffset, r1.data.byteLength);
      if (data.length !== expected) {
        throw new Error(`USB CBW 读取长度异常: ${data.length} != ${expected}`);
      }
      let r2 = await dev.transferIn(epIn, 0x400);
      let csw = new Uint8Array(r2.data.buffer, r2.data.byteOffset, r2.data.byteLength);
      if (csw.length === 0) {
        r2 = await dev.transferIn(epIn, 0x400);
        csw = new Uint8Array(r2.data.buffer, r2.data.byteOffset, r2.data.byteLength);
      }
      const okSig = csw.length >= 13 && csw[0] === 0x55 && csw[1] === 0x53 && csw[2] === 0x42 && csw[3] === 0x53 && csw[12] === 0;
      if (!okSig) throw new Error("USB CSW 校验失败");
      return data;
    }

    async enableTempSerial() {
      if (!("usb" in navigator)) {
        throw new Error("当前浏览器不支持 WebUSB，请使用电脑端 Chrome 或 Edge");
      }
      let dev;
      try {
        dev = await navigator.usb.requestDevice({
          filters: [
            { vendorId: 0x04da, productId: 0x2370 },
            { vendorId: 0x04da, productId: 0xfffe },
          ],
        });
      } catch (e) {
        if (e && e.name === "NotFoundError") return { cancelled: true };
        throw e;
      }

      if (dev.productId === 0xfffe) {
        this.onLog("✅ 检测到相机已处于调试串口模式 (04DA:FFFE)，可直接点击主按钮加载！");
        return { alreadyCdc: true };
      }

      this.onLog("正在连接服务模式设备 (04DA:2370)...");
      let claimedIf = null;
      try {
        await dev.open();
      } catch (e) {
        throw new Error(`无法打开服务模式设备 (04DA:2370)：Windows 首次使用请先确认相机已按住「回放 + AF-ON + 下方向键」开机进入服务模式并用 USB-C 连接电脑，再打开 Zadig（Options → List All Devices）为 04DA:2370 安装一次 WinUSB 驱动后重试 (${e.message})`);
      }
      try {
        if (dev.configuration === null) await dev.selectConfiguration(1);
        const vif = S9UsbSerialEnabler.findVendorIf(dev);
        if (!vif) {
          throw new Error("未找到 04DA:2370 厂商接口：请确认相机已进入服务模式并用 USB-C 连接电脑，且 Windows 首次已在此状态下打开 Zadig 为 04DA:2370 安装 WinUSB 驱动");
        }
        try {
          await dev.claimInterface(vif.num);
        } catch (e) {
          throw new Error(`无法占用 04DA:2370 接口：请确认 Windows 已在相机处于服务模式并连接 USB 时用 Zadig 为 04DA:2370 安装 WinUSB 驱动，且没有其他软件占用相机 (${e.message})`);
        }
        claimedIf = vif.num;
        try { await dev.selectAlternateInterface(vif.num, vif.alt); } catch (_) {}

        const p02 = await this.exchange(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktShort(0x02), 0x03);
        const model = String.fromCharCode(...p02.subarray(4, 11)).replace(/\u0000+$/, "");
        if (model !== "DSCD641") {
          throw new Error(`机型校验不匹配：读到 "${model}"（仅支持 LUMIX DC-S9 / DSCD641）`);
        }
        this.onLog(`✅ WebUSB 已识别机型: DC-S9 (${model})`);

        await this.exchange(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktShort(0x73), 0x74);
        await this.readCbw(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktFwBlock());

        const cfgLive = await this.readCbw(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktConfig(0x10, true));
        const cfg10 = await this.readCbw(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktConfig(0x10, false));
        const cfg11 = await this.readCbw(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktConfig(0x11, false));
        const u16 = (b, o) => b[o] | (b[o + 1] << 8);
        const wLive = u16(cfgLive, 0x680), w10 = u16(cfg10, 0x680), w11 = u16(cfg11, 0x680);
        this.onLog(`  读取 0x9340 状态: RAM=0x${wLive.toString(16).padStart(4, "0")}, EEPROM=0x${w10.toString(16).padStart(4, "0")}/0x${w11.toString(16).padStart(4, "0")}`);

        if (w10 !== 0 || w11 !== 0) {
          throw new Error(`EEPROM 存档值非原厂默认 (0x${w10.toString(16)}/0x${w11.toString(16)})，为安全已停止写入`);
        }
        if (wLive === 1) {
          this.onLog("✅ RAM 临时串口标志 (0x9340) 已是开启状态！请保持相机开机，拔插一次 USB-C 线后即可点主按钮加载。");
          return { alreadyEnabled: true };
        }
        if (wLive !== 0) {
          throw new Error(`RAM 0x9340 数值异常 (0x${wLive.toString(16)})，已停止写入`);
        }

        const ack = await this.exchange(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktSelector(1), [0x01, 0x34]);
        for (let i = 4; i < 14; i++) {
          if (ack[i] !== 0) throw new Error(`写选择子回执非全零 (offset=${i}, val=0x${ack[i].toString(16)})`);
        }

        const afterLive = await this.readCbw(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktConfig(0x10, true));
        const after10 = await this.readCbw(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktConfig(0x10, false));
        const after11 = await this.readCbw(dev, vif.epOut, vif.epIn, S9UsbSerialEnabler.pktConfig(0x11, false));
        for (let i = 0; i < cfgLive.length; i++) {
          const want = i === 0x680 ? 1 : (i === 0x681 ? 0 : cfgLive[i]);
          if (afterLive[i] !== want) throw new Error(`写后 RAM 回读校验异常 @ 0x${i.toString(16)}`);
        }
        for (let i = 0; i < cfg10.length; i++) {
          if (after10[i] !== cfg10[i] || after11[i] !== cfg11[i]) {
            throw new Error(`EEPROM 存档校验异常 @ 0x${i.toString(16)}，请立即关闭相机电源`);
          }
        }
        this.onLog("✅ 已写入 RAM 0x9340=1（全 8 KB 回读校验通过，EEPROM 0 字节改动）！");
        this.onLog("👉 请保持相机开机，拔下并重新插一次 USB-C 线，等待 2 秒后点击「连接 S9 并加载 VividGate Lite」。");
        return { enabled: true };
      } finally {
        try { if (claimedIf !== null) await dev.releaseInterface(claimedIf); } catch (_) {}
        try { await dev.close(); } catch (_) {}
      }
    }
  }

  global.S9Activator = S9Activator;
  global.S9UsbSerialEnabler = S9UsbSerialEnabler;
})(typeof window !== "undefined" ? window : globalThis);
