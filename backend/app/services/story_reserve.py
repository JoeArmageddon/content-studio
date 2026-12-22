"""
Spare stories for source outages.

Every healthy fetch banks the best unused candidates per channel. When the
live source gives curation nothing usable (the Reddit archive has gone down
for days at a time), it picks from here instead. Stories are kept best-first
and dropped once used.
"""
from app.core.db import SessionLocal
from app.core.models import Story, StoryReserve

MAX_PER_CHANNEL = 40  # about 13 days at 3 videos a day
_FIELDS = ("source", "title", "content", "subreddit", "score", "num_comments")


def save(channel_id: int, candidates: list[dict]) -> int:
    """Adds unused candidates, removes used ones, trims to the best. Returns how many are banked."""
    db = SessionLocal()
    try:
        used = {sid for (sid,) in db.query(Story.source_id).filter(Story.used.is_(True)) if sid}
        rows = {r.source_id: r for r in db.query(StoryReserve).filter(StoryReserve.channel_id == channel_id)}
        stored = set(rows)
        for c in candidates:
            sid = c.get("source_id")
            if not sid or not c.get("content"):
                continue
            row = rows.get(sid)
            if row is None:
                row = rows[sid] = StoryReserve(channel_id=channel_id, source_id=sid)
            for field in _FIELDS:
                setattr(row, field, c.get(field))

        ranked = sorted((r for sid, r in rows.items() if sid not in used), key=lambda r: r.score or 0, reverse=True)
        keep = {r.source_id for r in ranked[:MAX_PER_CHANNEL]}
        for sid, row in rows.items():
            if sid in keep:
                db.add(row)
            elif sid in stored:
                db.delete(row)
        db.commit()
        return len(keep)
    finally:
        db.close()


def load(channel_id: int) -> list[dict]:
    db = SessionLocal()
    try:
        rows = db.query(StoryReserve).filter(StoryReserve.channel_id == channel_id).all()
        return [{"source_id": r.source_id, **{f: getattr(r, f) for f in _FIELDS},
                 "score": r.score or 0, "num_comments": r.num_comments or 0} for r in rows]
    finally:
        db.close()
