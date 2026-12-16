"""
Provider-agnostic LLM client with task-based model routing.

Backends (Western/allied-origin only):
- Groq (GPT-OSS 120b primary, 20b secondary; Llama models removed Sep 2026)
- Gemini (4 Hydrogen primary, 3.8 Flash, 3.6 Flash, 3.5 Flash-Lite, 3.1 Flash-Lite as fallback)

Each task maps to a specific model fallback chain. The editorial/synthesis
chain never contains 8B — enforced by assertion.
"""

import json
import os
import re
import sys
import time

# ---------------------------------------------------------------------------
# Task → model routing table (CO §7)
# ---------------------------------------------------------------------------
# Each task defines a chain of (backend, model) pairs tried in order.
# "groq" models are tried before any "gemini" model per project policy.

# Models that break under Groq's strict json_object response_format.
NO_JSON_MODE = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}

TASK_CHAINS: dict[str, list[tuple[str, str]]] = {
    "discovery": [
        ("groq", "openai/gpt-oss-120b"),
        ("groq", "openai/gpt-oss-20b"),
        ("gemini", "gemini-4-hydrogen"),
        ("gemini", "gemini-3.8-flash"),
        ("gemini", "gemini-3.6-flash"),
        ("gemini", "gemini-3.5-flash-lite"),
        ("gemini", "gemini-3.1-flash-lite"),
    ],
    "summarize": [
        ("groq", "openai/gpt-oss-120b"),
        ("groq", "openai/gpt-oss-20b"),
        ("gemini", "gemini-4-hydrogen"),
        ("gemini", "gemini-3.8-flash"),
        ("gemini", "gemini-3.6-flash"),
        ("gemini", "gemini-3.5-flash-lite"),
        ("gemini", "gemini-3.1-flash-lite"),
    ],
    "editorial": [
        ("groq", "openai/gpt-oss-120b"),
        ("gemini", "gemini-4-hydrogen"),
        ("gemini", "gemini-3.8-flash"),
        ("gemini", "gemini-3.6-flash"),
        ("gemini", "gemini-3.5-flash-lite"),
        ("gemini", "gemini-3.1-flash-lite"),
    ],
    "verify": [
        ("groq", "openai/gpt-oss-120b"),
        ("gemini", "gemini-4-hydrogen"),
        ("gemini", "gemini-3.8-flash"),
        ("gemini", "gemini-3.6-flash"),
        ("gemini", "gemini-3.5-flash-lite"),
        ("gemini", "gemini-3.1-flash-lite"),
    ],
    "emergency": [
        ("groq", "openai/gpt-oss-120b"),
        ("gemini", "gemini-4-hydrogen"),
        ("gemini", "gemini-3.8-flash"),
        ("gemini", "gemini-3.6-flash"),
        ("gemini", "gemini-3.5-flash-lite"),
        ("gemini", "gemini-3.1-flash-lite"),
    ],
}

# Hard constraint: 8B must never appear in editorial/finalize chains.
for _task in ("editorial", "verify"):
    for _be, _model in TASK_CHAINS[_task]:
        assert "8b" not in _model.lower(), f"8B model in {_task} chain: {_model}"

GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

DEFAULT_DELAY = 5
REQUEST_DELAY = int(os.environ.get("LLM_DELAY_SECONDS", str(DEFAULT_DELAY)))
MAX_RETRIES = int(os.environ.get("LLM_MAX_RETRIES", "3"))


class ProjectError(Exception):
    """Unrecoverable error (bad key, banned project, spending cap)."""


class QuotaExhausted(Exception):
    """Daily quota exhausted for a model — caller should checkpoint and exit 0."""
    def __init__(self, model: str, scope: str = "daily"):
        self.model = model
        self.scope = scope
        super().__init__(f"Quota exhausted for {model} ({scope})")


# ---------------------------------------------------------------------------
# Rate-limit budget tracking (from Groq response headers)
# ---------------------------------------------------------------------------

_budget: dict[str, dict] = {}
_exhausted_models: set[str] = set()
_no_reasoning_params: set[str] = set()
# Models whose *daily* quota is gone. Tracked separately: if a whole chain
# fails and any member is daily-exhausted, the stage checkpoints instead of
# recording a hard failure.
_daily_exhausted: set[str] = set()


def get_budget() -> dict[str, dict]:
    return dict(_budget)


def _update_budget_from_headers(model: str, headers: dict):
    info = {}
    for key, field in [
        ("x-ratelimit-remaining-requests", "remaining_requests"),
        ("x-ratelimit-remaining-tokens", "remaining_tokens"),
        ("retry-after", "retry_after"),
        ("x-ratelimit-reset-requests", "reset_requests"),
        ("x-ratelimit-reset-tokens", "reset_tokens"),
    ]:
        val = headers.get(key)
        if val is not None:
            try:
                info[field] = int(val) if field.startswith("remaining") else val
            except (ValueError, TypeError):
                info[field] = val
    if info:
        _budget[model] = info


