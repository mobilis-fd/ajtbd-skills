"""Market Data Recorder v0.3 — read-only, PUBLIC Binance endpoints only, no keys, no orders.

Remediation of the 24 h pilot defects (MARKET_DATA_PILOT_REPORT.md P1-P10, MDR-REMEDIATION-01):

* P1  the high-rate spot WebSocket runs in its own process (src.collector.ingest) with a frame path that does not
      parse or re-serialise JSON; futures WS, REST polls, backfill and control stay in this (main) process;
* P1  the 1 s sampler is a thread in the ingest process, not an event-loop task;
* P2  Storage rescan runs in a thread and only reports drift; P3 Parquet writes happen in writer threads;
* P4  compaction streams one source file at a time and is a separate, optional phase (`compaction_on_exit`) or the
      `cli compact` command; P5 recording end, queue drain and compaction are timed and reported separately;
* P6  REST requests are retried within a deadline with backoff + jitter; 429 honours Retry-After; 418 stops the run;
      403/451/"restricted" stop the run immediately (never retried, never bypassed); OI is polled per symbol
      independently on a fixed slot schedule and a late answer is stored as `late_poll` with its real exchange time,
      never as the value of the missed slot; every slot outcome is journalled in _polls.main.jsonl;
* P7  kline backfill retries with backoff, keeps provenance (source rest, actual receive/available time) and a final
      reconciliation pass covers gaps at the end of the recording;
* P8  clock: the startup check takes the minimum-RTT poll; every poll is journalled with its RTT bound;
* P10 loop-lag probes in both processes, per-process CPU/RSS samples and the shared-quota peak are recorded;
* buffers are bounded; overflow drops are counted and journalled (never silent);
* every row has event_time, local_receive_time, process_time and available_time; the commit (persist) time of each
  file is in _index.<writer>.jsonl;
* profiles: bbo_mode `full` (every bookTicker update + 1 s samples) or `core` (1 s samples only, no per-update rows).
"""
from __future__ import annotations

import asyncio
import collections
import json
import multiprocessing as mp
import os
import platform
import random
import signal
import time
from array import array
from pathlib import Path

import numpy as np

from src.collector.core import Backoff, assert_public_url
from src.collector.ingest import NS, MIN, date_of, ingest_entry, iso
from src.collector.service import ENDPOINTS, RESTRICTED_MARKERS, keep_awake, os_time_sync_status
from src.collector.storage3 import (SCHEMA_VERSION, Columns, QuotaExceeded, SharedQuota, Storage3, compact_all,
                                    disk_scan)

MAX_DURATION_S = 24 * 3600
MAX_QUOTA_BYTES = 2 * 2**30          # MDR-REMEDIATION-01: the 2 GiB quota must not be raised


class SourceUnavailable(Exception):
    pass


class RateLimitBan(Exception):
    pass


class RestFailed(Exception):
    pass


def qstats(a) -> dict:
    a = np.asarray(a, dtype="float64")
    if a.size == 0:
        return {"n": 0}
    return {"n": int(a.size), "p50": float(np.quantile(a, .5)), "p95": float(np.quantile(a, .95)),
            "p99": float(np.quantile(a, .99)), "max": float(a.max())}


