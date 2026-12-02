"""Synthetic end-to-end tests of the v0.2 pilot service against a local fake exchange (no internet)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

from src.collector.service import Recorder
from tests.collector.fake_exchange import BOOK, FakeExchange

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch):
    for v in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(v, raising=False)


def cfg(**over):
    c = yaml.safe_load(open(ROOT / "configs" / "collector_pilot_v02.yaml"))
    c.update(flush_s=1, oi_poll_s=1, funding_poll_s=1, clock_poll_s=1, quota_reserve_mb=0.05)
    c.update(over)
    return c


def run(fx, out, seconds, **kw):
    c = kw.pop("config", cfg())
    rec = Recorder(c, out, quota_bytes=kw.pop("quota", 200 * 2**20), duration_s=seconds, endpoints=fx.endpoints, **kw)
    return rec, asyncio.run(rec.run())


def load(out: Path, stream: str, compacted=False) -> pd.DataFrame:
    base = out / "compacted" if compacted else out
    pat = "compact-*.parquet" if compacted else "part-*.parquet"
    files = sorted(base.glob(f"venue=*/market=*/type={stream}/date=*/symbol=*/{pat}"))
    return pd.concat([pd.read_parquet(f) for f in files], ignore_index=True) if files else pd.DataFrame()


def jl(out: Path, name: str) -> list[dict]:
    p = out / name
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_end_to_end_no_loss_and_streams(tmp_path):
    fx = FakeExchange().start()
    rec, s = run(fx, tmp_path, 8)
    assert s["stop_reason"] == "duration" and s["errors"] == []
    assert s["rows"]["lost"] == 0 and s["rows"]["still_buffered"] == 0
    assert s["rows"]["written"] == s["rows"]["parsed"]
    bt = load(tmp_path, "bookTicker")
    for sym in BOOK:   # every quote received is on disk (allow the last in-flight batch at stop)
        assert fx.sent["bookTicker"][sym] - 30 <= (bt.symbol == sym).sum() <= fx.sent["bookTicker"][sym]
    assert not bt.duplicated(["symbol", "source_sequence"]).any()
    mp = load(tmp_path, "markPrice")
    assert set(mp.symbol) == set(BOOK) and mp.event_time.notna().all()
    assert json.loads(mp.payload.iloc[0])["i"] == "100.1"          # index price kept
    fo = load(tmp_path, "forceOrder")
    assert len(fo) > 0 and fo["flags"].str.contains("source_snapshot_latest_per_1000ms").all()
    fr = load(tmp_path, "fundingRealized")
    assert len(fr) == 9 and fr["flags"].str.contains("pre_start_history").all()
    oi = load(tmp_path, "openInterest")
    assert len(oi) >= 3 * 5
    for df in (bt, mp, fo, fr, oi):    # three timestamps on every row
        assert df.local_receive_time.notna().all() and df.available_time.notna().all()
    # compaction at stop: lossless and additive (raw parts kept)
    comp = load(tmp_path, "bookTicker", compacted=True)
    assert len(comp) == len(bt)
    assert any(r["status"] == "compacted" for r in s["compaction"])
    assert len(list(tmp_path.rglob("part-*.parquet"))) > 0
    assert not list(tmp_path.rglob(".tmp-*"))


def test_sampler_grid_independent_of_slow_rest(tmp_path):
    fx = FakeExchange(time_delay_s=0.8).start()
    rec, s = run(fx, tmp_path, 14)          # ~5 s of it is the start-up clock check (5 slow /time calls)
    smp = load(tmp_path, "bookTicker_1s")
    for sym in BOOK:
        t = pd.to_datetime(smp[smp.symbol == sym].sample_time, utc=True).sort_values()
        d = t.diff().dropna().dt.total_seconds()
        assert (d == 1.0).all(), d.value_counts()                 # exact 1 s grid, no drift, no repeats
        assert len(t) >= 7                                        # ~1 per second despite 0.8 s REST latency
    assert s["sampler"]["missed_ticks"] == 0


def test_recovery_ws_drop_parse_error_rest_error(tmp_path):
    fx = FakeExchange(spot_drop_at_s=2.5, malformed_at_s=1.5, oi_status=500).start()
    rec, s = run(fx, tmp_path, 9)
    assert s["stop_reason"] == "duration"
    assert s["ws"]["reconnects"].get("spot", 0) >= 1
    assert s["ws"]["parse_errors"].get("spot", 0) == 1
    assert s["rest"]["errors"] >= 3                     # OI 500s logged, loop kept polling
    assert s["task_restarts"] == {}
    gaps = jl(tmp_path, "_gaps.jsonl")
    assert any(g["reason"] == "ws_disconnect" and g["ws"] == "spot" for g in gaps)
    assert any(g["reason"] == "parse_error" for g in gaps)
    assert any(g["reason"].startswith("rest_error oi") for g in gaps)
    # data keeps flowing after the reconnect
    bt = load(tmp_path, "bookTicker")
    last = pd.to_datetime(bt.local_receive_time, utc=True).max()
    first_gap = pd.Timestamp(next(g["time"] for g in gaps if g["reason"] == "ws_disconnect"))
    assert last > first_gap + pd.Timedelta(seconds=2)


def test_fault_drill_closes_and_recovers(tmp_path):
    fx = FakeExchange().start()
    c = cfg(fault_drill={"spot_close_s": 2, "fut_close_s": 3, "parse_error_s": 4, "rest_timeout_s": 5})
    rec, s = run(fx, tmp_path, 9, config=c, fault_drill=True)
    h = [e["event"] for e in jl(tmp_path, "_health.jsonl")]
    assert h.count("drill_close_ws") == 2 and "drill_parse_error" in h and "drill_rest_timeout" in h
    assert s["ws"]["reconnects"].get("spot", 0) >= 1 and s["ws"]["reconnects"].get("usdm", 0) >= 1
    assert h.count("ws_connected") >= 4
    assert s["rest"]["errors"] >= 1 and s["rows"]["lost"] == 0 and s["task_restarts"] == {}


def test_kline_gap_detected_and_backfilled(tmp_path):
    fx = FakeExchange(skip_kline_index=3, kline_interval_s=0.3).start()
    rec, s = run(fx, tmp_path, 6)
    assert s["klines"]["gaps"] >= 9                    # one gap per symbol
    kl = load(tmp_path, "kline_1m")
    bf = kl[kl["flags"].str.contains("rest_backfill")]
    assert len(bf) >= 9
    for sym in kl.symbol.unique():                      # after backfill the series is continuous
        t = pd.to_datetime(kl[kl.symbol == sym].sample_time, utc=True).drop_duplicates().sort_values()
        assert (t.diff().dropna() == pd.Timedelta(minutes=1)).all()


def test_stale_stream_and_silent_connection(tmp_path):
    fx = FakeExchange(fut_silent=True).start()
    c = cfg(stale={**cfg()["stale"], "markPrice_s": 2, "connection_silent_s": 2})
    rec = Recorder(c, tmp_path, quota_bytes=2**27, duration_s=27, endpoints=fx.endpoints)
    s = asyncio.run(rec.run())
    h = jl(tmp_path, "_health.jsonl")
    stale = [e for e in h if e["event"] == "stale" and e["stream"] == "markPrice"]
    assert {e["symbol"] for e in stale} == set(BOOK) and all(e["never_received"] for e in stale)
    assert s["ws"]["forced_reconnects"] == 0          # never-connected-with-data is reported as stale, not looped


def test_live_funding_observed_time(tmp_path):
    fx = FakeExchange(new_funding_at_s=3).start()
    rec, s = run(fx, tmp_path, 7)
    fr = load(tmp_path, "fundingRealized")
    live = fr[fr["flags"].str.contains("observed_live_poll")]
    assert len(live) == 3
    assert (pd.to_datetime(live.available_time, utc=True) == pd.to_datetime(live.local_receive_time, utc=True)).all()
    pre = fr[fr["flags"].str.contains("pre_start_history")]
    assert (pd.to_datetime(pre.available_time, utc=True) - pd.to_datetime(pre.event_time, utc=True)
            == pd.Timedelta(minutes=5)).all()


def test_quota_autostop_no_overflow(tmp_path):
    fx = FakeExchange(book_interval_s=0.005).start()
    quota = 400_000
    rec, s = run(fx, tmp_path, 20, quota=quota, config=cfg(quota_reserve_mb=0.02))
    assert s["stop_reason"] == "disk_quota"
    used = sum(p.stat().st_size for p in tmp_path.rglob("*") if p.is_file())
    assert used <= quota
    assert not list(tmp_path.rglob(".tmp-*"))
    assert any(g["reason"] == "disk_quota_reached" for g in jl(tmp_path, "_gaps.jsonl"))


def test_clock_polls_persisted_and_skew_alert(tmp_path):
    fx = FakeExchange(server_time_offset_ms=800).start()
    rec, s = run(fx, tmp_path, 6)
    polls = jl(tmp_path, "_clock.jsonl")
    assert len(polls) >= 3
    # midpoint estimate: true offset lies within +-RTT/2 of the measurement (slow loopback on a busy laptop)
    assert all(abs(p["offset_ms"] - 800) <= p["rtt_ms"] / 2 + 25 for p in polls)
    alerts = [e for e in jl(tmp_path, "_health.jsonl") if e["event"] == "clock_skew"]
    assert alerts and all(abs(e["offset_ms"]) > 500 and e["rtt_ms"] < 500 for e in alerts)
    assert len(alerts) == sum(abs(p["offset_ms"]) > 500 and p["rtt_ms"] < 500 for p in polls)


def test_clock_refuses_start_above_tolerance(tmp_path):
    fx = FakeExchange(server_time_offset_ms=1500).start()
    rec, s = run(fx, tmp_path, 6)
    assert s["stop_reason"] == "clock_skew" and s["rows"]["written"] == 0


def test_pilot_analyze_on_short_run(tmp_path):
    from src.collector.pilot_analyze import analyse
    fx = FakeExchange().start()
    rec, s = run(fx, tmp_path, 8)
    (tmp_path / "run_summary.json").write_text(json.dumps(s, default=str))
    a = analyse(tmp_path)
    assert a["criteria"]["2_no_loss"] and a["criteria"]["11_no_403_451"]
    assert a["storage"]["index_rows"] == s["rows"]["written"] and not a["storage"]["tmp_files_left"]
    assert set(a["bookTicker_raw"]) == set(BOOK) and a["bookTicker_raw"]["BTCUSDT"]["spread_bps"]["p50"] > 0
    assert set(a["markPrice"]) == set(BOOK) and a["clock"]["polls"] >= 3