def _check_budget_before_call(model: str, min_tokens: int = 2000):
    b = _budget.get(model)
    if not b:
        return
    remaining = b.get("remaining_tokens")
    if remaining is not None and remaining < min_tokens:
        _exhausted_models.add(model)
        _daily_exhausted.add(model)
        return


def _parse_json(text: str):
    cleaned = (text or "").strip()
    fence = re.match(r"^```(?:json)?\s*\n?(.*?)```\s*$", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    return _extract_json(cleaned)


def _extract_json(text: str):
    """
    Pull JSON out of prose-wrapped output (reasoning models emit commentary
    around the answer). Tries every candidate opener and keeps the largest
    valid parse, so stray braces in prose don't win over the real payload.
    """
    best = None
    best_len = 0
    for start, ch in enumerate(text):
        if ch not in "{[":
            continue
        end = _match_balanced(text, start)
        if end is None or end - start <= best_len:
            continue
        try:
            candidate = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, (dict, list)):
            best = candidate
            best_len = end - start
    return best


def _match_balanced(text: str, start: int):
    """Index of the bracket closing text[start], or None if unbalanced."""
    opener = text[start]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return i
    return None


def _classify_error(e: Exception) -> str:
    msg = str(e).lower()
    if any(p in msg for p in [
        "api key expired", "api_key_invalid", "api key not valid",
        "invalid api key", "permission denied", "project has been deleted",
        "account is inactive", "unauthorized",
    ]):
        return "project"
    if "spending cap" in msg and "429" in msg:
        return "project"
    if "429" in msg or "resource_exhausted" in msg or "rate limit" in msg or "503" in msg or "unavailable" in msg:
        if "limit: 0" in msg:
            return "model_404"
        if any(w in msg for w in ["daily", "day", "24h"]):
            return "daily_limit"
        if "exceeded your current quota" in msg or "quota" in msg:
            return "quota_exhausted"
        return "rate_limit"
    if "404" in msg or "not found" in msg or "model_not_found" in msg:
        return "model_404"
    return "transient"


# ---------- Groq backend ----------

_groq_client = None


def _get_groq_client():
    global _groq_client
    if _groq_client is not None:
        return _groq_client
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        return None
    try:
        from groq import Groq
    except ImportError:
        print("  [groq] SDK not installed (pip install groq)", flush=True)
        return None
    _groq_client = Groq(api_key=api_key)
    return _groq_client


def _groq_generate(prompt: str, model: str, temperature: float):
    client = _get_groq_client()
    if client is None:
        raise RuntimeError("Groq backend unavailable (no key or SDK)")

    if model in _exhausted_models:
        print(f"  [groq:{model}] skipped (quota exhausted earlier)", flush=True)
        return None

    _check_budget_before_call(model)

    for attempt in range(MAX_RETRIES + 1):
        try:
            print(f"  [groq:{model} attempt {attempt + 1}/{MAX_RETRIES + 1}]", end=" ", flush=True)
            kwargs = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": temperature,
            }
            # GPT-OSS is a reasoning model: without this its chain-of-thought
            # lands in message.content ahead of the JSON. It also 400s under
            # Groq's strict json_object mode, so JSON comes from the prompt.
            if model in NO_JSON_MODE and model not in _no_reasoning_params:
                kwargs["reasoning_format"] = "hidden"
                kwargs["reasoning_effort"] = "low"
            if model not in NO_JSON_MODE:
                kwargs["response_format"] = {"type": "json_object"}
            resp = client.chat.completions.create(**kwargs)
            raw_resp = getattr(resp, "_raw_response", None) or getattr(resp, "http_response", None)
            if raw_resp and hasattr(raw_resp, "headers"):
                _update_budget_from_headers(model, dict(raw_resp.headers))

            text = resp.choices[0].message.content
            parsed = _parse_json(text)
            if parsed is None:
                print("JSON parse failed, retrying...", flush=True)
                if attempt < MAX_RETRIES:
                    time.sleep(10)
                    continue
                return None
            print("OK", flush=True)
            return parsed
        except Exception as e:
            kind = _classify_error(e)
            preview = str(e)[:150]
            if (
                "reasoning" in str(e).lower()
                and model not in _no_reasoning_params
            ):
                print("reasoning params rejected, retrying without", flush=True)
                _no_reasoning_params.add(model)
                continue
            if kind == "project":
                print(f"\n  FATAL: {preview}", flush=True)
                raise ProjectError(str(e)) from e
            if kind == "daily_limit":
                print(f"daily quota exhausted, trying next model", flush=True)
                _exhausted_models.add(model)
                _daily_exhausted.add(model)
                return None
            if kind == "quota_exhausted":
                print(f"quota exhausted, skipping for rest of run", flush=True)
                _exhausted_models.add(model)
                return None
            if kind == "model_404":
                print(f"not available", flush=True)
                return None
            if kind == "rate_limit":
                if attempt < MAX_RETRIES:
                    wait = 30 * (attempt + 1)
                    print(f"rate-limited, waiting {wait}s...", flush=True)
                    time.sleep(wait)
                else:
                    print(f"exhausted retries", flush=True)
                    return None
            else:
                print(f"error: {preview}", flush=True)
                if attempt < MAX_RETRIES:
                    time.sleep(10)
                else:
                    return None
    return None