class Recorder3:
    def __init__(self, cfg: dict, out_dir: Path, *, quota_bytes: int, duration_s: int, endpoints: dict | None = None,
                 clock_tolerance_ms: float = 1000.0, compact_at_s: float | None = None, write_delay_s: float = 0.0):
        if not (0 < duration_s <= MAX_DURATION_S):
            raise ValueError(f"duration must be 1..{MAX_DURATION_S} s")
        if quota_bytes > MAX_QUOTA_BYTES:
            raise ValueError("quota above 2 GiB refused")
        self.cfg = cfg
        self.ep = {**ENDPOINTS, **(endpoints or {})}
        for u in self.ep.values():
            assert_public_url(u)
        self.out = Path(out_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        used0, _, _ = disk_scan(self.out)
        self.quota = SharedQuota(quota_bytes, int(cfg.get("quota_reserve_mb", 8) * 2**20), used0)
        self.store = Storage3(self.out, self.quota, "main", write_delay_s=write_delay_s)
        self.write_delay_s = write_delay_s
        self.duration_s = duration_s
        self.flush_s = cfg.get("flush_s", 60)
        self.bbo_mode = cfg.get("bbo_mode", "full")
        self.clock_tolerance_ms = clock_tolerance_ms
        self.compact_at_s = compact_at_s
        self.rows: collections.deque = collections.deque()
        self.max_rows = int(cfg.get("max_buffer_rows", 1_000_000))
        self.c = collections.Counter()
        self.errors: list[str] = []
        self.stop_reason: str | None = None
        self.stop = asyncio.Event()
        self.phase: dict[str, str] = {}
        self.lag = array("f")
        self.clock: list[dict] = []
        self.mark_last: dict[str, float] = {}
        self.mark_stale: dict[str, bool] = {s: False for s in cfg["futures_symbols"]}
        self.funding_seen: dict[str, int] = {}
        self.backfill: list[dict] = []
        self.ingest_stats: dict = {}
        self.ingest_final: list[dict] = []
        self.ingest_gen = 0
        self.ingest_proc = None
        self.ingest_last_msg = time.monotonic()
        self.quota_peak = self.quota.used
        self.res_samples: list[dict] = []
        self.rest_weight_max = 0
        self.session = None
        self.dropping = False
        self.t0_mono = time.monotonic()
        self._rest_sem = None

    # ------------------------------------------------------------------ rows / writing (main process streams)
    def add(self, row: dict) -> None:
        if len(self.rows) >= self.max_rows:
            self.c["dropped_overflow"] += 1
            if not self.dropping:
                self.dropping = True
                self.store.log("gaps", {"time": iso(time.time_ns()), "reason": "queue_overflow_start", "writer": "main"})
            return
        self.dropping = False
        self.c[f"parsed_{row['stream']}"] += 1
        self.rows.append(row)

    def flush(self) -> None:
        n = len(self.rows)
        batch = [self.rows.popleft() for _ in range(n)]
        groups: dict[tuple, Columns] = {}
        for r in batch:
            key = (r["market_type"], r["stream"], r["symbol"], date_of(r["local_receive_time"]))
            groups.setdefault(key, Columns()).append(r)
        for (market, stream, sym, date), cols in groups.items():
            try:
                self.store.write_table(cols.to_table(), venue="binance", market=market, stream=stream, date=date,
                                       symbol=sym, est_bytes=cols.payload_bytes + 200 * cols.n)
                self.c[f"written_{stream}"] += cols.n
            except QuotaExceeded as e:
                self.c["rows_not_written_quota"] += cols.n
                self.errors.append(str(e))
                self.request_stop("disk_quota")
            except Exception as e:
                self.c["rows_not_written_error"] += cols.n
                self.store.log("gaps", {"time": iso(time.time_ns()), "reason": "write_error", "stream": stream,
                                        "symbol": sym, "rows": cols.n, "error": f"{type(e).__name__}: {e}"[:200]})

    def row(self, stream: str, market: str, sym: str, recv: int, payload: str, *, event=None, sample=None, seq=None,
            flags="", source="binance_public_ws", available=None) -> dict:
        return {"schema_version": SCHEMA_VERSION, "source": source, "venue": "binance", "market_type": market,
                "stream": stream, "symbol": sym, "event_time": event, "local_receive_time": recv,
                "process_time": time.time_ns(), "available_time": available if available is not None else recv,
                "sample_time": sample, "source_sequence": seq, "flags": flags, "payload": payload}

    def request_stop(self, reason: str) -> None:
        if not self.stop.is_set():
            self.stop_reason = reason
            self.phase["recording_end"] = iso(time.time_ns())
            self.store.log("health", {"time": iso(time.time_ns()), "event": "stop_requested", "reason": reason})
            self.stop.set()

    # ------------------------------------------------------------------ REST with bounded retries
    async def rest_get(self, url: str, *, deadline: float | None = None, timeout: float = 10.0, attempts: int = 3):
        """GET with retries until `deadline` (monotonic). Returns (body, sent_ns, recv_ns, attempts_used).
        403/451/restricted -> SourceUnavailable (no retry). 418 -> RateLimitBan. 429 -> wait Retry-After."""
        import aiohttp
        assert_public_url(url)
        bo = Backoff(base=0.5, cap=8, rng=random.Random())
        last = None
        for i in range(1, attempts + 1):
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                break
            t_out = timeout if deadline is None else max(0.5, min(timeout, deadline - now))
            sent = time.time_ns()
            self.c["rest_requests"] += 1
            try:
                async with self._rest_sem:
                    async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=t_out)) as r:
                        raw = await r.read()
                        recv = time.time_ns()
                        w = r.headers.get("X-MBX-USED-WEIGHT-1M") or r.headers.get("X-MBX-USED-WEIGHT")
                        if w and w.isdigit():
                            self.rest_weight_max = max(self.rest_weight_max, int(w))
                        text = raw[:300].decode("utf-8", "replace").lower()
                        if r.status in (403, 451) or any(m in text for m in RESTRICTED_MARKERS):
                            raise SourceUnavailable(f"HTTP {r.status} {url}: {text[:120]}")
                        if r.status == 418:
                            raise RateLimitBan(f"HTTP 418 {url}")
                        if r.status == 429:
                            ra = float(r.headers.get("Retry-After", "5") or 5)
                            self.c["rest_429"] += 1
                            last = f"HTTP 429 retry-after {ra}"
                            if deadline is not None and time.monotonic() + ra >= deadline:
                                break
                            await asyncio.sleep(min(ra, 120))
                            continue
                        if r.status != 200:
                            raise RuntimeError(f"HTTP {r.status}")
                        return json.loads(raw), sent, recv, i
            except (SourceUnavailable, RateLimitBan):
                raise
            except asyncio.CancelledError:
                raise
            except Exception as e:
                last = f"{type(e).__name__}: {e}"[:200]
                self.c["rest_attempt_errors"] += 1
            if i < attempts:
                d = bo.next_delay()
                if deadline is not None and time.monotonic() + d >= deadline:
                    break
                await asyncio.sleep(d)
        raise RestFailed(last or "deadline")

    # ------------------------------------------------------------------ clock
    async def clock_poll(self) -> dict:
        body, sent, recv, _ = await self.rest_get(f"{self.ep['spot_rest']}/api/v3/time", attempts=1, timeout=5)
        mid = sent + (recv - sent) // 2
        off = {"time": iso(recv), "offset_ms": (int(body["serverTime"]) * 1_000_000 - mid) / 1e6,
               "rtt_ms": (recv - sent) / 1e6}
        off["lower_ms"], off["upper_ms"] = off["offset_ms"] - off["rtt_ms"] / 2, off["offset_ms"] + off["rtt_ms"] / 2
        self.clock.append(off)
        self.store.log("clock", off)
        return off

    async def check_clock(self, n: int = 7) -> dict:
        polls = []
        for _ in range(n):
            try:
                polls.append(await self.clock_poll())
            except (SourceUnavailable, RateLimitBan):
                raise
            except Exception:
                pass
            await asyncio.sleep(0.2)
        if not polls:
            raise RestFailed("clock check: no successful poll")
        best = min(polls, key=lambda p: p["rtt_ms"])
        lo = max(p["lower_ms"] for p in polls); hi = min(p["upper_ms"] for p in polls)
        res = {"time": iso(time.time_ns()), "event": "clock_check", "best_offset_ms": best["offset_ms"],
               "best_rtt_ms": best["rtt_ms"], "interval_ms": [lo, hi], "polls": len(polls),
               "os_sync": os_time_sync_status()}
        self.store.log("health", res)
        return res

    # ------------------------------------------------------------------ futures WS (main process, low rate)
    async def ws_usdm(self, url: str) -> None:
        import websockets
        bo = Backoff()
        while not self.stop.is_set():
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=20, max_size=2 ** 22,
                                              open_timeout=15) as ws:
                    self.store.log("health", {"time": iso(time.time_ns()), "event": "ws_connected", "ws": "usdm"})
                    bo.reset()
                    while not self.stop.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), 1.0)
                        except asyncio.TimeoutError:
                            continue
                        recv = time.time_ns()
                        self.c["usdm_frames"] += 1
                        try:
                            self.on_fut(json.loads(raw)["data"], recv)
                        except Exception as e:
                            self.c["usdm_parse_errors"] += 1
                            if self.c["usdm_parse_errors"] <= 100:
                                self.store.log("gaps", {"time": iso(recv), "reason": "parse_error", "ws": "usdm",
                                                        "error": f"{type(e).__name__}: {e}"[:200]})
                    if not self.stop.is_set():
                        raise ConnectionError("closed")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self.stop.is_set():
                    break
                msg = f"{type(e).__name__}: {e}"[:300]
                self.c["usdm_reconnects"] += 1
                self.store.log("gaps", {"time": iso(time.time_ns()), "reason": "ws_disconnect", "ws": "usdm", "error": msg})
                if any(c in msg for c in (" 403", " 451")) or any(m in msg.lower() for m in RESTRICTED_MARKERS):
                    self.errors.append(f"source unavailable (usdm): {msg}")
                    self.request_stop("source_unavailable")
                    return
            if not self.stop.is_set():
                try:
                    await asyncio.wait_for(self.stop.wait(), bo.next_delay())
                except asyncio.TimeoutError:
                    pass

    def on_fut(self, d: dict, recv: int) -> None:
        e = d.get("e")
        payload = json.dumps(d, separators=(",", ":"))
        if e == "markPriceUpdate":
            s = d["s"]
            self.add(self.row("markPrice", "usdm_futures", s, recv, payload, event=int(d["E"]) * 1_000_000,
                              flags="indicative_funding_rate"))
            self.mark_last[s] = time.monotonic()
            if self.mark_stale.get(s):
                self.mark_stale[s] = False
                self.store.log("health", {"time": iso(recv), "event": "recovered", "stream": "markPrice", "symbol": s})
        elif e == "forceOrder":
            o = d.get("o", {})
            self.add(self.row("forceOrder", "usdm_futures", o["s"], recv, payload, event=int(d["E"]) * 1_000_000,
                              sample=int(o["T"]) * 1_000_000 if o.get("T") else None,
                              flags="source_snapshot_latest_per_1000ms,incomplete"))

    # ------------------------------------------------------------------ periodic REST tasks
    async def slot_loop(self, name: str, period: float, fn) -> None:
        """Fixed slots on the monotonic clock: slot k at t0 + k*period; a slow slot never shifts later slots."""
        t0 = time.monotonic()
        w0 = time.time_ns()
        k = 0
        while not self.stop.is_set():
            due = t0 + k * period
            try:
                await asyncio.wait_for(self.stop.wait(), max(0.0, due - time.monotonic()))
                break
            except asyncio.TimeoutError:
                pass
            slot_ns = w0 + int(k * period * NS)
            try:
                await fn(slot_ns, due + period)
            except (SourceUnavailable, RateLimitBan) as e:
                self.errors.append(str(e))
                self.request_stop("source_unavailable" if isinstance(e, SourceUnavailable) else "rate_limit_ban")
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.c[f"rest_error_{name}"] += 1
                self.store.log("gaps", {"time": iso(time.time_ns()), "reason": f"rest_error {name}",
                                        "error": f"{type(e).__name__}: {e}"[:300]})
            k = max(k + 1, int((time.monotonic() - t0) // period) + 1)      # skip slots already past, never bunch

    async def poll_clock(self, slot_ns: int, deadline: float) -> None:
        off = await self.clock_poll()
        if abs(off["offset_ms"]) > self.cfg.get("clock_skew_alert_ms", 500) and off["rtt_ms"] < 200:
            self.store.log("health", {"event": "clock_skew", **off})

    async def poll_oi(self, slot_ns: int, deadline: float) -> None:
        timely_ns = int(self.cfg.get("oi_timely_s", 60) * NS)

        async def one(s: str):
            st = {"slot": iso(slot_ns), "symbol": s, "stream": "openInterest"}
            try:
                body, sent, recv, att = await self.rest_get(f"{self.ep['fut_rest']}/fapi/v1/openInterest?symbol={s}",
                                                            deadline=time.monotonic() + self.cfg.get("oi_timely_s", 60))
            except RestFailed as e:
                self.c["oi_failed"] += 1
                self.store.log("polls", {**st, "status": "failed", "error": str(e)[:200]})
                return
            late = recv - slot_ns > timely_ns
            ev = int(body["time"]) * 1_000_000 if body.get("time") else None
            payload = json.dumps({**body, "request_sent_time": iso(sent), "scheduled_slot": iso(slot_ns),
                                  "attempts": att}, separators=(",", ":"))
            # sample_time = scheduled slot only when on time; a late answer keeps only its real exchange time
            self.add(self.row("openInterest", "usdm_futures", s, recv, payload, event=ev,
                              sample=None if late else slot_ns, flags="late_poll" if late else "on_time",
                              source="binance_public_rest"))
            self.c["oi_late" if late else "oi_on_time"] += 1
            self.store.log("polls", {**st, "status": "late" if late else "on_time", "attempts": att,
                                     "recv_minus_slot_s": (recv - slot_ns) / NS})
        await asyncio.gather(*(one(s) for s in self.cfg["futures_symbols"]))

    async def poll_funding(self, slot_ns: int, deadline: float) -> None:
        lag = self.cfg["funding_publication_lag_min"]["primary"]

        async def one(s: str):
            last = self.funding_seen.get(s)
            q = f"&startTime={last + 1}" if last else "&limit=3"
            try:
                body, sent, recv, att = await self.rest_get(f"{self.ep['fut_rest']}/fapi/v1/fundingRate?symbol={s}{q}",
                                                            deadline=deadline)
            except RestFailed as e:
                self.c["funding_failed"] += 1
                self.store.log("polls", {"slot": iso(slot_ns), "symbol": s, "stream": "fundingRealized",
                                         "status": "failed", "error": str(e)[:200]})
                return
            for ev in body:
                ft = int(ev["fundingTime"]) * 1_000_000
                payload = json.dumps(ev, separators=(",", ":"))
                if last is None:
                    self.add(self.row("fundingRealized", "usdm_futures", s, recv, payload, event=ft,
                                      available=ft + lag * MIN, flags=f"assumed_publication_lag_{lag}m,pre_start_history",
                                      source="binance_public_rest"))
                else:
                    self.add(self.row("fundingRealized", "usdm_futures", s, recv, payload, event=ft,
                                      flags="observed_live_poll", source="binance_public_rest"))
                self.funding_seen[s] = max(self.funding_seen.get(s, 0), ft // 1_000_000)
            if last is None and s not in self.funding_seen:
                self.funding_seen[s] = 0
            self.store.log("polls", {"slot": iso(slot_ns), "symbol": s, "stream": "fundingRealized", "status": "ok",
                                     "attempts": att, "events": len(body)})
        await asyncio.gather(*(one(s) for s in self.cfg["futures_symbols"]))

    # ------------------------------------------------------------------ kline backfill with retries
    def queue_backfill(self, sym: str, a_ns: int, b_ns: int, reason: str = "gap") -> None:
        if b_ns < a_ns:
            return
        self.backfill.append({"symbol": sym, "start_ns": a_ns, "end_ns": b_ns, "attempts": 0, "next": 0.0,
                              "reason": reason})

    async def backfill_once(self, job: dict) -> bool:
        s, a, b = job["symbol"], job["start_ns"], job["end_ns"]
        url = (f"{self.ep['spot_rest']}/api/v3/klines?symbol={s}&interval=1m&startTime={a // 1_000_000}"
               f"&endTime={b // 1_000_000}&limit=1000")
        job["attempts"] += 1
        try:
            body, sent, recv, att = await self.rest_get(url, attempts=2)
        except RestFailed as e:
            self.store.log("gaps", {"time": iso(time.time_ns()), "reason": "kline_backfill_attempt_failed",
                                    "symbol": s, "attempt": job["attempts"], "error": str(e)[:200]})
            return False
        for k in body:
            payload = json.dumps({"e": "kline", "s": s, "k": {"t": k[0], "o": k[1], "h": k[2], "l": k[3], "c": k[4],
                                  "v": k[5], "T": k[6], "q": k[7], "n": k[8], "V": k[9], "Q": k[10], "x": True}},
                                 separators=(",", ":"))
            self.add(self.row("kline_1m", "spot", s, recv, payload, sample=int(k[0]) * 1_000_000,
                              flags=f"rest_backfill,{job['reason']}", source="binance_public_rest"))
            self.c["kline_backfilled"] += 1
        self.store.log("gaps", {"time": iso(recv), "reason": "kline_backfilled", "symbol": s, "bars": len(body),
                                "from": iso(a), "to": iso(b), "attempts": job["attempts"]})
        return True

    async def backfill_worker(self) -> None:
        max_att = self.cfg.get("backfill_max_attempts", 6)
        while not self.stop.is_set():
            now = time.monotonic()
            for job in [j for j in self.backfill if j["next"] <= now]:
                ok = await self.backfill_once(job)
                self.backfill.remove(job)
                if not ok:
                    if job["attempts"] < max_att:
                        job["next"] = time.monotonic() + min(300, 5 * 2 ** job["attempts"]) * random.uniform(0.8, 1.2)
                        self.backfill.append(job)
                    else:
                        self.c["kline_backfill_gave_up"] += 1
                        self.store.log("gaps", {"time": iso(time.time_ns()), "reason": "kline_backfill_gave_up",
                                                "symbol": job["symbol"], "from": iso(job["start_ns"]),
                                                "to": iso(job["end_ns"])})
            try:
                await asyncio.wait_for(self.stop.wait(), 1.0)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------ ingest child process
    def start_ingest(self, ctx) -> None:
        self.ingest_gen += 1
        wid = f"spot{self.ingest_gen}"
        cfg = self.cfg
        spot = "/".join([f"{s.lower()}@kline_1m" for s in cfg["kline_symbols"]] +
                        [f"{s.lower()}@bookTicker" for s in cfg["book_symbols"]])
        opts = {"bbo_mode": self.bbo_mode, "flush_s": self.flush_s, "max_buffer_rows": self.max_rows,
                "write_delay_s": self.write_delay_s, "stale_s": cfg["stale"]["bookTicker_s"]}
        self.ingest_proc = ctx.Process(target=ingest_entry, name=f"mdr-ingest-{wid}",
                                       args=(cfg, str(self.out), self.ep["spot_ws"] + spot, self.quota, self.stop_evt,
                                             self.msg_q, wid, opts), daemon=True)
        self.ingest_proc.start()
        self.ingest_last_msg = time.monotonic()
        self.store.log("health", {"time": iso(time.time_ns()), "event": "ingest_started", "writer": wid,
                                  "pid": self.ingest_proc.pid})

    def drain_msgs(self) -> None:
        while True:
            try:
                m = self.msg_q.get_nowait()
            except Exception:
                return
            self.ingest_last_msg = time.monotonic()
            t = m.get("type")
            if t == "stats":
                self.ingest_stats = m
            elif t == "backfill":
                self.queue_backfill(m["symbol"], m["start_ns"], m["end_ns"])
            elif t == "final":
                self.ingest_final.append(m)
            elif t == "fatal":
                self.errors.append(f"ingest: {m.get('reason')} {m.get('error')}")
                if m.get("reason") in ("source_unavailable", "disk_quota"):
                    self.request_stop(m["reason"])

    async def watchdog(self) -> None:
        import psutil
        me = psutil.Process()
        last_rescan = last_res = time.monotonic()
        rescan_s = self.cfg.get("rescan_s", 600)
        bo = Backoff(base=2, cap=60)
        while not self.stop.is_set():
            await asyncio.sleep(1.0)
            m = time.monotonic()
            self.drain_msgs()
            self.quota_peak = max(self.quota_peak, self.quota.used)
            if m - self.t0_mono >= self.duration_s:
                self.request_stop("duration"); break
            if (self.out / "STOP").exists():
                self.request_stop("stop_file"); break
            if self.quota.is_full:
                self.request_stop("disk_quota"); break
            p = self.ingest_proc
            if p is not None and not p.is_alive() and not self.stop.is_set():
                self.c["ingest_restarts"] += 1
                self.store.log("gaps", {"time": iso(time.time_ns()), "reason": "ingest_process_exited",
                                        "exitcode": p.exitcode, "restart": self.c["ingest_restarts"]})
                await asyncio.sleep(bo.next_delay())
                if not self.stop.is_set():
                    self.start_ingest(self._ctx)
            elif p is not None and m - self.ingest_last_msg > 30:
                self.store.log("health", {"time": iso(time.time_ns()), "event": "ingest_silent", "silent_s": m - self.ingest_last_msg})
                self.ingest_last_msg = m
            for s, last in list(self.mark_last.items()):
                if not self.mark_stale[s] and m - last > self.cfg["stale"].get("markPrice_s", 5):
                    self.mark_stale[s] = True
                    self.c["markPrice_stale_events"] += 1
                    self.store.log("health", {"time": iso(time.time_ns()), "event": "stale", "stream": "markPrice",
                                              "symbol": s, "silent_s": round(m - last, 1)})
            if m - last_rescan > rescan_s:
                last_rescan = m
                tot, nf, tmp = await asyncio.to_thread(disk_scan, self.out)
                self.store.log("health", {"time": iso(time.time_ns()), "event": "disk_scan", "bytes_on_disk": tot,
                                          "files": nf, "quota_counter": self.quota.used, "tmp_files": len(tmp)})
            if m - last_res > 10:
                last_res = m
                snap = {"t": round(m - self.t0_mono, 1), "main_cpu_s": sum(me.cpu_times()[:2]),
                        "main_rss_mb": me.memory_info().rss / 2**20, "quota_used": self.quota.used,
                        "ingest_rss_mb": self.ingest_stats.get("rss_mb"), "ingest_cpu_s": self.ingest_stats.get("cpu_s"),
                        "ingest_buffered": self.ingest_stats.get("buffered"),
                        "ingest_oldest_buffered_s": self.ingest_stats.get("oldest_buffered_s"),
                        "ingest_lag_max_ms": self.ingest_stats.get("lag_max_ms"), "main_buffered": len(self.rows)}
                try:
                    snap["threads_cpu_s"] = {t.id: round(t.user_time + t.system_time, 2) for t in me.threads()}
                except Exception:
                    pass
                self.res_samples.append(snap)
                self.store.log("health", {"time": iso(time.time_ns()), "event": "resources", **snap})

    async def lag_probe(self) -> None:
        while not self.stop.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(0.05)
            self.lag.append((time.perf_counter() - t0 - 0.05) * 1e3)

    def writer_thread(self) -> None:
        nxt = time.monotonic() + self.flush_s
        while not self._writer_stop.wait(max(0.0, nxt - time.monotonic())):
            nxt += self.flush_s
            self.flush()

    async def compact_mid(self) -> None:
        await asyncio.sleep(self.compact_at_s)
        t0 = time.perf_counter()
        res = await asyncio.to_thread(compact_all, self.out, self.quota, "count", None, self._log_compaction)
        self.phase["mid_compaction_s"] = f"{time.perf_counter() - t0:.2f}"
        self.c["mid_compacted_partitions"] += sum(r["status"] == "compacted" for r in res)

    def _log_compaction(self, r: dict) -> None:
        self.store.log("compaction", r)

    # ------------------------------------------------------------------ run
    def run_blocking(self) -> dict:
        return asyncio.run(self.run())

    async def run(self) -> dict:
        import threading
        import aiohttp
        cfg = self.cfg
        self._ctx = mp.get_context("spawn")
        self.stop_evt = self._ctx.Event()
        self.msg_q = self._ctx.Queue(maxsize=2000)
        self._writer_stop = threading.Event()
        self._rest_sem = asyncio.Semaphore(cfg.get("rest_concurrency", 4))
        started = time.time_ns()
        self.phase["start"] = iso(started)
        self.store.log("health", {"time": iso(started), "event": "start", "duration_s": self.duration_s,
                                  "quota": self.quota.quota, "bbo_mode": self.bbo_mode, "host": platform.platform(),
                                  "pid": os.getpid(), "service": "recorder-v0.3"})
        self._install_signal_handlers()
        self.store.log("health", {"time": iso(time.time_ns()), "event": "keep_awake", "status": keep_awake(True)})
        fut = "/".join([f"{s.lower()}@markPrice@1s" for s in cfg["futures_symbols"]] +
                       ([f"{s.lower()}@forceOrder" for s in cfg["futures_symbols"]] if cfg.get("liquidations") else []))
        clk = None
        wt = threading.Thread(target=self.writer_thread, name="main-writer", daemon=True)
        async with aiohttp.ClientSession(trust_env=False) as self.session:
            try:
                clk = await self.check_clock()
            except (SourceUnavailable, RateLimitBan) as e:
                self.errors.append(str(e)); self.request_stop("source_unavailable")
            except Exception as e:
                self.errors.append(f"clock check failed: {e}"); self.request_stop("clock_check_failed")
            if clk and abs(clk["best_offset_ms"]) > self.clock_tolerance_ms:
                self.errors.append(f"clock offset {clk['best_offset_ms']:.0f} ms > {self.clock_tolerance_ms} ms")
                self.request_stop("clock_skew")
            if self.stop.is_set():
                keep_awake(False)
                return self.summary(started, clk)
            self.t0_mono = time.monotonic()
            self.phase["recording_start"] = iso(time.time_ns())
            self.start_ingest(self._ctx)
            wt.start()
            tasks = [asyncio.create_task(c) for c in (
                self.ws_usdm(self.ep["fut_ws"] + fut), self.watchdog(), self.lag_probe(), self.backfill_worker(),
                self.slot_loop("clock", cfg.get("clock_poll_s", 60), self.poll_clock),
                self.slot_loop("oi", cfg["oi_poll_s"], self.poll_oi),
                self.slot_loop("funding", cfg.get("funding_poll_s", 300), self.poll_funding))]
            if self.compact_at_s:
                tasks.append(asyncio.create_task(self.compact_mid()))
            await self.stop.wait()
            # ---- phase 2: drain. Stop the child (it flushes everything it holds), then main tasks and writer.
            self.stop_evt.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            t_drain = time.monotonic()
            while self.ingest_proc is not None and self.ingest_proc.is_alive() and time.monotonic() - t_drain < 900:
                self.drain_msgs()
                await asyncio.sleep(0.2)
            if self.ingest_proc is not None and self.ingest_proc.is_alive():
                self.errors.append("ingest did not exit within 900 s of stop; terminated")
                self.ingest_proc.terminate()
            await asyncio.sleep(0.2)
            self.drain_msgs()
            self.phase["ingest_drained"] = iso(time.time_ns())
            # final reconciliation of klines: bars closed before recording_end that were never seen
            if self.stop_reason in ("duration", "stop_file", "signal"):
                await self.final_kline_reconcile()
            self.phase["reconciled"] = iso(time.time_ns())
        self._writer_stop.set()
        wt.join(600)
        self.flush()
        keep_awake(False)
        self.phase["drained"] = iso(time.time_ns())
        compaction = []
        if cfg.get("compaction_on_exit", False) and not self.quota.is_full:
            t0 = time.perf_counter()
            compaction = await asyncio.to_thread(compact_all, self.out, self.quota, "count", None, self._log_compaction)
            self.phase["compaction_s"] = f"{time.perf_counter() - t0:.2f}"
        self.phase["finished"] = iso(time.time_ns())
        return self.summary(started, clk, compaction)

    async def final_kline_reconcile(self) -> None:
        """Bounded (<= 120 s): retry pending backfills once more and fetch bars after the last WS bar per symbol."""
        end_ns = int(time.time_ns() // MIN * MIN) - MIN          # last bar fully closed before now
        rec_end = self.phase.get("recording_end")
        last = {}
        for f in self.ingest_final:
            for s, op in (f.get("last_kline_open") or {}).items():
                last[s] = max(last.get(s, 0), int(op))
        import pandas as pd
        rec0 = int(pd.Timestamp(self.phase["recording_start"]).value // MIN * MIN)
        for s, op in last.items():
            a = max(op + MIN, rec0)
            if a <= end_ns:
                self.queue_backfill(s, a, end_ns, reason="end_reconcile")
        t0 = time.monotonic()
        for job in list(self.backfill):
            if time.monotonic() - t0 > 120:
                break
            if await self.backfill_once(job):
                self.backfill.remove(job)
        for job in self.backfill:
            self.c["kline_backfill_gave_up"] += 1
            self.store.log("gaps", {"time": iso(time.time_ns()), "reason": "kline_backfill_gave_up", "symbol": job["symbol"],
                                    "from": iso(job["start_ns"]), "to": iso(job["end_ns"]), "recording_end": rec_end})

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()

        def _h(*_):
            loop.call_soon_threadsafe(self.request_stop, "signal")
        try:
            signal.signal(signal.SIGINT, _h)
            if hasattr(signal, "SIGBREAK"):
                signal.signal(signal.SIGBREAK, _h)
        except ValueError:
            pass

    def summary(self, started: int, clk, compaction=None) -> dict:
        ing = {}
        for f in self.ingest_final:
            for k, v in (f.get("counters") or {}).items():
                ing[k] = ing.get(k, 0) + v
        if not self.ingest_final and self.ingest_stats:
            ing = dict(self.ingest_stats.get("counters") or {})
        main_parsed = {k[7:]: v for k, v in self.c.items() if k.startswith("parsed_")}
        main_written = {k[8:]: v for k, v in self.c.items() if k.startswith("written_")}
        ing_written = {k[8:]: v for k, v in ing.items() if k.startswith("written_")}

        def dur(a, b):
            try:
                import pandas as pd
                return (pd.Timestamp(self.phase[b]) - pd.Timestamp(self.phase[a])).total_seconds()
            except Exception:
                return None
        return {
            "service": "recorder-v0.3", "schema_version": SCHEMA_VERSION, "bbo_mode": self.bbo_mode,
            "stop_reason": self.stop_reason, "errors": self.errors, "phase": self.phase,
            "recording_s": dur("recording_start", "recording_end"), "drain_s": dur("recording_end", "drained"),
            "process_s": dur("start", "finished"), "clock_check": clk, "clock_polls": len(self.clock),
            "main": {"counters": dict(self.c), "parsed": main_parsed, "written": main_written,
                     "still_buffered": len(self.rows),
                     "lost": sum(main_parsed.values()) - sum(main_written.values()) - len(self.rows)
                     - self.c["rows_not_written_quota"] - self.c["rows_not_written_error"]},
            "ingest": {**ing, "written": ing_written, "generations": self.ingest_gen,
                       "finals": [{k: f.get(k) for k in ("writer", "phase", "loop_lag_ms", "sampler_late_ms", "write_s",
                                                         "still_buffered", "fatal", "write_errors")}
                                  for f in self.ingest_final]},
            "loop_lag_ms": {"main": qstats(self.lag),
                            "ingest": (self.ingest_final[-1].get("loop_lag_ms") if self.ingest_final else None)},
            "sampler_late_ms": self.ingest_final[-1].get("sampler_late_ms") if self.ingest_final else None,
            "ws": {"reconnects": {"spot": ing.get("reconnects", 0), "usdm": self.c["usdm_reconnects"]},
                   "spot_frames": ing.get("frames"), "usdm_frames": self.c["usdm_frames"]},
            "rest": {"requests": self.c["rest_requests"], "attempt_errors": self.c["rest_attempt_errors"],
                     "http_429": self.c["rest_429"], "max_used_weight_1m": self.rest_weight_max},
            "storage": {"quota_bytes": self.quota.quota, "quota_counter_end": self.quota.used,
                        "quota_peak_sampled_1s": self.quota_peak, "full": self.quota.is_full,
                        "main_files": self.store.files, "main_rows": self.store.rows},
            "resources": self.res_samples[-1] if self.res_samples else None,
            "resources_peak": {"main_rss_mb": max((r["main_rss_mb"] for r in self.res_samples), default=None),
                               "ingest_rss_mb": max((r["ingest_rss_mb"] or 0 for r in self.res_samples), default=None)},
            "compaction": [{k: v for k, v in c.items() if k != "sources"} for c in (compaction or [])],
            "pending_backfills": len(self.backfill),
        }
