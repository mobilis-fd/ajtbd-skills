"""Offline analysis of an MDR-S1 smoke directory (no network). Writes smoke_analysis.json next to smoke_report.json.

    python -m src.collector.smoke_analyze ./data/recorder_smoke
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

from src.collector.core import kline_gaps

Q = [0.5, 0.9, 0.95, 0.99]


def _q(s: pd.Series) -> dict:
    s = pd.Series(s, dtype=float).dropna()
    if s.empty:
        return {"n": 0}
    d = {f"p{int(q * 100)}": float(s.quantile(q)) for q in Q}
    d.update(n=int(len(s)), mean=float(s.mean()), min=float(s.min()), max=float(s.max()))
    return d


def _load(store: Path, stream: str) -> pd.DataFrame:
    files = sorted(store.glob(f"venue=*/market=*/type={stream}/date=*/symbol=*/part-*.parquet"))
    if not files:
        return pd.DataFrame()
    return pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)


def analyse(run_dir: Path) -> dict:
    run_dir = Path(run_dir)
    store = run_dir / "store"
    rep = json.loads((run_dir / "smoke_report.json").read_text())
    elapsed = float(rep.get("elapsed_s") or 0)
    out: dict = {"run_dir": str(run_dir), "elapsed_s": elapsed}

    clock = pd.DataFrame(rep.get("clock") or [])
    off = float(clock["offset_ms"].median()) if not clock.empty else 0.0
    out["clock"] = {"offset_ms": _q(clock["offset_ms"]) if not clock.empty else {"n": 0},
                    "rtt_ms": _q(clock["rtt_ms"]) if not clock.empty else {"n": 0},
                    "abs_median_offset_over_500ms_alert": abs(off) > 500}

    # ---------------- spreads (raw ticks = event-weighted; 1 s samples = time-weighted)
    bt = _load(store, "bookTicker")
    spreads = {}
    if not bt.empty:
        p = bt["payload"].map(json.loads)
        bt["bid"] = p.map(lambda d: float(d["b"]))
        bt["ask"] = p.map(lambda d: float(d["a"]))
        bt["bidq"] = p.map(lambda d: float(d["B"]))
        bt["askq"] = p.map(lambda d: float(d["A"]))
        bt["spread_abs"] = bt["ask"] - bt["bid"]
        bt["spread_bps"] = 1e4 * bt["spread_abs"] / ((bt["ask"] + bt["bid"]) / 2)
        for s, g in bt.groupby("symbol"):
            tick = float(g.loc[g["spread_abs"] > 0, "spread_abs"].min()) if (g["spread_abs"] > 0).any() else None
            spreads[s] = {"raw_updates": {"bps": _q(g["spread_bps"]), "abs_usd": _q(g["spread_abs"])},
                          "min_positive_spread_usd": tick,
                          "share_at_min_spread": float((g["spread_abs"] <= (tick or 0) * 1.0001).mean()) if tick else None,
                          "crossed_or_locked_quotes": int((g["spread_abs"] <= 0).sum()),
                          "updates_per_s": len(g) / elapsed if elapsed else None,
                          "top_qty_usd_median": float(((g["bidq"] * g["bid"] + g["askq"] * g["ask"]) / 2).median())}
            u = g["source_sequence"].astype("float64")
            spreads[s]["update_id_non_increasing"] = int((u.diff() <= 0).sum())
    s1 = _load(store, "bookTicker_1s")
    samp = {}
    if not s1.empty:
        p = s1["payload"].map(json.loads)
        s1["status"] = p.map(lambda d: d["status"])
        s1["spread_bps"] = p.map(lambda d: d.get("spread_bps"))
        s1["age"] = p.map(lambda d: d.get("quote_age_s"))
        for s, g in s1.groupby("symbol"):
            ok = g[g["status"] == "ok"]
            samp[s] = {"samples": int(len(g)), "missing": int((g["status"] != "ok").sum()),
                       "missing_share": float((g["status"] != "ok").mean()),
                       "spread_bps_time_weighted": _q(ok["spread_bps"]), "quote_age_s": _q(ok["age"])}
            st = pd.to_datetime(g["sample_time"], utc=True).sort_values()
            samp[s]["sample_interval_s"] = _q(st.diff().dt.total_seconds())
    out["spreads"] = {"raw": spreads, "sampled_1s": samp}

    # ---------------- klines: gaps, duplicates, close-to-publish delay
    kl = _load(store, "kline_1m")
    kq = {}
    if not kl.empty:
        kl["open"] = pd.to_datetime(kl["sample_time"], utc=True)
        kl["E"] = pd.to_datetime(kl["event_time"], utc=True)
        kl["recv"] = pd.to_datetime(kl["local_receive_time"], utc=True)
        for s, g in kl.groupby("symbol"):
            gaps = kline_gaps(list(g["open"]))
            close = g["open"] + pd.Timedelta(minutes=1)
            kq[s] = {"bars": int(len(g)), "unique_bars": int(g["open"].nunique()),
                     "duplicate_bars_stored": int(len(g) - g["open"].nunique()), "gaps": gaps,
                     "first_open": str(g["open"].min()), "last_open": str(g["open"].max()),
                     "event_minus_close_ms": _q((g["E"] - close).dt.total_seconds() * 1e3),
                     "recv_minus_close_ms_clock_corrected": _q((g["recv"] - close).dt.total_seconds() * 1e3 + off)}
    out["klines"] = kq

    # ---------------- markPrice (1 s stream): inter-arrival gaps; indicative funding seen
    mp = _load(store, "markPrice")
    mq = {}
    if not mp.empty:
        mp["E"] = pd.to_datetime(mp["event_time"], utc=True)
        p = mp["payload"].map(json.loads)
        mp["r"] = p.map(lambda d: float(d.get("r", "nan") or "nan"))
        mp["T"] = p.map(lambda d: d.get("T"))
        for s, g in mp.groupby("symbol"):
            dt = g["E"].sort_values().diff().dt.total_seconds()
            mq[s] = {"events": int(len(g)), "dup_event_time": int(g["E"].duplicated().sum()),
                     "interarrival_s": _q(dt), "gaps_over_2s": int((dt > 2).sum()),
                     "indicative_funding_rate_last": float(g["r"].iloc[-1]),
                     "next_funding_time": str(pd.Timestamp(int(g["T"].iloc[-1]), unit="ms", tz="UTC"))}
    out["mark_price_funding"] = mq

    oi = _load(store, "openInterest")
    out["open_interest"] = {s: {"polls": int(len(g)), "values": g["payload"].map(lambda x: json.loads(x)["openInterest"]).tolist()}
                            for s, g in oi.groupby("symbol")} if not oi.empty else {}

    # ---------------- latency exchange event -> local receive (clock corrected)
    lp = run_dir / "latency_samples.parquet"
    if lp.exists():
        lat = pd.read_parquet(lp)
        lat["lat_corr_ms"] = lat["lat_ms"] + off
        out["latency_ms_clock_corrected"] = {f"{e}": _q(g["lat_corr_ms"]) for e, g in lat.groupby("event")}
        out["latency_negative_share"] = float((lat["lat_corr_ms"] < 0).mean()) if len(lat) else None

    # ---------------- storage
    idx = pd.read_json(store / "_index.jsonl", lines=True) if (store / "_index.jsonl").exists() else pd.DataFrame()
    stor = {}
    if not idx.empty and elapsed:
        idx["type"] = idx["file"].str.extract(r"type=([^/\\]+)")
        by = idx.groupby("type").agg(rows=("rows", "sum"), bytes=("bytes", "sum"), files=("file", "count"))
        f = 86400 / elapsed
        tot = int(by["bytes"].sum())
        stor = {"by_stream": {k: {"rows": int(v.rows), "bytes": int(v.bytes), "files": int(v.files),
                                  "bytes_per_row": float(v.bytes / v.rows) if v.rows else None,
                                  "mb_per_day": float(v.bytes * f / 2 ** 20)} for k, v in by.iterrows()},
                "total_bytes": tot, "files": int(by["files"].sum()),
                "extrapolated_mb": {"day": tot * f / 2 ** 20, "week": tot * f * 7 / 2 ** 20,
                                    "month_30d": tot * f * 30 / 2 ** 20},
                "files_per_day_extrapolated": float(by["files"].sum() * f),
                "note": "linear extrapolation from one 15-min window; volatility and file-size effects not modelled"}
        # compacted estimate: one ZSTD Parquet per stream for the whole window (what a daily compaction would give)
        comp = {}
        tmp = run_dir / "_compaction_probe.parquet"
        for st in by.index:
            df = _load(store, st)
            df.to_parquet(tmp, index=False, compression="zstd")
            comp[st] = tmp.stat().st_size
        tmp.unlink(missing_ok=True)
        ct = sum(comp.values())
        stor["compacted"] = {"by_stream_bytes": comp, "total_bytes": ct,
                             "extrapolated_mb": {"day": ct * f / 2 ** 20, "week": ct * f * 7 / 2 ** 20,
                                                 "month_30d": ct * f * 30 / 2 ** 20}}
        t0 = time.perf_counter()
        n = sum(1 for p in store.rglob("*") if p.is_file())
        stor["v01_used_bytes_walk_ms_at_end"] = (time.perf_counter() - t0) * 1e3
        stor["files_on_disk"] = n
    out["storage"] = stor

    # ---------------- resources / network
    res = pd.DataFrame(rep.get("resources") or [])
    net = rep.get("net") or {}
    rq = {}
    if not res.empty:
        rq = {"cpu_pct_of_one_core": _q(res["cpu_pct"]), "rss_mb": _q(res["rss_mb"]),
              "system_net_recv_mb_total": float(res["sys_net_recv"].iloc[-1] / 2 ** 20),
              "system_net_sent_mb_total": float(res["sys_net_sent"].iloc[-1] / 2 ** 20)}
    if elapsed:
        app = net.get("ws_bytes", 0) + net.get("rest_bytes", 0)
        rq.update(app_payload_mb_total=app / 2 ** 20, app_payload_kbps=app * 8 / elapsed / 1e3,
                  app_payload_gb_per_day=app * 86400 / elapsed / 2 ** 30,
                  cpu_s_per_hour_est=(float(res["cpu_pct"].mean()) / 100 * 3600) if not res.empty else None)
    out["resources"] = rq
    out["net"] = net
    out["reconnects"] = rep.get("reconnects", [])
    out["errors"] = (rep.get("stats") or {}).get("errors", [])
    gp = store / "_gaps.jsonl"
    out["gap_log"] = [json.loads(l) for l in gp.read_text().splitlines()] if gp.exists() else []

    # silent-stream check: every configured WS stream must have produced rows
    cfg = rep.get("config") or {}
    expected = {"kline_1m": cfg.get("kline_symbols", []), "bookTicker": cfg.get("book_symbols", []),
                "markPrice": cfg.get("futures_symbols", [])}
    present = {"kline_1m": set(kq), "bookTicker": set(spreads), "markPrice": set(mq)}
    out["silent_streams"] = {k: sorted(set(v) - present[k]) for k, v in expected.items() if set(v) - present[k]}

    out["headline"] = {
        "silent_streams": out["silent_streams"],
        "spread_bps_raw": {s: {k: v.get(k) for k in ("p50", "p90", "p95", "p99")}
                           for s, v in ((s, d["raw_updates"]["bps"]) for s, d in spreads.items())},
        "spread_bps_1s": {s: {k: d["spread_bps_time_weighted"].get(k) for k in ("p50", "p90", "p95", "p99")}
                          for s, d in samp.items()},
        "kline_gaps": {s: len(d["gaps"]) for s, d in kq.items()},
        "reconnects": len(out["reconnects"]), "errors": out["errors"],
        "storage_mb_day_week_month": stor.get("extrapolated_mb"),
        "storage_compacted_mb_day_week_month": (stor.get("compacted") or {}).get("extrapolated_mb"),
        "cpu_pct_mean": rq.get("cpu_pct_of_one_core", {}).get("mean"), "rss_mb_max": rq.get("rss_mb", {}).get("max"),
        "app_net_gb_per_day": rq.get("app_payload_gb_per_day"),
    }
    (run_dir / "smoke_analysis.json").write_text(json.dumps(out, indent=2, default=str))
    return out


if __name__ == "__main__":
    print(json.dumps(analyse(Path(sys.argv[1]))["headline"], indent=2, default=str))
