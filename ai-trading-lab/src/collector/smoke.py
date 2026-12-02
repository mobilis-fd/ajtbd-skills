"""Market Data Recorder smoke harness (MDR-S1). Read-only, public Binance endpoints only, no keys, no orders.

Wraps the v0.1 recorder (`service.Recorder`, `core.*`) without changing its record schema or parsers and adds what the
smoke test must measure:

* preflight probe of public REST endpoints (book depth, trades, funding, open interest) with HTTP status, latency,
  payload size and rate-limit weight headers; HTTP 403/451 or "restricted location" stops everything (CLAUDE.md rule 6);
* hard auto-stop (duration capped at 1800 s for `smoke`) and a disk cap (default 512 MB) checked by a watchdog as well as
  by the writer;
* application-level network bytes, per-message exchange-to-local latency, reconnect timeline, process CPU/RAM samples;
* a short WebSocket availability probe of depth20@100ms and aggTrade (counted, not stored);
* offline analysis of the written Parquet: spreads p50/p90/p95/p99, gaps, duplicates, timestamps, storage extrapolation.

Differences from `service.Recorder` (smoke-only subclass, the v0.1 files are untouched):
1. `poll_loop` survives REST timeouts/connection errors (v0.1 lets the task die silently, which stops the 1 s sampler,
   OI polling and clock checks);
2. the writer keeps an incremental byte counter instead of re-walking the whole tree on every write (v0.1 `used_bytes()`
   walks all files on each of ~13 writes/s, O(files^2)); the cost of the v0.1 walk is measured separately in analysis;
3. buffered rows are flushed every `--flush-s` seconds (default 60) instead of every second: v0.1 writes one Parquet file
   per stream/symbol per second, ~8.8 KB each even for a single row, i.e. >250k files and >2 GB per day from the
   1 s sampler alone, which would hit the 2 GB quota within a day. The analysis also reports a compacted estimate;
4. CPU/RAM via psutil so it also runs on Windows (`resource` is Unix-only).

Usage (owner's machine, after authorisation):
    python -m src.collector.smoke --duration 900 --out ./data/recorder_smoke --i-am-authorized
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import yaml

from src.collector.core import PartitionWriter, QuotaExceeded, assert_public_url, clock_offset, parse_open_interest
from src.collector.service_v01 import FUT_REST, FUT_WS, FUT_WS_PUBLIC, SPOT_REST, SPOT_WS, Recorder, now
from src.config import ROOT

DEFAULT_CFG = ROOT / "configs" / "collector_v01.yaml"
MAX_SMOKE_S = 1800
RESTRICTED_MARKERS = ("restricted location", "service unavailable from a restricted", "eligibility")


class SourceUnavailable(Exception):
    pass


def probe_endpoints(sym: str = "BTCUSDT") -> list[dict]:
    """GET each public endpoint once (sequentially, ~15 requests in total). Nothing is stored except metadata."""
    import urllib.error
    import urllib.request

    eps = [
        ("spot", "server_time", f"{SPOT_REST}/api/v3/time"),
        ("spot", "book_depth_L2_snapshot", f"{SPOT_REST}/api/v3/depth?symbol={sym}&limit=100"),
        ("spot", "book_top_rest", f"{SPOT_REST}/api/v3/ticker/bookTicker?symbol={sym}"),
        ("spot", "trades_recent", f"{SPOT_REST}/api/v3/trades?symbol={sym}&limit=100"),
        ("spot", "agg_trades", f"{SPOT_REST}/api/v3/aggTrades?symbol={sym}&limit=100"),
        ("spot", "klines_1m_rest_backfill", f"{SPOT_REST}/api/v3/klines?symbol={sym}&interval=1m&limit=5"),
        ("usdm", "server_time", f"{FUT_REST}/fapi/v1/time"),
        ("usdm", "book_depth_L2_snapshot", f"{FUT_REST}/fapi/v1/depth?symbol={sym}&limit=100"),
        ("usdm", "agg_trades", f"{FUT_REST}/fapi/v1/aggTrades?symbol={sym}&limit=100"),
        ("usdm", "funding_rate_history", f"{FUT_REST}/fapi/v1/fundingRate?symbol={sym}&limit=10"),
        ("usdm", "premium_index_mark_funding", f"{FUT_REST}/fapi/v1/premiumIndex?symbol={sym}"),
        ("usdm", "funding_info", f"{FUT_REST}/fapi/v1/fundingInfo"),
        ("usdm", "open_interest_now", f"{FUT_REST}/fapi/v1/openInterest?symbol={sym}"),
        ("usdm", "open_interest_hist_5m", f"{FUT_REST}/futures/data/openInterestHist?symbol={sym}&period=5m&limit=30"),
    ]
    out = []
    for market, name, url in eps:
        assert_public_url(url)
        t0 = time.time()
        row = {"market": market, "name": name, "url": url}
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "ai-trading-lab-recorder-smoke/0.1"})
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read()
                row.update(status=r.status, headers={k: v for k, v in r.headers.items()
                                                     if k.lower().startswith(("x-mbx", "x-sapi", "retry"))})
        except urllib.error.HTTPError as e:
            body = e.read()
            row.update(status=e.code, headers={k: v for k, v in e.headers.items() if k.lower().startswith("x-mbx")})
        except Exception as e:  # DNS, TLS, timeout
            body = b""
            row.update(status=None, error=f"{type(e).__name__}: {e}")
        row.update(latency_ms=round((time.time() - t0) * 1e3, 1), bytes=len(body))
        text = body[:400].decode("utf-8", "replace")
        if row.get("status") in (403, 451) or any(m in text.lower() for m in RESTRICTED_MARKERS):
            row["restricted"] = True
            row["body_head"] = text
        else:
            try:
                js = json.loads(body) if body else None
                row["shape"] = (f"list[{len(js)}]" if isinstance(js, list) else
                                f"dict keys={sorted(js)[:8]}" if isinstance(js, dict) else None)
                if name == "open_interest_hist_5m" and isinstance(js, list) and js:
                    row["first_ts"] = str(pd.Timestamp(js[0]["timestamp"], unit="ms", tz="UTC"))
                if name == "funding_rate_history" and isinstance(js, list) and js:
                    row["last_funding_time"] = str(pd.Timestamp(js[-1]["fundingTime"], unit="ms", tz="UTC"))
            except Exception:
                row["shape"] = "non-json"
        out.append(row)
        time.sleep(0.2)
    return out


class CountingWriter(PartitionWriter):
    """Same files/index/gaps as PartitionWriter; keeps the used-bytes total incrementally (see module doc, item 2)."""

    def __init__(self, root: Path, quota_bytes: int):
        super().__init__(root, quota_bytes)
        self._used = super().used_bytes()
        self.files = 0

    def used_bytes(self) -> int:
        return self._used

    def write(self, rows, part_seq):
        # the parent's quota check sees the total before this file (error of at most one small file)
        path = super().write(rows, part_seq)
        if path is not None:
            self._used += path.stat().st_size
            self.files += 1
        return path


class SmokeRecorder(Recorder):
    def __init__(self, cfg: dict, out_dir: Path, quota_bytes: int, flush_s: int = 60):
        super().__init__(cfg, out_dir)
        self.flush_s = flush_s
        self._last_flush = time.time()
        self.w = CountingWriter(out_dir, quota_bytes)
        self.net = {"ws_bytes": 0, "ws_messages": 0, "rest_bytes": 0, "rest_requests": 0, "rest_errors": 0}
        self.lat: list[tuple] = []          # (stream, symbol, local_receive_ms - event_ms)
        self.reconnect_log: list[dict] = []
        self.connect_log: list[dict] = []
        self.ws_status: dict[str, str] = {}
        self.parse_errors: list[str] = []

    async def ws_loop(self, url: str, handler):
        import websockets
        from src.collector.core import Backoff
        assert_public_url(url)
        bo = Backoff()
        tag = "usdm" if "fstream." in url else "spot"
        while not self.stop.is_set():
            try:
                t0 = time.time()
                async with websockets.connect(url, ping_interval=20, max_size=2 ** 22) as ws:
                    self.connect_log.append({"ws": tag, "time": str(now()), "handshake_ms": round((time.time() - t0) * 1e3, 1)})
                    self.ws_status[tag] = "connected"
                    bo.reset()
                    async for raw in ws:
                        recv = now()
                        self.stats["messages"] += 1
                        self.net["ws_bytes"] += len(raw)
                        self.net["ws_messages"] += 1
                        d = json.loads(raw).get("data", {})
                        ev = d.get("E")
                        if ev:
                            self.lat.append((d.get("e", "?"), d.get("s", "?"), recv.value / 1e6 - ev))
                        try:
                            handler(d, recv)
                        except Exception as e:  # v0.1: a parser error drops the whole connection; here it is counted
                            self.parse_errors.append(f"{tag} {type(e).__name__}: {e}"[:200])
                        if self.stop.is_set():
                            break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"[:300]
                self.stats["reconnects"] += 1
                self.reconnect_log.append({"ws": tag, "time": str(now()), "error": msg})
                self.w.record_gap({"time": str(now()), "reason": f"ws_disconnect {type(e).__name__}", "url": url})
                if any(c in msg for c in ("403", "451")) or any(m in msg.lower() for m in RESTRICTED_MARKERS):
                    self.ws_status[tag] = "restricted"
                    self.stats["errors"].append(f"source unavailable ({tag} ws): {msg}")
                    self.stop.set()
                    return
                self.ws_status[tag] = "reconnecting"
                await asyncio.sleep(bo.next_delay())

    async def rest_get(self, session, url: str):
        import aiohttp
        assert_public_url(url)
        sent = now()
        self.net["rest_requests"] += 1
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
            raw = await r.read()
            self.net["rest_bytes"] += len(raw)
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"_non_json": raw[:200].decode("utf-8", "replace")}
            return r.status, body, sent, now()

    async def poll_loop(self, session):
        """v0.1 poll loop body, made resilient to REST errors (each failure is logged as a gap, loop continues)."""
        syms = self.cfg["futures_symbols"]
        last_oi = 0.0
        while not self.stop.is_set():
            try:
                st, body, sent, recv = await self.rest_get(session, f"{SPOT_REST}/api/v3/time")
                if st == 200:
                    self.stats["clock"].append(clock_offset(sent, pd.Timestamp(body["serverTime"], unit="ms", tz="UTC"), recv))
                elif st in (403, 451):
                    self.stats["errors"].append(f"source unavailable HTTP {st}")
                    self.stop.set(); return
                if time.time() - last_oi >= self.cfg["oi_poll_s"]:
                    for s in syms:
                        st, body, sent, recv = await self.rest_get(session, f"{FUT_REST}/fapi/v1/openInterest?symbol={s}")
                        if st == 200:
                            self.add(parse_open_interest(body, sent, recv, None))
                        else:
                            self.net["rest_errors"] += 1
                    last_oi = time.time()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.net["rest_errors"] += 1
                self.w.record_gap({"time": str(now()), "reason": f"rest_error {type(e).__name__}: {e}"[:300]})
            for s in self.cfg["book_symbols"]:
                smp = self.sampler.sample(s, now())
                self.add({"schema_version": "rec-0.1", "source": "sampler", "venue": "binance", "market_type": "spot",
                          "stream": "bookTicker_1s", "symbol": s, "event_time": None, "local_receive_time": now(),
                          "available_time": now(), "sample_time": smp["sample_time"], "source_sequence": smp.get("update_id"),
                          "flags": smp["status"], "payload": json.dumps(smp, default=str)})
            try:
                if time.time() - self._last_flush >= self.flush_s or self.stop.is_set():
                    self.flush()
                    self._last_flush = time.time()
            except Exception as e:  # never let a write error kill sampling silently
                self.stats["errors"].append(f"flush: {type(e).__name__}: {e}")
                self.stop.set(); return
            await asyncio.sleep(1)


async def ws_probe(seconds: int = 60) -> list[dict]:
    """Availability check of depth and trade streams: count messages/bytes, store nothing."""
    import websockets
    urls = {"spot depth20@100ms + aggTrade (BTC,ETH,SOL)": SPOT_WS + "/".join(
                f"{s}@depth20@100ms/{s}@aggTrade" for s in ("btcusdt", "ethusdt", "solusdt")),
            "usdm /public depth20@100ms (BTC,ETH,SOL)": FUT_WS_PUBLIC + "/".join(
                f"{s}@depth20@100ms" for s in ("btcusdt", "ethusdt", "solusdt")),
            "usdm /market aggTrade + forceOrder (BTC,ETH,SOL)": FUT_WS + "/".join(
                f"{s}@aggTrade/{s}@forceOrder" for s in ("btcusdt", "ethusdt", "solusdt"))}
    out = []
    for name, url in urls.items():
        assert_public_url(url)
        row = {"probe": name, "seconds": seconds, "messages": 0, "bytes": 0, "by_stream": {}}
        try:
            async with websockets.connect(url, ping_interval=20, max_size=2 ** 22) as ws:
                end = time.time() + seconds
                while time.time() < end:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, end - time.time()))
                    except asyncio.TimeoutError:
                        break
                    row["messages"] += 1
                    row["bytes"] += len(raw)
                    st = json.loads(raw).get("stream", "?")
                    row["by_stream"][st] = row["by_stream"].get(st, 0) + 1
            row["status"] = "ok"
        except Exception as e:
            row["status"] = f"error {type(e).__name__}: {e}"[:300]
        out.append(row)
    return out


class ResourceSampler(threading.Thread):
    def __init__(self, out_dir: Path, quota_bytes: int, rec: SmokeRecorder, loop, every_s: float = 5.0):
        super().__init__(daemon=True)
        import psutil
        self.p = psutil.Process(os.getpid())
        self.psutil = psutil
        self.out_dir, self.quota, self.rec, self.loop, self.every = out_dir, quota_bytes, rec, loop, every_s
        self.samples: list[dict] = []
        self.halt = threading.Event()
        self.p.cpu_percent(None)
        self.net0 = psutil.net_io_counters()

    def run(self):
        while not self.halt.wait(self.every):
            mi = self.p.memory_info()
            n = self.psutil.net_io_counters()
            used = self.rec.w.used_bytes()
            self.samples.append({"t": time.time(), "cpu_pct": self.p.cpu_percent(None), "rss_mb": mi.rss / 2 ** 20,
                                 "sys_net_recv": n.bytes_recv - self.net0.bytes_recv,
                                 "sys_net_sent": n.bytes_sent - self.net0.bytes_sent, "disk_bytes": used})
            if used > self.quota:     # watchdog in addition to the writer's own check
                self.rec.stats["errors"].append(f"watchdog: disk cap {self.quota} exceeded")
                self.loop.call_soon_threadsafe(self.rec.stop.set)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m src.collector.smoke")
    ap.add_argument("--duration", type=int, default=900)
    ap.add_argument("--quota-mb", type=int, default=512)
    ap.add_argument("--flush-s", type=int, default=60)
    ap.add_argument("--probe-ws-seconds", type=int, default=60)
    ap.add_argument("--config", default=str(DEFAULT_CFG))
    ap.add_argument("--out", default=str(ROOT / "data" / "recorder_smoke"))
    ap.add_argument("--i-am-authorized", action="store_true")
    a = ap.parse_args(argv)
    if not a.i_am_authorized:
        print("REFUSED: needs --i-am-authorized (owner approval of a public-data smoke). Nothing was started.")
        return 6
    if not (0 < a.duration <= MAX_SMOKE_S):
        print(f"REFUSED: smoke duration must be 1..{MAX_SMOKE_S} s"); return 6
    out = Path(a.out)
    if out.exists() and any(out.iterdir()):
        print(f"REFUSED: {out} is not empty; use a fresh directory"); return 6
    out.mkdir(parents=True, exist_ok=True)
    cfg = yaml.safe_load(open(a.config))
    quota = a.quota_mb * 2 ** 20
    report = {"harness": "MDR-S1", "started_utc": str(now()), "duration_s_requested": a.duration, "quota_mb": a.quota_mb, "flush_s": a.flush_s,
              "host": {"platform": platform.platform(), "python": sys.version.split()[0], "cpus": os.cpu_count()},
              "config": cfg}

    print("[1/4] preflight probe of public REST endpoints ...", flush=True)
    probe = probe_endpoints()
    report["rest_probe"] = probe
    restricted = [p for p in probe if p.get("restricted")]
    if restricted or all(p.get("status") is None for p in probe):
        report["verdict"] = "SOURCE_UNAVAILABLE"
        report["note"] = "stopped before streaming (CLAUDE.md rule 6: do not bypass)"
        (out / "smoke_report.json").write_text(json.dumps(report, indent=2, default=str))
        print(json.dumps(report["rest_probe"], indent=2, default=str))
        print("STOPPED: source unavailable from this location. Report written to", out / "smoke_report.json")
        return 7

    print(f"[2/4] recording for {a.duration} s (disk cap {a.quota_mb} MB) ...", flush=True)
    rec = SmokeRecorder(cfg, out / "store", quota, a.flush_s)

    async def _run():
        sampler = ResourceSampler(out / "store", quota, rec, asyncio.get_running_loop())
        sampler.start()
        t0 = time.time()
        stats = await rec.run(a.duration)
        sampler.halt.set()
        return stats, sampler, time.time() - t0

    stats, sampler, elapsed = asyncio.run(_run())
    report.update(elapsed_s=elapsed, stats={k: v for k, v in stats.items() if k != "clock"},
                  clock=stats["clock"], net=rec.net, reconnects=rec.reconnect_log, parse_errors=rec.parse_errors[:50],
                  parse_error_count=len(rec.parse_errors), connects=rec.connect_log,
                  dedup_dropped_in_memory=rec.dedup.duplicates, files_written=rec.w.files,
                  resources=sampler.samples)
    lat = pd.DataFrame(rec.lat, columns=["event", "symbol", "lat_ms"])
    lat.to_parquet(out / "latency_samples.parquet", index=False)

    if not stats["errors"] or all("watchdog" in e or "quota" in e for e in stats["errors"]):
        print(f"[3/4] WS availability probe of depth/trades ({a.probe_ws_seconds} s per market) ...", flush=True)
        report["ws_probe"] = asyncio.run(ws_probe(a.probe_ws_seconds))
    report["finished_utc"] = str(now())
    (out / "smoke_report.json").write_text(json.dumps(report, indent=2, default=str))

    print("[4/4] analysing ...", flush=True)
    from src.collector.smoke_analyze import analyse
    summary = analyse(out)
    print(json.dumps(summary["headline"], indent=2, default=str))
    print("Done. Send back:", out / "smoke_report.json", "and", out / "smoke_analysis.json")
    return 0 if not stats["errors"] else 7


if __name__ == "__main__":
    sys.exit(main())
