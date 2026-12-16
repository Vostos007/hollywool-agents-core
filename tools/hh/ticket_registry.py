"""ticket_registry: the ONE source of the hh-ticket command contract.

hh-ticket turns a staff complaint thread into one GitHub issue. The model
side never names a title, a body or a user: the exact command shape is

    hh-ticket create [--slot N] --repo OWNER/NAME

and the listener builds the issue itself from the trusted trigger record
(fixed title pattern, class, permalink, marker line — no message text, no
author, no names/phones/emails).

This module is imported by BOTH borders that must agree (the PreToolUse
deny hook's `_ticket_allowed` and the listener-side sayd.handle_ticket):
`validate` takes the already-split argument words and returns
{"op", "slot", "repo"}, or None for anything outside the contract — wrong
op, unknown flags, duplicated flags, positionals, a zero/oversized slot or
a repo that is not a plain OWNER/NAME. WHICH repos are allowed is not a
shape question: sayd checks the [work] repos allowlist from routes.toml
(fail closed) on its own, exactly like gh reads [github].repos.
"""
from __future__ import annotations

import re

OP_NAMES = frozenset({"create"})
# hh-say/hh-read slot semantics: a plain 1..99 integer, no leading zero.
SLOT_RE = re.compile(r"[1-9]\d{0,1}")
# GitHub owner/name: owner 1-39, name 1-100 (the same shape routing uses).
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}$")


def validate(words: list[str]) -> dict | None:
    """{"op", "slot", "repo"} for split hh-ticket arguments, or None.

    `slot` is None when omitted (hh-say semantics: with one target the slot
    may be left out). Every flag may appear once, in any order; `--slot N`
    and `--slot=N` are both accepted; nothing else is.
    """
    if not words or not all(isinstance(word, str) and word and "\n" not in word for word in words):
        return None
    op, args = words[0], words[1:]
    if op not in OP_NAMES:
        return None
    slot: int | None = None
    repo: str | None = None
    seen: set[str] = set()
    args_iter = iter(args)
    for arg in args_iter:
        option, equals, value = arg.partition("=")
        if option == "--slot":
            if option in seen:
                return None
            if not equals:
                value = next(args_iter, None)
            if not isinstance(value, str) or not SLOT_RE.fullmatch(value):
                return None
            slot = int(value)
        elif option == "--repo":
            if option in seen:
                return None
            if not equals:
                value = next(args_iter, None)
            if not isinstance(value, str) or not REPO_NAME_RE.fullmatch(value):
                return None
            repo = value
        else:
            return None
        seen.add(option)
    if repo is None:
        return None
    return {"op": op, "slot": slot, "repo": repo}
