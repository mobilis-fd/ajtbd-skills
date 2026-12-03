"""Synthetic tests of recorder v0.3 (separate spot ingest process) against the local load simulator. No internet."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

from src.collector.loadsim import LoadSim
from src.collector.service3 import Recorder3
from src.collector.storage3 import compact_all, disk_scan

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    for v in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(v, raising=False)


def cfg(**over):
    c = yaml.safe_load(open(ROOT / "configs" / "collector_v03.yaml"))
    c.update(flush_s=2, oi_poll_s=4, funding_poll_s=4, clock_poll_s=4, quota_reserve_mb=0.05, oi_timely_s=3)
    c.update(over)
    return c


def run(sim, out, seconds, quota=200 * 2**20, **kw):
    c = kw.pop("config", cfg())
    rec = Recorder3(c, out, quota_bytes=quota, duration_s=seconds, endpoints=sim.endpoints, **kw)
    return rec, rec.run_blocking()


def load(out: Path, stream: str) -> pd.DataFrame:
    fs = sorted(out.glob(f"venue=*/market=*/type={stream}/date=*/symbol=*/part-*.parquet"))
    return pd.concat([pq.read_table(f).to_pandas() for f in fs], ignore_index=True) if fs else pd.DataFrame()


def jl(out: Path, pattern: str) -> list[dict]:
    rows = []
    for p in sorted(out.glob(pattern)):
        rows += [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    return rows


def sim(**k):
    k.setdefault("profile", 300)
    k.setdefault("bar_s", 2)
    k.setdefault("synthetic_bars", True)
    return LoadSim(**k).start()


def test_end_to_end_no_loss_times_and_phases(tmp_path):
    fx = sim(skip_bars={2}, spot_drop_at_s=[6])
    rec, s = run(fx, tmp_path, 12)
    fx.stop()
    assert s["stop_reason"] == "duration" and s["errors"] == []
    ing = s["ingest"]
    sent = sum(fx.sent["bookTicker"].values())
    assert ing["bt_received"] == ing["written"]["bookTicker"]                 # every received update is on disk
    assert sent - 50 <= ing["bt_received"] <= sent                            # only frames in flight at the drop
    assert s["main"]["lost"] == 0 and s["main"]["still_buffered"] == 0
    assert s["ws"]["reconnects"]["spot"] == 1
    bt = load(tmp_path, "bookTicker")
    assert len(bt) == ing["bt_received"] and bt["source_sequence"].notna().all()
    assert (bt["process_time"] >= bt["local_receive_time"]).all()
    assert bt["payload"].str.startswith('{"u":').all()                        # raw data object, not re-serialised
    idx = jl(tmp_path, "_index.*.jsonl")
    assert all("persist_time" in i and len(i["sha256"]) == 64 for i in idx)
    kl = load(tmp_path, "kline_1m")
    bf = kl[kl["flags"].str.contains("rest_backfill")]
    assert len(bf) >= 9 and (bf["source"] == "binance_public_rest").all()
    assert (bf["available_time"] == bf["local_receive_time"]).all()           # real availability = REST response time
    smp = load(tmp_path, "bookTicker_1s")
    assert set(smp["flags"]) <= {"ok", "missing"} and (smp["flags"] == "missed_tick").sum() == 0
    for k in ("recording_start", "recording_end", "ingest_drained", "drained", "finished"):
        assert k in s["phase"]
    assert 11 <= s["recording_s"] <= 13.5


def test_core_profile_stores_samples_not_every_update(tmp_path):
    fx = sim(profile=500)
    _, s = run(fx, tmp_path, 8, config=cfg(bbo_mode="core"))
    fx.stop()
    assert load(tmp_path, "bookTicker").empty
    assert s["ingest"]["bt_received"] > 2000
    smp = load(tmp_path, "bookTicker_1s")
    assert len(smp) >= 3 * 6 and (smp["flags"] == "ok").mean() > 0.9


def test_slow_disk_does_not_stall_event_loop_or_sampler(tmp_path):
    fx = sim(profile=600)
    _, s = run(fx, tmp_path, 12, write_delay_s=1.5)
    fx.stop()
    assert s["loop_lag_ms"]["ingest"]["max"] < 300 and s["loop_lag_ms"]["main"]["max"] < 300
    assert s["ingest"].get("missed_ticks", 0) == 0
    assert s["ingest"]["bt_received"] == s["ingest"]["written"]["bookTicker"]


def test_queue_overflow_is_counted_and_journalled(tmp_path):
    fx = sim(profile=1500)
    _, s = run(fx, tmp_path, 8, write_delay_s=3.0, config=cfg(max_buffer_rows=800, flush_s=3))
    fx.stop()
    ing = s["ingest"]
    assert ing["dropped_overflow"] > 0
    stored = ing["written"].get("bookTicker", 0)
    assert stored + ing["dropped_overflow"] + ing.get("rows_not_written_error", 0) >= ing["bt_received"]
    gaps = jl(tmp_path, "_gaps.*.jsonl")
    assert any(g["reason"] == "queue_overflow_start" for g in gaps)


def test_rest_timeouts_retries_and_late_oi_not_used_as_slot_value(tmp_path):
    fx = sim(oi_delay_s=4.0, rest_429_first=2, retry_after_s=1)
    _, s = run(fx, tmp_path, 12)
    fx.stop()
    polls = [p for p in jl(tmp_path, "_polls.*.jsonl") if p["stream"] == "openInterest"]
    assert polls and all(p["status"] in ("failed", "late") for p in polls)
    oi = load(tmp_path, "openInterest")
    if not oi.empty:                                      # a late answer never carries the slot as its sample time
        assert oi["sample_time"].isna().all() and (oi["flags"] == "late_poll").all()
    assert s["rest"]["http_429"] == 2                    # Retry-After honoured, then succeeded
    assert s["clock_polls"] >= 3


def test_kline_backfill_retries_with_provenance(tmp_path):
    fx = sim(skip_bars={2}, klines_fail_first=2)
    _, s = run(fx, tmp_path, 14, config=cfg(backfill_max_attempts=6))
    fx.stop()
    gaps = jl(tmp_path, "_gaps.*.jsonl")
    assert sum(g["reason"] == "kline_backfill_attempt_failed" for g in gaps) >= 1
    assert any(g["reason"] == "kline_backfilled" for g in gaps)
    kl = load(tmp_path, "kline_1m")
    assert kl["flags"].str.contains("rest_backfill").sum() >= 9


def test_ingest_crash_is_restarted_and_documented(tmp_path):
    fx = sim()
    c = cfg()
    rec = Recorder3(c, tmp_path, quota_bytes=200 * 2**20, duration_s=14, endpoints=fx.endpoints)

    def killer():
        time.sleep(5)
        p = rec.ingest_proc
        if p is not None and p.is_alive():
            p.kill()                                     # abrupt: no flush of that generation's buffer
    threading.Thread(target=killer, daemon=True).start()
    s = rec.run_blocking()
    fx.stop()
    assert s["stop_reason"] == "duration" and s["ingest"]["generations"] == 2
    gaps = jl(tmp_path, "_gaps.*.jsonl")
    assert any(g["reason"] == "ingest_process_exited" for g in gaps)
    assert len(load(tmp_path, "bookTicker_1s")) > 0
    assert disk_scan(tmp_path)[2] == []                  # no temporary files left


def test_stop_file(tmp_path):
    fx = sim()

    def stopper():
        time.sleep(5)
        (tmp_path / "STOP").write_text("x")
    threading.Thread(target=stopper, daemon=True).start()
    _, s = run(fx, tmp_path, 60)
    fx.stop()
    assert s["stop_reason"] == "stop_file" and s["recording_s"] < 10


def test_quota_exhaustion_stops_without_overshoot(tmp_path):
    fx = sim(profile=1500)
    quota = 600_000
    _, s = run(fx, tmp_path, 30, quota=quota, config=cfg(flush_s=1))
    fx.stop()
    assert s["stop_reason"] == "disk_quota"
    total, _, tmp = disk_scan(tmp_path)
    assert total <= quota and tmp == []
    assert s["storage"]["quota_peak_sampled_1s"] <= quota


@pytest.mark.parametrize("knob", ["status_451", "ws_451"])
def test_451_stops_without_retry_or_bypass(tmp_path, knob):
    fx = sim(**{knob: True})
    _, s = run(fx, tmp_path, 20)
    fx.stop()
    assert s["stop_reason"] == "source_unavailable"
    assert s["recording_s"] is None or s["recording_s"] < 10
    if knob == "status_451":
        assert fx.rest["requests"] == 1                  # the first 451 ends the run, no retry


def test_streaming_compaction_lossless_by_content(tmp_path):
    fx = sim(profile=800)
    _, s = run(fx, tmp_path, 8)
    fx.stop()
    res = compact_all(tmp_path, None, verify="digest")
    assert res and all(r["status"] == "compacted" for r in res)
    raw = sum(pq.ParquetFile(f).metadata.num_rows for f in tmp_path.glob("venue=*/**/part-*.parquet"))
    cmp = sum(pq.ParquetFile(f).metadata.num_rows for f in tmp_path.glob("compacted/**/compact-*.parquet"))
    assert raw == cmp


def test_quota_above_2gib_refused(tmp_path):
    with pytest.raises(ValueError):
        Recorder3(cfg(), tmp_path, quota_bytes=2 * 2**30 + 1, duration_s=10)
