"""Spot ingest process of recorder v0.3: the high-rate spot WebSocket (bookTicker + 1m klines) isolated from futures,
REST and control tasks, which stay in the main process.

Inside this process:
* event loop: ONLY the spot WebSocket, a 50 ms loop-lag probe, a 1 s stats/health task. Per frame it takes the receive
  timestamp, slices the stream name and the raw `data` object out of the frame text (no json.loads, no re-serialising)
  and appends one tuple to a bounded deque. Unclosed kline updates are counted and dropped by design; closed bars are
  parsed (9 per minute).
* sampler thread: the 1 s grid on the monotonic clock. A thread is scheduled by the OS and gets the GIL within the
  interpreter switch interval (5 ms), so a busy event loop no longer delays the grid (v0.2 ran it as a loop task).
* writer thread: every flush_s drains the deques, builds Arrow columns and writes Parquet; the event loop never waits
  for the disk.
* bounded buffers: above `max_buffer_rows` new rows are DROPPED, counted (dropped_overflow) and logged as a gap
  episode; nothing is dropped silently.
Communication with the main process: a bounded multiprocessing.Queue (stats every 1 s, backfill requests, fatal
errors) and a stop Event. The disk quota is shared (storage3.SharedQuota).
"""
from __future__ import annotations

import asyncio
import collections
import json
import os
import threading
import time
from array import array
from pathlib import Path

import pyarrow as pa

from src.collector.core import Backoff, assert_public_url
from src.collector.storage3 import FIELDS, SCHEMA, SCHEMA_VERSION, Columns, QuotaExceeded, SharedQuota, Storage3

RESTRICTED = ("restricted location", "service unavailable from a restricted", "eligibility")
NS = 1_000_000_000
MIN = 60 * NS


