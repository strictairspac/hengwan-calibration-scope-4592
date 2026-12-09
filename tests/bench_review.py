"""Scale benchmark for the month-end review (not part of the default suite).

Builds roughly 600,000 candidate exposures across 80,000 inquiries spread over
several generations, then runs the full batch review and reports wall time and
peak resident memory.  Run explicitly:

    python3 -I tests/bench_review.py
"""
import os
import resource
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import Store  # noqa: E402
from app.review import batch_review  # noqa: E402
from app.service import CatalogService  # noqa: E402

TARGET_INQUIRIES = 80_000
TARGET_EXPOSURES = 600_000
GENERATIONS = 4
EVENTS = ("selected", "completed", "rejected", "opened")
# One inquiry in EMPTY_EVERY becomes an empty result.
EMPTY_EVERY = int(os.environ.get("BENCH_EMPTY_EVERY", "10"))


def build(path):
    service = CatalogService(path)
    first = service.seed()["generation"]
    store = Store(path)
    per_generation = TARGET_INQUIRIES // GENERATIONS
    impression_seq = 0
    exposure_total = 0
    for offset in range(GENERATIONS):
        generation = first + offset
        with store.transaction(write=True) as db:
            impression_rows = []
            response_rows = []
            for _ in range(per_generation):
                impression_seq += 1
                impression = f"imp-{impression_seq:08d}"
                if EMPTY_EVERY and impression_seq % EMPTY_EVERY == 0:
                    items = []
                else:
                    # Deterministic spread of 1..14 items (average ~7.5).
                    width = (impression_seq % 14) + 1
                    items = [f"{impression}-item-{k}" for k in range(width)]
                exposure_total += len(items)
                impression_rows.append(
                    (impression, "bench-viewer", generation,
                     "[" + ",".join(f'"{item}"' for item in items) + "]"))
                # Roughly two thirds of inquiries produce receipts; every
                # candidate with receipts gets a sequence of distinct events.
                if items and impression_seq % 3 != 0:
                    for index, item in enumerate(items):
                        for step, event in enumerate(EVENTS):
                            if (impression_seq + index + step) % 4 != 0:
                                response_rows.append((impression, item, event))
            db.executemany(
                "INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                impression_rows)
            db.executemany(
                "INSERT INTO responses(impression,item,event) VALUES (?,?,?)",
                response_rows)
            if offset:
                # Insert a release row so each generation is a reviewable
                # generation with a parent chain.
                db.execute(
                    "INSERT INTO releases(revision,parent,high_water,checksum,reason,actor) "
                    "VALUES (?,?,?,?,?,?)",
                    (1, generation - 1, 0, f"bench-checksum-{generation}", "benchmark", "bench"))
    return first, exposure_total


def main():
    workdir = Path(os.environ.get("BENCH_DIR", "/workspace/tmp-bench"))
    workdir.mkdir(parents=True, exist_ok=True)
    existing = os.environ.get("BENCH_DB")
    if existing:
        path = Path(existing)
        exposures = TARGET_EXPOSURES
    else:
        path = Path(tempfile.mkdtemp(prefix="review-bench-", dir=workdir)) / "bench.sqlite3"
        started = time.perf_counter()
        first_generation, exposures = build(path)
        built = time.perf_counter() - started
        print(f"built {TARGET_INQUIRIES} inquiries / {exposures} candidate exposures "
              f"across {GENERATIONS} generations in {built:.1f}s at {path}")

    store = Store(path)
    started = time.perf_counter()
    with store.transaction() as db:
        report = batch_review(db)
    elapsed = time.perf_counter() - started
    peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(f"batch review elapsed: {elapsed:.2f}s (budget 45s)")
    print(f"peak RSS: {peak_kib / 1024:.1f} MiB (ceiling 128 MiB)")
    print(f"generations={report['generation_count']} "
          f"impressions={report['total_impressions']} "
          f"exposures={report['total_candidate_exposures']} "
          f"empty={report['total_empty_impressions']}")
    print(f"main_ratio={report['main_ratio']} decision={report['decision']}")
    assert report["total_impressions"] == TARGET_INQUIRIES
    if not existing:
        assert report["total_candidate_exposures"] == exposures
    assert elapsed <= 45, f"review too slow: {elapsed:.2f}s"
    assert peak_kib / 1024 <= 128, f"memory over ceiling: {peak_kib / 1024:.1f} MiB"
    print("BENCH OK")


if __name__ == "__main__":
    main()
