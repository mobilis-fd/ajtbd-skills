"""Offline checks of the MDR-S1 smoke harness guards (no network)."""
from src.collector import smoke


def test_refuses_without_authorization(tmp_path):
    assert smoke.main(["--out", str(tmp_path / "o")]) == 6
    assert not (tmp_path / "o").exists()


def test_refuses_long_duration(tmp_path):
    assert smoke.main(["--duration", "3600", "--out", str(tmp_path / "o"), "--i-am-authorized"]) == 6


def test_refuses_non_empty_out(tmp_path):
    (tmp_path / "x").write_text("1")
    assert smoke.main(["--duration", "10", "--out", str(tmp_path), "--i-am-authorized"]) == 6


def test_counting_writer_tracks_bytes(tmp_path):
    import pandas as pd
    w = smoke.CountingWriter(tmp_path, 10 ** 9)
    rec = {"schema_version": "rec-0.1", "source": "t", "venue": "binance", "market_type": "spot", "stream": "s",
           "symbol": "BTCUSDT", "event_time": None, "local_receive_time": pd.Timestamp("2026-01-01", tz="UTC"),
           "available_time": None, "sample_time": None, "source_sequence": 1, "flags": "", "payload": "{}"}
    p = w.write([rec], 1)
    assert w.used_bytes() == p.stat().st_size and w.files == 1
