"""Offline analysis of a recorder v0.2 run directory (pilot or control). No network. Streams the raw parts file by
file so a 24 h run fits in memory. Writes <run>/pilot_analysis.json and prints the headline + criteria table.

    python -m src.collector.pilot_analyze .\\data\\pilot_24h
"""
from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

Q = (0.5, 0.9, 0.95, 0.99)


def q(a) -> dict:
    a = np.asarray(a, dtype="float64")
    a = a[~np.isnan(a)]
    if a.size == 0:
        return {"n": 0}
    out = {f"p{int(x * 100)}": float(np.quantile(a, x)) for x in Q}
    out.update(n=int(a.size), mean=float(a.mean()), min=float(a.min()), max=float(a.max()))
    return out


def jl(run: Path, name: str) -> list[dict]:
    p = run / name
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def parts(run: Path, stream: str) -> list[Path]:
    return sorted(run.glob(f"venue=*/market=*/type={stream}/date=*/symbol=*/part-*.parquet"))


def ts(s) -> pd.Series:
    return pd.to_datetime(s, utc=True, format="mixed")


def analyse(run: Path) -> dict:
    t_start = time.time()
    run = Path(run)
    summ = json.loads((run / "run_summary.json").read_text()) if (run / "run_summary.json").exists() else {}
    health, gaps, clock = jl(run, "_health.jsonl"), jl(run, "_gaps.jsonl"), jl(run, "_clock.jsonl")
    index, comp = jl(run, "_index.jsonl"), jl(run, "_compaction.jsonl")
    start = pd.Timestamp(next((h["time"] for h in health if h["event"] == "start"), summ.get("started_utc")))
    stop = pd.Timestamp(summ.get("finished_utc") or health[-1]["time"])
    dur = (stop - start).total_seconds()
    # midpoint offset error is up to RTT/2: judge the clock on low-RTT polls (fallback: all polls)
    good = [c for c in clock if c["rtt_ms"] < 300] or clock
    off = float(np.median([c["offset_ms"] for c in good])) if good else 0.0
    out: dict = {"run": str(run), "start": str(start), "stop": str(stop), "duration_s": dur,
                 "stop_reason": summ.get("stop_reason"), "errors": summ.get("errors"), "rows": summ.get("rows")}

    # ---------------- clock
    out["clock"] = {"polls": len(clock), "offset_ms": q([c["offset_ms"] for c in clock]),
                    "rtt_ms": q([c["rtt_ms"] for c in clock]),
                    "low_rtt_polls": len([c for c in clock if c["rtt_ms"] < 300]),
                    "offset_ms_low_rtt": q([c["offset_ms"] for c in clock if c["rtt_ms"] < 300]),
                    "median_used_for_corrections_ms": off,
                    "skew_events": sum(h["event"] == "clock_skew" for h in health),
                    "start_check": next((h for h in health if h["event"] == "clock_check"), None)}

    # ---------------- bookTicker raw (streamed)
    spreads, crossed, nonincr, counts = defaultdict(list), defaultdict(int), defaultdict(int), defaultdict(int)
    last_u: dict = {}
    for f in parts(run, "bookTicker"):
        df = pd.read_parquet(f, columns=["symbol", "payload", "source_sequence"])
        sym = df.symbol.iloc[0]
        p = df.payload.map(json.loads)
        b = p.map(lambda d: float(d["b"])).to_numpy()
        a = p.map(lambda d: float(d["a"])).to_numpy()
        sp = 1e4 * (a - b) / ((a + b) / 2)
        spreads[sym].append(sp.astype("float32"))
        crossed[sym] += int((a <= b).sum())
        u = df.source_sequence.astype("float64").to_numpy()
        if sym in last_u and u.size:
            nonincr[sym] += int(u[0] <= last_u[sym])
        nonincr[sym] += int((np.diff(u) <= 0).sum())
        if u.size:
            last_u[sym] = u[-1]
        counts[sym] += len(df)
    out["bookTicker_raw"] = {s: {"updates": counts[s], "updates_per_s": counts[s] / dur if dur else None,
                                 "spread_bps": q(np.concatenate(spreads[s])), "crossed_or_locked": crossed[s],
                                 "update_id_non_increasing": nonincr[s]} for s in counts}

    # ---------------- 1 s samples
    smp = {}
    for s in sorted({f.parent.name.split("=", 1)[1] for f in parts(run, "bookTicker_1s")}):
        fs = [f for f in parts(run, "bookTicker_1s") if f.parent.name == f"symbol={s}"]
        df = pd.concat([pd.read_parquet(f, columns=["sample_time", "flags", "payload"]) for f in fs], ignore_index=True)
        t = ts(df.sample_time)
        d = t.sort_values().diff().dt.total_seconds().dropna()
        ok = df[df["flags"] == "ok"]
        sp = ok.payload.map(lambda x: json.loads(x).get("spread_bps"))
        age = ok.payload.map(lambda x: json.loads(x).get("quote_age_s"))
        exp = int(dur)
        smp[s] = {"samples": len(df), "expected_approx": exp, "status": df["flags"].value_counts().to_dict(),
                  "missing_or_missed_share": float((df["flags"] != "ok").mean()),
                  "grid_step_exact_1s_share": float((d == 1.0).mean()) if len(d) else None,
                  "duplicate_sample_times": int(t.duplicated().sum()),
                  "spread_bps_time_weighted": q(sp), "quote_age_s": q(age)}
    out["bookTicker_1s"] = smp

    # ---------------- klines
    kl = {}
    for s in sorted({f.parent.name.split("=", 1)[1] for f in parts(run, "kline_1m")}):
        fs = [f for f in parts(run, "kline_1m") if f.parent.name == f"symbol={s}"]
        df = pd.concat([pd.read_parquet(f) for f in fs], ignore_index=True)
        op = ts(df.sample_time)
        u = op.drop_duplicates().sort_values()
        exp = int((u.max() - u.min()) / pd.Timedelta(minutes=1)) + 1 if len(u) else 0
        live = df[~df["flags"].astype(str).str.contains("rest_backfill")]
        close = ts(live.sample_time) + pd.Timedelta(minutes=1)
        kl[s] = {"bars_unique": int(len(u)), "expected_between_first_last": exp, "missing_after_backfill": exp - len(u),
                 "missing_share": (exp - len(u)) / exp if exp else None,
                 "backfilled": int(len(df) - len(live)), "duplicate_rows": int(op.duplicated().sum()),
                 "event_minus_close_ms": q((ts(live.event_time) - close).dt.total_seconds() * 1e3),
                 "recv_minus_close_ms_clock_corrected": q((ts(live.local_receive_time) - close).dt.total_seconds() * 1e3 + off)}
    out["klines"] = kl

    # ---------------- markPrice
    mp = {}
    for s in sorted({f.parent.name.split("=", 1)[1] for f in parts(run, "markPrice")}):
        fs = [f for f in parts(run, "markPrice") if f.parent.name == f"symbol={s}"]
        df = pd.concat([pd.read_parquet(f, columns=["event_time", "local_receive_time", "payload"]) for f in fs],
                       ignore_index=True)
        e = ts(df.event_time).sort_values()
        d = e.diff().dt.total_seconds().dropna()
        secs = e.dt.floor("s").nunique()
        last = json.loads(df.payload.iloc[-1])
        mp[s] = {"events": len(df), "distinct_seconds": int(secs), "seconds_without_event_share": 1 - secs / dur if dur else None,
                 "interarrival_s": q(d), "gaps_over_2s": int((d > 2).sum()), "gaps_over_60s": int((d > 60).sum()),
                 "longest_gap_s": float(d.max()) if len(d) else None, "duplicate_event_times": int(e.duplicated().sum()),
                 "latency_ms_clock_corrected": q((ts(df.local_receive_time) - ts(df.event_time)).dt.total_seconds() * 1e3 + off),
                 "last_indicative_funding": last.get("r"), "last_index_price": last.get("i")}
    out["markPrice"] = mp

    # ---------------- realized funding, OI, liquidations
    def load(stream):
        fs = parts(run, stream)
        return pd.concat([pd.read_parquet(f) for f in fs], ignore_index=True) if fs else pd.DataFrame()
    fr = load("fundingRealized")
    if not fr.empty:
        fr["lag_s"] = (ts(fr.available_time) - ts(fr.event_time)).dt.total_seconds()
        out["fundingRealized"] = [{"symbol": r.symbol, "funding_time": str(r.event_time), "flags": r.flags,
                                   "rate": json.loads(r.payload)["fundingRate"], "available_minus_event_s": r.lag_s}
                                  for r in fr.sort_values(["symbol", "event_time"]).itertuples()]
    oi = load("openInterest")
    out["openInterest"] = {s: {"polls": int(len(g)), "expected": int(dur // 300) + 1}
                           for s, g in oi.groupby("symbol")} if not oi.empty else {}
    fo = load("forceOrder")
    out["forceOrder"] = {"events_by_symbol": fo.symbol.value_counts().to_dict() if not fo.empty else {},
                         "note": "Binance pushes at most the latest liquidation per symbol per second: incomplete"}

    # ---------------- reconnects, stale, tasks
    conns = [h for h in health if h["event"] == "ws_connected"]
    rec = []
    for g in (g for g in gaps if g.get("reason") == "ws_disconnect"):
        t = pd.Timestamp(g["time"])
        nxt = next((pd.Timestamp(c["time"]) for c in conns if c["ws"] == g["ws"] and pd.Timestamp(c["time"]) > t), None)
        rec.append({"ws": g["ws"], "time": g["time"], "error": g.get("error"),
                    "reconnected_after_s": (nxt - t).total_seconds() if nxt is not None else None})
    out["reconnects"] = rec
    out["reconnect_max_s"] = max([r["reconnected_after_s"] or 1e9 for r in rec], default=0)
    out["health_events"] = pd.Series([h["event"] for h in health]).value_counts().to_dict()
    out["stale_events"] = [h for h in health if h["event"] in ("stale", "connection_silent_forced_reconnect",
                                                               "task_heartbeat_missed", "task_crashed_restarting")][:200]
    out["gap_reasons"] = pd.Series([g.get("reason") for g in gaps]).value_counts().to_dict() if gaps else {}

    # ---------------- storage
    files = [p for p in run.rglob("*") if p.is_file()]
    raw = [p for p in files if p.name.startswith("part-")]
    cmp = [p for p in files if p.name.startswith("compact-")]
    by = defaultdict(int)
    for p in raw:
        by[next(x for x in p.parts if x.startswith("type=")).split("=", 1)[1]] += p.stat().st_size
    out["storage"] = {"total_bytes": sum(p.stat().st_size for p in files), "files": len(files),
                      "raw_bytes": sum(p.stat().st_size for p in raw), "raw_files": len(raw),
                      "compacted_bytes": sum(p.stat().st_size for p in cmp), "compacted_files": len(cmp),
                      "raw_bytes_by_stream": dict(by), "tmp_files_left": [str(p) for p in files if p.name.startswith(".tmp-")],
                      "index_rows": sum(i["rows"] for i in index), "compaction_rows": sum(c.get("rows", 0) for c in comp),
                      "compaction_status": pd.Series([c.get("status") for c in comp]).value_counts().to_dict() if comp else {}}

    # ---------------- criteria (MARKET_DATA_PILOT_READINESS.md §4)
    st, r = out["storage"], summ.get("rows") or {}
    crit = {
        "1_stop_duration_24h": out["stop_reason"] == "duration" and abs(dur - 86400) <= 120,
        "2_no_loss": r.get("lost") == 0 and r.get("still_buffered") == 0 and st["index_rows"] == r.get("written"),
        "3_klines_missing_le_0.1pct": all((v["missing_share"] or 0) <= 0.001 for v in kl.values()) and bool(kl),
        "4_samples_missing_le_0.5pct_and_grid": all(v["missing_or_missed_share"] <= 0.005 and (v["grid_step_exact_1s_share"] or 0) > 0.999
                                                    for v in smp.values()) and bool(smp),
        "5_markprice_seconds_missing_le_0.5pct": all((v["seconds_without_event_share"] or 1) <= 0.005 for v in mp.values()) and bool(mp),
        "6_realized_funding_3_live_per_symbol_lag_le_6min": bool(out.get("fundingRealized")) and all(
            sum(1 for f in out["fundingRealized"] if f["symbol"] == s and "observed_live_poll" in f["flags"]
                and f["available_minus_event_s"] <= 360) >= 3 for s in mp),
        "7_oi_polls_ge_95pct": all(v["polls"] >= 0.95 * v["expected"] for v in out["openInterest"].values()) and bool(out["openInterest"]),
        "8_reconnects_lt_60s_no_dead_tasks": out["reconnect_max_s"] < 60 and not summ.get("task_restarts"),
        "9_clock_median_lt_500ms": abs(off) < 500,
        "10_disk_le_2GB_no_tmp_compaction_lossless": st["total_bytes"] <= 2 * 2**30 and not st["tmp_files_left"]
            and (not comp or st["compaction_rows"] == sum(c.get("rows", 0) for c in comp if c.get("status") == "compacted")),
        "11_no_403_451": not any("unavailable" in str(e) for e in (summ.get("errors") or [])),
    }
    out["criteria"] = crit
    out["analysis_seconds"] = time.time() - t_start
    (run / "pilot_analysis.json").write_text(json.dumps(out, indent=2, default=str))
    return out


if __name__ == "__main__":
    o = analyse(Path(sys.argv[1]))
    print(json.dumps({"criteria": o["criteria"], "duration_s": o["duration_s"], "stop_reason": o["stop_reason"],
                      "storage": {k: o["storage"][k] for k in ("total_bytes", "raw_bytes", "compacted_bytes", "files")},
                      "reconnects": len(o["reconnects"]), "clock_offset_p50": o["clock"]["offset_ms"].get("p50")},
                     indent=2, default=str))
