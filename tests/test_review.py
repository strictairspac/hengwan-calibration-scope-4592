import sqlite3
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app import review
from app.domain.contracts import POLICY
from app.errors import Conflict
from app.jsoncodec import dump
from tests.support import CatalogCase, PUBLISHER, VIEWER, nonempty_example


def add_impression(db, impression, generation, items):
    db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
               (impression, "tester", generation, dump(items)))


def add_receipt(db, impression, item, event):
    db.execute("INSERT INTO responses(impression,item,event) VALUES (?,?,?)",
               (impression, item, event))


class ReviewAccountingTests(CatalogCase):
    def prepare(self):
        generation = self.seed()
        with self.catalog.store.transaction(write=True) as db:
            add_impression(db, "imp-a", generation, ["a1", "a2"])
            add_impression(db, "imp-b", generation, ["b1"])
            add_impression(db, "imp-empty", generation, [])
        return generation

    def test_last_business_receipt_wins_and_no_double_count(self):
        generation = self.prepare()
        with self.catalog.store.transaction(write=True) as db:
            # a1 selected then completed: must land in completed exactly once.
            add_receipt(db, "imp-a", "a1", "selected")
            add_receipt(db, "imp-a", "a1", "completed")
            # a2 only selected.
            add_receipt(db, "imp-a", "a2", "selected")
            # b1 selected then rejected: rejection is the final outcome.
            add_receipt(db, "imp-b", "b1", "selected")
            add_receipt(db, "imp-b", "b1", "rejected")
            # A later "opened" must not erase the last business result.
            add_receipt(db, "imp-a", "a1", "opened")
        with self.catalog.store.transaction() as db:
            summary = review.summarize(db, generation)
        self.assertEqual(summary["candidate_outcomes"],
                         {"completed": 1, "rejected": 1, "selected": 1})
        self.assertEqual(summary["candidate_exposures"], 3)
        self.assertEqual(summary["unresolved_candidates"], 0)

    def test_each_inquiry_keeps_total_weight_one_and_empty_stays_included(self):
        generation = self.prepare()
        with self.catalog.store.transaction(write=True) as db:
            add_receipt(db, "imp-a", "a1", "completed")
            add_receipt(db, "imp-a", "a2", "rejected")
            add_receipt(db, "imp-b", "b1", "completed")
        with self.catalog.store.transaction() as db:
            summary = review.summarize(db, generation)
        # imp-a weight is split 0.5/0.5; imp-b contributes a full 1.0.
        self.assertEqual(summary["inquiry_weights"],
                         {"completed": 1.5, "rejected": 0.5, "selected": 0.0})
        self.assertEqual(summary["total_inquiry_weight"], 2.0)
        # The empty inquiry is still counted; only its weight is zero.
        self.assertEqual(summary["impressions"], 3)
        self.assertEqual(summary["empty_impressions"], 1)
        self.assertEqual(summary["empty_result_rate"], round(1 / 3, 6))
        # Main ratio = completed inquiry weight / non-empty inquiries.
        self.assertEqual(summary["main_ratio"], 0.75)
        self.assertEqual(summary["inquiry_outcome_rates"]["completed"], 0.75)
        # Candidate-denominator rate is reported separately for cross-checking.
        self.assertEqual(summary["candidate_outcome_rates"]["completed"], round(2 / 3, 6))

    def test_unresolved_candidates_reconcile_the_totals(self):
        generation = self.prepare()
        with self.catalog.store.transaction(write=True) as db:
            add_receipt(db, "imp-a", "a1", "selected")
            add_receipt(db, "imp-b", "b1", "opened")  # opened is not a business result
        with self.catalog.store.transaction() as db:
            summary = review.summarize(db, generation)
        self.assertEqual(summary["candidate_outcomes"],
                         {"completed": 0, "rejected": 0, "selected": 1})
        # a2 never acted upon and b1 only opened remain unresolved.
        self.assertEqual(summary["unresolved_candidates"], 2)
        resolved = sum(summary["candidate_outcomes"].values())
        self.assertEqual(resolved + summary["unresolved_candidates"],
                         summary["candidate_exposures"])
        self.assertAlmostEqual(
            sum(summary["inquiry_weights"].values()) + summary["unresolved_inquiry_weight"],
            summary["total_inquiry_weight"])
        # Non-empty inquiries exist but none completed: an explicit zero, not null.
        self.assertEqual(summary["main_ratio"], 0.0)
        self.assertEqual(summary["decision"], "add_candidates")  # 0.0 < 10%

    def test_single_main_ratio_drives_both_sides_and_thresholds(self):
        generation = self.prepare()
        with self.catalog.store.transaction() as db:
            summary = review.summarize(db, generation)
        # Non-empty inquiries exist but none completed: an explicit zero.
        self.assertEqual(summary["main_ratio"], 0.0)
        self.assertEqual(summary["decision"], "add_candidates")
        # Both sides always reference the same single ratio and decision.
        self.assertEqual(summary["candidate_side"]["main_ratio"],
                         summary["inquiry_side"]["main_ratio"])
        self.assertEqual(summary["candidate_side"]["decision"],
                         summary["inquiry_side"]["decision"])
        for ratio, expected in [(0.0, "add_candidates"), (0.0999, "add_candidates"),
                                (0.1, "rectify"), (0.1999, "rectify"),
                                (0.2, "pass"), (1.0, "pass")]:
            self.assertEqual(review.decision(ratio), expected)

    def test_empty_only_generation_has_undefined_main_ratio(self):
        generation = self.seed()
        with self.catalog.store.transaction(write=True) as db:
            add_impression(db, "only-empty", generation, [])
        with self.catalog.store.transaction() as db:
            summary = review.summarize(db, generation)
        self.assertEqual(summary["impressions"], 1)
        self.assertEqual(summary["empty_impressions"], 1)
        self.assertIsNone(summary["main_ratio"])
        self.assertEqual(summary["decision"], "no_data")
        self.assertEqual(summary["candidate_side"]["decision"], "no_data")
        self.assertEqual(summary["inquiry_side"]["decision"], "no_data")

    def test_corrupt_receipt_on_unexposed_item_is_rejected(self):
        generation = self.prepare()
        with self.catalog.store.transaction(write=True) as db:
            add_receipt(db, "imp-a", "ghost", "selected")
        with self.catalog.store.transaction() as db:
            with self.assertRaises(Conflict):
                review.summarize(db, generation)

    def test_repeated_runs_are_identical(self):
        generation = self.prepare()
        with self.catalog.store.transaction(write=True) as db:
            add_receipt(db, "imp-a", "a1", "selected")
            add_receipt(db, "imp-a", "a1", "completed")
        with self.catalog.store.transaction() as db:
            first = review.summarize(db, generation)
        with self.catalog.store.transaction() as db:
            second = review.summarize(db, generation)
        self.assertEqual(first, second)
        batch = self.catalog.review(PUBLISHER)
        self.assertEqual(batch["main_ratio"], first["main_ratio"])
        self.assertEqual(batch["generation_count"], 1)

    def test_both_denominators_reconcile_exactly(self):
        generation = self.prepare()
        with self.catalog.store.transaction(write=True) as db:
            add_receipt(db, "imp-a", "a1", "selected")
            add_receipt(db, "imp-a", "a1", "completed")
            add_receipt(db, "imp-b", "b1", "rejected")
        with self.catalog.store.transaction() as db:
            summary = review.summarize(db, generation)
        # Candidate side: resolved + unresolved = every exposed candidate.
        self.assertEqual(
            sum(summary["candidate_outcomes"].values()) + summary["unresolved_candidates"],
            summary["candidate_exposures"])
        # Inquiry side: every non-empty inquiry's weights total exactly 1.0.
        self.assertEqual(
            round(sum(summary["inquiry_weights"].values())
                  + summary["unresolved_inquiry_weight"], 9),
            summary["total_inquiry_weight"])
        self.assertEqual(summary["total_inquiry_weight"],
                         float(summary["nonempty_impressions"]))


