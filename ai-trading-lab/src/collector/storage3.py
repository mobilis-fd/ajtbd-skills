"""Recorder storage v0.3: columnar Parquet/ZSTD batches written by several processes under ONE shared disk quota.

Changes against v0.2 (storage.py, kept unchanged for the old service):
* fixed Arrow schema `rec-0.2` (adds process_time); batches are built from columns, never from a list of dicts;
* the quota is shared between processes (multiprocessing.Value) and RESERVED before a temporary file is written:
  reservation = upper bound of the file size, adjusted to the real size after the write. Parallel writers can never
  overshoot the quota, temporary files included;
* every writer has its own journals (_index.<writer>.jsonl, _gaps.<writer>.jsonl, _health.<writer>.jsonl): no two
  processes append to the same file (Windows has no atomic append);
* each index line carries the commit time (persist_time) of the file: rows become visible to a reader then;
* rescan() never runs in an event loop: callers use a thread; it reports drift and never lowers the counter;
* compaction streams row groups (one source file in memory at a time) and is a separate phase/command;
* an optional write delay simulates a slow disk in tests.
"""
from __future__ import annotations

import hashlib
import json
import multiprocessing as mp
import os
import threading
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

SCHEMA_VERSION = "rec-0.2"
TS = pa.timestamp("ns", tz="UTC")
SCHEMA = pa.schema([
    ("schema_version", pa.string()), ("source", pa.string()), ("venue", pa.string()), ("market_type", pa.string()),
    ("stream", pa.string()), ("symbol", pa.string()), ("event_time", TS), ("local_receive_time", TS),
    ("process_time", TS), ("available_time", TS), ("sample_time", TS), ("source_sequence", pa.int64()),
    ("flags", pa.string()), ("payload", pa.string()),
])
FIELDS = SCHEMA.names
PART_OVERHEAD = 64 * 1024          # parquet footer + page headers upper bound per file


