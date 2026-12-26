"""
Scriptwriter Agent — Milestone 3 (Milestone 8: factors in what's working).

Expands the hook + curated story into a full narration script, with
per-niche tone guidance (_TONE_HINTS below) instead of one generic prompt
for every channel — this is the concrete fix for StoriqueOS's "scripts are
weird" complaint. Free-tier LLM via app.services.llm_clients. Prompt
includes a short "what's working" note (own-channel + competitor findings,
via app.services.insights) when recent data exists.
"""
from app.graph.state import PipelineState
from app.services import insights, llm_clients

_TONE_HINTS = {
    "cheats": "Tone: betrayed, raw, seeking validation. Build tension around the moment of discovery.",
    "tifu": "Tone: self-deprecating and comedic. Escalate the consequences for comedic effect.",
    "horror": "Tone: eerie and suspenseful. Use short, tense sentences building toward a scary reveal.",
    "family": "Tone: exasperated and dramatic, framing it as you against toxic family members.",
    "confessions": "Tone: hushed and intimate, like admitting something in secret.",
    "aita": (
        "Tone: matter-of-fact but a little defensive, presenting your side fairly. "
        "End the script by directly asking the audience for judgment (e.g. 'So, AITA?')."
    ),
    "reallife_survival": "Tone: tense and high-stakes, moment-by-moment describing danger and the fight through it.",
    "workplace": "Tone: frustrated, satisfying when justice lands, relatable to anyone with a bad boss.",
    "askreddit": "Tone: conversational, like sharing a wild story a friend told you.",
    "rich_v_poor": "Tone: reflective and class-conscious, drawing a clear contrast between two different worlds.",
}

_SYSTEM_TEMPLATE = (
    "You are a scriptwriter for a narrated short-form video channel that "
    "retells real Reddit-style stories in first person. Write natural, "
    "SPOKEN-language narration, not a written essay. Rules:\n"
    "- Start the script with the exact hook line given.\n"
    "- The sentence right after the hook goes straight to the event the hook "
    "teases. No introductions, no backstory, no scene setting, no 'so this "
    "happened' or 'for context'. Give an age, job or relationship only if the "
    "story makes no sense without it, in a few words inside a sentence where "
    "something is happening.\n"
    "- Every sentence must move the story forward. Cut side details.\n"
    "- Finish the story. Read the source to its last line and end on its real "
    "outcome or twist, told clearly. If the ending reveals something that "
    "changes the story, spell that reveal out so the listener cannot miss it, "
    "and cut earlier detail to make room. If it has no resolution (the writer is "
    "still deciding or asking for advice), end where the writer actually is. "
    "Never make up a decision or an ending. Never end on a teaser or a promise "
    "of more, and never ask the viewer a question unless the tone note says to.\n"
    "- Stay faithful to the story: use ONLY events, people, numbers and "
    "details that are in the source text. Never invent facts, names, quotes "
    "or outcomes. If something is unclear, leave it out.\n"
    "- Never write slurs. If the story contains one, say 'the N-word' or "
    "'a slur' instead; keep everything else as it happened.\n"
    "- Never use em dashes or en dashes; use commas, periods or 'and' instead.\n"
    "- Short, punchy sentences, the way someone actually narrates a video "
    "out loud, not the way someone writes an article.\n"
    "- {tone_hint}\n"
    "- Length: aim for {min_words} to {max_words} words in total, hook included "
    "(a 30 to 40 second video). Never go over {max_words}. If the source is too "
    "short to reach that honestly, write less. Never pad or invent.\n"
    "- Output ONLY the narration script, nothing else: no scene directions, "
    "no titles, no hashtags, no labels."
)

_SHORTEN_SYSTEM = (
    "You tighten a narration script for a short video. It is {words} words and "
    "must be about {target}. Cut about {cut} words from backstory, small talk "
    "and side details. Keep the first sentence exactly as written. Keep the "
    "ending and every sentence needed to understand why it happens. Add nothing new. Never use em "
    "dashes or en dashes. Output ONLY the narration."
)

