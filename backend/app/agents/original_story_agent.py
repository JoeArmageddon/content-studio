"""
Original Story Agent: the last resort when there is no story to use.

Looks at which of the channel's stories have actually done well, then writes a
completely new one in that spirit. These are ORIGINAL FICTION and are labelled
as such everywhere downstream (story card, narration prompts, title rules and
description). Never used for channels whose premise is real accounts.
"""
import re
import uuid

import sqlalchemy as sa

from app.core.config import settings
from app.services import llm_clients
from app.services.content_filter import NO_DASH_RULE, strip_dashes
from app.services.vector_store import find_duplicate

SOURCE = "original"
# "Real-Life" survival and "what Reddit answered" would be fake accounts even with a label.
_EXCLUDED = {"reallife_survival", "askreddit"}
_WORKED_VIEWS = 30  # a video below this never really got shown, so it teaches nothing
_COPY_RUN = 8  # this many consecutive words shared with an example counts as copying

_SYSTEM = (
    "You write ORIGINAL FICTION for a short narrated video channel. First work out what the channel's "
    "best performing stories have in common (how they open, what is at stake, where they turn, how they "
    "end). Then write one completely new story that uses those strengths.\n"
    "Rules:\n"
    "- New characters, setting, situation and ending. Never reuse a plot, twist or sentence from the examples.\n"
    "- First person, plain spoken English, 170 to 220 words.\n"
    "- A concrete, surprising event in the first sentence, a clear turn, and a definite ending.\n"
    "- No real people, brands, companies, schools or identifiable places. No slurs, sexual content, "
    "self-harm, or harm to children.\n"
    "- Never claim or suggest it really happened.\n"
    f"- {NO_DASH_RULE}\n"
    "Output exactly three parts and nothing else:\n"
    "PATTERN: one sentence on what the best stories share\n"
    "TITLE: a short title\n"
    "STORY: the story"
)


def _examples(db, channel_id: int) -> tuple[list, list]:
    """(best performers, weak ones). Borrows other channels' hits when this one has too few."""
    query = sa.text(
        "select v.story_title title, v.views, c.key channel, "
        "(select substr(s.content, 1, 700) from stories s where s.channel_id = v.channel_id and s.title = v.story_title limit 1) body "
        "from videos v join channels c on c.id = v.channel_id "
        "where v.status = 'published' and v.story_title is not null and (cast(:cid as integer) is null or v.channel_id = :cid) "
        "order by v.views desc nulls last limit :n"
    )
    mine = [r for r in db.execute(query, {"cid": channel_id, "n": 5}).mappings() if (r["views"] or 0) >= _WORKED_VIEWS]
    if len(mine) < 3:
        titles = {r["title"] for r in mine}
        mine += [r for r in db.execute(query, {"cid": None, "n": 5}).mappings() if r["title"] not in titles]
    weak = db.execute(
        sa.text("select story_title from videos where channel_id = :cid and status = 'published' "
                "and story_title is not null and coalesce(views, 0) <= 2 order by id desc limit 4"),
        {"cid": channel_id},
    ).scalars().all()
    return mine[:5], list(weak)


def _copies(story: str, examples: list) -> bool:
    words = re.findall(r"[a-z']+", story.lower())
    runs = {" ".join(words[i : i + _COPY_RUN]) for i in range(len(words) - _COPY_RUN + 1)}
    for e in examples:
        other = " ".join(re.findall(r"[a-z']+", (e["body"] or "").lower()))
        if any(run in other for run in runs):
            return True
    return False


def write(db, channel: dict) -> dict | None:
    """A candidate story, or None if this channel may not use fiction or nothing usable came back."""
    key, channel_id = channel.get("key"), channel.get("id")
    if not settings.original_fiction_fallback or key in _EXCLUDED or not channel_id:
        return None

    best, weak = _examples(db, channel_id)
    recent = db.execute(
        sa.text("select title from stories where channel_id = :cid and source = :src order by id desc limit 15"),
        {"cid": channel_id, "src": SOURCE},
    ).scalars().all()
    shown = "\n\n".join(
        f"[{r['views']} views, {r['channel']} channel] {r['title']}\n{r['body'] or ''}" for r in best
    )
    prompt = (
        f"Channel: {channel.get('name') or key}. Niche: {channel.get('niche', 'storytelling')}.\n"
        "Write for THIS niche. Examples from other channels are only there for their openings and pacing.\n\n"
        f"Best performing stories:\n{shown or '(none yet)'}\n\n"
        f"Recent stories that did badly: {weak}\n"
        f"Already written, so do something different: {list(recent)}"
    )

    for _ in range(2):
        try:
            raw = llm_clients.generate(prompt, system=_SYSTEM, max_tokens=1500, temperature=0.9)
        except Exception as exc:  # noqa: BLE001 — no story is the existing failure, keep it that way
            print(f"WARNING: could not write an original story for {key}: {exc}")
            return None
        m = re.search(r"PATTERN:\s*(.*?)\s*TITLE:\s*(.*?)\s*STORY:\s*(.*)", raw, re.S)
        if not m:
            continue
        pattern, title, story = (strip_dashes(x.strip().strip("*").strip()) or "" for x in m.groups())
        if not title or not 120 <= len(story.split()) <= 320 or _copies(story, best) or find_duplicate(db, None, title):
            continue
        print(f"{key}: no story available, wrote an original one ('{title}'). What has worked: {pattern}")
        return {
            "source": SOURCE, "source_id": f"original-{uuid.uuid4().hex[:12]}", "title": title,
            "content": story, "subreddit": None, "score": 0, "num_comments": 0,
        }
    print(f"WARNING: original story for {key} was unusable twice")
    return None
