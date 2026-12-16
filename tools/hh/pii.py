"""Redaction shared by staff posts, complaint snapshots and the hh-ops server."""
import re
from collections.abc import Iterator
from itertools import pairwise
from unicodedata import category, decimal, normalize

_EMAIL_LOCAL = r"[\w.!#$%&'*+/=?^\x60{|}~-]"
_EMAIL_RE = re.compile(
    rf'(?:"[^"\r\n]+"|(?<!{_EMAIL_LOCAL}){_EMAIL_LOCAL}+)@(?:[\w-]+\.)+[\w-]+',
    re.IGNORECASE,
)

CREDENTIAL_MASK = "[учётные данные скрыты]"
_CREDENTIAL_RE = re.compile(
    r"(?i)\b(?:(?:(?:proxy-)?authorization|(?:set-)?cookie|(?:x-)?api-key)[ \t]*[:=][^\r\n]*"
    r"|bearer[ \t]+[^\s,;]+"
    r"|(?:xox[abposr]|xapp|sk|ghp|gho|github_pat)[-_][A-Za-z0-9_\-]{8,}"
    r"|\btoken=[^\s&'\"]+"
    r"|[A-Za-z0-9+/]{40,}={0,2})",
)


def mask_emails(text: str) -> str:
    return _EMAIL_RE.sub("[почта скрыта]", text)


def mask_credentials(text: str) -> str:
    return _CREDENTIAL_RE.sub(CREDENTIAL_MASK, text)


NUMBER_MASK = "[номер скрыт]"
_EXTRA_SEPARATORS = frozenset("\u200b\u200c\u200d\u2060\ufeff\u2212./")
_MIN_DIGITS, _MAX_DIGITS = 15, 19
_GROUPED_LAYOUTS = ((4, 4, 4, 4), (4, 4, 4, 4, 3), (4, 6, 5))


def _is_separator(char: str) -> bool:
    kind = category(char)
    return kind.startswith("Z") or kind in {"Cc", "Pd"} or char in _EXTRA_SEPARATORS


def _digit_runs(text: str) -> Iterator[tuple[list[int], list[int], list[int]]]:
    """Yield each separator-connected run with source offsets and group boundaries."""
    digits, offsets, boundaries = [], [], []
    in_group = False
    for offset, source in enumerate(text):
        # Preserve the source span even when one character folds to several.
        for char in normalize("NFKC", source):
            if char.isdecimal():
                if not in_group:
                    boundaries.append(len(digits))
                    in_group = True
                digits.append(decimal(char))
                offsets.append(offset)
            else:
                in_group = False
                if digits and not _is_separator(char):
                    yield digits, offsets, [*boundaries, len(digits)]
                    digits, offsets, boundaries = [], [], []
    if digits:
        yield digits, offsets, [*boundaries, len(digits)]


def _passes_luhn(digits: list[int]) -> bool:
    doubled = (digit * 2 for digit in digits[-2::-2])
    checksum = sum(digits[-1::-2]) + sum(value if value < 10 else value - 9 for value in doubled)
    return checksum % 10 == 0


def _grouped_windows(boundaries: list[int], sizes: tuple[int, ...], index: int) -> Iterator[tuple[int, int]]:
    for layout in _GROUPED_LAYOUTS:
        end = index + len(layout)
        if sizes[index:end] == layout:
            yield boundaries[index], boundaries[end]


def _candidate_windows(boundaries: list[int]) -> Iterator[tuple[int, int]]:
    """Yield candidate digit spans in start order so overlaps can be merged."""
    lengths = range(_MIN_DIGITS, _MAX_DIGITS + 1)
    sizes = tuple(right - left for left, right in pairwise(boundaries))
    for index, size in enumerate(sizes):
        left, right = boundaries[index:index + 2]
        if size > _MAX_DIGITS:
            for length in lengths:
                yield left, left + length
            for length in reversed(lengths):
                yield right - length, right
        elif size >= _MIN_DIGITS:
            yield left, right
        else:
            yield from _grouped_windows(boundaries, sizes, index)