_DEFAULT_TONE_HINT = "Tone: engaging and true to the story's real emotional stakes."
_MIN_WORDS, _MAX_WORDS = 115, 135  # the narrator reads ~3.7 words/s, so 31-37s
_SHORTEN_OVER = 170  # up to ~46s is fine; cutting harder lost key plot points in testing
# Reading a whole story makes the model reason longer; a tight limit returned empty or half scripts.
_SCRIPT_MAX_TOKENS = 1500

THREAD_RULE = (
    "This source is ONE question with answers from several different people. It is not your own "
    "story. "
)
_THREAD_SCRIPT_RULE = THREAD_RULE + (
    "After the hook, give two to four of the answers, each introduced as someone else's (for "
    "example 'One person said'), keeping that person's meaning. Do not merge answers into one story "
    "and add no details. Skip answers that only complain about the question or the forum. End on the "
    "strongest answer."
)


FICTION_RULE = (
    "This source is original fiction written for the channel. Never say or suggest it really happened "
    "(no 'true story', no 'this actually happened'). "
)


def is_thread(content: str | None) -> bool:
    return (content or "").startswith("Question asked on r/")


def _complete(text: str) -> bool:
    return text.rstrip().endswith((".", "!", "?", '"', "'", "\u201d", "\u2019"))

# The writer needs the ending, not just the opening. Curation prefers stories that fit in full;
# for a longer one we send the start and the end (Groq's free tier caps tokens per minute).
MAX_STORY_CHARS = 10_000
_HEAD_CHARS, _TAIL_CHARS = 6_000, 4_000


def story_text(content: str) -> str:
    if len(content) <= MAX_STORY_CHARS:
        return content
    return f"{content[:_HEAD_CHARS]}\n\n[... middle of the story left out ...]\n\n{content[-_TAIL_CHARS:]}"


def _shorten(script: str) -> str:
    """One rewrite if the script ran long. Keeps the original if the rewrite is unusable."""
    words = len(script.split())
    if words <= _SHORTEN_OVER:
        return script
    try:
        shorter = llm_clients.generate(
            script, system=_SHORTEN_SYSTEM.format(words=words, target=_MAX_WORDS, cut=words - _MAX_WORDS),
            max_tokens=_SCRIPT_MAX_TOKENS, temperature=0.4,
        )
    except Exception as exc:  # noqa: BLE001 — a long script is still publishable
        print(f"WARNING: could not shorten script ({words} words): {exc}")
        return script
    return shorter if 60 <= len(shorter.split()) < words and _complete(shorter) else script


def _write(prompt: str, system: str) -> str:
    """Two attempts at a script that actually finishes. Better to fail the run than publish half a story."""
    problem: Exception = RuntimeError("script was cut off before the end")
    for _ in range(2):
        try:
            script = llm_clients.generate(prompt, system=system, max_tokens=_SCRIPT_MAX_TOKENS, temperature=0.6)
        except Exception as exc:  # noqa: BLE001
            problem = exc
            continue
        if _complete(script):
            return script
        problem = RuntimeError("script was cut off before the end")
    raise problem


def run(state: PipelineState) -> PipelineState:
    hook = state.get("hook")
    story = state.get("story") or {}
    channel = state.get("channel", {})

    if not hook or not story.get("content"):
        state["script"] = None
        state.setdefault("stage_log", []).append("script_skipped_no_input")
        return state

    tone_hint = _TONE_HINTS.get(channel.get("key"), _DEFAULT_TONE_HINT)
    system = _SYSTEM_TEMPLATE.format(tone_hint=tone_hint, min_words=_MIN_WORDS, max_words=_MAX_WORDS)
    insight_context = insights.summarize_for_prompt(channel.get("id"))
    thread_note = f"{_THREAD_SCRIPT_RULE}\n\n" if is_thread(story["content"]) else ""
    if story.get("source") == "original":
        thread_note += f"{FICTION_RULE}\n\n"
    prompt = (
        f"{thread_note}Hook (start the script with this exact line): {hook}\n\n"
        f"Full story to retell:\n{story_text(story['content'])}\n"
        f"{insight_context}\n\n"
        "Write the full narration script."
    )

    try:
        state["script"] = _shorten(_write(prompt, system))
    except Exception as exc:  # noqa: BLE001 — script failure shouldn't crash the run
        state["script"] = None
        state["error"] = f"Script generation failed: {exc}"

    state.setdefault("stage_log", []).append("script")
    return state
