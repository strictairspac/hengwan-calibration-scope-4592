"""Backward-compatible measurement facade.

The review module owns the corrected accounting (last receipt wins, inquiry
weights, a single main ratio).  This facade keeps the historical field names
used by the audit endpoint and its clients; new callers should use
``app.review`` directly.
"""
from app import review

# Events that resolve a candidate into one business result.  ``opened`` is only
# a viewing signal and never a final outcome.
LEGACY_EVENTS = review.OUTCOME_ORDER


def _legacy_events(summary):
    return {event: count for event, count in summary["candidate_outcomes"].items() if count}


def _distinct_exposed_items(db, generation):
    row = db.execute(
        "SELECT COUNT(DISTINCT je.value) FROM impressions i, json_each(i.ids) je "
        "WHERE i.generation=?", (generation,)).fetchone()
    return row[0]


def _legacy_view(db, summary):
    return {
        **summary,
        # Legacy aliases for older audit clients.
        "events": _legacy_events(summary),
        "exposures": summary["candidate_exposures"],
        "distinct_exposed_items": _distinct_exposed_items(db, summary["generation"]),
    }


def measurements(db, generation):
    result = review.measurements(db, generation)
    view = _legacy_view(db, result)
    if result["previous"] is not None:
        view["previous"] = _legacy_view(db, result["previous"])
        view["delta"] = {
            "impressions": result["delta"]["impressions"],
            "exposures": result["delta"]["candidate_exposures"],
            "events": dict(result["delta"]["candidate_outcomes"]),
            "main_ratio": result["delta"]["main_ratio"],
        }
    return view
