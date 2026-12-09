"""Month-end review.

One exposed candidate (an ``impression``/``item`` pair) is assigned to exactly
one business result by its *last* receipt: ``selected``, ``completed`` or
``rejected``.  A later receipt supersedes an earlier one, so a candidate that was
selected and then completed is counted once as ``completed`` instead of being
double counted.  ``opened`` and candidates without a business receipt stay
unresolved and only reconcile the totals.

The main ratio is a single number per generation: the inquiry-weighted
completion rate.  Every inquiry (impression) keeps total weight 1.0, split
evenly across its exposed candidates, so empty inquiries keep their zero
weight inside the denominator instead of being dropped.  Candidate-denominator
rates are kept alongside it only for cross-checking.

The review never mutates committed data: it builds file-backed temporary tables
so the working set stays small even for hundreds of thousands of exposures.
"""
from app import feedback, releases
from app.errors import BusinessError, Conflict
from app.jsoncodec import integer, load

# Governance thresholds.  Both the candidate and the inquiry side act on the
# same main ratio: below ADD_CANDIDATES_THRESHOLD add candidates, otherwise
# below RECTIFY_THRESHOLD start rectification, otherwise the generation passes.
ADD_CANDIDATES_THRESHOLD = 0.10
RECTIFY_THRESHOLD = 0.20
BUSINESS_OUTCOMES = ("completed", "rejected", "selected")
OUTCOME_ORDER = tuple(sorted(BUSINESS_OUTCOMES))
_TEMP_STORE_FILE = 1


def _invalid(generation):
    return Conflict("Stored observations failed validation", details={"generation": generation})


