"""Repeatable local storage microbenchmark; no workers or project commands.

Run from Architech: python -m tools.benchmark_storage --saves 25
Use --report saved/report.json to replay a copy of a real state. All databases
are temporary; source reports, checkpoints and project files are read only.
This measures checkpoint storage, not complete pipeline or provider latency.
"""

import argparse
import json
import random
import sqlite3
import string
import tempfile
import time
from pathlib import Path

from architech_pipeline.persistence import RunStore


def benchmark(state, saves):
    with tempfile.TemporaryDirectory(prefix="devloop-storage-benchmark-") as temporary:
        root = Path(temporary)
        baseline = root / "baseline.sqlite3"
        with sqlite3.connect(baseline) as db:
            db.executescript(
                "CREATE TABLE checkpoint(id INTEGER PRIMARY KEY, state TEXT); CREATE TABLE events(payload TEXT);"
            )
        started = time.perf_counter()
        for index in range(saves):
            value = {**state, "benchmark_step": index}
            encoded = json.dumps(value, sort_keys=True, ensure_ascii=False)
            with sqlite3.connect(baseline) as db:
                db.execute("PRAGMA synchronous=FULL")
                old = db.execute("SELECT state FROM checkpoint WHERE id=1").fetchone()
                if old:
                    assert json.loads(old[0]).get("run_id") == value.get("run_id")
                db.execute(
                    "INSERT OR REPLACE INTO checkpoint VALUES (1, ?)", (encoded,)
                )
                db.execute("INSERT INTO events VALUES (?)", (encoded,))
        baseline_seconds = time.perf_counter() - started
        store = RunStore(root / "optimized")
        started = time.perf_counter()
        for index in range(saves):
            store.save({**state, "benchmark_step": index}, export=False)
        optimized_seconds = time.perf_counter() - started
        assert store.load() == {**state, "benchmark_step": saves - 1}
        return {
            "scope": "Full-state event layout versus content-addressed RunStore; excludes exports, LangGraph, workers and project checks",
            "saves": saves,
            "state_json_bytes": len(json.dumps(state, ensure_ascii=False).encode()),
            "baseline": {"bytes": baseline.stat().st_size, "seconds": baseline_seconds},
            "optimized": {
                "bytes": store.path.stat().st_size,
                "seconds": optimized_seconds,
            },
            "roundtrip_verified": True,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--saves", type=int, default=25)
    args = parser.parse_args()
    if args.saves < 1:
        parser.error("--saves must be positive")
    state = (
        json.loads(args.report.read_text())
        if args.report
        else {
            "run_id": "storage-benchmark",
            "root": "/synthetic-workspace",
            "worker_jobs": {
                "receipt": {
                    "result": "".join(
                        random.Random(17).choices(string.ascii_letters, k=1_000_000)
                    )
                }
            },
        }
    )
    if not isinstance(state, dict):
        parser.error("--report must contain an object")
    print(json.dumps(benchmark(state, args.saves), indent=2))


if __name__ == "__main__":
    main()
