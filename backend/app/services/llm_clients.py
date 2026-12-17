"""
LLM client wrappers — Milestone 3.

Groq (free tier) is tried first for Hook/Scriptwriter/Script QA agents,
Google Gemini (free tier) as fallback if Groq isn't configured or fails —
mirrors StoriqueOS's provider choice, which already proved workable on the
free tier. Raises a clear error (not a silent empty string) when neither is
configured, so callers can decide how to degrade gracefully.
"""
import re
import time
from typing import Optional

from app.core.config import settings

# Groq's free tier caps tokens per MINUTE (8000 for gpt-oss-120b); a burst (several agents back to
# back, or a manual test during a scheduled run) gets a 429 that says how long to wait. Waiting
# it out beats failing the whole run, and there is no other provider configured to fall back to.
_GROQ_RATE_LIMIT_RETRIES = 3
_MAX_RATE_LIMIT_WAIT = 30.0
_DAILY_LIMIT_PAUSE = 900.0  # once a model's day is used up, skip it for this long instead of asking again
_exhausted_until: dict[str, float] = {}


def _is_daily_limit(exc: Exception) -> bool:
    """A 429 about the per-day allowance (requests or tokens) will not clear within a retry or two."""
    text = str(exc).lower()
    return ("429" in text or "rate limit" in text) and ("per day" in text or "(rpd)" in text or "(tpd)" in text)


def _rate_limit_wait(exc: Exception) -> float | None:
    """Seconds to wait if exc is a rate-limit error, else None."""
    text = str(exc)
    if "429" not in text and "rate limit" not in text.lower():
        return None
    m = re.search(r"try again in (?:(\d+)m)?\s*([\d.]+)s", text)
    wait = (int(m.group(1) or 0) * 60 + float(m.group(2)) + 1.0) if m else 10.0
    return min(wait, _MAX_RATE_LIMIT_WAIT)

_GEMINI_MODEL = "gemini-1.5-flash"  # NOT re-verified — likely retired like Groq's Llama was; confirm before relying on this fallback

# Reasoning models (openai/gpt-oss-*) spend part of max_tokens on hidden
# reasoning, so a tight limit (e.g. the Hook Agent's 60) can come back as an
# EMPTY string with finish_reason="length" — caught when the Llama model we
# originally hardcoded was retired by Groq and its replacement was tested.
_REASONING_HEADROOM_TOKENS = 300


class LLMNotConfigured(RuntimeError):
    """Raised when neither GROQ_API_KEY nor GEMINI_API_KEY is set."""


def _generate_groq(model: str, prompt: str, system: Optional[str], max_tokens: int, temperature: float) -> str:
    from groq import Groq  # imported lazily — only needed on this path

    client = Groq(api_key=settings.groq_api_key)
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    extra = {}
    if "gpt-oss" in model:
        extra["reasoning_effort"] = "low"
        max_tokens += _REASONING_HEADROOM_TOKENS

    resp = client.chat.completions.create(
        model=model,
        messages=messages,
        max_tokens=max_tokens,
        temperature=temperature,
        **extra,
    )
    text = (resp.choices[0].message.content or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()  # some models print their reasoning inline
    if not text:
        raise RuntimeError(
            f"Groq model {model} returned empty content "
            f"(finish_reason={resp.choices[0].finish_reason})"
        )
    return text


class _DailyLimit(RuntimeError):
    """The model's per-day allowance is used up."""


def _generate_groq_retrying(model: str, prompt: str, system: Optional[str], max_tokens: int, temperature: float) -> str:
    """One model: wait out per-minute limits, but raise _DailyLimit straight away on a per-day one."""
    for attempt in range(_GROQ_RATE_LIMIT_RETRIES + 1):
        try:
            return _generate_groq(model, prompt, system, max_tokens, temperature)
        except Exception as exc:  # noqa: BLE001
            if _is_daily_limit(exc):
                _exhausted_until[model] = time.time() + _DAILY_LIMIT_PAUSE
                raise _DailyLimit("daily limit") from exc
            wait = _rate_limit_wait(exc)
            if wait is None or attempt >= _GROQ_RATE_LIMIT_RETRIES:
                raise
            print(f"WARNING: Groq rate limit, waiting {wait:.0f}s then retrying ({attempt + 1}/{_GROQ_RATE_LIMIT_RETRIES})")
            time.sleep(wait)
    raise RuntimeError("unreachable")


def _generate_gemini(prompt: str, system: Optional[str], max_tokens: int, temperature: float) -> str:
    import google.generativeai as genai  # imported lazily

    genai.configure(api_key=settings.gemini_api_key)
    model = genai.GenerativeModel(_GEMINI_MODEL, system_instruction=system)
    resp = model.generate_content(
        prompt,
        generation_config={"max_output_tokens": max_tokens, "temperature": temperature},
    )
    return resp.text.strip()


def generate(
    prompt: str,
    system: Optional[str] = None,
    max_tokens: int = 500,
    temperature: float = 0.9,
) -> str:
    """Groq first, Gemini fallback. Raises if neither is configured or both fail."""
    errors = []

    if settings.groq_api_key:
        models = [settings.groq_model] + [m.strip() for m in settings.groq_fallback_models.split(",") if m.strip()]
        available = [m for m in models if _exhausted_until.get(m, 0) <= time.time()]
        if not available:
            errors.append("groq: every model has used its daily allowance")
        for model in available:
            try:
                return _generate_groq_retrying(model, prompt, system, max_tokens, temperature)
            except _DailyLimit as exc:
                print(f"WARNING: Groq model {model} has used its daily allowance, trying the next one")
                errors.append(f"groq {model}: {exc}")
            except Exception as exc:  # noqa: BLE001 — another kind of failure: don't spend the other models' allowance on it
                errors.append(f"groq {model}: {exc}")
                break

    if settings.gemini_api_key:
        try:
            return _generate_gemini(prompt, system, max_tokens, temperature)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"gemini: {exc}")

    if errors:
        raise RuntimeError(f"All configured LLM providers failed: {'; '.join(errors)}")
    raise LLMNotConfigured(
        "No LLM configured — set GROQ_API_KEY or GEMINI_API_KEY in backend/.env "
        "(both have free tiers; see .env.example)"
    )
