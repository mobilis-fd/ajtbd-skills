"""Storage v0.2: batch writes, no overwrite, quota incl. temporary files, lossless additive compaction; CLI guards."""
import json

import pandas as pd
import pyarrow.parquet as pq
import pytest

from src.collector import cli
from src.collector.core import QuotaExceeded, record
from src.collector.storage import Storage


def rows(n, sym="BTCUSDT", day="2026-12-01"):
    t = pd.Timestamp(f"{day} 10:00", tz="UTC")
    return [record("bookTicker", "spot", sym, t + pd.Timedelta(milliseconds=i), {"u": i, "b": "1", "a": "2"}, seq=i)
            for i in range(n)]


def test_batches_never_overwrite_and_index(tmp_path):
    st = Storage(tmp_path, 10**9, reserve_bytes=0)
    p1, p2 = st.write_batch(rows(10)), st.write_batch(rows(5))
    assert p1 != p2 and p1.exists() and p2.exists()
    idx = [json.loads(x) for x in (tmp_path / "_index.jsonl").read_text().splitlines()]
    assert [i["rows"] for i in idx] == [10, 5] and all(len(i["sha256"]) == 64 for i in idx)
    st.seq = 0                                   # simulate a sequence collision
    with pytest.raises(FileExistsError):
        st.write_batch(rows(1))


def test_quota_counts_tmp_and_reserve(tmp_path):
    st = Storage(tmp_path, 12_000, reserve_bytes=3_000)
    with pytest.raises(QuotaExceeded):
        for _ in range(100):
            st.write_batch(rows(50))
    on_disk = sum(p.stat().st_size for p in tmp_path.rglob("*") if p.is_file())
    assert on_disk <= 12_000 and st.full and not list(tmp_path.rglob(".tmp-*"))
    assert abs(st.used_bytes() - on_disk) == 0


def test_compaction_lossless_additive_idempotent(tmp_path):
    st = Storage(tmp_path, 10**9, reserve_bytes=0)
    for k in range(4):
        st.write_batch(rows(25))
    parts = sorted(tmp_path.rglob("part-*.parquet"))
    before = {p: p.read_bytes() for p in parts}
    res = st.compact_closed_days("2026-12-02")
    assert res[0]["status"] == "compacted" and res[0]["rows"] == 100
    comp = list((tmp_path / "compacted").rglob("compact-*.parquet"))
    assert len(comp) == 1 and pq.ParquetFile(comp[0]).metadata.num_rows == 100
    assert {p: p.read_bytes() for p in parts} == before            # sources untouched
    assert st.compact_closed_days("2026-12-02")[0]["status"] == "already_compacted"
    assert st.compact_closed_days("2026-12-01") == []                  # open day is not compacted


def test_compaction_skipped_when_quota_too_small(tmp_path):
    st = Storage(tmp_path, 10**9, reserve_bytes=0)
    st.write_batch(rows(200))
    st.quota = st.used_bytes() + 100                                    # no room for a compacted copy
    assert st.compact_closed_days("2026-12-02")[0]["status"] == "skipped_quota"
    assert not list((tmp_path / "compacted").rglob("*.parquet"))


@pytest.mark.parametrize("argv", [
    ["control", "--duration", "60", "--out", "X"],                                        # not authorized
    ["control", "--duration", "3600", "--out", "X", "--i-am-authorized"],                 # control > 30 min
    ["pilot", "--duration", "86400", "--out", "X", "--i-am-authorized"],                  # pilot without confirm
    ["pilot", "--duration", "90000", "--out", "X", "--i-am-authorized", "--confirm-pilot"],   # > 24 h
])
def test_cli_guards(tmp_path, argv):
    argv = [a if a != "X" else str(tmp_path / "o") for a in argv]
    assert cli.main(argv) == 6 and not (tmp_path / "o").exists()


def test_cli_refuses_non_empty_out(tmp_path):
    (tmp_path / "keep.txt").write_text("raw")
    assert cli.main(["control", "--duration", "60", "--out", str(tmp_path), "--i-am-authorized"]) == 6
    assert (tmp_path / "keep.txt").read_text() == "raw"
