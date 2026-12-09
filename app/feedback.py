from sqlite3 import IntegrityError
from uuid import uuid4

from app.errors import BusinessError, Forbidden, Missing
from app.jsoncodec import dump, load, text

EVENTS = {"opened", "selected", "completed", "rejected"}


def expose(db, actor, generation, result):
    impression = uuid4().hex
    ids = list(dict.fromkeys(item["id"] for item in result["items"]))
    db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
               (impression, actor, generation, dump(ids)))
    return impression


def record(db, actor, payload):
    key = text(payload.get("impression_id"), "impression", 32)
    item = text(payload.get("item_id"), "item", 80)
    event = text(payload.get("event"), "event", 30)
    if event not in EVENTS:
        raise BusinessError("Unknown feedback event")
    row = db.execute("SELECT * FROM impressions WHERE id=?", (key,)).fetchone()
    if row is None:
        raise Missing("Impression does not exist")
    if row["actor"] != actor:
        raise Forbidden("Impression belongs to a different actor")
    if item not in load(row["ids"]):
        raise BusinessError("Item was absent from the recorded response")
    # A receipt belongs to exactly one impression/generation.  The unique
    # constraint turns a retried receipt into an idempotent no-op instead of
    # double counting or attaching the item to a different exposure.
    try:
        db.execute(
            "INSERT INTO responses(impression,item,event) VALUES (?,?,?)",
            (key, item, event))
    except IntegrityError as error:
        exists = db.execute(
            "SELECT 1 FROM responses WHERE impression=? AND item=? AND event=?",
            (key, item, event)).fetchone()
        if exists is None:
            raise BusinessError("Feedback could not be recorded") from error
        saved = False
    else:
        saved = True
    return {"impression_id": key, "item_id": item, "event": event,
            "generation": row["generation"], "recorded": saved}