# ---------- Gemini backend ----------

_gemini_client = None


def _get_gemini_client():
    global _gemini_client
    if _gemini_client is not None:
        return _gemini_client
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    try:
        from google import genai
    except ImportError:
        print("  [gemini] SDK not installed (pip install google-genai)", flush=True)
        return None
    _gemini_client = genai.Client(api_key=api_key)
    return _gemini_client


def _gemini_generate(prompt: str, model: str, temperature: float):
    client = _get_gemini_client()
    if client is None:
        raise RuntimeError("Gemini backend unavailable (no key or SDK)")

    if model in _exhausted_models:
        print(f"  [gemini:{model}] skipped (quota exhausted earlier)", flush=True)
        return None

    from google.genai import types

    for attempt in range(MAX_RETRIES + 1):
        try:
            print(f"  [gemini:{model} attempt {attempt + 1}/{MAX_RETRIES + 1}]", end=" ", flush=True)
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=temperature,
                ),
            )
            parsed = _parse_json(resp.text)
            if parsed is None:
                print("JSON parse failed, retrying...", flush=True)
                if attempt < MAX_RETRIES:
                    time.sleep(15)
                    continue
                return None
            print("OK", flush=True)
            return parsed
        except Exception as e:
            kind = _classify_error(e)
            preview = str(e)[:150]
            if kind == "project":
                print(f"\n  FATAL: {preview}", flush=True)
                raise ProjectError(str(e)) from e
            if kind == "daily_limit":
                print(f"daily quota exhausted, trying next model", flush=True)
                _exhausted_models.add(model)
                _daily_exhausted.add(model)
                return None
            if kind == "quota_exhausted":
                print(f"quota exhausted, skipping for rest of run", flush=True)
                _exhausted_models.add(model)
                return None
            if kind == "model_404":
                print(f"not available", flush=True)
                return None
            if kind == "rate_limit":
                if attempt < MAX_RETRIES:
                    wait = 60 * (attempt + 1)
                    print(f"rate-limited, waiting {wait}s...", flush=True)
                    time.sleep(wait)
                else:
                    print(f"exhausted retries", flush=True)
                    return None
            else:
                print(f"error: {preview}", flush=True)
                if attempt < MAX_RETRIES:
                    time.sleep(15)
                else:
                    return None
    return None


# ---------- Backend dispatch ----------

_BACKEND_DISPATCH = {
    "groq": _groq_generate,
    "gemini": _gemini_generate,
}


# ---------- Public API ----------

def generate_json(
    prompt: str,
    *,
    task: str = "summarize",
    backend: str | None = None,
    temperature: float = 0.3,
):
    """
    Generate a JSON response using the model chain for `task`.

    If `backend` is provided (legacy callers), a flat fallback is used:
    all Groq models then all Gemini models. New callers should use `task`.
    """
    if backend is not None:
        # Legacy path: flat chain through all models in backend order
        chain = _build_legacy_chain(backend)
    else:
        chain = TASK_CHAINS.get(task)
        if chain is None:
            raise ValueError(f"Unknown task: {task}")

    for be, model in chain:
        impl = _BACKEND_DISPATCH.get(be)
        if impl is None:
            continue
        try:
            result = impl(prompt, model, temperature)
        except (ProjectError, QuotaExhausted):
            raise
        except RuntimeError as e:
            print(f"  [{be}] unavailable: {e}", flush=True)
            continue
        if result is not None:
            return result
        print(f"  [{be}:{model}] failed, trying next", flush=True)

    # Only checkpoint the stage once the whole chain is gone. A single model
    # hitting its daily cap must not stop a run that still has models left.
    starved = [m for _, m in chain if m in _daily_exhausted]
    if starved:
        raise QuotaExhausted(starved[0], "daily")

    print("  WARNING: All models exhausted, returning None", file=sys.stderr, flush=True)
    return None


def _build_legacy_chain(backend: str) -> list[tuple[str, str]]:
    chain: list[tuple[str, str]] = []
    chain.extend(("gemini", m) for m in GEMINI_MODELS)
    return chain


def throttle(extra_delay: int = 0):
    total = REQUEST_DELAY + extra_delay
    if total > 0:
        print(f"  [throttle {total}s]", flush=True)
        time.sleep(total)