def _rate(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


def decision(ratio):
    """Single decision table shared by every side and every caller."""
    if ratio is None:
        return "no_data"
    if ratio < ADD_CANDIDATES_THRESHOLD:
        return "add_candidates"
    if ratio < RECTIFY_THRESHOLD:
        return "rectify"
    return "pass"


def _prepare(db, generation):
    """Validate stored observations and build file-backed working tables."""
    # Keep large working tables out of the process heap (128 MiB ceiling).
    db.execute(f"PRAGMA temp_store={_TEMP_STORE_FILE}")
    db.execute("CREATE TEMP TABLE review_exposure(impression TEXT PRIMARY KEY, size INTEGER NOT NULL)")
    db.execute(
        "CREATE TEMP TABLE review_pair(impression TEXT NOT NULL, item TEXT NOT NULL, "
        "PRIMARY KEY (impression, item)) WITHOUT ROWID"
    )
    rows = db.execute(
        "SELECT id, ids FROM impressions WHERE generation=? ORDER BY id", (generation,))
    cardinality = []
    for row in rows:
        try:
            items = load(row["ids"])
        except BusinessError as error:
            raise _invalid(generation) from error
        if (not isinstance(items, list)
                or any(not isinstance(item, str) or not item.strip() or len(item) > 1024
                       or any(ord(letter) < 32 for letter in item) for item in items)
                or len(set(items)) != len(items)):
            raise _invalid(generation)
        cardinality.append((row["id"], len(items)))
    db.executemany("INSERT INTO review_exposure(impression, size) VALUES (?,?)", cardinality)
    # Relational form of the exposure lists, expanded once inside SQLite.
    db.execute(
        "INSERT INTO review_pair(impression, item) "
        "SELECT i.id, je.value FROM impressions i, json_each(i.ids) je "
        "WHERE i.generation=?",
        (generation,),
    )
    stray = db.execute(
        "SELECT 1 FROM responses r JOIN impressions i ON i.id = r.impression "
        "LEFT JOIN review_pair p ON p.impression = r.impression AND p.item = r.item "
        "WHERE i.generation = ? AND p.impression IS NULL LIMIT 1",
        (generation,),
    ).fetchone()
    if stray is not None:
        raise _invalid(generation)
    unknown = db.execute(
        "SELECT 1 FROM responses r JOIN impressions i ON i.id = r.impression "
        "WHERE i.generation = ? AND r.event NOT IN (?,?,?,?) LIMIT 1",
        (generation, *sorted(feedback.EVENTS)),
    ).fetchone()
    if unknown is not None:
        raise _invalid(generation)
    return cardinality


def _outcome_rows(db, generation):
    """Final business result per exposed candidate, weighted per inquiry."""
    placeholders = ",".join("?" for _ in BUSINESS_OUTCOMES)
    return db.execute(
        f"""
        WITH ranked AS (
            SELECT r.impression, r.item, r.event,
                   row_number() OVER (PARTITION BY r.impression, r.item
                                      ORDER BY r.seq DESC) AS rn
            FROM responses r JOIN impressions i ON i.id = r.impression
            WHERE i.generation = ? AND r.event IN ({placeholders})
        ),
        final AS (
            SELECT impression, item, event FROM ranked WHERE rn = 1
        )
        SELECT f.event,
               COUNT(*) AS candidate_count,
               COALESCE(SUM(1.0 / e.size), 0.0) AS inquiry_weight
        FROM final f JOIN review_exposure e ON e.impression = f.impression
        GROUP BY f.event
        ORDER BY f.event
        """,
        (generation, *BUSINESS_OUTCOMES),
    ).fetchall()


def summarize(db, generation):
    """Deterministic, read-only summary for one released generation."""
    integer(generation, "generation", 1)
    try:
        cardinality = _prepare(db, generation)

        impressions = len(cardinality)
        nonempty = sum(size > 0 for _, size in cardinality)
        empty = impressions - nonempty
        candidate_exposures = sum(size for _, size in cardinality)

        candidate_outcomes = {event: 0 for event in OUTCOME_ORDER}
        weighted_outcomes = {event: 0.0 for event in OUTCOME_ORDER}
        for row in _outcome_rows(db, generation):
            candidate_outcomes[row["event"]] = row["candidate_count"]
            weighted_outcomes[row["event"]] = round(row["inquiry_weight"], 9)

        unresolved_candidates = candidate_exposures - sum(candidate_outcomes.values())
        resolved_weight = round(sum(weighted_outcomes.values()), 9)
        unresolved_weight = round(nonempty - resolved_weight, 9)
        # Total inquiry weight is always the number of non-empty inquiries;
        # empty inquiries contribute their zero completion weight in the ratio.
        total_inquiry_weight = float(nonempty)

        candidate_rates = {event: _rate(candidate_outcomes[event], candidate_exposures)
                           for event in OUTCOME_ORDER}
        weighted_rates = {event: _rate(weighted_outcomes[event], nonempty)
                          for event in OUTCOME_ORDER}

        main_ratio = weighted_rates["completed"]
        return {
            "generation": generation,
            "impressions": impressions,
            "nonempty_impressions": nonempty,
            "empty_impressions": empty,
            "empty_result_rate": _rate(empty, impressions),
            "candidate_exposures": candidate_exposures,
            "candidate_outcomes": candidate_outcomes,
            "unresolved_candidates": unresolved_candidates,
            "candidate_outcome_rates": candidate_rates,
            "inquiry_weights": weighted_outcomes,
            "total_inquiry_weight": round(total_inquiry_weight, 9),
            "unresolved_inquiry_weight": unresolved_weight,
            "inquiry_outcome_rates": weighted_rates,
            "main_ratio": main_ratio,
            "thresholds": {"add_candidates_below": ADD_CANDIDATES_THRESHOLD,
                           "rectify_below": RECTIFY_THRESHOLD},
            "decision": decision(main_ratio),
            "candidate_side": {"decision": decision(main_ratio), "main_ratio": main_ratio},
            "inquiry_side": {"decision": decision(main_ratio), "main_ratio": main_ratio},
        }
    finally:
        db.execute("DROP TABLE IF EXISTS review_pair")
        db.execute("DROP TABLE IF EXISTS review_exposure")


def _rate_delta(new, old):
    if new is None or old is None:
        return None
    return round(new - old, 6)


def _delta(current, previous):
    return {
        "impressions": current["impressions"] - previous["impressions"],
        "candidate_exposures": current["candidate_exposures"] - previous["candidate_exposures"],
        "candidate_outcomes": {
            event: current["candidate_outcomes"][event] - previous["candidate_outcomes"][event]
            for event in OUTCOME_ORDER},
        "inquiry_weights": {
            event: round(current["inquiry_weights"][event] - previous["inquiry_weights"][event], 9)
            for event in OUTCOME_ORDER},
        "main_ratio": _rate_delta(current["main_ratio"], previous["main_ratio"]),
    }


def measurements(db, generation):
    release = releases.get_release(db, generation)
    current = summarize(db, generation)
    parent = release["parent"]
    previous = summarize(db, releases.get_release(db, parent)["generation"]) if parent is not None else None
    return {**current, "previous": previous,
            "delta": _delta(current, previous) if previous is not None else None}


def batch_review(db):
    """Review every released generation in one consistent read snapshot."""
    generations = [row["generation"] for row in
                   db.execute("SELECT generation FROM releases ORDER BY generation")]
    summaries = [summarize(db, generation) for generation in generations]
    total_nonempty = sum(item["nonempty_impressions"] for item in summaries)
    total_weighted_completed = round(
        sum(item["inquiry_weights"]["completed"] for item in summaries), 9)
    main_ratio = _rate(total_weighted_completed, total_nonempty)
    return {
        "generations": generations,
        "generation_count": len(generations),
        "total_impressions": sum(item["impressions"] for item in summaries),
        "total_candidate_exposures": sum(item["candidate_exposures"] for item in summaries),
        "total_nonempty_impressions": total_nonempty,
        "total_empty_impressions": sum(item["empty_impressions"] for item in summaries),
        "total_inquiry_weight": round(float(total_nonempty), 9),
        "total_completed_inquiry_weight": total_weighted_completed,
        "main_ratio": main_ratio,
        "thresholds": {"add_candidates_below": ADD_CANDIDATES_THRESHOLD,
                       "rectify_below": RECTIFY_THRESHOLD},
        "decision": decision(main_ratio),
        "summaries": summaries,
    }
