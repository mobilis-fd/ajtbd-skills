"""Market Data Recorder v0.2 — pilot service. Read-only, PUBLIC Binance endpoints only, no keys, no orders.

Carries over every fix proven in smoke MDR-S1 (2026-12-02) and adds what the 24 h pilot needs:

* event streams (WebSocket) and periodic tasks (REST polls, 1 s sampler, flush, compaction) are separate tasks under
  a supervisor: a crashed task is logged and restarted with backoff; a hung task is detected by its heartbeat;
* 1 s quote sampler on a monotonic-clock grid (sample k is due at t0 + k s regardless of REST latency); a missed
  tick is recorded explicitly as `missed_tick`, never silently skipped;
* health monitor: per stream/symbol staleness (bookTicker, markPrice, kline), silent connection -> forced reconnect,
  periodic-task heartbeat; every transition is written to _health.jsonl;
* parser errors are counted per stream and never drop the connection; REST timeouts/errors never kill a loop;
* kline gaps detected on arrival and back-filled once from public REST (flag `rest_backfill`);
* funding stored separately: `markPrice` (indicative rate r, mark p, index i, next funding T, every 1 s) and
  `fundingRealized` (from /fapi/v1/fundingRate; live-observed rows have available_time = first local receive time,
  pre-start history rows have the conservative assumed publication lag and a flag);
* liquidations (`forceOrder`) stored as their own stream, flagged `source_snapshot_latest_per_1000ms` because Binance
  pushes at most the latest liquidation per symbol per second (incomplete by design);
* every row keeps event_time (exchange), local_receive_time and available_time;
* batched Parquet writes (default 60 s), no overwrite, quota incl. temporary files with a reserve, auto-stop at quota;
  additive lossless compaction of closed days and at stop (sources kept);
* clock check against Binance server time at start (refuse > 1000 ms unless overridden) and every 60 s.

Stop: duration (hard max 24 h), quota, source unavailable (403/451/"restricted"), Ctrl+C, or a file named STOP in
the output directory.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from src.collector.core import (Backoff, BookTickerSampler, Deduper, QuotaExceeded, assert_public_url, clock_offset,
                                parse_book_ticker, parse_funding_event, parse_mark_price, parse_open_interest,
                                parse_spot_kline, record)
from src.collector.storage import Storage

ENDPOINTS = {
    "spot_ws": "wss://stream.binance.com:9443/stream?streams=",
    # USD-M WS is routed since 2026-04-23: /market for markPrice/forceOrder/aggTrade/kline, /public for book streams
    "fut_ws": "wss://fstream.binance.com/market/stream?streams=",
    "spot_rest": "https://api.binance.com",
    "fut_rest": "https://fapi.binance.com",
}
MAX_DURATION_S = 24 * 3600
RESTRICTED_MARKERS = ("restricted location", "service unavailable from a restricted", "eligibility")
SCHEMA_NOTE = "rec-0.1 schema; v0.2 adds streams fundingRealized/forceOrder/bookTicker_1s flags; payload is raw JSON"


def utcnow() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def parse_force_order(msg: dict, recv: pd.Timestamp) -> dict:
    o = msg.get("o", {})
    return record("forceOrder", "usdm_futures", o["s"], recv, msg, event_time=pd.Timestamp(int(msg["E"]), unit="ms", tz="UTC"),
                  sample_time=pd.Timestamp(int(o["T"]), unit="ms", tz="UTC") if o.get("T") else None,
                  flags=("source_snapshot_latest_per_1000ms",))


def parse_funding_live(ev: dict, recv: pd.Timestamp) -> dict:
    """Realized funding first seen by a live poll: available no later than the local receive time (observed)."""
    ft = pd.Timestamp(int(ev["fundingTime"]), unit="ms", tz="UTC")
    return record("fundingRealized", "usdm_futures", ev["symbol"], recv, ev, event_time=ft, available_time=recv,
                  flags=("observed_live_poll",), source="binance_public_rest")


def parse_rest_kline(sym: str, k: list, recv: pd.Timestamp) -> dict:
    payload = {"e": "kline", "s": sym, "k": {"t": k[0], "o": k[1], "h": k[2], "l": k[3], "c": k[4], "v": k[5],
                                             "T": k[6], "q": k[7], "n": k[8], "V": k[9], "Q": k[10], "x": True}}
    return record("kline_1m", "spot", sym, recv, payload, event_time=None,
                  sample_time=pd.Timestamp(int(k[0]), unit="ms", tz="UTC"), flags=("rest_backfill",),
                  source="binance_public_rest")


class SourceUnavailable(Exception):
    pass


@dataclass
class Health:
    """Staleness tracker for one (stream, symbol). Uses monotonic time; logs transitions only."""
    stale_s: float
    last: float | None = None
    stale: bool = False
    count: int = 0
    stale_events: int = 0


@dataclass
class Counters:
    received: dict = field(default_factory=dict)     # raw WS messages per connection
    parsed: dict = field(default_factory=dict)       # rows produced per stream
    duplicates: int = 0
    parse_errors: dict = field(default_factory=dict)
    rest_requests: int = 0
    rest_errors: int = 0
    rest_bytes: int = 0
    ws_bytes: int = 0
    reconnects: dict = field(default_factory=dict)
    forced_reconnects: int = 0
    task_restarts: dict = field(default_factory=dict)
    missed_ticks: int = 0
    samples: int = 0
    backfilled_klines: int = 0
    kline_gaps: int = 0


class Recorder:
    def __init__(self, cfg: dict, out_dir: Path, *, quota_bytes: int, duration_s: int, endpoints: dict | None = None,
                 flush_s: float | None = None, fault_drill: bool = False, clock_tolerance_ms: float = 1000.0):
        if not (0 < duration_s <= MAX_DURATION_S):
            raise ValueError(f"duration must be 1..{MAX_DURATION_S} s")
        self.cfg = cfg
        self.ep = {**ENDPOINTS, **(endpoints or {})}
        for u in self.ep.values():
            assert_public_url(u)
        self.out = Path(out_dir)
        self.store = Storage(self.out, quota_bytes, reserve_bytes=int(cfg.get("quota_reserve_mb", 8) * 2 ** 20))
        self.duration_s = duration_s
        self.flush_s = flush_s if flush_s is not None else cfg.get("flush_s", 60)
        self.fault_drill = fault_drill
        self.clock_tolerance_ms = clock_tolerance_ms
        self.buf: dict[tuple, list] = {}
        self.dedup = Deduper(maxlen=500_000)
        st = cfg["stale"]
        self.sampler = BookTickerSampler(pd.Timedelta(seconds=st["bookTicker_s"]))
        self.health: dict[tuple, Health] = {}
        for s in cfg["book_symbols"]:
            self.health[("bookTicker", s)] = Health(st.get("bookTicker_health_s", 10))
        for s in cfg["futures_symbols"]:
            self.health[("markPrice", s)] = Health(st.get("markPrice_s", 5))
        for s in cfg["kline_symbols"]:
            self.health[("kline_1m", s)] = Health(st["kline_s"] + 60)   # a closed bar every 60 s + allowed delay
        self.conn_last: dict[str, float] = {}
        self.conn_silent_s = st.get("connection_silent_s", 30)
        self.ws_objs: dict[str, object] = {}
        self.heartbeat: dict[str, tuple[float, float]] = {}            # task -> (last beat mono, expected period)
        self.last_kline_open: dict[str, pd.Timestamp] = {}
        self.funding_seen: dict[str, int] = {}
        self.c = Counters()
        self.clock: list[dict] = []
        self.errors: list[str] = []
        self.stop_reason: str | None = None
        self.stop = asyncio.Event()
        self.t0_mono = time.monotonic()
        self.session = None
        self.backfill_q: asyncio.Queue | None = None

    # ------------------------------------------------------------------ helpers
    def beat(self, task: str, period: float) -> None:
        self.heartbeat[task] = (time.monotonic(), period)

    def request_stop(self, reason: str) -> None:
        if not self.stop.is_set():
            self.stop_reason = reason
            self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "stop_requested", "reason": reason})
            self.stop.set()

    def touch(self, stream: str, symbol: str) -> None:
        h = self.health.get((stream, symbol))
        if h is None:
            return
        h.last, h.count = time.monotonic(), h.count + 1
        if h.stale:
            h.stale = False
            self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "recovered", "stream": stream,
                                             "symbol": symbol})

    def add(self, rec: dict | None) -> None:
        if rec is None:
            return
        key = (rec["stream"], rec["symbol"], rec["source_sequence"], str(rec["sample_time"]), str(rec["event_time"]),
               rec["source"])
        if not self.dedup.is_new(key):
            self.c.duplicates += 1
            return
        self.c.parsed[rec["stream"]] = self.c.parsed.get(rec["stream"], 0) + 1
        self.buf.setdefault((rec["stream"], rec["symbol"]), []).append(rec)

    def flush(self) -> None:
        for k in list(self.buf):
            rows, self.buf[k] = self.buf[k], []
            if not rows:
                continue
            try:
                self.store.write_batch(rows)
            except QuotaExceeded as e:
                self.errors.append(str(e))
                self.request_stop("disk_quota")
                return

    def buffered_rows(self) -> int:
        return sum(len(v) for v in self.buf.values())

    # ------------------------------------------------------------------ REST
    async def rest_get(self, url: str, timeout: float = 10.0):
        import aiohttp
        assert_public_url(url)
        sent = utcnow()
        self.c.rest_requests += 1
        async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            raw = await r.read()
            self.c.rest_bytes += len(raw)
            recv = utcnow()
            text = raw[:300].decode("utf-8", "replace").lower()
            if r.status in (403, 451) or any(m in text for m in RESTRICTED_MARKERS):
                raise SourceUnavailable(f"HTTP {r.status} {url}: {text[:120]}")
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status} {url}")
            return json.loads(raw), sent, recv

    async def check_clock(self, n: int = 5) -> dict:
        offs = []
        for _ in range(n):
            body, sent, recv = await self.rest_get(f"{self.ep['spot_rest']}/api/v3/time")
            offs.append(clock_offset(sent, pd.Timestamp(body["serverTime"], unit="ms", tz="UTC"), recv))
            await asyncio.sleep(0.2)
        med = float(pd.Series([o["offset_ms"] for o in offs]).median())
        res = {"time": str(utcnow()), "event": "clock_check", "median_offset_ms": med,
               "rtt_ms_median": float(pd.Series([o["rtt_ms"] for o in offs]).median()), "os_sync": os_time_sync_status()}
        self.store.log("_health.jsonl", res)
        return res

    # ------------------------------------------------------------------ event streams
    def on_spot(self, d: dict, recv: pd.Timestamp) -> None:
        if d.get("e") == "kline":
            rec = parse_spot_kline(d, recv)
            if rec is not None:
                s, op = rec["symbol"], rec["sample_time"]
                prev = self.last_kline_open.get(s)
                if prev is not None and op - prev > pd.Timedelta(minutes=1):
                    self.c.kline_gaps += 1
                    gap = {"time": str(recv), "reason": "kline_gap", "symbol": s, "from_open": str(prev),
                           "to_open": str(op), "missing_bars": int((op - prev) / pd.Timedelta(minutes=1)) - 1}
                    self.store.log("_gaps.jsonl", gap)
                    if self.backfill_q is not None:
                        self.backfill_q.put_nowait((s, prev + pd.Timedelta(minutes=1), op - pd.Timedelta(minutes=1)))
                if prev is None or op > prev:
                    self.last_kline_open[s] = op
                self.add(rec)
                self.touch("kline_1m", s)
        elif "b" in d and "a" in d and "s" in d:
            self.sampler.on_quote(d, recv)
            self.add(parse_book_ticker(d, recv))
            self.touch("bookTicker", d["s"])

    def on_fut(self, d: dict, recv: pd.Timestamp) -> None:
        e = d.get("e")
        if e == "markPriceUpdate":
            self.add(parse_mark_price(d, recv))
            self.touch("markPrice", d["s"])
        elif e == "forceOrder":
            self.add(parse_force_order(d, recv))

    async def ws_loop(self, name: str, url: str, handler) -> None:
        import websockets
        assert_public_url(url)
        bo = Backoff()
        while not self.stop.is_set():
            try:
                t0 = time.monotonic()
                async with websockets.connect(url, ping_interval=20, max_size=2 ** 22, open_timeout=15) as ws:
                    self.ws_objs[name] = ws
                    self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "ws_connected", "ws": name,
                                                     "handshake_ms": round((time.monotonic() - t0) * 1e3, 1)})
                    bo.reset()
                    async for raw in ws:
                        recv = utcnow()
                        self.conn_last[name] = time.monotonic()
                        self.c.received[name] = self.c.received.get(name, 0) + 1
                        self.c.ws_bytes += len(raw)
                        try:
                            handler(json.loads(raw).get("data", {}), recv)
                        except Exception as e:   # never drop the connection on one bad message
                            n = self.c.parse_errors.get(name, 0) + 1
                            self.c.parse_errors[name] = n
                            if n <= 100:
                                self.store.log("_gaps.jsonl", {"time": str(recv), "reason": "parse_error", "ws": name,
                                                               "error": f"{type(e).__name__}: {e}"[:200]})
                        if self.stop.is_set():
                            break
                if not self.stop.is_set():          # iteration ended without an exception: closed cleanly
                    raise ConnectionError(f"closed code={getattr(ws, 'close_code', None)}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"[:300]
                self.c.reconnects[name] = self.c.reconnects.get(name, 0) + 1
                self.store.log("_gaps.jsonl", {"time": str(utcnow()), "reason": "ws_disconnect", "ws": name, "error": msg})
                if any(c in msg for c in (" 403", " 451")) or any(m in msg.lower() for m in RESTRICTED_MARKERS):
                    self.errors.append(f"source unavailable ({name}): {msg}")
                    self.request_stop("source_unavailable")
                    return
            finally:
                self.ws_objs.pop(name, None)
            if not self.stop.is_set():
                await asyncio.sleep(bo.next_delay())
        # normal exit on stop

    # ------------------------------------------------------------------ periodic tasks
    async def sampler_loop(self) -> None:
        """Monotonic 1 s grid: tick k due at m0 + k; wall sample_time = w0 + k s (exact grid labels)."""
        m0, w0 = time.monotonic(), utcnow().ceil("s")
        m0 += (w0 - utcnow()).total_seconds()
        k = 0
        while not self.stop.is_set():
            k += 1
            due = m0 + k
            delay = due - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            now_m = time.monotonic()
            behind = int(now_m - due)            # whole ticks we are late
            if behind >= 1:                      # event loop was blocked: record missed ticks explicitly
                for j in range(behind):
                    st = w0 + pd.Timedelta(seconds=k + j)
                    for s in self.cfg["book_symbols"]:
                        self.add({"schema_version": "rec-0.1", "source": "sampler", "venue": "binance",
                                  "market_type": "spot", "stream": "bookTicker_1s", "symbol": s, "event_time": None,
                                  "local_receive_time": utcnow(), "available_time": utcnow(), "sample_time": st,
                                  "source_sequence": None, "flags": "missed_tick",
                                  "payload": json.dumps({"status": "missed_tick"})})
                self.c.missed_ticks += behind
                k += behind
            st = w0 + pd.Timedelta(seconds=k)
            t = utcnow()
            for s in self.cfg["book_symbols"]:
                smp = self.sampler.sample(s, t)
                smp["grid_time"] = str(st)
                self.add({"schema_version": "rec-0.1", "source": "sampler", "venue": "binance", "market_type": "spot",
                          "stream": "bookTicker_1s", "symbol": s, "event_time": None, "local_receive_time": t,
                          "available_time": t, "sample_time": st, "source_sequence": smp.get("update_id"),
                          "flags": smp["status"], "payload": json.dumps(smp, default=str)})
            self.c.samples += 1
            self.beat("sampler", 1)

    async def poll(self, name: str, period: float, fn) -> None:
        """Generic periodic REST task on a monotonic schedule; errors are logged and never end the loop."""
        nxt = time.monotonic()
        while not self.stop.is_set():
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except SourceUnavailable as e:
                self.errors.append(str(e))
                self.request_stop("source_unavailable")
                return
            except Exception as e:
                self.c.rest_errors += 1
                self.store.log("_gaps.jsonl", {"time": str(utcnow()), "reason": f"rest_error {name}",
                                               "error": f"{type(e).__name__}: {e}"[:300]})
            self.beat(name, period)
            nxt += period
            await asyncio.sleep(max(0.0, nxt - time.monotonic()))

    async def poll_clock(self) -> None:
        body, sent, recv = await self.rest_get(f"{self.ep['spot_rest']}/api/v3/time")
        off = clock_offset(sent, pd.Timestamp(body["serverTime"], unit="ms", tz="UTC"), recv)
        off["time"] = str(recv)
        self.clock.append(off)
        self.store.log("_clock.jsonl", off)          # every poll persisted (control run: only the median survived)
        if abs(off["offset_ms"]) > self.cfg.get("clock_skew_alert_ms", 500) and off["rtt_ms"] < 500:
            self.store.log("_health.jsonl", {"time": str(recv), "event": "clock_skew", **off})

    async def poll_oi(self) -> None:
        for s in self.cfg["futures_symbols"]:
            body, sent, recv = await self.rest_get(f"{self.ep['fut_rest']}/fapi/v1/openInterest?symbol={s}")
            self.add(parse_open_interest(body, sent, recv, None))

    async def poll_funding(self) -> None:
        lag = self.cfg["funding_publication_lag_min"]["primary"]
        for s in self.cfg["futures_symbols"]:
            last = self.funding_seen.get(s)
            q = f"&startTime={last + 1}" if last else "&limit=3"
            body, sent, recv = await self.rest_get(f"{self.ep['fut_rest']}/fapi/v1/fundingRate?symbol={s}{q}")
            for ev in body:
                ft = int(ev["fundingTime"])
                if last is None:      # history from before the run: publication time unknown -> assumed lag
                    rec = parse_funding_event(ev, recv, lag_min=lag)
                    rec["flags"] += ",pre_start_history"
                else:
                    rec = parse_funding_live(ev, recv)
                self.add(rec)
                self.funding_seen[s] = max(self.funding_seen.get(s, 0), ft)
            if last is None and s not in self.funding_seen:
                self.funding_seen[s] = 0

    async def backfill_worker(self) -> None:
        while not self.stop.is_set():
            try:
                s, a, b = await asyncio.wait_for(self.backfill_q.get(), timeout=5)
            except asyncio.TimeoutError:
                self.beat("backfill", 5)
                continue
            try:
                url = (f"{self.ep['spot_rest']}/api/v3/klines?symbol={s}&interval=1m"
                       f"&startTime={int(a.value // 10**6)}&endTime={int(b.value // 10**6)}&limit=1000")
                body, sent, recv = await self.rest_get(url)
                for k in body:
                    self.add(parse_rest_kline(s, k, recv))
                    self.c.backfilled_klines += 1
            except SourceUnavailable as e:
                self.errors.append(str(e)); self.request_stop("source_unavailable"); return
            except Exception as e:
                self.c.rest_errors += 1
                self.store.log("_gaps.jsonl", {"time": str(utcnow()), "reason": "kline_backfill_failed", "symbol": s,
                                               "error": f"{type(e).__name__}: {e}"[:200]})
            self.beat("backfill", 5)

    async def flush_loop(self) -> None:
        nxt = time.monotonic()
        day = utcnow().strftime("%Y-%m-%d")
        while not self.stop.is_set():
            nxt += self.flush_s
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=max(0.0, nxt - time.monotonic()))
            except asyncio.TimeoutError:
                pass
            self.flush()
            today = utcnow().strftime("%Y-%m-%d")
            if today != day and self.cfg.get("compaction", True):
                res = await asyncio.to_thread(self.store.compact_closed_days, today)
                self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "compaction", "partitions": len(res)})
                day = today
            self.beat("flush", self.flush_s)

    async def watchdog(self) -> None:
        last_rescan = time.monotonic()
        while not self.stop.is_set():
            await asyncio.sleep(1)
            m = time.monotonic()
            if m - self.t0_mono >= self.duration_s:
                self.request_stop("duration"); break
            if (self.out / "STOP").exists():
                self.request_stop("stop_file"); break
            if self.store.full:
                self.request_stop("disk_quota"); break
            warm = m - self.t0_mono > 20
            for (stream, sym), h in self.health.items():
                ref = h.last if h.last is not None else self.t0_mono
                if warm and not h.stale and m - ref > h.stale_s:
                    h.stale, h.stale_events = True, h.stale_events + 1
                    self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "stale", "stream": stream,
                                                     "symbol": sym, "silent_s": round(m - ref, 1),
                                                     "never_received": h.last is None})
            for name, last in list(self.conn_last.items()):
                ws = self.ws_objs.get(name)
                if ws is not None and m - last > self.conn_silent_s:
                    self.c.forced_reconnects += 1
                    self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "connection_silent_forced_reconnect",
                                                     "ws": name, "silent_s": round(m - last, 1)})
                    self.conn_last[name] = m
                    asyncio.create_task(ws.close())
            for task, (beat, period) in self.heartbeat.items():
                if warm and m - beat > max(3 * period, 15):
                    self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "task_heartbeat_missed",
                                                     "task": task, "since_s": round(m - beat, 1)})
                    self.heartbeat[task] = (m, period)     # log once per 3 periods
            if m - last_rescan > 600:
                self.store.rescan(); last_rescan = m
            self.beat("watchdog", 1)

    async def supervise(self, name: str, factory) -> None:
        """Run a task; on crash log it and restart with backoff until stop."""
        bo = Backoff(base=1, cap=30)
        while not self.stop.is_set():
            try:
                await factory()
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.c.task_restarts[name] = self.c.task_restarts.get(name, 0) + 1
                self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "task_crashed_restarting",
                                                 "task": name, "error": f"{type(e).__name__}: {e}"[:300]})
                await asyncio.sleep(bo.next_delay())

    async def fault_drill_task(self) -> None:
        """Control-run only: force-close each WS once, inject one malformed message and one REST timeout."""
        plan = self.cfg.get("fault_drill", {"spot_close_s": 120, "fut_close_s": 180, "parse_error_s": 240,
                                            "rest_timeout_s": 300})
        t0 = time.monotonic()

        async def at(sec):
            await asyncio.sleep(max(0.0, t0 + sec - time.monotonic()))
        await at(plan["spot_close_s"])
        if (ws := self.ws_objs.get("spot")) is not None:
            self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "drill_close_ws", "ws": "spot"})
            await ws.close()
        await at(plan["fut_close_s"])
        if (ws := self.ws_objs.get("usdm")) is not None:
            self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "drill_close_ws", "ws": "usdm"})
            await ws.close()
        await at(plan["parse_error_s"])
        self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "drill_parse_error"})
        try:
            self.on_spot({"e": "kline", "k": {"x": True}}, utcnow())     # malformed on purpose
        except Exception as e:
            self.c.parse_errors["drill"] = self.c.parse_errors.get("drill", 0) + 1
            self.store.log("_gaps.jsonl", {"time": str(utcnow()), "reason": "parse_error", "ws": "drill",
                                           "error": f"{type(e).__name__}: {e}"[:200]})
        await at(plan["rest_timeout_s"])
        self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "drill_rest_timeout"})
        try:
            await self.rest_get(f"{self.ep['spot_rest']}/api/v3/time", timeout=0.001)
        except Exception as e:
            self.c.rest_errors += 1
            self.store.log("_gaps.jsonl", {"time": str(utcnow()), "reason": "rest_error drill",
                                           "error": f"{type(e).__name__}: {e}"[:200]})

    # ------------------------------------------------------------------ run
    async def run(self) -> dict:
        import aiohttp
        cfg = self.cfg
        spot = "/".join([f"{s.lower()}@kline_1m" for s in cfg["kline_symbols"]] +
                        [f"{s.lower()}@bookTicker" for s in cfg["book_symbols"]])
        fut = "/".join([f"{s.lower()}@markPrice@1s" for s in cfg["futures_symbols"]] +
                       ([f"{s.lower()}@forceOrder" for s in cfg["futures_symbols"]] if cfg.get("liquidations") else []))
        self.backfill_q = asyncio.Queue()
        started = utcnow()
        self.store.log("_health.jsonl", {"time": str(started), "event": "start", "duration_s": self.duration_s,
                                         "quota": self.store.quota, "host": platform.platform(), "pid": os.getpid()})
        self._install_signal_handlers()
        self.store.log("_health.jsonl", {"time": str(utcnow()), "event": "keep_awake", "status": keep_awake(True)})
        async with aiohttp.ClientSession() as self.session:
            clk = await self.check_clock()
            if abs(clk["median_offset_ms"]) > self.clock_tolerance_ms:
                self.errors.append(f"clock offset {clk['median_offset_ms']:.0f} ms > {self.clock_tolerance_ms} ms")
                self.request_stop("clock_skew")
                return self.summary(started, clk)
            tasks = [
                ("ws_spot", lambda: self.ws_loop("spot", self.ep["spot_ws"] + spot, self.on_spot)),
                ("ws_usdm", lambda: self.ws_loop("usdm", self.ep["fut_ws"] + fut, self.on_fut)),
                ("sampler", self.sampler_loop),
                ("clock", lambda: self.poll("clock", cfg.get("clock_poll_s", 60), self.poll_clock)),
                ("oi", lambda: self.poll("oi", cfg["oi_poll_s"], self.poll_oi)),
                ("funding", lambda: self.poll("funding", cfg.get("funding_poll_s", 300), self.poll_funding)),
                ("backfill", self.backfill_worker),
                ("flush", self.flush_loop),
                ("watchdog", self.watchdog),
            ]
            if self.fault_drill:
                tasks.append(("fault_drill", self.fault_drill_task))
            running = [asyncio.create_task(self.supervise(n, f), name=n) for n, f in tasks]
            await self.stop.wait()
            for t in running:
                t.cancel()
            await asyncio.gather(*running, return_exceptions=True)
        keep_awake(False)
        self.flush()                                    # final flush (quota reserve keeps room for it)
        compaction = []
        if cfg.get("compaction", True) and not self.store.full:
            compaction = await asyncio.to_thread(lambda: [self.store.compact(d) for d in self.store.partitions()])
        return self.summary(started, clk, compaction)

    def _install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()

        def _h(*_):
            loop.call_soon_threadsafe(self.request_stop, "signal")
        try:
            signal.signal(signal.SIGINT, _h)
            if hasattr(signal, "SIGBREAK"):
                signal.signal(signal.SIGBREAK, _h)
        except ValueError:          # not main thread (tests)
            pass

    def summary(self, started, clk, compaction=None) -> dict:
        c = self.c
        written = self.store.rows
        parsed = sum(c.parsed.values())
        return {
            "service": "recorder-v0.2", "schema_note": SCHEMA_NOTE, "started_utc": str(started),
            "finished_utc": str(utcnow()), "elapsed_s": time.monotonic() - self.t0_mono,
            "stop_reason": self.stop_reason, "errors": self.errors, "clock_check": clk,
            "clock_polls": len(self.clock),
            "clock_offset_ms_p50": float(pd.Series([x["offset_ms"] for x in self.clock]).median()) if self.clock else None,
            "rows": {"parsed": parsed, "written": written, "still_buffered": self.buffered_rows(),
                     "lost": parsed - written - self.buffered_rows(), "by_stream": c.parsed,
                     "duplicates_dropped": c.duplicates},
            "ws": {"messages": c.received, "bytes": c.ws_bytes, "reconnects": c.reconnects,
                   "forced_reconnects": c.forced_reconnects, "parse_errors": c.parse_errors},
            "rest": {"requests": c.rest_requests, "errors": c.rest_errors, "bytes": c.rest_bytes},
            "sampler": {"ticks": c.samples, "missed_ticks": c.missed_ticks},
            "klines": {"gaps": c.kline_gaps, "backfilled": c.backfilled_klines},
            "health": {f"{k[0]}:{k[1]}": {"count": h.count, "stale_events": h.stale_events, "stale_now": h.stale}
                       for k, h in self.health.items()},
            "task_restarts": c.task_restarts,
            "storage": {"used_bytes": self.store.used_bytes(), "files": self.store.files, "quota": self.store.quota,
                        "full": self.store.full},
            "compaction": compaction or [],
        }


def keep_awake(on: bool) -> str:
    """Windows: ask the OS not to sleep while this process runs (SetThreadExecutionState; released automatically when
    the process exits, no admin rights, no persistent power-setting change). Lid close / battery policies still apply."""
    if platform.system() != "Windows":
        return "not_windows"
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        prev = ctypes.windll.kernel32.SetThreadExecutionState(flags)
        return "ok" if prev else "failed"
    except Exception as e:
        return f"error {type(e).__name__}"


def os_time_sync_status() -> str:
    """Best-effort OS time sync status (never fails the run)."""
    try:
        if platform.system() == "Windows":
            cmd = ["w32tm", "/query", "/status"]
        elif platform.system() == "Darwin":
            cmd = ["sntp", "-d", "time.apple.com"]
        else:
            cmd = ["timedatectl", "show", "-p", "NTPSynchronized", "-p", "NTP"]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        return (out.stdout or out.stderr).strip()[:600]
    except Exception as e:
        return f"unavailable: {type(e).__name__}"