def date_of(ns: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ns // NS))


def iso(ns: int | None) -> str | None:
    if ns is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ns // NS)) + f".{ns % NS:09d}Z"


class SpotIngest:
    def __init__(self, cfg: dict, out: Path, url: str, quota: SharedQuota, stop_evt, msg_q, writer_id: str,
                 bbo_mode: str = "full", flush_s: float = 60.0, max_buffer_rows: int = 1_000_000,
                 write_delay_s: float = 0.0, stale_s: float = 5.0):
        assert_public_url(url)
        self.cfg, self.out, self.url = cfg, Path(out), url
        self.quota, self.stop_evt, self.q = quota, stop_evt, msg_q
        self.store = Storage3(self.out, quota, writer_id, write_delay_s=write_delay_s)
        self.writer_id = writer_id
        self.full_bbo = bbo_mode == "full"
        self.flush_s, self.max_rows = flush_s, max_buffer_rows
        self.stale_ns = int(stale_s * NS)
        self.book_syms = list(cfg["book_symbols"])
        self.bt: collections.deque = collections.deque()       # (recv_ns, SYMBOL, data_str)
        self.gen: collections.deque = collections.deque()      # generic row dicts (closed klines, 1 s samples)
        self.latest: dict[str, tuple[int, str]] = {}
        self.last_mono: dict[str, float] = {}
        self.stale: dict[str, bool] = {s: False for s in self.book_syms}
        self.last_kline_open: dict[str, int] = {}
        self.kline_seen: set = set()          # (symbol, open): ~13 k entries per day, O(1)
        self.c = collections.Counter()
        self.dropping = False
        self.lag = array("f")
        self.sampler_late = array("f")
        self.stop_local = threading.Event()
        self.final_evt = threading.Event()
        self.fatal: str | None = None
        self.ws = None
        self.conn_last = time.monotonic()
        self.phase: dict[str, str] = {}
        self.write_errors: list[str] = []

    # ------------------------------------------------------------------ helpers
    def send(self, msg: dict, block: bool = False) -> None:
        try:
            if block:
                self.q.put(msg, timeout=5)
            else:
                self.q.put_nowait(msg)
        except Exception:
            self.c["stats_msgs_dropped"] += 1

    def buffered(self) -> int:
        return len(self.bt) + len(self.gen)

    def admit(self, now_ns: int) -> bool:
        if self.buffered() < self.max_rows:
            if self.dropping:
                self.dropping = False
                self.store.log("gaps", {"time": iso(now_ns), "reason": "queue_overflow_end",
                                        "dropped_total": self.c["dropped_overflow"]})
            return True
        self.c["dropped_overflow"] += 1
        if not self.dropping:
            self.dropping = True
            self.store.log("gaps", {"time": iso(now_ns), "reason": "queue_overflow_start", "buffered": self.buffered(),
                                    "max_buffer_rows": self.max_rows})
        return False

    # ------------------------------------------------------------------ frame handling (event loop)
    def on_frame(self, raw: str, recv: int) -> None:
        if raw.startswith('{"stream":"'):
            j = raw.find('"', 11)
            stream = raw[11:j]
            k = raw.find('"data":', j)
            data = raw[k + 7:-1] if k > 0 else None
        else:
            obj = json.loads(raw)                        # raises on malformed -> counted by caller
            stream = obj["stream"]
            data = json.dumps(obj["data"], separators=(",", ":"))
        if data is None:
            raise ValueError("frame without data")
        name, _, kind = stream.partition("@")
        if kind == "bookTicker":
            sym = name.upper()
            self.latest[sym] = (recv, data)
            m = time.monotonic()
            self.last_mono[sym] = m
            if self.stale.get(sym):
                self.stale[sym] = False
                self.store.log("health", {"time": iso(recv), "event": "recovered", "stream": "bookTicker", "symbol": sym})
            self.c["bt_received"] += 1
            if self.full_bbo and self.admit(recv):
                self.bt.append((recv, sym, data))
        elif kind.startswith("kline"):
            if '"x":true' not in data:
                self.c["kline_unclosed_dropped_by_design"] += 1
                return
            self.on_closed_kline(json.loads(data), recv, data)
        else:
            self.c["unknown_stream"] += 1

    def on_closed_kline(self, d: dict, recv: int, data: str) -> None:
        k = d["k"]
        sym, op = k["s"], int(k["t"]) * 1_000_000
        if (sym, op) in self.kline_seen:
            self.c["kline_duplicates_dropped"] += 1
            return
        self.kline_seen.add((sym, op))
        prev = self.last_kline_open.get(sym)
        if prev is not None and op - prev > MIN:
            self.c["kline_gaps"] += 1
            self.store.log("gaps", {"time": iso(recv), "reason": "kline_gap", "symbol": sym, "from_open": iso(prev),
                                    "to_open": iso(op), "missing_bars": (op - prev) // MIN - 1})
            self.send({"type": "backfill", "symbol": sym, "start_ns": prev + MIN, "end_ns": op - MIN}, block=True)
        if prev is None or op > prev:
            self.last_kline_open[sym] = op
        self.c["kline_closed"] += 1
        if self.admit(recv):
            self.gen.append({"schema_version": SCHEMA_VERSION, "source": "binance_public_ws", "venue": "binance",
                             "market_type": "spot", "stream": "kline_1m", "symbol": sym,
                             "event_time": int(d["E"]) * 1_000_000 if d.get("E") else None, "local_receive_time": recv,
                             "process_time": time.time_ns(), "available_time": recv, "sample_time": op,
                             "source_sequence": k.get("L"), "flags": "", "payload": data})

    # ------------------------------------------------------------------ event-loop tasks
    async def ws_loop(self) -> None:
        import websockets
        bo = Backoff()
        while not self.stop_local.is_set():
            try:
                t0 = time.monotonic()
                async with websockets.connect(self.url, ping_interval=20, ping_timeout=20, max_size=2 ** 22,
                                              open_timeout=15, max_queue=4096) as ws:
                    self.ws = ws
                    self.c["connects"] += 1
                    self.store.log("health", {"time": iso(time.time_ns()), "event": "ws_connected", "ws": "spot",
                                              "handshake_ms": round((time.monotonic() - t0) * 1e3, 1)})
                    bo.reset()
                    async for raw in ws:
                        recv = time.time_ns()
                        self.conn_last = time.monotonic()
                        self.c["frames"] += 1
                        self.c["bytes"] += len(raw)
                        try:
                            self.on_frame(raw if isinstance(raw, str) else raw.decode(), recv)
                        except Exception as e:
                            self.c["parse_errors"] += 1
                            if self.c["parse_errors"] <= 100:
                                self.store.log("gaps", {"time": iso(recv), "reason": "parse_error", "ws": "spot",
                                                        "error": f"{type(e).__name__}: {e}"[:200]})
                        if self.stop_local.is_set():
                            break
                if not self.stop_local.is_set():
                    raise ConnectionError(f"closed code={getattr(ws, 'close_code', None)}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"[:300]
                if self.stop_local.is_set():
                    break
                self.c["reconnects"] += 1
                self.store.log("gaps", {"time": iso(time.time_ns()), "reason": "ws_disconnect", "ws": "spot", "error": msg})
                if any(c in msg for c in (" 403", " 451")) or any(m in msg.lower() for m in RESTRICTED):
                    self.fatal = f"source_unavailable spot: {msg}"
                    self.send({"type": "fatal", "reason": "source_unavailable", "error": msg}, block=True)
                    self.stop_local.set()
                    break
            finally:
                self.ws = None
            if not self.stop_local.is_set():
                await asyncio.sleep(bo.next_delay())

    async def lag_probe(self) -> None:
        while not self.stop_local.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(0.05)
            self.lag.append((time.perf_counter() - t0 - 0.05) * 1e3)

    async def monitor(self) -> None:
        """1 s: stale/silent checks, stats to the main process, stop signal."""
        import psutil
        proc = psutil.Process()
        silent_s = self.cfg["stale"].get("connection_silent_s", 30)
        health_s = self.cfg["stale"].get("bookTicker_health_s", 10)
        warm = time.monotonic() + 20
        nlag = 0
        while not self.stop_local.is_set():
            await asyncio.sleep(1.0)
            if self.stop_evt.is_set():
                self.phase["stop_seen"] = iso(time.time_ns())
                self.stop_local.set()
                if self.ws is not None:
                    asyncio.create_task(self.ws.close())
                break
            m = time.monotonic()
            if m > warm:
                for s in self.book_syms:
                    last = self.last_mono.get(s, warm - 20)
                    if not self.stale[s] and m - last > health_s:
                        self.stale[s] = True
                        self.c["stale_events"] += 1
                        self.store.log("health", {"time": iso(time.time_ns()), "event": "stale", "stream": "bookTicker",
                                                  "symbol": s, "silent_s": round(m - last, 1)})
                if self.ws is not None and m - self.conn_last > silent_s:
                    self.c["forced_reconnects"] += 1
                    self.store.log("health", {"time": iso(time.time_ns()), "event": "connection_silent_forced_reconnect",
                                              "ws": "spot", "silent_s": round(m - self.conn_last, 1)})
                    self.conn_last = m
                    asyncio.create_task(self.ws.close())
            lag_last = list(self.lag[nlag:]); nlag = len(self.lag)
            oldest = (time.time_ns() - self.bt[0][0]) / NS if self.bt else 0.0
            self.send({"type": "stats", "writer": self.writer_id, "t": time.time(), "counters": dict(self.c),
                       "buffered": self.buffered(), "oldest_buffered_s": oldest,
                       "lag_max_ms": max(lag_last) if lag_last else None, "rss_mb": proc.memory_info().rss / 2**20,
                       "cpu_s": sum(proc.cpu_times()[:2]), "files": self.store.files, "rows_written": self.store.rows,
                       "last_kline_open": self.last_kline_open, "fatal": self.fatal})

    # ------------------------------------------------------------------ threads
    def sampler(self) -> None:
        """1 s grid on the monotonic clock (thread). Late by >= 1 s -> explicit missed_tick rows (never skipped)."""
        w0 = (time.time_ns() // NS + 1) * NS
        m0 = time.monotonic() + (w0 - time.time_ns()) / NS
        k = 0
        while not self.stop_local.is_set():
            k += 1
            due = m0 + k
            d = due - time.monotonic()
            if d > 0:
                if self.stop_local.wait(d):
                    break
            now_m = time.monotonic()
            self.sampler_late.append((now_m - due) * 1e3)
            behind = int(now_m - due)
            if behind >= 1:
                for j in range(behind):
                    st = w0 + (k + j) * NS
                    for s in self.book_syms:
                        self._sample_row(s, st, None, "missed_tick")
                self.c["missed_ticks"] += behind
                k += behind
            st = w0 + k * NS
            for s in self.book_syms:
                self._sample_row(s, st, self.latest.get(s), None)
            self.c["samples"] += 1

    def _sample_row(self, sym: str, st: int, last, forced: str | None) -> None:
        t = time.time_ns()
        if forced:
            status, p = forced, {"status": forced}
            seq = None
        elif last is None:
            status, p, seq = "missing", {"status": "missing", "quote_age_s": None}, None
        else:
            recv, data = last
            age = (st - recv) / NS
            if age > self.stale_ns / NS or age < -0.5:
                status, p, seq = "missing", {"status": "missing", "quote_age_s": age}, None
            else:
                d = json.loads(data)
                b, a = float(d["b"]), float(d["a"])
                seq = d.get("u")
                status = "ok"
                p = {"status": "ok", "quote_age_s": age, "bid": b, "ask": a, "spread_bps": 1e4 * (a - b) / ((a + b) / 2),
                     "update_id": seq, "quote_recv": iso(recv)}
        p["grid_time"] = iso(st)
        if self.admit(t):
            self.gen.append({"schema_version": SCHEMA_VERSION, "source": "sampler", "venue": "binance",
                             "market_type": "spot", "stream": "bookTicker_1s", "symbol": sym, "event_time": None,
                             "local_receive_time": t, "process_time": t, "available_time": t, "sample_time": st,
                             "source_sequence": seq, "flags": status, "payload": json.dumps(p, separators=(",", ":"))})

    def writer(self) -> None:
        """Periodic flush. The FINAL flush waits for `final_evt`, which run() sets only after the event loop and the
        sampler have stopped, so no row can be appended after the last drain (race seen on Windows: 1 row of 3021)."""
        nxt = time.monotonic() + self.flush_s
        while not self.final_evt.wait(max(0.0, nxt - time.monotonic())):
            nxt += self.flush_s
            self.flush()
        self.flush()

    def flush(self) -> None:
        """Drain both deques (exactly the rows present now) and write one Parquet file per partition."""
        nb, ng = len(self.bt), len(self.gen)
        bt = [self.bt.popleft() for _ in range(nb)]
        gen = [self.gen.popleft() for _ in range(ng)]
        proc = time.time_ns()
        groups: dict[tuple, list] = {}
        for r in bt:
            groups.setdefault(("bookTicker", r[1], date_of(r[0])), []).append(r)
        for r in gen:
            groups.setdefault((r["stream"], r["symbol"], date_of(r["local_receive_time"])), []).append(r)
        for (stream, sym, date), rows in groups.items():
            if stream == "bookTicker":
                tbl, est = self._bt_table(sym, rows, proc)
            else:
                cols = Columns()
                for r in rows:
                    cols.append(r)
                tbl, est = cols.to_table(), cols.payload_bytes + 200 * cols.n
            try:
                self.store.write_table(tbl, venue="binance", market="spot", stream=stream, date=date, symbol=sym,
                                       est_bytes=est)
                self.c[f"written_{stream}"] += tbl.num_rows
            except QuotaExceeded as e:
                self.c["rows_not_written_quota"] += tbl.num_rows
                self.fatal = f"disk_quota: {e}"
                self.send({"type": "fatal", "reason": "disk_quota", "error": str(e)}, block=True)
            except Exception as e:     # e.g. disk error: keep the process alive, account the rows
                self.c["rows_not_written_error"] += tbl.num_rows
                self.write_errors.append(f"{type(e).__name__}: {e}"[:200])
                self.store.log("gaps", {"time": iso(time.time_ns()), "reason": "write_error", "stream": stream,
                                        "symbol": sym, "rows": tbl.num_rows, "error": f"{type(e).__name__}: {e}"[:200]})

    def _bt_table(self, sym: str, rows: list, proc: int) -> tuple[pa.Table, int]:
        n = len(rows)
        recv = [r[0] for r in rows]
        data = [r[2] for r in rows]
        seq = []
        for d in data:
            if d.startswith('{"u":'):
                j = d.find(",", 5)
                try:
                    seq.append(int(d[5:j])); continue
                except ValueError:
                    pass
            seq.append(json.loads(d).get("u"))
        cols = {"schema_version": pa.array([SCHEMA_VERSION] * n), "source": pa.array(["binance_public_ws"] * n),
                "venue": pa.array(["binance"] * n), "market_type": pa.array(["spot"] * n),
                "stream": pa.array(["bookTicker"] * n), "symbol": pa.array([sym] * n),
                "event_time": pa.nulls(n, SCHEMA.field("event_time").type),
                "local_receive_time": pa.array(recv, SCHEMA.field("local_receive_time").type),
                "process_time": pa.array([proc] * n, SCHEMA.field("process_time").type),
                "available_time": pa.array(recv, SCHEMA.field("available_time").type),
                "sample_time": pa.nulls(n, SCHEMA.field("sample_time").type),
                "source_sequence": pa.array(seq, pa.int64()), "flags": pa.array(["no_event_time"] * n),
                "payload": pa.array(data, pa.string())}
        return pa.table([cols[f] for f in FIELDS], schema=SCHEMA), sum(map(len, data)) + 120 * n

    # ------------------------------------------------------------------ run
    async def main(self) -> None:
        tasks = [asyncio.create_task(self.ws_loop()), asyncio.create_task(self.lag_probe()),
                 asyncio.create_task(self.monitor())]
        while not self.stop_local.is_set():
            await asyncio.sleep(0.2)
        self.phase["loop_stopping"] = iso(time.time_ns())
        if self.ws is not None:
            try:
                await asyncio.wait_for(self.ws.close(), 3)
            except Exception:
                pass
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def run(self) -> dict:
        self.phase["start"] = iso(time.time_ns())
        th_s = threading.Thread(target=self.sampler, name="sampler", daemon=True)
        th_w = threading.Thread(target=self.writer, name="writer", daemon=True)
        th_s.start(); th_w.start()
        asyncio.run(self.main())
        self.phase["ws_closed"] = iso(time.time_ns())
        th_s.join(5)
        self.final_evt.set()                # producers have stopped: the writer's last flush drains everything
        th_w.join(600)
        self.phase["drained"] = iso(time.time_ns())
        import numpy as np
        lag = np.asarray(self.lag, dtype="float64"); late = np.asarray(self.sampler_late, dtype="float64")

        def st(a):
            return {"n": int(a.size), "p50": float(np.quantile(a, .5)), "p95": float(np.quantile(a, .95)),
                    "p99": float(np.quantile(a, .99)), "max": float(a.max())} if a.size else {"n": 0}
        res = {"writer": self.writer_id, "counters": dict(self.c), "phase": self.phase, "fatal": self.fatal,
               "loop_lag_ms": st(lag), "sampler_late_ms": st(late), "files": self.store.files,
               "rows_written": self.store.rows, "bytes_written": self.store.bytes,
               "write_s": st(np.asarray(self.store.write_s)), "still_buffered": self.buffered(),
               "last_kline_open": self.last_kline_open, "write_errors": self.write_errors[:20],
               "bbo_mode": "full" if self.full_bbo else "core"}
        (self.out / f"_ingest_summary.{self.writer_id}.json").write_text(json.dumps(res, indent=2, default=str))
        self.send({"type": "final", **res}, block=True)
        return res


def ingest_entry(cfg, out, url, quota, stop_evt, msg_q, writer_id, opts) -> None:
    """Child-process entry point (spawn-safe)."""
    try:
        SpotIngest(cfg, Path(out), url, quota, stop_evt, msg_q, writer_id, **opts).run()
    except Exception as e:
        try:
            msg_q.put({"type": "fatal", "reason": "ingest_crash", "error": f"{type(e).__name__}: {e}"[:300]}, timeout=5)
        except Exception:
            pass
        raise
