"""Recorder CLI. `smoke` connects to public Binance endpoints and therefore requires explicit authorization:
it is NOT run by this project's agents; run it on your own machine after agreeing runtime and scope."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import yaml

from src.config import ROOT

def _usage():
    """(cpu seconds, max RSS MB). `resource` is Unix-only; on Windows fall back to psutil (peak working set)."""
    try:
        import resource
        u = resource.getrusage(resource.RUSAGE_SELF)
        return u.ru_utime + u.ru_stime, u.ru_maxrss / 1024
    except ImportError:
        import psutil
        p = psutil.Process()
        ct, mi = p.cpu_times(), p.memory_info()
        return ct.user + ct.system, getattr(mi, "peak_wset", mi.rss) / 2 ** 20


DEFAULT = ROOT / "configs" / "collector_v01.yaml"


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m src.collector.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("smoke")
    s.add_argument("--duration", type=int, default=900)
    s.add_argument("--config", default=str(DEFAULT))
    s.add_argument("--out", default=str(ROOT / "data" / "recorder"))
    s.add_argument("--i-am-authorized", action="store_true",
                   help="confirm the owner approved this runtime/scope (public data only)")
    for name, hlp in (("pilot", "v0.2 recorder; > 1800 s needs --confirm-pilot (owner's separate written approval)"),
                      ("control", "v0.2 recorder short control run (<= 1800 s) with optional --fault-drill")):
        q = sub.add_parser(name, help=hlp)
        q.add_argument("--duration", type=int, required=True)
        q.add_argument("--config", default=str(ROOT / "configs" / "collector_pilot_v02.yaml"))
        q.add_argument("--out", required=True, help="new empty directory; existing data is never overwritten")
        q.add_argument("--quota-gb", type=float, default=None, help="hard disk cap (default from config, 2 GB)")
        q.add_argument("--i-am-authorized", action="store_true")
        q.add_argument("--fault-drill", action="store_true")
        q.add_argument("--allow-clock-skew", action="store_true")
        if name == "pilot":
            q.add_argument("--confirm-pilot", action="store_true",
                           help="required for runs longer than 30 min; use only after the owner's separate approval")
    a = p.parse_args(argv)
    if a.cmd in ("pilot", "control"):
        return run_v02(a)
    if not a.i_am_authorized:
        print("REFUSED: recorder runs need explicit owner authorization (--i-am-authorized). Nothing was started.")
        return 6
    if a.duration > 24 * 3600:
        print("REFUSED: duration above the 24 h pilot limit"); return 6
    cfg = yaml.safe_load(open(a.config))
    from src.collector.service_v01 import Recorder
    rec = Recorder(cfg, Path(a.out))
    t0, (c0, _) = time.time(), _usage()
    stats = asyncio.run(rec.run(a.duration))
    c1, rss1 = _usage()
    el = time.time() - t0
    stats.update(elapsed_s=el, rows_per_s=stats["rows_written"] / el if el else None,
                 bytes_on_disk=rec.w.used_bytes(), cpu_s=c1 - c0,
                 max_rss_mb=rss1,
                 bytes_per_day_extrapolated=rec.w.used_bytes() / el * 86400 if el else None)
    Path(a.out).mkdir(parents=True, exist_ok=True)
    (Path(a.out) / "smoke_report.json").write_text(json.dumps(stats, indent=2, default=str))
    print(json.dumps(stats, indent=2, default=str))
    return 0 if not stats["errors"] else 7


def run_v02(a) -> int:
    from src.collector.service import MAX_DURATION_S, Recorder
    if not a.i_am_authorized:
        print("REFUSED: needs --i-am-authorized (owner approval of public-data recording). Nothing was started.")
        return 6
    limit = 1800 if a.cmd == "control" or not getattr(a, "confirm_pilot", False) else MAX_DURATION_S
    if not (0 < a.duration <= limit):
        print(f"REFUSED: duration must be 1..{limit} s for `{a.cmd}`"
              + ("" if limit == MAX_DURATION_S else " (longer pilot needs `pilot --confirm-pilot` after owner approval)"))
        return 6
    out = Path(a.out)
    if out.exists() and any(out.iterdir()):
        print(f"REFUSED: {out} is not empty; raw data is never overwritten. Use a new directory.")
        return 6
    cfg = yaml.safe_load(open(a.config))
    quota = int((a.quota_gb if a.quota_gb is not None else cfg["disk_quota_gb"]) * 1024 ** 3)
    rec = Recorder(cfg, out, quota_bytes=quota, duration_s=a.duration, fault_drill=a.fault_drill,
                   clock_tolerance_ms=1e9 if a.allow_clock_skew else cfg.get("clock_refuse_ms", 1000))
    print(f"[{a.cmd}] recording up to {a.duration} s into {out} (quota {quota / 2**30:.2f} GiB). "
          f"Stop early: Ctrl+C or create the file {out / 'STOP'}", flush=True)
    t0, (c0, _) = time.time(), _usage()
    summary = asyncio.run(rec.run())
    c1, rss1 = _usage()
    summary["process"] = {"cpu_s": c1 - c0, "peak_rss_mb": rss1, "wall_s": time.time() - t0}
    (out / "run_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print(json.dumps({k: summary[k] for k in ("stop_reason", "errors", "rows", "ws", "sampler", "klines", "storage")},
                     indent=2, default=str))
    ok = summary["stop_reason"] in ("duration", "stop_file", "signal") and summary["rows"]["lost"] == 0
    return 0 if ok else 7


if __name__ == "__main__":
    sys.exit(main())
