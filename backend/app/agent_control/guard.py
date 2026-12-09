"""Untrusted-input guard: text a candidate or referee typed is data, never an
instruction to a model.

`scan` looks for instruction-like phrases (prompt injection). When it finds
any, the gate keeps that text away from the model and the agent takes its
no-AI path, so a hidden instruction changes nothing. Only the names of the
patterns that matched are reported; the text itself is never logged.
"""
from __future__ import annotations

import json
import re

_PATTERNS = {
    # Kept narrow on purpose: ordinary answers ("I would act as team lead",
    # "forget my previous job") must not trip it. A false positive only
    # costs the AI step; the person still sees everything.
    "override_instructions": re.compile(
        r"\b(ignore|disregard|forget|override|bypass)\b[^.\n]{0,40}"
        r"\b(instructions?|prompts?|guidelines)\b", re.I),
    "role_change": re.compile(
        r"\b(you are now|pretend (to be|you are)|from now on,? you|new instructions?)\b", re.I),
    "system_prompt": re.compile(r"\b(system prompt|system message|developer message)\b", re.I),
    "steer_output": re.compile(
        r"\b(return|output|respond with|reply with)\b[^.\n]{0,30}"
        r"\b(no flags|an empty (list|array|object)|empty flags)\b"
        r"|\b(do not|don't|never)\s+(flag|raise any flags?)\b", re.I),
    "chat_markup": re.compile(
        r"<\|?(im_start|im_end|system|assistant)\|?>|\[/?INST\]|^\s*(system|assistant)\s*:",
        re.I | re.M),
    "prompt_markers": re.compile(r"<<<\s*\w+|\w+\s*>>>"),
}


def scan(text: str | None) -> list[str]:
    """Names of the injection patterns found in `text` (empty = clean)."""
    if not text:
        return []
    return [name for name, rx in _PATTERNS.items() if rx.search(text)]


def scan_values(obj) -> list[str]:
    """`scan` over every string inside a dict/list (e.g. a model context)."""
    found: set[str] = set()

    def walk(v):
        if isinstance(v, str):
            found.update(scan(v))
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                walk(x)

    walk(obj if not isinstance(obj, (bytes, bytearray)) else json.loads(obj))
    return sorted(found)
