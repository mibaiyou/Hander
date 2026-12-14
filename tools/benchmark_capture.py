"""Measure repeat snapshot capture using real local Git and verified file hashes."""

import json
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hander.storage import BlobStore, capture, git


def measure(root, store, repeat=5):
    times = []
    for _ in range(repeat + 1):
        started = time.perf_counter()
        _, files = capture(root, store)
        times.append(round((time.perf_counter() - started) * 1000, 1))
    return {"files": len(files), "cold_ms": times[0],
            "warm_median_ms": statistics.median(times[1:]), "warm_ms": times[1:]}


def main():
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".capture-bench-") as staging:
        work = Path(staging)
        data = random.Random(41)
        results = {}
        for label, count, large in (("small", 2, 0), ("assets", 250, 16)):
            root = work / label
            root.mkdir()
            git(root, "init", "-q")
            for index in range(count):
                (root / f"file-{index}.txt").write_bytes(b"sample content " * 512)
            if large:
                (root / "asset.bin").write_bytes(data.randbytes(large * 1024 * 1024))
            git(root, "add", ".")
            results[label] = measure(root, BlobStore(work / f"{label}-objects"))
        print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
