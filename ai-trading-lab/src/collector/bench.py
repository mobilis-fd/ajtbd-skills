"""Offline load bench for the recorder: same reproducible scenarios against the old (v0.2) and new (v0.3) services.

Everything runs on 127.0.0.1: a load simulator process (src.collector.loadsim), the recorder under test in its own
process (`bench child`), and this orchestrator, which samples CPU per process and thread, RSS and disk usage from the
outside so the measurement does not compete for the recorder's GIL.

    python -m src.collector.bench run --impl old --profile 600 --duration 180 --out .\\bench\\old_600
    python -m src.collector.bench run --impl new --bbo full --profile 600:60,3000:5 --duration 180 --out ...
    python -m src.collector.bench matrix --out .\\bench --duration 180          (all levels, both impls)

Scenario extras (both impls): --prefill-files 27000 (directory with 27 k files, as after the 24 h pilot),
--rescan-every 60 (old: the watchdog's synchronous Storage.rescan, called more often than its 600 s to fit the run),
--compact-at 90 (old: the midnight compaction path, asyncio.to_thread(compact_closed_days); new: streaming compaction).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]


# ======================================================================== child (runs the recorder under test)
class LagProbe:
    """Event-loop lag: a task sleeps `step` and records how late it woke up."""

    def __init__(self, step: float = 0.05):
        self.step, self.lag_ms, self.t = step, [], []

    async def run(self, stop: asyncio.Event):
        while not stop.is_set():
            t0 = time.perf_counter()
            await asyncio.sleep(self.step)
            self.lag_ms.append((time.perf_counter() - t0 - self.step) * 1e3)
            self.t.append(time.time())


class OrderedDeduper:
    """O(1) FIFO eviction (OrderedDict.popitem(last=False)); v0.2's Deduper pops via next(iter(dict)), which scans the
    deleted-entry prefix of the dict and becomes O(n) once the 500 k window is full."""

    def __init__(self, maxlen: int):
        from collections import OrderedDict
        self.seen, self.maxlen, self.duplicates = OrderedDict(), maxlen, 0

    def is_new(self, key) -> bool:
        if key in self.seen:
            self.duplicates += 1
            return False
        self.seen[key] = None
        if len(self.seen) > self.maxlen:
            self.seen.popitem(last=False)
        return True


def lag_stats(a) -> dict:
    a = np.asarray(a, dtype="float64")
    if a.size == 0:
        return {"n": 0}
    return {"n": int(a.size), "p50": float(np.quantile(a, .5)), "p95": float(np.quantile(a, .95)),
            "p99": float(np.quantile(a, .99)), "max": float(a.max()), "over_1s": int((a > 1000).sum())}


def prefill(out: Path, n: int) -> None:
    d = out / "prefill_27k"
    for i in range(n):
        sub = d / f"d{i // 1000:03d}"
        if i % 1000 == 0:
            sub.mkdir(parents=True, exist_ok=True)
        (sub / f"f{i:06d}.bin").write_bytes(b"x" * 512)


def child(a) -> int:
    import yaml
    sim = json.loads(Path(a.sim_info).read_text())
    cfg = yaml.safe_load(open(a.config))
    out = Path(a.out) / "data"
    out.mkdir(parents=True, exist_ok=True)
    if a.prefill_files:
        prefill(out, a.prefill_files)
    res: dict = {"impl": a.impl, "pid": os.getpid()}
    if a.impl == "old":
        from src.collector.service import Recorder
        rec = Recorder(cfg, out, quota_bytes=int(a.quota_gb * 2**30), duration_s=a.duration, endpoints=sim["endpoints"],
                       clock_tolerance_ms=1e9)
        if a.old_dedup_fix:                 # diagnostic variant: same v0.2 code with an O(1) eviction deduper
            rec.dedup = OrderedDeduper(500_000)
        probe = LagProbe()
        extra = {"rescan_s": [], "compaction_s": None, "dedup_fix": bool(a.old_dedup_fix)}

        async def rescans():
            while not rec.stop.is_set() and a.rescan_every:
                await asyncio.sleep(a.rescan_every)
                t0 = time.perf_counter()
                rec.store.rescan()                       # same synchronous call the v0.2 watchdog makes
                extra["rescan_s"].append(time.perf_counter() - t0)

        async def compact_mid():
            if a.compact_at:
                await asyncio.sleep(a.compact_at)
                rec.flush()
                t0 = time.perf_counter()
                await asyncio.to_thread(rec.store.compact_closed_days, "9999-12-31")   # midnight path of v0.2
                extra["compaction_s"] = time.perf_counter() - t0

        async def go():
            stop = asyncio.Event()
            ts = [asyncio.create_task(probe.run(stop)), asyncio.create_task(rescans()), asyncio.create_task(compact_mid())]
            s = await rec.run()
            stop.set()
            for t in ts[1:]:
                t.cancel()
            await asyncio.gather(*ts, return_exceptions=True)
            return s
        s = asyncio.run(go())
        cfg["compaction"] = False
        res.update(summary=s, loop_lag_ms=lag_stats(probe.lag_ms), extra=extra,
                   lag_series=[[round(t, 3), round(l, 2)] for t, l in zip(probe.t, probe.lag_ms) if l > 100])
    else:
        from src.collector.service3 import Recorder3
        cfg["bbo_mode"] = a.bbo
        if a.rescan_every:
            cfg["rescan_s"] = a.rescan_every
        rec = Recorder3(cfg, out, quota_bytes=int(a.quota_gb * 2**30), duration_s=a.duration,
                        endpoints=sim["endpoints"], clock_tolerance_ms=1e9, compact_at_s=a.compact_at or None)
        s = rec.run_blocking()
        res.update(summary=s)
    Path(a.out, "child_result.json").write_text(json.dumps(res, indent=2, default=str))
    return 0


# ======================================================================== orchestrator
def disk_usage(p: Path) -> tuple[int, int]:
    tot = n = 0
    stack = [p]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        try:
                            tot += e.stat().st_size; n += 1
                        except FileNotFoundError:
                            pass
        except FileNotFoundError:
            pass
    return tot, n


def sample_tree(proc) -> dict:
    import psutil
    out = {}
    try:
        procs = [proc] + proc.children(recursive=True)
    except psutil.NoSuchProcess:
        return out
    for p in procs:
        try:
            with p.oneshot():
                ct, mi = p.cpu_times(), p.memory_info()
                th = {t.id: t.user_time + t.system_time for t in p.threads()}
                out[p.pid] = {"cpu_s": ct.user + ct.system, "rss_mb": mi.rss / 2**20, "threads": th,
                              "name": " ".join(p.cmdline()[-6:])[:120]}
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return out


def run_one(a) -> dict:
    import psutil
    out = Path(a.out)
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"REFUSED: {out} not empty")
    out.mkdir(parents=True, exist_ok=True)
    info = out / "sim_info.json"
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    for v in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY", "all_proxy"):
        env.pop(v, None)
    env["NO_PROXY"] = "127.0.0.1,localhost"
    sim = subprocess.Popen([sys.executable, "-m", "src.collector.loadsim", "--profile", a.profile, "--info-file",
                            str(info), "--duration", str(a.duration + 600)], cwd=ROOT, env=env,
                           stdout=open(out / "sim.log", "w"), stderr=subprocess.STDOUT)
    for _ in range(100):
        if info.exists():
            break
        time.sleep(0.1)
    cmd = [sys.executable, "-m", "src.collector.bench", "child", "--impl", a.impl, "--sim-info", str(info),
           "--duration", str(a.duration), "--out", str(out), "--config", a.config, "--bbo", a.bbo,
           "--quota-gb", str(a.quota_gb), "--prefill-files", str(a.prefill_files),
           "--rescan-every", str(a.rescan_every), "--compact-at", str(a.compact_at)] + \
        (["--old-dedup-fix"] if a.old_dedup_fix else [])
    t0 = time.time()
    ch = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=open(out / "child.log", "w"), stderr=subprocess.STDOUT)
    pc = psutil.Process(ch.pid)
    samples, peak_disk, peak_rss = [], 0, {}
    while ch.poll() is None:
        s = sample_tree(pc)
        du, nf = disk_usage(out / "data")
        peak_disk = max(peak_disk, du)
        tot_rss = sum(v["rss_mb"] for v in s.values())
        samples.append({"t": round(time.time() - t0, 2), "disk": du, "files": nf, "rss_total_mb": tot_rss,
                        "procs": {str(k): {"cpu_s": v["cpu_s"], "rss_mb": v["rss_mb"], "name": v["name"],
                                           "threads": v["threads"]} for k, v in s.items()}})
        time.sleep(2.0)
    wall = time.time() - t0
    sim.terminate()
    try:
        sim.wait(10)
    except subprocess.TimeoutExpired:
        sim.kill()
    simres = json.loads(info.read_text()) if info.exists() else {}
    child_res = json.loads((out / "child_result.json").read_text()) if (out / "child_result.json").exists() else {}
    res = {"impl": a.impl, "bbo": a.bbo, "profile": a.profile, "duration": a.duration, "wall_s": wall,
           "exit_code": ch.returncode, "sim": simres, "peak_disk_bytes": peak_disk,
           "resources": summarise_samples(samples), "child": child_res,
           "data": analyse_output(out / "data", simres)}
    (out / "samples.json").write_text(json.dumps(samples))
    (out / "bench_result.json").write_text(json.dumps(res, indent=2, default=str))
    return res


def summarise_samples(samples: list[dict]) -> dict:
    if len(samples) < 2:
        return {}
    first, last = samples[0], samples[-1]
    dt = last["t"] - first["t"]
    procs = {}
    for pid, v in last["procs"].items():
        v0 = next((s["procs"][pid] for s in samples if pid in s["procs"]), v)
        th = {tid: c - v0["threads"].get(tid, 0.0) for tid, c in v["threads"].items()}
        top = sorted(th.values(), reverse=True)[:4]
        procs[pid] = {"name": v["name"], "cpu_pct_of_core": 100 * (v["cpu_s"] - v0["cpu_s"]) / dt if dt else None,
                      "busiest_threads_pct_of_core": [round(100 * x / dt, 1) for x in top],
                      "peak_rss_mb": max(s["procs"].get(pid, {}).get("rss_mb", 0) for s in samples)}
    # per-interval busiest-thread utilisation peaks (2 s windows) for the main and child processes
    return {"interval_s": dt, "processes": procs, "peak_rss_total_mb": max(s["rss_total_mb"] for s in samples),
            "files_end": last["files"]}


def analyse_output(data: Path, sim: dict) -> dict:
    import pandas as pd
    import pyarrow.parquet as pq

    from src.collector.pilot_reanalyze import to_ns

    def files(stream):
        return sorted(data.glob(f"venue=*/market=*/type={stream}/date=*/symbol=*/part-*.parquet"))
    out: dict = {}
    bt = files("bookTicker")
    got = {}
    lat = []
    for f in bt:
        t = pq.read_table(f, columns=["symbol", "local_receive_time", "payload"]).to_pandas()
        got[t.symbol.iloc[0]] = got.get(t.symbol.iloc[0], 0) + len(t)
        sub = t.iloc[::25]
        st = sub.payload.map(lambda x: json.loads(x).get("_st"))
        rt = to_ns(sub.local_receive_time)
        lat.append((rt - st.astype("int64").to_numpy()) / 1e6)
    sent = (sim.get("sent") or {}).get("bookTicker", {})
    out["bookTicker_rows"] = got
    out["bookTicker_sent"] = sent
    out["bookTicker_recv_latency_ms"] = lag_stats(np.concatenate(lat)) if lat else {}
    s1 = files("bookTicker_1s")
    if s1:
        df = pd.concat([pq.read_table(f, columns=["symbol", "flags"]).to_pandas() for f in s1])
        out["samples"] = {s: {"rows": int(len(g)), "ok": int((g["flags"] == "ok").sum()),
                              "missed_tick": int((g["flags"] == "missed_tick").sum()),
                              "missing": int((g["flags"] == "missing").sum()),
                              "unusable_share": float((g["flags"] != "ok").mean())} for s, g in df.groupby("symbol")}
    mp = files("markPrice")
    if mp:
        df = pd.concat([pq.read_table(f, columns=["local_receive_time", "payload"]).to_pandas() for f in mp])
        st = df.payload.map(lambda x: json.loads(x).get("_st")).astype("int64")
        rt = to_ns(df.local_receive_time)
        out["markPrice_rows"] = int(len(df))
        out["markPrice_recv_latency_ms"] = lag_stats((rt - st.to_numpy()) / 1e6)
    return out


def matrix(a) -> int:
    rows = []
    if a.plan:
        plan = json.loads(Path(a.plan).read_text())
        done = {r.get("run") for r in json.loads((Path(a.out) / "matrix.json").read_text())} \
            if (Path(a.out) / "matrix.json").exists() else set()
        if done:
            rows = json.loads((Path(a.out) / "matrix.json").read_text())
        for step in plan["runs"]:
            name = step["name"]
            if name in done:
                continue
            ns = argparse.Namespace(**{**vars(a), **{k: v for k, v in step.items() if k != "name"},
                                       "out": str(Path(a.out) / name)})
            print(f"== {name} ({step})", flush=True)
            try:
                r = run_one(ns)
                rows.append(compact_row(name, r))
            except SystemExit as e:
                rows.append({"run": name, "error": str(e)})
            print(json.dumps(rows[-1], default=str), flush=True)
            Path(a.out, "matrix.json").write_text(json.dumps(rows, indent=2, default=str))
        return 0
    levels = [p for p in a.levels.split(";")]
    for impl, bbo in [x.split(":") for x in a.impls.split(",")]:
        for lv in levels:
            name = f"{impl}_{bbo}_{lv.replace(':', 'x').replace(',', '_')}"
            ns = argparse.Namespace(**{**vars(a), "impl": impl, "bbo": bbo, "profile": lv, "out": str(Path(a.out) / name)})
            print(f"== {name}", flush=True)
            r = run_one(ns)
            rows.append(compact_row(name, r))
            print(json.dumps(rows[-1]), flush=True)
    Path(a.out, "matrix.json").write_text(json.dumps(rows, indent=2))
    return 0


def compact_row(name: str, r: dict) -> dict:
    ch = r.get("child", {})
    s = ch.get("summary", {})
    lag = ch.get("loop_lag_ms") or (s.get("loop_lag_ms") or {}).get("main")
    smp = r["data"].get("samples", {})
    return {"run": name, "exit": r["exit_code"], "sent": sum(r["data"].get("bookTicker_sent", {}).values()),
            "stored_bt": sum(r["data"].get("bookTicker_rows", {}).values()),
            "unusable_max": max((v["unusable_share"] for v in smp.values()), default=None),
            "missed_tick": max((v["missed_tick"] for v in smp.values()), default=None),
            "lag": lag, "ingest_lag": (s.get("loop_lag_ms") or {}).get("ingest"),
            "reconnects": (s.get("ws") or {}).get("reconnects"),
            "bt_lat": r["data"].get("bookTicker_recv_latency_ms"), "mp_lat": r["data"].get("markPrice_recv_latency_ms"),
            "cpu": {k: v["cpu_pct_of_core"] for k, v in r["resources"].get("processes", {}).items()},
            "peak_rss_mb": r["resources"].get("peak_rss_total_mb"), "peak_disk": r["peak_disk_bytes"],
            "dropped": (s.get("ingest") or {}).get("dropped_overflow")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "child", "matrix"):
        q = sub.add_parser(name)
        q.add_argument("--impl", default="new", choices=["old", "new"])
        q.add_argument("--bbo", default="full", choices=["full", "core"])
        q.add_argument("--profile", default="600")
        q.add_argument("--duration", type=int, default=180)
        q.add_argument("--out", required=True)
        q.add_argument("--config", default=str(ROOT / "configs" / "collector_pilot_v02.yaml"))
        q.add_argument("--quota-gb", type=float, default=2.0)
        q.add_argument("--prefill-files", type=int, default=0)
        q.add_argument("--rescan-every", type=float, default=0)
        q.add_argument("--compact-at", type=float, default=0)
        q.add_argument("--sim-info", default=None)
        q.add_argument("--old-dedup-fix", action="store_true")
        q.add_argument("--plan", default=None, help="matrix: JSON plan with a list of runs")
        q.add_argument("--levels", default="300;600;1000;1500;600:20,3000:5")
        q.add_argument("--impls", default="old:full,new:full,new:core")
    a = ap.parse_args(argv)
    if a.quota_gb > 2.0:
        raise SystemExit("REFUSED: the 2 GiB quota must not be raised")
    if a.cmd == "child":
        return child(a)
    if a.cmd == "run":
        r = run_one(a)
        print(json.dumps(compact_row(Path(a.out).name, r), indent=2, default=str))
        return 0
    return matrix(a)


if __name__ == "__main__":
    raise SystemExit(main())
