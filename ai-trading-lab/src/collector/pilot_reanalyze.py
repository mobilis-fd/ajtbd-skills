"""MDR-REMEDIATION-01 stage 1: READ-ONLY re-analysis of an existing recorder v0.2 run (24 h pilot).

Never writes into the run directory. Output goes to a separate new directory (default: <run>_reanalysis).
No network. Streams files so the 24 h pilot (48.6 M rows, 27 k files) fits in a few GB of RAM.

    python -m src.collector.pilot_reanalyze .\\data\\pilot_24h [--out .\\data\\pilot_24h_reanalysis] [--skip-content]

Sections (keys of reanalysis.json):
  A01 internal vs incoming losses        A02 markPrice seconds        A03 OI schedule
  A04 inputs for the original READINESS criteria (strict reading)      A05 message load (per s / per min)
  A06 disk peak evidence + content integrity of compaction (order-independent row digests) + file checksums
  A07 clock offset sign, method and uncertainty (interval intersection)
  manifest.csv: relative path, bytes, sha256 of every file in the run directory.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

TIME_COLS = ("event_time", "local_receive_time", "available_time", "sample_time")
NS = 10**9


def jl(run: Path, name: str) -> list[dict]:
    p = run / name
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []


def T(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def stats(a) -> dict:
    a = np.asarray(a, dtype="float64")
    a = a[~np.isnan(a)]
    if a.size == 0:
        return {"n": 0}
    return {"n": int(a.size), "mean": float(a.mean()), "p50": float(np.quantile(a, .5)), "p95": float(np.quantile(a, .95)),
            "p99": float(np.quantile(a, .99)), "max": float(a.max()), "min": float(a.min())}


def parts(run: Path, stream: str, sym: str | None = None, compacted: bool = False) -> list[Path]:
    base = run / "compacted" if compacted else run
    pat = "compact-*.parquet" if compacted else "part-*.parquet"
    s = f"symbol={sym}" if sym else "symbol=*"
    return sorted(base.glob(f"venue=*/market=*/type={stream}/date=*/{s}/{pat}"))


def to_ns(s) -> np.ndarray:
    """Timestamps (any unit/tz, strings or objects) -> int64 ns since epoch; NaT -> min int64."""
    v = pd.to_datetime(pd.Series(s), utc=True, format="mixed")
    return v.dt.tz_localize(None).to_numpy("datetime64[ns]").view("int64")


def ns_col(tbl_col) -> np.ndarray:
    return to_ns(tbl_col.to_pandas())


def read_ns(files: list[Path], col: str) -> np.ndarray:
    out = [ns_col(pq.read_table(f, columns=[col]).column(col)) for f in files]
    return np.concatenate(out) if out else np.array([], dtype="int64")


# ------------------------------------------------------------------ row digest (content integrity)
def _norm(df: pd.DataFrame) -> pd.DataFrame:
    out = {}
    for c in df.columns:
        s = df[c]
        if c in TIME_COLS:
            out[c] = to_ns(s.reset_index(drop=True))
        elif c == "source_sequence":
            out[c] = pd.to_numeric(s, errors="coerce").astype("Float64").fillna(-1).astype("float64")
        else:
            out[c] = s.astype(object).where(s.notna(), "").astype(str)
    return pd.DataFrame(out)[sorted(out)]


def digest_files(files: list[Path], batch: int = 1_000_000) -> dict:
    """Order-independent multiset digest of rows: count, sum and xor of 64-bit row hashes."""
    n, sm, xr = 0, np.uint64(0), np.uint64(0)
    for f in files:
        pf = pq.ParquetFile(f)
        for b in pf.iter_batches(batch_size=batch):
            h = pd.util.hash_pandas_object(_norm(b.to_pandas()), index=False).to_numpy(np.uint64)
            n += h.size
            with np.errstate(over="ignore"):
                sm = np.uint64(sm + h.sum(dtype=np.uint64))
            xr = np.uint64(xr ^ np.bitwise_xor.reduce(h)) if h.size else xr
    return {"rows": n, "sum": int(sm), "xor": int(xr)}


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ main analysis
def reanalyse(run: Path, out: Path, content: bool = True) -> dict:
    t_start = time.time()
    run, out = Path(run).resolve(), Path(out).resolve()
    if out == run or run in out.parents:
        raise SystemExit("REFUSED: output must be outside the run directory (read-only analysis)")
    out.mkdir(parents=True, exist_ok=True)
    summ = json.loads((run / "run_summary.json").read_text())
    health, gaps, clock = jl(run, "_health.jsonl"), jl(run, "_gaps.jsonl"), jl(run, "_clock.jsonl")
    index, comp = jl(run, "_index.jsonl"), jl(run, "_compaction.jsonl")
    ev = lambda name: [h for h in health if h["event"] == name]
    start = T(ev("start")[0]["time"])
    stop_req = T(ev("stop_requested")[0]["time"])
    finished = T(summ["finished_utc"])
    res: dict = {"run": str(run), "generated_utc": str(pd.Timestamp.now(tz="UTC")),
                 "window": {"start": str(start), "stop_requested": str(stop_req), "finished": str(finished),
                            "recording_s": (stop_req - start).total_seconds(),
                            "process_s": (finished - start).total_seconds(),
                            "after_stop_s": (finished - stop_req).total_seconds()}}
    w0, w1 = start.value, stop_req.value
    rows = summ["rows"]["by_stream"]
    spot_disc = [g for g in gaps if g.get("reason") == "ws_disconnect" and g.get("ws") == "spot"]
    conns = [h for h in health if h["event"] == "ws_connected" and h["ws"] == "spot"]

    # ================= A05 first (per-second receive counts are reused by A01)
    nsec = int(np.ceil((finished.value - w0) / NS)) + 1
    per_sec: dict[str, np.ndarray] = {}
    recv_sorted: dict[str, np.ndarray] = {}
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        r = np.sort(read_ns(parts(run, "bookTicker", sym), "local_receive_time"))
        recv_sorted[sym] = r
        idx = ((r - w0) // NS).astype("int64")
        idx = idx[(idx >= 0) & (idx < nsec)]
        per_sec[sym] = np.bincount(idx, minlength=nsec)
    rec_n = int((w1 - w0) // NS)
    agg = sum(per_sec.values())[:rec_n]
    per_min = agg[: rec_n // 60 * 60].reshape(-1, 60).sum(1)
    hours = pd.date_range(start.floor("h"), stop_req.floor("h"), freq="h")
    hourly = []
    for h0 in hours:
        a = max(0, int((h0.value - w0) // NS)); b = min(rec_n, int((h0.value + 3600 * NS - w0) // NS))
        if b <= a:
            continue
        seg = agg[a:b]
        hourly.append({"hour": str(h0), "seconds": b - a, "msgs": int(seg.sum()), "mean_per_s": float(seg.mean()),
                       "p95_per_s": float(np.quantile(seg, .95)), "p99_per_s": float(np.quantile(seg, .99)),
                       "max_per_s": int(seg.max())})
    top = np.argsort(agg)[-10:][::-1]
    res["A05_load"] = {
        "basis": "bookTicker rows per second of LOCAL RECEIVE time (spot bookTicker has no exchange event time). "
                 "Bursts right after a loop stall or reconnect are backlog, so receive-side p99/max overstate the "
                 "exchange-side send rate. Kline messages (~3/s incl. unclosed updates) are not stored and not counted.",
        "per_symbol_per_s": {s: stats(per_sec[s][:rec_n]) for s in per_sec},
        "aggregate_per_s": stats(agg),
        "aggregate_per_min_as_msgs_per_s": stats(per_min / 60.0),
        "aggregate_per_min_msgs": stats(per_min),
        "top10_seconds": [{"time": str(start + pd.Timedelta(seconds=int(i))), "msgs": int(agg[i])} for i in top],
        "share_of_seconds_above": {str(k): float((agg > k).mean()) for k in (300, 600, 1000, 1500, 3000)},
        "hourly": hourly,
    }

    # ================= A01 internal vs incoming
    kl_rows = rows.get("kline_1m", 0)
    kl_backfilled = summ["klines"]["backfilled"]
    spot_msgs = summ["ws"]["messages"]["spot"]
    usdm_msgs = summ["ws"]["messages"]["usdm"]
    file_rows = defaultdict(int)
    for f in run.glob("venue=*/market=*/type=*/date=*/symbol=*/part-*.parquet"):
        file_rows[next(p for p in f.parts if p.startswith("type=")).split("=", 1)[1]] += pq.ParquetFile(f).metadata.num_rows
    # outage windows on the spot socket: last receive before the disconnect .. first receive after it (any symbol)
    allr = np.sort(np.concatenate(list(recv_sorted.values())))
    outages, est_lost = [], 0.0
    for g in spot_disc:
        t = T(g["time"]).value
        i = np.searchsorted(allr, t)
        prev = allr[i - 1] if i > 0 else w0
        nxt = allr[i] if i < allr.size else w1
        sil = (nxt - prev) / NS
        a = max(0, int((prev - w0) // NS) - 60); b = max(a + 1, int((prev - w0) // NS))
        rate = float(agg[a:b].mean()) if b <= agg.size else float("nan")
        est_lost += rate * sil
        outages.append({"disconnect": g["time"], "last_recv_before": str(pd.Timestamp(prev, tz="UTC")),
                        "first_recv_after": str(pd.Timestamp(nxt, tz="UTC")), "silence_s": sil,
                        "rate_60s_before_per_s": rate, "est_bookTicker_updates_not_received": rate * sil})
    sil_arr = np.array([o["silence_s"] for o in outages]) if outages else np.array([])
    win = [(pd.Timestamp(o["last_recv_before"]).value, pd.Timestamp(o["first_recv_after"]).value) for o in outages]

    def in_outage(t_ns: int, pad_s: float = 0.0) -> bool:
        return any(a - pad_s * NS <= t_ns <= b + pad_s * NS for a, b in win)

    # 1 s samples: missed_tick = internal (sampler late); missing = quote older than 5 s -> incoming if inside an outage
    smp = {}
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        fs = parts(run, "bookTicker_1s", sym)
        tb = pd.concat([pq.read_table(f, columns=["sample_time", "flags"]).to_pandas() for f in fs], ignore_index=True)
        st = to_ns(tb.sample_time)
        fl = tb["flags"].astype(str).to_numpy()
        miss = st[fl == "missing"]
        inc = int(sum(in_outage(int(x), 5.0) for x in miss))
        grid = np.arange(st.min(), st.max() + 1, NS)
        smp[sym] = {"rows": int(st.size), "grid_seconds_first_to_last": int(grid.size),
                    "absent_grid_seconds": int(np.setdiff1d(grid, st).size), "duplicate_sample_times": int(st.size - np.unique(st).size),
                    "missed_tick_internal": int((fl == "missed_tick").sum()),
                    "missing_total": int(miss.size), "missing_inside_spot_outage_incoming": inc,
                    "missing_outside_outage_internal_or_unknown": int(miss.size - inc),
                    "ok": int((fl == "ok").sum())}
    # kline gaps: incoming if a spot disconnect happened inside the gap; remaining bars after backfill
    kg = [g for g in gaps if g.get("reason") == "kline_gap"]
    disc_ns = np.array(sorted(T(g["time"]).value for g in spot_disc))
    kg_inc = 0
    for g in kg:
        a = T(g["from_open"]).value + 60 * NS; b = T(g["time"]).value
        kg_inc += int(((disc_ns >= a) & (disc_ns <= b)).any())
    bf_fail = [g for g in gaps if g.get("reason") == "kline_backfill_failed"]
    res["A01_losses"] = {
        "internal_pipeline": {
            "rows_parsed": summ["rows"]["parsed"], "rows_written": summ["rows"]["written"],
            "rows_lost_parsed_minus_written": summ["rows"]["lost"], "duplicates_dropped": summ["rows"]["duplicates_dropped"],
            "parse_errors": summ["ws"]["parse_errors"], "index_rows": sum(i["rows"] for i in index),
            "rows_in_raw_files_by_stream": dict(file_rows), "rows_counter_by_stream": rows,
            "raw_files_equal_counters": all(file_rows.get(k, 0) == v for k, v in rows.items()),
        },
        "message_accounting": {
            "usdm_messages": usdm_msgs, "usdm_rows_markPrice_plus_forceOrder": rows.get("markPrice", 0) + rows.get("forceOrder", 0),
            "spot_messages": spot_msgs, "spot_bookTicker_rows": rows.get("bookTicker", 0),
            "spot_closed_kline_rows_from_ws": kl_rows - kl_backfilled,
            "spot_messages_not_stored_by_design_unclosed_kline_updates": spot_msgs - rows.get("bookTicker", 0) - (kl_rows - kl_backfilled),
            "note": "Unclosed kline updates (k.x=false) are dropped by design (only closed 1m bars are stored); "
                    "their count is not separately logged, so this residual is inferred, not measured.",
        },
        "incoming_spot_outages": {"count": len(outages), "silence_s": stats(sil_arr), "silence_total_s": float(sil_arr.sum()),
                                  "est_bookTicker_updates_not_received": est_lost,
                                  "est_share_of_received": est_lost / max(1, rows.get("bookTicker", 1)),
                                  "longest10": sorted(outages, key=lambda o: -o["silence_s"])[:10]},
        "bookTicker_1s": smp,
        "kline": {"gaps_logged": len(kg), "gaps_with_spot_disconnect_inside": kg_inc, "gaps_without_disconnect": len(kg) - kg_inc,
                  "backfilled_bars": kl_backfilled, "backfill_failures": len(bf_fail),
                  "backfill_failure_symbols": pd.Series([g["symbol"] for g in bf_fail]).value_counts().to_dict() if bf_fail else {}},
        "rest_errors": pd.Series([g["reason"] for g in gaps if str(g.get("reason", "")).startswith("rest_error")]).value_counts().to_dict(),
        "rest_errors_hourly": pd.Series([T(g["time"]).floor("h").strftime("%m-%d %H") for g in gaps
                                         if str(g.get("reason", "")).startswith("rest_error")]).value_counts().sort_index().to_dict(),
    }

    # ================= A02 markPrice seconds
    mp = {}
    s0, s1 = int(np.ceil(w0 / NS)), int(w1 // NS)          # whole seconds inside the recording window
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        e = np.sort(read_ns(parts(run, "markPrice", sym), "event_time"))
        secs = np.unique(e // NS)
        inwin = secs[(secs >= s0) & (secs < s1)]
        expected = s1 - s0
        missing = np.setdiff1d(np.arange(s0, s1), inwin)
        mp[sym] = {"events": int(e.size), "distinct_event_seconds": int(secs.size),
                   "first_event": str(pd.Timestamp(int(e[0]), tz="UTC")), "last_event": str(pd.Timestamp(int(e[-1]), tz="UTC")),
                   "old_formula_share": 1 - secs.size / ((finished.value - w0) / NS),
                   "recording_window_seconds": int(expected), "seconds_with_event_in_window": int(inwin.size),
                   "missing_seconds_in_window": int(missing.size), "missing_share_in_window": missing.size / expected,
                   "missing_seconds_list_first20": [str(pd.Timestamp(int(x) * NS, tz="UTC")) for x in missing[:20]],
                   "events_after_stop_requested": int((e >= w1).sum())}
    res["A02_markPrice_seconds"] = {
        "explanation": "pilot_analyze used share = 1 - distinct_seconds / (finished - start), i.e. the denominator "
                       "included the ~312 s of shutdown/compaction after stop_requested when nothing is recorded.",
        "per_symbol": mp}

    # ================= A03 OI schedule
    oi_err = [T(g["time"]) for g in gaps if g.get("reason") == "rest_error oi"]
    oi = {}
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        fs = parts(run, "openInterest", sym)
        d = pd.concat([pq.read_table(f, columns=["local_receive_time", "event_time", "payload"]).to_pandas() for f in fs],
                      ignore_index=True)
        d["sent"] = pd.to_datetime(d.payload.map(lambda x: json.loads(x).get("request_sent_time")), utc=True, format="mixed")
        d["recv"] = pd.to_datetime(d.local_receive_time, utc=True)
        oi[sym] = d.sort_values("sent").reset_index(drop=True)
    first = min(v.sent.iloc[0] for v in oi.values())
    period = 300
    n_slots = int(np.floor((stop_req - first).total_seconds() / period)) + 1
    slots = [first + pd.Timedelta(seconds=k * period) for k in range(n_slots)]
    per = {}
    for sym, d in oi.items():
        k = np.floor((d.sent - first).dt.total_seconds() / period).astype(int)
        filled = set(k.tolist())
        per[sym] = {"polls": int(len(d)), "slots_filled": len(filled), "duplicate_slot_polls": int(len(d) - len(filled)),
                    "response_minus_slot_s": stats(((d.recv - first).dt.total_seconds() - k * period).to_numpy()),
                    "rtt_s": stats((d.recv - d.sent).dt.total_seconds().to_numpy()),
                    "exchange_time_minus_slot_s": stats(((pd.to_datetime(d.event_time, utc=True) - first).dt.total_seconds()
                                                         - k * period).to_numpy())}
    err_slots = sorted({int(np.floor((t - first).total_seconds() / period)) for t in oi_err})
    res["A03_open_interest"] = {
        "period_s": period, "first_poll_sent": str(first), "last_slot_before_stop": str(slots[-1]),
        "expected_slots_in_recording_window": n_slots,
        "old_formula_expected": int(res["window"]["process_s"] // period) + 1,
        "old_formula_note": "pilot_analyze: int((finished - start) // 300) + 1 -> includes the shutdown tail and the +1",
        "rest_error_oi_events": len(oi_err), "slots_with_oi_error": len(err_slots),
        "per_symbol": per,
        "note": "poll_oi requests BTC, ETH, SOL sequentially; an exception on one aborts the rest of that cycle, so a "
                "timeout on BTC costs all three symbols that slot. There is no retry, so every error = one lost slot.",
    }

    # ================= A04 inputs for original criteria (strict)
    kl = {}
    for f_sym in sorted({p.parent.name.split("=", 1)[1] for p in parts(run, "kline_1m")}):
        o = np.unique(read_ns(parts(run, "kline_1m", f_sym), "sample_time"))
        # bars whose close time lies inside the recording window
        lo = int(np.ceil(w0 / (60 * NS))) * 60 * NS
        hi = (w1 // (60 * NS)) * 60 * NS - 60 * NS
        exp = np.arange(lo, hi + 1, 60 * NS)
        if exp.size == 0 and o.size:          # synthetic runs: bars are not inside the wall-clock window
            exp = np.arange(o.min(), o.max() + 1, 60 * NS)
        miss = np.setdiff1d(exp, o)
        logged = 0
        for m in miss:
            logged += int(any(T(g["from_open"]).value < m < T(g["to_open"]).value for g in kg if g["symbol"] == f_sym))
        kl[f_sym] = {"expected_bars_full_minutes_in_window": int(exp.size), "present": int(np.intersect1d(exp, o).size),
                     "missing": int(miss.size), "missing_share": miss.size / exp.size if exp.size else None,
                     "missing_bars_listed_in_gaps_journal": logged,
                     "missing_list": [str(pd.Timestamp(int(x), tz="UTC")) for x in miss[:40]]}
    mp_pause = {s: v["missing_seconds_in_window"] for s, v in mp.items()}
    off_all = np.array([c["offset_ms"] for c in clock]); rtt_all = np.array([c["rtt_ms"] for c in clock])
    res["A04_criteria_inputs"] = {
        "c1_recording_s": res["window"]["recording_s"], "c1_process_s": res["window"]["process_s"],
        "c3_klines": kl, "c5_markPrice_missing_seconds": mp_pause,
        "c7_oi_expected_slots": n_slots, "c7_oi_polls": {s: v["polls"] for s, v in per.items()},
        "c9_clock_all_polls_median_ms": float(np.median(off_all)) if off_all.size else None,
        "c9_hourly_median_ms": {h: float(g.median()) for h, g in pd.Series(off_all, index=pd.to_datetime([c["time"] for c in clock], utc=True, format="mixed")).groupby(lambda t: t.strftime("%m-%d %H"))},
        "task_restarts": summ.get("task_restarts"),
    }

    # ================= A06 disk + integrity
    files = sorted(p for p in run.rglob("*") if p.is_file())
    man_rows = []
    for p in files:
        man_rows.append((p.relative_to(run).as_posix(), p.stat().st_size, sha256(p)))
    with open(out / "manifest.csv", "w", newline="") as fh:
        wr = csv.writer(fh); wr.writerow(["path", "bytes", "sha256"]); wr.writerows(man_rows)
    man = {r[0]: r for r in man_rows}
    idx_bad = [i["file"] for i in index if i["file"] not in man or man[i["file"]][2] != i["sha256"] or man[i["file"]][1] != i["bytes"]]
    cmp_bad = [c["file"] for c in comp if c.get("status") == "compacted" and
               (c["file"] not in man or man[c["file"]][2] != c["sha256"])]
    cls = defaultdict(int)
    for rel, size, _ in man_rows:
        k = ("raw_part" if "/part-" in rel else "compacted" if rel.startswith("compacted/") else
             "journal" if rel.startswith("_") else "tmp" if "/.tmp-" in rel or rel.startswith(".tmp-") else f"other:{rel}")
        cls[k] += size
    total = sum(r[1] for r in man_rows)
    after = {k: v for k, v in cls.items() if k.startswith("other:")}
    integ = []
    if content:
        for c in comp:
            if c.get("status") != "compacted":
                continue
            pdir = run / c["partition"]
            srcs = [pdir / s for s in c["sources"]]
            a = digest_files(srcs); b = digest_files([run / c["file"]])
            integ.append({"partition": c["partition"], "rows_raw": a["rows"], "rows_compacted": b["rows"],
                          "digest_equal": a == b})
    res["A06_disk_and_integrity"] = {
        "files": len(man_rows), "total_bytes_now": total, "bytes_by_class": dict(cls),
        "service_counter_used_bytes_at_end": summ["storage"]["used_bytes"], "quota_bytes": summ["storage"]["quota"],
        "files_created_after_run": after,
        "peak_evidence": "Storage never deletes or truncates files (a rejected .tmp is the only unlink, and no quota "
                         "rejection occurred: no disk_quota_reached / compaction_skipped_quota events). Every .tmp was "
                         "renamed to its final name, so the on-disk total grew monotonically and its maximum is the "
                         "end state. Disk usage over time was NOT sampled, so the transient peak of .tmp files during "
                         "the final compaction is bounded by the end state but not directly measured.",
        "peak_bound_bytes": total - sum(after.values()),
        "quota_events": [g for g in gaps if "quota" in str(g.get("reason", ""))],
        "tmp_files": [r[0] for r in man_rows if ".tmp-" in r[0]],
        "index_entries": len(index), "index_files_missing_or_changed": idx_bad[:20], "index_bad_count": len(idx_bad),
        "compaction_entries": len(comp), "compaction_files_missing_or_changed": cmp_bad,
        "content_integrity": {"checked": bool(content), "partitions": len(integ),
                              "all_equal": all(i["digest_equal"] for i in integ) if integ else None,
                              "mismatches": [i for i in integ if not i["digest_equal"]],
                              "method": "per partition: multiset of 64-bit row hashes (pandas hash_pandas_object over "
                                        "all 13 columns, times normalised to int64 ns, nulls to sentinels); count, "
                                        "sum mod 2^64 and xor compared between raw parts and the compacted file"},
    }

    # ================= A07 clock
    ct = pd.to_datetime([c["time"] for c in clock], utc=True, format="mixed")
    lo_b, hi_b = off_all - rtt_all / 2, off_all + rtt_all / 2
    def inter(mask):
        if not mask.any():
            return None
        return {"polls": int(mask.sum()), "lower_ms": float(lo_b[mask].max()), "upper_ms": float(hi_b[mask].min()),
                "consistent": bool(lo_b[mask].max() <= hi_b[mask].min()),
                "best_poll_rtt_ms": float(rtt_all[mask].min()), "best_poll_offset_ms": float(off_all[mask][rtt_all[mask].argmin()])}
    hourly_c = {}
    for h, g in pd.Series(np.arange(len(clock)), index=ct).groupby(lambda t: t.strftime("%m-%d %H")):
        m = np.zeros(len(clock), bool); m[g.to_numpy()] = True
        hourly_c[h] = inter(m)
    sync = pd.Timestamp("2026-12-03 09:56:15", tz="UTC")
    res["A07_clock"] = {
        "sign": "offset_ms = server_time - midpoint(local_send, local_recv). Positive = local clock BEHIND Binance. "
                "Corrected local time = local + offset; latency = (local_receive + offset) - event_time.",
        "bound": "If the server stamped its time between the true send and receive, |true_offset - offset| <= RTT/2. "
                 "Local send/recv stamps are taken in the event loop, so loop delays widen RTT but keep the bound valid "
                 "(the interval only gets wider), they bias the midpoint when the delay is one-sided.",
        "polls": len(clock), "all_polls": inter(np.ones(len(clock), bool)),
        "before_last_os_sync_09_56Z": inter(np.asarray(ct < sync)), "after_last_os_sync": inter(np.asarray(ct >= sync)),
        "hourly_interval": hourly_c,
        "start_check": ev("clock_check")[0] if ev("clock_check") else None,
        "note": "The OS clock may have been stepped by w32tm syncs during the run (poll 1024 s, last success 09:56Z); "
                "an inconsistent (empty) intersection means the offset was not constant over that set of polls.",
    }
    res["seconds"] = time.time() - t_start
    (out / "reanalysis.json").write_text(json.dumps(res, indent=2, default=str))
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run")
    ap.add_argument("--out", default=None)
    ap.add_argument("--skip-content", action="store_true")
    a = ap.parse_args(argv)
    run = Path(a.run)
    out = Path(a.out) if a.out else run.parent / f"{run.name}_reanalysis"
    r = reanalyse(run, out, content=not a.skip_content)
    print(json.dumps({"out": str(out), "seconds": r["seconds"], "window": r["window"],
                      "A06_content_all_equal": r["A06_disk_and_integrity"]["content_integrity"]["all_equal"],
                      "index_bad": r["A06_disk_and_integrity"]["index_bad_count"]}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