class GenerationAttributionTests(CatalogCase):
    def observe(self):
        query, expected = nonempty_example()
        result = self.catalog.search(VIEWER, query, observe=True)
        return {"impression_id": result["impression_id"], "item_id": expected,
                "event": "selected", "generation": result["generation"]}

    def test_late_receipt_stays_in_its_own_generation_and_publish_is_isolated(self):
        old = self.seed()
        payload = self.observe()
        self.assertEqual(payload["generation"], old)
        staged = self.edit("stage", {"policy": {**POLICY, "test_feedback_generation": True}}, "g2")
        new = self.edit("publish",
                        {"revision": staged["revision"], "expected_generation": old}, "pub")["generation"]
        self.assertGreater(new, old)

        # A back-filled receipt for the old impression after publication must
        # not move any data into the new generation.
        recorded = self.catalog.add_feedback(
            VIEWER, {k: payload[k] for k in ("impression_id", "item_id", "event")})
        self.assertEqual(recorded["generation"], old)
        old_summary = self.catalog.measurements(PUBLISHER, old)
        new_summary = self.catalog.measurements(PUBLISHER, new)
        self.assertEqual(old_summary["candidate_outcomes"]["selected"], 1)
        self.assertEqual(new_summary["impressions"], 0)
        self.assertIsNone(new_summary["main_ratio"])
        # Re-running the same generation yields the same counts.
        self.assertEqual(
            self.catalog.measurements(PUBLISHER, old)["candidate_outcomes"],
            old_summary["candidate_outcomes"])

    def test_batch_review_keeps_generations_separate(self):
        old = self.seed()
        self.observe()
        staged = self.edit("stage", {"policy": {**POLICY, "test_feedback_generation": True}}, "g2")
        new = self.edit("publish",
                        {"revision": staged["revision"], "expected_generation": old}, "pub")["generation"]
        batch = self.catalog.review(PUBLISHER)
        self.assertEqual(batch["generation_count"], 2)
        by_generation = {item["generation"]: item for item in batch["summaries"]}
        self.assertEqual(set(by_generation), {old, new})
        self.assertEqual(by_generation[old]["impressions"], 1)
        self.assertEqual(by_generation[new]["impressions"], 0)

    def test_concurrent_publish_and_backfilled_receipt_never_loses_data(self):
        old = self.seed()
        payload = self.observe()
        feedback_body = {k: payload[k] for k in ("impression_id", "item_id", "event")}
        staged = self.edit("stage", {"policy": {**POLICY, "test_feedback_generation": True}}, "g2")

        def publish(_):
            return self.edit("publish",
                             {"revision": staged["revision"], "expected_generation": old}, "pub")

        def backfill(_):
            return self.catalog.add_feedback(VIEWER, feedback_body)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda fn: fn[0](fn[1]),
                                    [(publish, 0), (backfill, 0)]))
        receipt = next(item for item in results if "recorded" in item)
        self.assertEqual(receipt["recorded"], True)
        self.assertEqual(receipt["generation"], old)

        # The back-filled receipt is fully present and stays in the old
        # generation, regardless of which transaction committed first.
        old_summary = self.catalog.measurements(PUBLISHER, old)
        self.assertEqual(old_summary["candidate_outcomes"]["selected"], 1)
        with self.catalog.store.transaction() as db:
            stored = db.execute(
                "SELECT i.generation, r.event FROM responses r "
                "JOIN impressions i ON i.id = r.impression").fetchall()
        self.assertEqual([(row["generation"], row["event"]) for row in stored],
                         [(old, "selected")])
        # Replaying the same feedback is idempotent and the review is stable.
        self.assertFalse(self.catalog.add_feedback(VIEWER, feedback_body)["recorded"])
        self.assertEqual(
            self.catalog.measurements(PUBLISHER, old)["candidate_outcomes"],
            old_summary["candidate_outcomes"])


