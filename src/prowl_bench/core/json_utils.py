"""JSON extraction from LLM responses — handles code fences, trailing commas, etc."""

from __future__ import annotations

import json
import logging
import re

log = logging.getLogger("prowl_bench.json")


def _repair_json(raw: str) -> str:
    """Drop trailing commas and escape raw control characters, both only outside/inside string literals
    as appropriate: a tab between tokens is valid JSON whitespace and must stay as is."""
    out, in_str, esc = [], False, False
    for i, ch in enumerate(raw):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            elif ch in "\n\r\t":
                ch = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}[ch]
            out.append(ch)
            continue
        if ch == '"':
            in_str = True
        elif ch == ",":
            j = i + 1
            while j < len(raw) and raw[j] in " \t\r\n":
                j += 1
            if j < len(raw) and raw[j] in "}]":
                continue
        out.append(ch)
    return "".join(out)


def _json_candidates(text: str) -> list[str]:
    cands = [m.group(1) for m in re.finditer(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL)]
    cands.append(text)
    return cands


_JSON_START = re.compile(r'\{\s*"|\[\s*\{')


def _is_cut_off(raw: str) -> bool:
    """True when `raw` opens like real JSON and the text ends before that bracket closes."""
    if not _JSON_START.match(raw):
        return False
    depth, in_str, esc = 0, False, False
    for ch in raw:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0:
                return False
    return True


def _decode_first(raw: str):
    """Longest JSON object/array in the text, trying every '{'/'[' start, so leading prose such as
    '[Note] Result: {...}' does not stop the search at the bracketed note.

    The search stops at an answer cut off by the token limit: what decodes inside it is a fragment
    (one test of a plan, the `dimensions` of a score), and callers would read it as the whole."""
    dec = json.JSONDecoder()
    best, best_len = None, -1
    for i, ch in enumerate(raw):
        if ch not in "{[":
            continue
        for attempt in (raw[i:], _repair_json(raw[i:])):
            try:
                obj, end = dec.raw_decode(attempt)
            except (json.JSONDecodeError, RecursionError):
                continue
            if isinstance(obj, (dict, list)) and end > best_len:
                best, best_len = obj, end
            break
        else:
            if _is_cut_off(raw[i:]):
                break
    if best_len < 0:
        raise ValueError("no JSON")
    return best


def _extract(text: str):
    for cand in _json_candidates(text):
        try:
            return _decode_first(cand)
        except ValueError:
            continue
    raise ValueError("no JSON")


def extract_json(text: str) -> dict | list:
    """Extract JSON from an LLM response: code fences, leading prose (even bracketed),
    trailing commas, raw control characters inside strings. Structural tabs are left alone."""
    try:
        return _extract(text)
    except ValueError:
        log.warning("JSON extraction failed. Full response (%d chars): %s", len(text), text[:1000])
        raise ValueError(f"No JSON found in response: {text[:200]}") from None
