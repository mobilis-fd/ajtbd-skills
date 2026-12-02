"""Recorder storage v0.2: batched Parquet/ZSTD parts, no overwrite, disk quota that includes temporary files,
and lossless compaction that never deletes or rewrites source parts.

Layout (unchanged partitioning from v0.1):
    <root>/venue=.../market=.../type=<stream>/date=YYYY-MM-DD/symbol=<S>/part-<seq>.parquet      raw batches
    <root>/compacted/venue=.../type=<stream>/date=.../symbol=<S>/compact-<date>.parquet          optional
    <root>/_index.jsonl      one line per written file: rows, bytes, sha256, schema
    <root>/_gaps.jsonl       explicit gaps / errors / quota events
    <root>/_health.jsonl     stale / silent / task-restart events

Quota rule: a write is admitted only if used + incoming_tmp_size <= quota - reserve. The reserve keeps room for the
final flush and the journals. Compaction is admitted only if used + sum(input sizes) <= quota - reserve (the
compacted file is never larger than its inputs by more than Parquet footer overhead; the sum is a safe upper bound).
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

from src.collector.core import RECORD_FIELDS, SCHEMA_VERSION, QuotaExceeded


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Storage:
    def __init__(self, root: Path, quota_bytes: int, reserve_bytes: int = 8 * 2 ** 20):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.quota = int(quota_bytes)
        self.reserve = int(reserve_bytes)
        self._lock = threading.Lock()
        self._used = sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())
        self.seq = 0
        self.files = 0
        self.rows = 0
        self.full = False                       # set once the quota refused a write -> service stops

    # ------------------------------------------------------------------ accounting
    def used_bytes(self) -> int:
        return self._used

    def rescan(self) -> int:
        """Exact on-disk size (slow path, used by the watchdog every few minutes to correct drift)."""
        self._used = sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file())
        return self._used

    def _add(self, n: int) -> None:
        with self._lock:
            self._used += n

    def _admit(self, extra: int) -> bool:
        return self._used + extra <= self.quota - self.reserve

    # ------------------------------------------------------------------ journals (always written, tiny)
    def log(self, name: str, obj: dict) -> None:
        path = self.root / name
        line = (json.dumps(obj, default=str) + "\n").encode()
        with self._lock:
            with open(path, "ab") as fh:
                fh.write(line)
        self._add(len(line))

    # ------------------------------------------------------------------ raw batches
    def write_batch(self, rows: list[dict]) -> Path | None:
        """Write one partition batch atomically. Never overwrites. On quota refusal nothing is written, the rows
        are reported in _gaps.jsonl and QuotaExceeded is raised (the caller stops the service)."""
        if not rows:
            return None
        r0 = rows[0]
        date = pd.Timestamp(r0["local_receive_time"]).strftime("%Y-%m-%d")
        d = self.root / f"venue={r0['venue']}" / f"market={r0['market_type']}" / f"type={r0['stream']}" / \
            f"date={date}" / f"symbol={r0['symbol']}"
        d.mkdir(parents=True, exist_ok=True)
        self.seq += 1
        final = d / f"part-{self.seq:07d}.parquet"
        if final.exists():
            raise FileExistsError(f"refusing to overwrite {final}")
        tmp = d / f".tmp-{self.seq:07d}-{os.getpid()}.parquet"
        pd.DataFrame(rows, columns=RECORD_FIELDS).to_parquet(tmp, index=False, compression="zstd")
        size = tmp.stat().st_size
        if not self._admit(size):
            tmp.unlink()                     # the tmp file was never part of the dataset
            self.full = True
            self.log("_gaps.jsonl", {"time": str(pd.Timestamp.now(tz="UTC")), "reason": "disk_quota_reached",
                                     "stream": r0["stream"], "symbol": r0["symbol"], "rows_not_written": len(rows),
                                     "used": self._used, "quota": self.quota})
            raise QuotaExceeded(f"quota {self.quota} B (reserve {self.reserve}) reached at {self._used} B")
        os.replace(tmp, final)
        self._add(size)
        self.files += 1
        self.rows += len(rows)
        self.log("_index.jsonl", {"file": final.relative_to(self.root).as_posix(), "rows": len(rows), "bytes": size,
                                  "sha256": _sha(final), "schema_version": SCHEMA_VERSION})
        return final

    # ------------------------------------------------------------------ compaction (additive, lossless)
    def partitions(self) -> list[Path]:
        return sorted({p.parent for p in self.root.glob("venue=*/market=*/type=*/date=*/symbol=*/part-*.parquet")})

    def compact(self, part_dir: Path) -> dict:
        """Merge all raw parts of one partition into compacted/.../compact-<date>-<n>.parquet.
        Source parts are kept untouched. Verified by row count and by re-reading. Idempotent: if a compacted file
        with the same source list exists it is skipped."""
        parts = sorted(part_dir.glob("part-*.parquet"))
        if not parts:
            return {"partition": str(part_dir), "status": "empty"}
        rel = part_dir.relative_to(self.root)
        out_dir = self.root / "compacted" / rel
        out_dir.mkdir(parents=True, exist_ok=True)
        manifest_key = hashlib.sha256("\n".join(p.name for p in parts).encode()).hexdigest()[:12]
        date = rel.parts[3].split("=", 1)[1]
        final = out_dir / f"compact-{date}-{manifest_key}.parquet"
        if final.exists():
            return {"partition": rel.as_posix(), "status": "already_compacted", "file": final.name}
        in_bytes = sum(p.stat().st_size for p in parts)
        if not self._admit(in_bytes):
            self.log("_gaps.jsonl", {"time": str(pd.Timestamp.now(tz="UTC")), "reason": "compaction_skipped_quota",
                                     "partition": rel.as_posix(), "needed": in_bytes, "used": self._used})
            return {"partition": rel.as_posix(), "status": "skipped_quota", "needed": in_bytes}
        n_in = sum(pq.ParquetFile(p).metadata.num_rows for p in parts)
        df = pd.concat([pd.read_parquet(p) for p in parts], ignore_index=True)
        tmp = out_dir / f".tmp-compact-{os.getpid()}.parquet"
        df.to_parquet(tmp, index=False, compression="zstd")
        n_out = pq.ParquetFile(tmp).metadata.num_rows
        if n_out != n_in or len(df) != n_in:
            tmp.unlink()
            raise RuntimeError(f"compaction row mismatch {rel}: in {n_in}, out {n_out}")
        os.replace(tmp, final)
        size = final.stat().st_size
        self._add(size)
        rec = {"partition": rel.as_posix(), "status": "compacted", "file": final.relative_to(self.root).as_posix(),
               "sources": [p.name for p in parts], "rows": n_in, "in_bytes": in_bytes, "out_bytes": size,
               "sha256": _sha(final)}
        self.log("_compaction.jsonl", rec)
        return rec

    def compact_closed_days(self, today: str) -> list[dict]:
        """Compact only partitions whose date is before `today` (UTC) — closed days receive no more rows."""
        out = []
        for d in self.partitions():
            date = d.parent.name.split("=", 1)[1]
            if date < today:
                out.append(self.compact(d))
        return out