class SchemaMigrationTests(CatalogCase):
    def test_v1_without_rowid_table_migrates_to_ordered_receipts(self):
        # Build a genuine version-1 database by hand.
        temporary = tempfile.TemporaryDirectory(prefix="catalog-v1-")
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "v1.sqlite3"
        raw = sqlite3.connect(path)
        raw.execute("PRAGMA journal_mode=WAL")
        raw.execute("PRAGMA user_version=1")
        for statement in SCHEMA_V1.split(";"):
            if statement.strip():
                raw.execute(statement)
        raw.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                    ("imp1", "tester", 1, '["x"]'))
        raw.execute("INSERT INTO responses(impression,item,event) VALUES (?,?,?)",
                    ("imp1", "x", "selected"))
        raw.execute("INSERT INTO responses(impression,item,event) VALUES (?,?,?)",
                    ("imp1", "x", "completed"))
        raw.commit()
        raw.close()

        from app.service import CatalogService
        service = CatalogService(path)
        with service.store.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
            events = [row["event"] for row in
                      db.execute("SELECT event FROM responses ORDER BY seq")]
            self.assertEqual(events, ["selected", "completed"])
            summary = review.summarize(db, 1)
        self.assertEqual(summary["candidate_outcomes"]["completed"], 1)
        self.assertEqual(summary["candidate_outcomes"]["selected"], 0)


SCHEMA_V1 = """
CREATE TABLE impressions (
    id TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    generation INTEGER NOT NULL,
    ids TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE responses (
    impression TEXT NOT NULL,
    item TEXT NOT NULL,
    event TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (impression, item, event)
);
"""
