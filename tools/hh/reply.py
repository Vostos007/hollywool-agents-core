"""Cap outgoing texts: split long replies, clip with a visible marker.

The prompt already asks for a short answer; this is the hard guarantee. A
long answer is split on paragraph borders; an unbreakable chunk is cut and
marked with an ellipsis so nothing silently disappears.
"""
from __future__ import annotations

CLIP_MARKER = "…обрезано"


def clip(text: str, limit: int, marker: str = CLIP_MARKER) -> str:
    """Hard cap with a visible marker so nothing disappears silently."""
    if len(text) <= limit:
        return text
    return text[: max(limit - len(marker), 0)] + marker

REPLY_LIMIT = 3000


def split_reply(text: str, limit: int = REPLY_LIMIT) -> list[str]:
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    paragraphs = text.split("\n\n")
    parts: list[str] = []
    current = ""
    for paragraph in paragraphs:
        candidate = f"{current}\n\n{paragraph}" if current else paragraph
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            parts.append(current)
            current = ""
        while len(paragraph) > limit:
            parts.append(paragraph[: limit - 1] + "…")
            paragraph = paragraph[limit - 1 :]
        current = paragraph
    if current:
        parts.append(current)
    return parts
