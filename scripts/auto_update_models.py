"""
Auto-update dead models in llm_client.py TASK_CHAINS and GEMINI_MODELS.

Reads model_health.py output to find dead models, queries live provider
APIs for current model lists, and patches the file. Designed to run from
CI after model_health.py exits 1 (dead models found).

Exit codes:
  0 — file patched successfully (or no dead models)
  1 — could not resolve a replacement; manual intervention needed
"""

import json
import os
import re
import sys


def get_live_gemini_models() -> list[str]:
    """Return Flash/Lite model IDs from the Gemini API, newest first."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return []
    try:
        from google import genai
        client = genai.Client(api_key=api_key)
        models = []
        for m in client.models.list():
            name = m.name
            if not name:
                continue
            model_id = name.replace("models/", "")
            if "flash" in model_id.lower() or "lite" in model_id.lower():
                models.append(model_id)
        return sorted(models, reverse=True)
    except Exception as e:
        print(f"  Warning: could not list Gemini models: {e}")
        return []


def get_live_groq_models() -> list[str]:
    """Return available Groq model IDs."""
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        return []
    try:
        from groq import Groq
        client = Groq(api_key=api_key)
        return [m.id for m in client.models.list().data]
    except Exception as e:
        print(f"  Warning: could not list Groq models: {e}")
        return []


def find_replacement(dead_model: str, backend: str,
                     live_gemini: list[str], live_groq: list[str]) -> str | None:
    """Pick a replacement for a dead model from the live list."""
    if backend == "gemini":
        is_lite = "lite" in dead_model.lower()
        version = _extract_version(dead_model)
        candidates = live_gemini
        best = None
        best_ver = 0.0
        for c in candidates:
            c_is_lite = "lite" in c.lower()
            if is_lite != c_is_lite:
                continue
            c_ver = _extract_version(c)
            if c_ver > best_ver and c != dead_model:
                best = c
                best_ver = c_ver
        if best:
            return best
        for c in candidates:
            c_ver = _extract_version(c)
            if c_ver > best_ver and c != dead_model:
                best = c
                best_ver = c_ver
        return best

    if backend == "groq":
        prefix = dead_model.rsplit("-", 1)[0] if "-" in dead_model else dead_model
        for m in live_groq:
            if m.startswith(prefix) and m != dead_model:
                return m
    return None


def _extract_version(model_id: str) -> float:
    """Pull a numeric version like 3.8 from 'gemini-3.8-flash'."""
    match = re.search(r"(\d+\.\d+)", model_id)
    return float(match.group(1)) if match else 0.0


def patch_file(filepath: str, replacements: dict[str, str]) -> bool:
    """Replace dead model IDs in the file. Returns True if anything changed."""
    text = open(filepath).read()
    original = text
    for old, new in replacements.items():
        text = text.replace(f'"{old}"', f'"{new}"')
    if text == original:
        return False
    with open(filepath, "w") as f:
        f.write(text)
    return True


def main():
    from llm_client import TASK_CHAINS

    dead_models: list[tuple[str, str]] = []
    health_output = os.environ.get("HEALTH_OUTPUT", "")
    for line in health_output.splitlines():
        if "[DEAD]" in line:
            match = re.search(r"\[DEAD\]\s+(\w+):(.+?)\s+—", line)
            if match:
                dead_models.append((match.group(1), match.group(2)))

    if not dead_models:
        print("No dead models to replace.")
        return

    print(f"Dead models to replace: {dead_models}")

    live_gemini = get_live_gemini_models()
    live_groq = get_live_groq_models()
    print(f"Live Gemini Flash/Lite models: {live_gemini}")
    print(f"Live Groq models: {len(live_groq)} total")

    replacements: dict[str, str] = {}
    failures: list[str] = []

    for backend, model in dead_models:
        replacement = find_replacement(model, backend, live_gemini, live_groq)
        if replacement:
            replacements[model] = replacement
            print(f"  {backend}:{model} -> {replacement}")
        else:
            failures.append(f"{backend}:{model}")
            print(f"  {backend}:{model} -> NO REPLACEMENT FOUND")

    if not replacements:
        print("\nNo replacements found for any dead model.")
        sys.exit(1)

    filepath = os.path.join(os.path.dirname(__file__), "llm_client.py")
    changed = patch_file(filepath, replacements)

    if changed:
        print(f"\nPatched {filepath}")
    else:
        print("\nNo text matched in file (models may already be updated).")

    if failures:
        print(f"\nWARNING: could not find replacements for: {failures}")
        sys.exit(1)


if __name__ == "__main__":
    main()