class QuotaExceeded(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def now_ns() -> int:
    return time.time_ns()


class SharedQuota:
    """Bytes in use (files + reservations) shared by all writer processes. Create in the parent, pass to children."""

    def __init__(self, quota_bytes: int, reserve_bytes: int, used: int = 0):
        self.quota, self.reserve_bytes = int(quota_bytes), int(reserve_bytes)
        ctx = mp.get_context("spawn")          # spawn-safe on Windows and Linux alike
        self.v = ctx.Value("q", int(used))
        self.full = ctx.Value("b", 0)

    def limit(self) -> int:
        return self.quota - self.reserve_bytes

    def reserve(self, n: int) -> bool:
        with self.v.get_lock():
            if self.v.value + n <= self.limit():
                self.v.value += n
                return True
            self.full.value = 1
            return False

    def add(self, n: int) -> None:           # journals: always admitted (tiny; covered by reserve_bytes)
        with self.v.get_lock():
            self.v.value += n

    @property
    def used(self) -> int:
        return self.v.value

    @property
    def is_full(self) -> bool:
        return bool(self.full.value)


class Columns:
    """Column buffers for one (stream, symbol) partition. append() is O(1) per row; to_table() builds Arrow arrays."""
    __slots__ = ("cols", "n", "payload_bytes")

    def __init__(self):
        self.cols = {f: [] for f in FIELDS}
        self.n = 0
        self.payload_bytes = 0

    def append(self, row: dict) -> None:
        for f in FIELDS:
            self.cols[f].append(row.get(f))
        self.n += 1
        self.payload_bytes += len(row.get("payload") or "")

    def to_table(self) -> pa.Table:
        return pa.table({f: pa.array(self.cols[f], type=SCHEMA.field(f).type) for f in FIELDS}, schema=SCHEMA)


class Storage3:
    def __init__(self, root: Path, quota: SharedQuota, writer: str, write_delay_s: float = 0.0):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.quota = quota
        self.writer = writer
        self.write_delay_s = write_delay_s
        self.seq = 0
        self.files = 0
        self.rows = 0
        self.bytes = 0
        self._jlock = threading.Lock()
        self.write_s: list[float] = []          # duration of each batch write (for the report)

    # ------------------------------------------------------------------ journals
    def log(self, name: str, obj: dict) -> None:
        path = self.root / f"_{name}.{self.writer}.jsonl"
        line = (json.dumps(obj, default=str) + "\n").encode()
        with self._jlock:
            with open(path, "ab") as fh:
                fh.write(line)
        self.quota.add(len(line))

    # ------------------------------------------------------------------ batches
    def part_dir(self, venue: str, market: str, stream: str, date: str, symbol: str) -> Path:
        return self.root / f"venue={venue}" / f"market={market}" / f"type={stream}" / f"date={date}" / f"symbol={symbol}"

    def write_table(self, table: pa.Table, *, venue: str, market: str, stream: str, date: str, symbol: str,
                    est_bytes: int) -> dict:
        """Reserve -> write .tmp -> adjust to real size -> atomic rename. Never overwrites. QuotaExceeded on refusal
        (nothing written, rows counted as not written by the caller)."""
        n = table.num_rows
        reservation = int(est_bytes) + PART_OVERHEAD
        if not self.quota.reserve(reservation):
            self.log("gaps", {"time": str(_ts(now_ns())), "reason": "disk_quota_reached", "stream": stream,
                              "symbol": symbol, "rows_not_written": n, "used": self.quota.used,
                              "limit": self.quota.limit()})
            raise QuotaExceeded(f"quota limit {self.quota.limit()} B reached at {self.quota.used} B")
        d = self.part_dir(venue, market, stream, date, symbol)
        d.mkdir(parents=True, exist_ok=True)
        self.seq += 1
        final = d / f"part-{self.writer}-{self.seq:07d}.parquet"
        tmp = d / f".tmp-{self.writer}-{self.seq:07d}.parquet"
        if final.exists():
            self.quota.add(-reservation)
            raise FileExistsError(f"refusing to overwrite {final}")
        t0 = time.perf_counter()
        try:
            if self.write_delay_s:
                time.sleep(self.write_delay_s)
            pq.write_table(table, tmp, compression="zstd")
            size = tmp.stat().st_size
            os.replace(tmp, final)
        except BaseException:
            if tmp.exists():
                tmp.unlink()
            self.quota.add(-reservation)          # nothing of this batch remains on disk
            raise
        self.quota.add(size - reservation)        # reservation -> real size
        commit = now_ns()
        self.write_s.append(time.perf_counter() - t0)
        self.files += 1
        self.rows += n
        self.bytes += size
        rec = {"file": final.relative_to(self.root).as_posix(), "rows": n, "bytes": size, "sha256": sha256_file(final),
               "schema_version": SCHEMA_VERSION, "persist_time": str(_ts(commit)), "writer": self.writer}
        self.log("index", rec)
        return rec


def _ts(ns: int):
    import pandas as pd
    return pd.Timestamp(ns, unit="ns", tz="UTC")


# ---------------------------------------------------------------------- compaction (streaming, additive)
def partitions(root: Path) -> list[Path]:
    return sorted({p.parent for p in Path(root).glob("venue=*/market=*/type=*/date=*/symbol=*/part-*.parquet")})


def compact_partition(root: Path, part_dir: Path, quota: SharedQuota | None = None, verify: str = "count") -> dict:
    """Merge all raw parts of one partition into compacted/<same path>/compact-<date>-<key>.parquet, one source file
    in memory at a time. Sources are never modified. verify: 'count' (row counts) or 'digest' (row content)."""
    root = Path(root)
    parts = sorted(part_dir.glob("part-*.parquet"))
    rel = part_dir.relative_to(root)
    if not parts:
        return {"partition": rel.as_posix(), "status": "empty"}
    key = hashlib.sha256("\n".join(p.name for p in parts).encode()).hexdigest()[:12]
    date = rel.parts[3].split("=", 1)[1]
    out_dir = root / "compacted" / rel
    out_dir.mkdir(parents=True, exist_ok=True)
    final = out_dir / f"compact-{date}-{key}.parquet"
    if final.exists():
        return {"partition": rel.as_posix(), "status": "already_compacted", "file": final.name}
    in_bytes = sum(p.stat().st_size for p in parts)
    reservation = in_bytes + PART_OVERHEAD
    if quota is not None and not quota.reserve(reservation):
        return {"partition": rel.as_posix(), "status": "skipped_quota", "needed": reservation}
    tmp = out_dir / f".tmp-compact-{os.getpid()}.parquet"
    n_in = 0
    t0 = time.perf_counter()
    try:
        with pq.ParquetWriter(tmp, SCHEMA, compression="zstd") as w:
            for p in parts:
                t = pq.read_table(p)
                if t.schema != SCHEMA:
                    t = t.select(FIELDS).cast(SCHEMA)
                n_in += t.num_rows
                w.write_table(t, row_group_size=1_000_000)
        n_out = pq.ParquetFile(tmp).metadata.num_rows
        if n_out != n_in:
            raise RuntimeError(f"compaction row mismatch {rel}: in {n_in}, out {n_out}")
        if verify == "digest":
            from src.collector.pilot_reanalyze import digest_files
            if digest_files(parts) != digest_files([tmp]):
                raise RuntimeError(f"compaction content mismatch {rel}")
        os.replace(tmp, final)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        if quota is not None:
            quota.add(-reservation)
        raise
    size = final.stat().st_size
    if quota is not None:
        quota.add(size - reservation)
    return {"partition": rel.as_posix(), "status": "compacted", "file": final.relative_to(root).as_posix(),
            "sources": [p.name for p in parts], "rows": n_in, "in_bytes": in_bytes, "out_bytes": size,
            "sha256": sha256_file(final), "seconds": time.perf_counter() - t0, "verify": verify}


def compact_all(root: Path, quota: SharedQuota | None = None, verify: str = "count", before_date: str | None = None,
                log=None) -> list[dict]:
    out = []
    for d in partitions(root):
        date = d.parent.name.split("=", 1)[1]
        if before_date and date >= before_date:
            continue
        r = compact_partition(root, d, quota, verify)
        out.append(r)
        if log and r["status"] == "compacted":
            log(r)
    return out


def disk_scan(root: Path) -> tuple[int, int, list[str]]:
    """Exact bytes and files on disk under root (+ any leftover .tmp files). Slow: call from a thread."""
    tot = n = 0
    tmp = []
    for dp, _dn, fn in os.walk(root):
        for f in fn:
            p = os.path.join(dp, f)
            try:
                tot += os.path.getsize(p); n += 1
            except FileNotFoundError:
                continue
            if f.startswith(".tmp-"):
                tmp.append(p)
    return tot, n, tmp
