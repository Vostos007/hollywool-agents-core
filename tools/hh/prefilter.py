"""Small-talk prefilter and batch settings for H_H (pure; wired into listener/turns).

Owner decision 26.11.2026: a message that, after the leading `<@bot>` tag is
removed, is only a short acknowledgement («спасибо», «ок», «понял», 👍, a
`:shortcode:` …) starts no model turn; it is audited as `prefiltered`. Config
is the `[prefilter]` section of routes.toml. Unlike the rights readers in
roles.py this one fails OPEN towards the model: a missing, disabled, empty or
broken section switches the filter off and every message reaches the model
exactly as before — a broken list must never swallow a staff message.

Never filtered, whatever the list says (the listener enforces the context
rules, this module the text rules):
* «да» and «нет» (a token from NEVER_FILTERED anywhere in the message);
* a task author's bare approval word (roles.is_bare_approval) — the
  listener checks the authority;
* messages with files or attachments (has_files);
* a reply in a thread where the bot's last message was a question or the
  cardinal-action notice, or where a points-adjustment proposal waits for
  its button (listener);
* service commands (they are answered before the filter is consulted).

Batching (same decision): several messages of one author in one thread (or
one DM) that arrive less than `[batch] window_s` apart run as ONE model turn;
`max_wait_s` caps the wait from the first message. `0` switches either off;
a missing or broken section means batching is off (the old behavior).
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping

# A message longer than this is never "just an acknowledgement".
MAX_ACK_CHARS = 80

# Short answers that carry a decision: never treated as small talk, even if
# a hand-edited list names them.
NEVER_FILTERED = frozenset({"да", "нет", "yes", "no", "не", "неа"})

# Batch bounds: a value outside [0, MAX_BATCH_S] invalidates the section.
MAX_BATCH_S = 3600

_SHORTCODE_RE = re.compile(r":[a-z0-9_+'\-]+:", re.IGNORECASE)
_WORD_RE = re.compile(r"\w+|\+")
# Punctuation and spaces that may surround the tokens without meaning.
_FILLER_RE = re.compile(r"[\s.,;:!?…\"'«»()\-—–]+")
# Emoji modifiers that are not category So: ZWJ, variation selectors, keycap.
_EMOJI_JOINERS = frozenset({"‍", "️", "︎", "⃣"})


def _section(config: object, name: str) -> dict:
    section = config.get(name) if isinstance(config, Mapping) else None
    return section if isinstance(section, dict) else {}


def _is_emoji_char(char: str) -> bool:
    if char in _EMOJI_JOINERS:
        return True
    category = unicodedata.category(char)
    # So: pictographs, dingbats (👍 🙏 ❤); Sk covers skin-tone modifiers.
    return category == "So" or (category == "Sk" and 0x1F3FB <= ord(char) <= 0x1F3FF)


def _strip_emoji(text: str) -> tuple[str, bool]:
    """The text without shortcodes and emoji characters, and whether any were found."""
    stripped = _SHORTCODE_RE.sub(" ", text)
    found = stripped != text
    kept = []
    for char in stripped:
        if _is_emoji_char(char):
            found = True
            kept.append(" ")
        else:
            kept.append(char)
    return "".join(kept), found


def _normal_word(word: str) -> str:
    return word.casefold().replace("ё", "е")


def ack_rules(config: object) -> tuple[frozenset[str], bool] | None:
    """(ack words, emoji-only counts) from `[prefilter]`; None = filter off.

    Fail open: `enabled` must be the boolean true and `acks` a non-empty list
    of non-empty strings — anything else (missing section, false, a wrong
    type, one bad entry) switches the filter off. A list entry made only of
    emoji (👍, ❤️) needs no word: `emoji_only` (default true) already covers
    every emoji-only message. Entries from NEVER_FILTERED are dropped.
    """
    section = _section(config, "prefilter")
    if section.get("enabled") is not True:
        return None
    acks = section.get("acks")
    if not isinstance(acks, list) or not acks:
        return None
    emoji_only = section.get("emoji_only", True)
    if not isinstance(emoji_only, bool):
        return None
    words: set[str] = set()
    for entry in acks:
        if not isinstance(entry, str) or not entry.strip() or len(entry) > MAX_ACK_CHARS:
            return None
        rest, _found = _strip_emoji(entry)
        for word in _WORD_RE.findall(rest):
            words.add(_normal_word(word))
    words -= NEVER_FILTERED
    if not words and not emoji_only:
        return None
    return frozenset(words), emoji_only


def is_ack(content: object, rules: tuple[frozenset[str], bool] | None) -> bool:
    """True when the whole message is acknowledgement words and/or emoji.

    Case and punctuation do not matter («Спасибо!!», «ок.», «👍👍»); every
    remaining word must be in the list, «да»/«нет» never pass, and anything
    else (a mention, a link, a digit, a question) keeps the message for the
    model. Junk in, False out; never raises.
    """
    if rules is None or not isinstance(content, str):
        return False
    words_allowed, emoji_only = rules
    text = content.strip()
    if not text or len(text) > MAX_ACK_CHARS or "?" in text:
        return False  # «ок?», «понял?» ask something
    rest, had_emoji = _strip_emoji(text)
    words = _WORD_RE.findall(rest)
    leftover = _FILLER_RE.sub("", _WORD_RE.sub("", rest))
    if leftover:
        return False  # <@U…>, links, symbols: not small talk
    normal = [_normal_word(word) for word in words]
    if any(word in NEVER_FILTERED for word in normal):
        return False
    if not normal:
        return had_emoji and emoji_only
    return all(word in words_allowed for word in normal)


def may_confirm(content: object) -> bool:
    """A task author's short message that may be a confirmation: never filtered.

    Wider than roles.is_bare_approval: any approval word among the tokens
    («ок, спасибо», «ок 👍») or any emoji at all (👍🏻 with a skin tone,
    `:+1::skin-tone-2:`) — an owner or Svetlana thumbs-up must reach the
    model as before. Never raises.
    """
    if not isinstance(content, str):
        return False
    from tools.hh import roles

    if roles.is_bare_approval(content):
        return True
    rest, had_emoji = _strip_emoji(content)
    if had_emoji:
        return True
    tokens = {_normal_word(word) for word in re.findall(r"\w+|\+1|\+", rest)}
    return bool(tokens & roles.BARE_APPROVAL_TOKENS)


def has_files(event: object) -> bool:
    """A message carrying files or attachments always reaches the model."""
    if not isinstance(event, Mapping):
        return False
    if event.get("subtype") == "file_share":
        return True
    return any(event.get(key) for key in ("files", "attachments", "upload"))


def batch_settings(config: object) -> tuple[float, float]:
    """(window_s, max_wait_s) from `[batch]`; (0, 0) = batching off.

    Missing or broken values (not a number, a bool, negative, above
    MAX_BATCH_S) switch batching off: the old one-turn-per-drain behavior.
    """
    section = _section(config, "batch")
    values = []
    for key in ("window_s", "max_wait_s"):
        value = section.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not 0 <= value <= MAX_BATCH_S:
            return 0.0, 0.0
        values.append(float(value))
    return values[0], values[1]


def kind_windows(config: object) -> tuple[float, float]:
    """(dm_window_s, mention_window_s) from `[batch]`; default 0 = the turn runs at once.

    DMs and @H_H mentions are answered fast (owner, review #68): the shared
    window_s applies only to bot threads in working channels and [intake].
    A missing or broken value is 0, never a delay.
    """
    section = _section(config, "batch")
    values = []
    for key in ("dm_window_s", "mention_window_s"):
        value = section.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not 0 <= value <= MAX_BATCH_S:
            value = 0
        values.append(float(value))
    return values[0], values[1]