def _card_spans(text: str) -> Iterator[tuple[int, int]]:
    for digits, offsets, boundaries in _digit_runs(text):
        for left, right in _candidate_windows(boundaries):
            if 2 <= digits[left] <= 6 and _passes_luhn(digits[left:right]):
                yield offsets[left], offsets[right - 1] + 1


def _merge_overlaps(spans: Iterator[tuple[int, int]]) -> Iterator[tuple[int, int]]:
    first = next(spans, None)
    if first is None:
        return
    start, end = first
    for left, right in spans:
        # Overlaps can also arise from one source character (e.g. ½ → 1⁄2).
        if left < end:
            end = max(end, right)
        else:
            yield start, end
            start, end = left, right
    yield start, end


def mask_cards(text: str) -> str:
    """Mask group-aligned cards without changing surrounding source text."""
    pieces, written = [], 0
    for start, end in _merge_overlaps(_card_spans(text)):
        pieces.extend((text[written:start], NUMBER_MASK))
        written = end
    pieces.append(text[written:])
    return "".join(pieces)


# --- phone masking (RU digit skeleton) -------------------------------------

def _phone_candidates(text: str):
    """Yield whole candidate spans and tails when any token-aligned window matches."""
    # Tokens retain original offsets; letters, commas, semicolons and long
    # joiner gaps separate candidates. No token is ever split.
    tokens = []
    candidate = 0
    i = 0
    gap_start = 0
    while i < len(text):
        ch = text[i]
        if ch.isdecimal():
            if i - gap_start > 5:
                candidate += 1
            start = i
            while i < len(text) and text[i].isdecimal():
                i += 1
            tokens.append((start, i, candidate))
            gap_start = i
        else:
            if ch in ',;' or category(ch).startswith('L'):
                candidate += 1
                gap_start = i + 1
            i += 1

    index = 0
    while index < len(tokens):
        end_index = index + 1
        while end_index < len(tokens) and tokens[end_index][2] == tokens[index][2]:
            end_index += 1
        found = False
        for pos in range(index, end_index):
            if decimal(text[tokens[pos][0]]) not in (3, 4, 7, 8, 9):
                continue
            digits = ''
            for a, b, _ in tokens[pos:min(pos + 11, end_index)]:
                if len(digits) + b - a > 11:
                    break
                digits += ''.join(str(decimal(c)) for c in text[a:b])
                if ((len(digits) == 10 and digits[0] in '3489') or
                        (len(digits) == 11 and digits[0] in '78' and digits[1] in '3489')):
                    found = True
                    break
            if found:
                start = tokens[index][0]
                end = tokens[end_index - 1][1]
                tail = ''
                for a, b, _ in reversed(tokens[index:end_index]):
                    tail = ''.join(str(decimal(c)) for c in text[max(a, b - 4):b]) + tail
                    if len(tail) >= 4:
                        break
                if start and text[start - 1] in '+(':
                    start -= 1
                yield start, end, tail[-4:]
                break
        index = end_index


def mask_phones(text: str) -> str:
    """Mask phone-bearing candidates for the worker snapshot."""
    pieces = []
    written = 0
    for start, end, tail in _phone_candidates(text):
        pieces.extend((text[written:start], f'…{tail[:2]}-{tail[2:]}'))
        written = end
    pieces.append(text[written:])
    return ''.join(pieces)


# --- strict layers for the hh-ops server free-text border --------------------
#
# The server answers carry free text from the DB/МойСклад (a promo campaign
# name): untrusted, low value and already inside a PII border. There ANY
# international phone (+ and 10–15 digits, separators allowed) and ANY
# maximal span of non-letter characters holding 10 OR MORE digits (review
# round 4, P1-3: digits joined by ANY non-letter — space, punctuation,
# underscore, pipe, the lot) is masked whole, false positives included. The
# calibrated rules above stay unchanged for the worker and Slack surfaces,
# where over-masking hides real order numbers.

