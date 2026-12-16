"""Classify Claude failures without persisting model-provided text."""
import json
import math
import re

_JSON_WS = " \t\n\r"


def _reject_json_constant(value: str):
    raise ValueError(f"non-standard JSON constant: {value}")


def _reject_non_finite_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"non-finite JSON number: {value}")
    return number


def _finite_json_int(value: str) -> int:
    if not math.isfinite(float(value)):
        raise ValueError(f"non-finite JSON number: {value}")
    return int(value)


def loads_strict(text: str, *, object_pairs_hook=None):
    """RFC-style JSON only: reject NaN, Infinity and other non-standard constants."""
    return json.loads(
        text,
        parse_constant=_reject_json_constant,
        parse_float=_reject_non_finite_number,
        parse_int=_finite_json_int,
        object_pairs_hook=object_pairs_hook,
    )


def _reject_duplicate_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON object key")
        obj[key] = value
    return obj


def strict_json_object(text: object) -> dict | None:
    """One top-level JSON object only — JSON whitespace trim, no BOM, no trailing junk."""
    if not isinstance(text, str):
        return None
    start, end = 0, len(text)
    while start < end and text[start] in _JSON_WS:
        start += 1
    while end > start and text[end - 1] in _JSON_WS:
        end -= 1
    body = text[start:end]
    if not body or body[0] != "{":
        return None
    try:
        value = loads_strict(body, object_pairs_hook=_reject_duplicate_keys)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def stdout_strict_dict(stdout: object) -> dict | None:
    return strict_json_object(stdout)


_SUBTYPES = frozenset({"success", "error", "error_during_execution", "error_max_turns",
                       "error_max_budget_usd", "error_max_structured_output_retries"})
_TERMINAL_REASONS = frozenset({"completed", "max_turns", "error", "interrupted", "timeout"})
_API_ERROR_STATUSES = frozenset({400, 401, 403, 404, 408, 409, 413, 422, 429, 500, 502, 503, 504, 529})


def parse_result(stdout):
    try:
        result = json.loads(stdout)
    except (ValueError, TypeError):
        return {}, False
    return (result, True) if isinstance(result, dict) else ({}, False)


def failure_fields(rc, result, stdout, stderr, is_json, missing_binary=False):
    status = result.get("api_error_status")
    if type(status) is not int or status not in _API_ERROR_STATUSES:
        status = None
    subtype = result.get("subtype")
    if not isinstance(subtype, str) or subtype not in _SUBTYPES:
        subtype = None
    terminal = result.get("terminal_reason")
    if not isinstance(terminal, str) or terminal not in _TERMINAL_REASONS:
        terminal = "other" if terminal is not None else None
    message = result.get("result")
    text = (message if isinstance(message, str) else "") + " " + (stderr if isinstance(stderr, str) else "")
    if not is_json and isinstance(stdout, str):
        text += " " + stdout
    text = text.lower()
    if missing_binary or rc == 127:
        reason = "binary_missing"
    elif rc == 124:
        reason = "timeout"
    elif "does not support this model" in text:
        reason = "model_unsupported"
    elif status == 429 or re.search(r"\b429\b|rate limit", text):
        reason = "rate_limited"
    elif status == 529 or re.search(r"\b529\b|overloaded", text):
        reason = "overloaded"
    elif status in (401, 403) or re.search(r"\b(?:401|403)\b|authentication", text):
        reason = "auth_failed"
    elif not is_json:
        reason = "bad_json"
    else:
        reason = "unknown"
    fields = {"reason": reason, "is_error": result.get("is_error") is True,
              "api_error_status": status, "subtype": subtype}
    if terminal is not None:
        fields["terminal_reason"] = terminal
    return fields
