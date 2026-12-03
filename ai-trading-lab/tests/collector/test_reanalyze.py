"""pilot_reanalyze: read-only, refuses to write into the run dir, detects content changes after compaction."""
from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pandas as pd
import pytest

from src.collector.pilot_reanalyze import reanalyse
from src.collector.service import Recorder
from tests.collector.fake_exchange import FakeExchange
from tests.collector.test_service_v02 import _no_proxy, cfg  # noqa: F401  (autouse fixture)


@pytest.fixture(scope="module")
def run_dir(tmp_path_factory):
    import os
    for v in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        os.environ.pop(v, None)
    out = tmp_path_factory.mktemp("r") / "run"
    fx = FakeExchange(spot_drop_at_s=5).start()
    rec = Recorder(cfg(), out, quota_bytes=200 * 2**20, duration_s=10, endpoints=fx.endpoints)
    s = asyncio.run(rec.run())
    (out / "run_summary.json").write_text(json.dumps(s, default=str))
    return out


def snapshot(d: Path) -> dict:
    return {p.relative_to(d).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns) for p in d.rglob("*") if p.is_file()}


def test_read_only_and_consistent(run_dir, tmp_path):
    before = snapshot(run_dir)
    r = reanalyse(run_dir, tmp_path / "out")
    assert snapshot(run_dir) == before                      # nothing written or touched in the run directory
    a6 = r["A06_disk_and_integrity"]
    assert a6["content_integrity"]["all_equal"] is True and a6["index_bad_count"] == 0
    assert r["A01_losses"]["internal_pipeline"]["raw_files_equal_counters"]
    assert r["A01_losses"]["incoming_spot_outages"]["count"] == 1
    assert (tmp_path / "out" / "manifest.csv").exists()
    with pytest.raises(SystemExit):
        reanalyse(run_dir, run_dir / "x")


def test_detects_changed_compacted_content(run_dir, tmp_path):
    cp = tmp_path / "copy"
    shutil.copytree(run_dir, cp)
    f = sorted((cp / "compacted").rglob("type=markPrice/**/compact-*.parquet"))[0]
    df = pd.read_parquet(f)
    df.loc[0, "payload"] = df.loc[0, "payload"].replace('"p":"100"', '"p":"101"')
    df.to_parquet(f, index=False)
    r = reanalyse(cp, tmp_path / "out2")
    a6 = r["A06_disk_and_integrity"]
    assert a6["content_integrity"]["all_equal"] is False and len(a6["content_integrity"]["mismatches"]) == 1
    assert a6["compaction_files_missing_or_changed"]                 # sha256 no longer matches the journal