_STRICT_SEPARATORS = (r"\s", r"()\[\]{}", r".,:;", "'\"", r"/", r"+",
                      "\u00b7\u2010-\u2015\u2212\u00a0\u200b\u200c\u200d",
                      "\u2060\ufeff-")
_STRICT_SEP = "[" + "".join(_STRICT_SEPARATORS) + "]"
_INTL_RUN = re.compile(rf"\+(?:{_STRICT_SEP}*\d)+")
_INTL_PHONE_DIGITS = (10, 15)
_STRICT_MIN_SEQUENCE_DIGITS = 10


def _is_letter(char: str) -> bool:
    return category(char).startswith("L")


def _digit_spans(text: str) -> Iterator[tuple[int, int]]:
    """Maximal spans of non-letter characters holding the digit threshold.

    Separator-agnostic (review round 4, P1-3): any character that is not a
    Unicode letter — a space, any punctuation, an underscore, a pipe, a
    symbol, a mark — keeps the span open between digits, so `4111|1111|1111|1111`
    and `Подарок 41111111_11111111` are one span each. The mask replaces the
    span trimmed to its first and last digit, so a sentence's trailing comma
    or the `+` before an over-long digit run stays untouched. Letters close
    the span: `Заказ 12345 6789` stays visible below the threshold."""
    span_open = False
    digits = 0
    first_digit = last_digit = None
    for index, char in enumerate(text):
        if char.isdecimal():
            span_open = True
            digits += 1
            if first_digit is None:
                first_digit = index
            last_digit = index + 1
        elif span_open and _is_letter(char):
            if digits >= _STRICT_MIN_SEQUENCE_DIGITS:
                yield first_digit, last_digit
            span_open, digits, first_digit = False, 0, None
    if span_open and digits >= _STRICT_MIN_SEQUENCE_DIGITS:
        yield first_digit, last_digit


def mask_international_phones(text: str) -> str:
    """Mask any +NN… international phone (10–15 digits with separators).

    A tail marker in the mask_phones shape: …NN-NN."""
    pieces, written = [], 0
    for match in _INTL_RUN.finditer(text):
        run = match.group(0)
        digits = [char for char in run if char.isdecimal()]
        if not _INTL_PHONE_DIGITS[0] <= len(digits) <= _INTL_PHONE_DIGITS[1]:
            continue
        tail = "".join(digits[-4:])
        pieces.extend((text[written:match.start()], f"…{tail[:2]}-{tail[2:]}") )
        written = match.end()
    pieces.append(text[written:])
    return "".join(pieces)


def mask_digit_sequences(text: str) -> str:
    """Mask any maximal span of non-letter characters holding 10+ digits.

    Separator-agnostic with no upper bound (review rounds 3–4, P1-3): a
    pipe or an underscore between digits joins them exactly like a space
    or a dash (`4111|1111|1111|1111`, `Подарок 41111111_11111111`), a run
    that swallowed a year in front of the card ("Акция 2026: 41111111 11111111")
    counts past 19 digits and is still masked whole — never skipped as too
    long. Letters always close the span, so short visible numbers and text
    survive."""
    pieces, written = [], 0
    for start, end in _digit_spans(text):
        pieces.extend((text[written:start], NUMBER_MASK))
        written = end
    pieces.append(text[written:])
    return "".join(pieces)


def mask_free_text(text: str) -> str:
    """The hh-ops server border chain for untrusted free text: NFKC, then
    credentials, then the shared e-mail/card/phone masks plus the strict
    international-phone and 10-plus-digit-sequence layers (review round 5:
    fullwidth/superscript digits, Bearer lines, quoted e-mail locals;
    round 2–4 P1 cases never leave the server clear)."""
    text = normalize("NFKC", text)
    text = mask_credentials(text)
    return mask_digit_sequences(
        mask_international_phones(mask_phones(mask_cards(mask_emails(text)))))
