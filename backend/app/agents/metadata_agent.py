"""
Metadata Agent — Milestone 6 (Milestone 8: reads via the shared insights module).

Caption/hashtag generation is trend/competitor-driven, not LLM-only: reads
recent findings for this channel (via app.services.insights — both
Competitor-Scan's market data and, since Milestone 8, the Feedback Agent's
own-channel performance data) and feeds them into the LLM call that writes
the title/description/tags. If no recent competitor scan exists (or it's
gone stale), triggers one synchronously first — see
competitor_scan_agent.py's docstring for why it's invoked lazily here
rather than on its own schedule for this particular purpose.
"""
import json
import re

from app.agents import competitor_scan_agent
from app.graph.state import PipelineState
from app.services import insights, llm_clients
from app.services.content_filter import NO_DASH_RULE, soften, strip_dashes

_SYSTEM = (
    "You write YouTube metadata for a short-form narrated video retelling a "
    "real story. Rules:\n"
    "- Title: under 100 characters, punchy, curiosity-driven, matching this "
    "niche's conventions.\n"
    "- Use ONLY facts present in the story title and hook below. Never invent "
    "details, numbers, dollar amounts, names, ages or outcomes. If the source "
    "is a question (e.g. an AskReddit thread), the title may pose that same "
    "question or tease the answers — never state made-up specifics.\n"
    f"- {NO_DASH_RULE}\n"
    "- Description: 2-3 sentences, then a line of relevant hashtags.\n"
    "- If given examples of what's currently working for other creators or "
    "on this channel, let that inform your style and hashtag choices — but "
    "never copy a title or hashtag verbatim.\n"
    'Output strict JSON only: {"title": "...", "description": "...", "tags": ["...", ...]}'
)


_FICTION_NOTE = "This is an original fictional story, not a real account. #fiction"
_REAL_CLAIM_RE = re.compile(r"true\s*stor|real\s*stor|real[\s-]*life|actually\s+happened|really\s+happened|based\s+on", re.I)


def _label_fiction(meta: dict, title_fallback: str) -> None:
    """Deterministic, so an original story can never be published as if it were real."""
    if _REAL_CLAIM_RE.search(meta["title"]):
        meta["title"] = title_fallback[:100]
    body = " ".join(w for w in re.split(r"(?<= )", meta["description"]) if not _REAL_CLAIM_RE.search(w)).replace("  ", " ")
    meta["description"] = f"{_FICTION_NOTE}\n\n{body.strip()}"[:4900]
    meta["tags"] = [t for t in meta["tags"] if not _REAL_CLAIM_RE.search(t)] + ["fiction"]


def run(state: PipelineState) -> PipelineState:
    story = state.get("story") or {}
    channel = state.get("channel", {})
    channel_id = channel.get("id")
    title_fallback = story.get("title") or "Untitled"

    if not insights.get_recent(channel_id, source="competitor_scan", limit=1):
        competitor_scan_agent.run(channel)  # persists a fresh Insight row, if it succeeds

    insight_context = insights.summarize_for_prompt(channel_id)

    is_thread = (story.get("content") or "").startswith("Question asked on r/")
    thread_rule = (
        "This video reads several different answers to ONE Reddit question. The title MUST be built "
        "from the question itself (keep its meaning; you may shorten it or add a short curiosity tag "
        "like 'The answers are wild'). Do NOT describe any single answer's anecdote in the title.\n"
        if is_thread else ""
    )
    fiction = story.get("source") == "original"
    if fiction:
        thread_rule += "This is original FICTION. Never call it true or real, in the title, description or tags.\n"
    prompt = (
        f"{thread_rule}Channel niche: {channel.get('niche', 'general')}\n"
        f"Story title: {story.get('title', '')}\n"
        f"Hook: {state.get('hook', '')}\n"
        f"{insight_context}\n\n"
        "Write the metadata."
    )

    try:
        raw = llm_clients.generate(prompt, system=_SYSTEM, max_tokens=300)
        parsed = json.loads(raw)
        state["metadata"] = {
            "title": (parsed.get("title") or title_fallback)[:100],
            "description": parsed.get("description", ""),
            "tags": parsed.get("tags", []),
        }
    except Exception as exc:  # noqa: BLE001 — metadata failure shouldn't crash the run
        state["metadata"] = {"title": title_fallback, "description": "", "tags": []}
        state["error"] = f"Metadata generation failed: {exc}"

    meta = state["metadata"]
    meta["title"] = strip_dashes(soften(meta.get("title"))) or "Untitled"
    meta["description"] = strip_dashes(soften(meta.get("description"))) or ""
    meta["tags"] = [strip_dashes(t) for t in (meta.get("tags") or []) if isinstance(t, str)]

    if fiction:
        _label_fiction(meta, title_fallback)

    credit = state.get("background_credit")
    if credit:
        meta = state["metadata"]
        meta["description"] = f"{meta.get('description', '').rstrip()}\n\n{credit}"[:4900]

    state.setdefault("stage_log", []).append("metadata")
    return state
