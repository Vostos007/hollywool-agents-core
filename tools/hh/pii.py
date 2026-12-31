"""Redaction shared by staff posts, complaint snapshots and the hh-ops server."""
import re
from bisect import bisect_left
from collections.abc import Iterator
from html.parser import HTMLParser
from itertools import pairwise
from unicodedata import category, decimal, normalize
from urllib.parse import unquote

_EMAIL_LOCAL = r"[\w.!#$%&'*+/=?^\x60{|}~-]"
_EMAIL_RE = re.compile(
    rf'(?:"[^"\r\n]+"|(?<!{_EMAIL_LOCAL}){_EMAIL_LOCAL}+)@(?:[\w-]+\.)+[\w-]+',
    re.IGNORECASE,
)

CREDENTIAL_MASK = "[учётные данные скрыты]"
_CREDENTIAL_RE = re.compile(
    r"(?i)\b(?:(?:(?:proxy-)?authorization|(?:set-)?cookie|(?:x-)?api-key)[ \t]*[:=][^\r\n]*"
    r"|bearer(?:[ \t]*[:=][ \t]*|[ \t]+)[^\s,;]+"
    r"|(?:xox[abposr]|xapp|sk|ghp|gho|github_pat)[-_][A-Za-z0-9_\-]{8,}"
    r"|\btoken=[^\s&'\"]+"
    r"|[A-Za-z0-9+/]{40,}={0,2})",
)


EMAIL_MASK = "[почта скрыта]"


def mask_emails(text: str) -> str:
    return _EMAIL_RE.sub(EMAIL_MASK, text)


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


# What a page of the shop is made of: dates, hours, prices in roubles, rows of sizes.
_PRICE = r"\d{1,3}(?:[ \u00a0\u202f]?\d{3})?(?:[.,]\d\d(?!\d))?"
_DAY, _MONTH, _TO = r"(?:0?[1-9]|[12]\d|3[01])", r"(?:0[1-9]|1[0-2])", r" ?[–—-] ?"
_DATE = rf"{_DAY}\.(?:{_MONTH}|[1-9])\.(?:(?:19|20)\d\d|2\d(?!\d))"
_HOUR = r"(?:(?:[01]?\d|2[0-3]):[0-5]\d|(?:[01]?\d|2[0-3])\.[0-5][05])"
_ALONE = r"(?![\w\-/:]|\.\d)"
_SHOP_NUMBERS = re.compile(
    r"(?<![\w.\-/+])(?:"
    rf"(?:(?:{_DATE}|{_DAY}(?:\.{_MONTH})?){_TO})?{_DATE}{_ALONE}"
    rf"|{_DAY}/{_MONTH}/20\d\d{_ALONE}|(?:19|20)\d\d-{_MONTH}-(?:0[1-9]|[12]\d|3[01]){_ALONE}"
    rf"|(?P<price>{_PRICE}(?: ?[–—/-] ?{_PRICE}){{0,2}}) ?(?:[₽€]|р(?!\w)|руб(?:л[а-яё]+)?(?!\w))"
    r"|\d{1,3}%(?: ?\d{1,3}%)+"
    r"|\d{1,3}(?:[.,]\d{1,2})? ?(?:мест[а-я]*|чел[а-я]*|час[а-я]*|мин[а-я]*|шт|ч|кг|г|гр|мм|см|м|%)(?!\w)"
    rf"|(?:{_DAY}\.{_MONTH}{_TO})?{_DAY}\.{_MONTH}{_ALONE}"
    rf"|{_HOUR}(?:{_TO}{_HOUR}|:[0-5]\d)?(?![\w:]|[.\-]\d)"
    rf"|20[23]\d(?: ?г(?:од[а-я]*)?(?!\w)|{_ALONE})|(?:0|6|12|16|18)\+(?!\d)"
    rf"|(?:{_DAY}{_TO})?{_DAY} ?(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр)[а-я]*)")
_WHOLE_PHONE = re.compile(r"[78]\d{10}|9\d{9}")
# One phone. After +7, or 8 on its own, the digits may be grouped in any way. Without them only the usual groups count:
# «912345 +7 (916)» has the same number of digits, but it is an order and the start of a phone.
_PHONE_LAYOUT = re.compile(
    r"\W*(?:\d{10,11}|(?:\+\W{0,3}[78]\W{0,3}|[78]\W{1,3})\d(?:[^\w+(]{0,3}\d){9}"
    r"|[78]?(?:\d{3}\W{1,3}(?:\d{7}|\d{3}\W{1,3}(?:\d{4}|\d\d\W{1,3}\d\d))"
    r"|\d{4}\W{1,3}(?:\d{6}|\d\d\W{1,3}\d\d\W{1,3}\d\d)))\W*")
_PHONE_TAIL = re.compile(r"\W*\d{3}( ?[–—/-] ?| ?)\d\d\1\d\d(?!\d)")  # 123-45-67 ₽ is never a price
_PAIRS = re.compile(r"(?<!\d)(?<!\d\.)0[1-9](?:[^\w,;:]{1,3}\d\d){4}(?![\d:]|\.\d)")  # 06.12.20 21.25 is rather a phone than a date
_SHARES = re.compile(r"(?<![\w%])\d{1,3}%(?: ?\d{1,3}%)+")  # 50%25%25%, a yarn
_SHARE = "\ue000"  # stands for % in it while encoded words are looked for
_ROW = re.compile(r"(?<![\w.\-/+])[1-9]\d{1,2}(?:(?:[ /]| / )[1-9]\d{1,2}){3,}(?![\w\-/]|[^\w,;]*\d)")
_BLOCK_TAGS = frozenset("p br div table thead tbody tr td th ul ol li dl dt dd h1 h2 h3 h4 h5 h6 hr".split())
_BORDER, _BLOCK = "\u2028", "\u2029"  # spaces for every mask, and neither is met in the text itself
_SOFT = "\u00ad"  # stands for every invisible character: a soft hyphen in a number, a zero-width space
_ENCODED = re.compile(r"%[0-9a-f]{2}|&#?\w+;", re.IGNORECASE)
_NEAR_AT = re.compile(r"(?<![^\s@])[^\s@]* ?@ ?\S*")  # whatever is left of an address
_SIZES = re.compile(r"(?<!\w)размер[а-яё]*[ :–—-]*$", re.IGNORECASE)  # a row of numbers alone may be a phone
_NUMBERS = re.compile(r"\d(?:[^\w,;]*\d)*")  # numbers with neither a word nor a comma between them


def _is_row(match, before) -> bool:
    row = [int(number) for number in re.findall(r"\d+", match[0])]
    steps = {after - before for before, after in zip(row, row[1:], strict=False)}
    return _SIZES.search(before) is not None and len(steps) == 1 and 0 < steps.pop() <= 10


class _Words(HTMLParser):
    """The text of HTML with the borders of its tags; attributes, comments, scripts and styles are not text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        if self.cdata_elem not in ("script", "style"):
            self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        self.parts.append(_BLOCK if tag in _BLOCK_TAGS else _BORDER)

    handle_endtag = handle_startendtag = lambda self, tag, attrs=(): self.handle_starttag(tag, attrs)

    @classmethod
    def of(cls, text):
        parser = cls()
        parser.feed(text)
        parser.close()
        return "".join(parser.parts)


# What is taken out before the search: the borders alone, then with the spaces and line ends of the markup around them.
_BORDERS = [re.compile(pattern) for pattern in (
    _SOFT, f"[{_SOFT}{_BORDER}]", f"[{_SOFT}{_BORDER}{_BLOCK}]",
    rf"[^\S{_BLOCK}]*[{_SOFT}{_BORDER}](?:[^\S{_BLOCK}]|{_SOFT})*", rf"\s*[{_SOFT}{_BORDER}{_BLOCK}](?:\s|{_SOFT})*")]
_BEARER = re.compile(r"bearer\s*(?:[:=]\s*)?[^\s,;]+", re.IGNORECASE)  # the space after it may have gone with a border


def _kept(gone: re.Pattern, text: str) -> Iterator[tuple[int, int]]:
    written = 0
    for match in gone.finditer(text):
        yield written, match.start()
        written = match.end()
    yield written, len(text)


def _percent_views(text: str) -> Iterator[tuple[str, list[tuple[int, int]]]]:
    """The text as it is and after each decoding of its percents, with the place of every character in the text."""
    places = [(index, index + 1) for index in range(len(text))]
    yield text, places
    for _ in range(3):
        chars, moved, written = [], [], 0
        for run in re.finditer(r"(?:%[0-9A-Fa-f]{2})+", text):
            chars += text[written:run.start()]
            moved += places[written:run.start()]
            at = run.start()
            for char in unquote(run[0], errors="surrogateescape"):
                size = 3 * len(char.encode("utf-8", "surrogateescape"))
                for plain in normalize("NFKC", char) if category(char) != "Cf" else "":  # as in the text itself
                    chars.append(plain)
                    moved.append((places[at][0], places[at + size - 1][1]))
                at += size
            written = run.end()
        if not written:
            return
        text, places = "".join(chars) + text[written:], moved + places[written:]
        yield text, places


def _hide_secrets(text: str) -> str:
    """Addresses and passwords in the words of `_Words`, looked for both across the borders and between them."""
    text = normalize("NFKC", "".join(_SOFT if category(char) == "Cf" else char for char in text))
    text = re.sub(r"[\r\n]+", _BLOCK, text)  # a new line of the text is a line like any other
    text = _SHARES.sub(lambda match: match[0].replace("%", _SHARE) if sum(
        map(int, re.findall(r"\d+", match[0]))) == 100 else match[0], text)
    spans = []
    # Across lines a word right before or after an address goes with it: it may be a part of the address.
    for gone in _BORDERS:
        inside = [index for start, end in _kept(gone, text) for index in range(start, end)]
        joined = "".join(text[index] for index in inside)
        # A key may begin at any border, though the word before that border now stands right against it.
        borders = [at for at in range(1, len(inside)) if inside[at] - inside[at - 1] > 1]
        found = []
        for view, places in _percent_views(joined):
            starts = [0, *(bisect_left(places, (at, 0)) for at in borders)]
            for pattern, mask in ((_CREDENTIAL_RE, CREDENTIAL_MASK), (_BEARER, CREDENTIAL_MASK), (_EMAIL_RE, EMAIL_MASK)):
                hits = [match.span() for match in pattern.finditer(view)]
                hits += [(at, at + match.end()) for at in starts if (match := pattern.match(view[at:]))]
                found += [(places[start][0], places[end - 1][1], mask) for start, end in hits]
        for word in re.finditer(r"\S*%[0-9A-Fa-f]{2}\S*", joined):
            starts = [word.start(), *(at for at in borders if word.start() < at < word.end())]
            if any(_hides_behind_percents(joined[start:word.end()]) for start in starts):
                found.append((word.start(), word.end(), CREDENTIAL_MASK))
        for start, end, mask in found:
            left, right = start, end
            while left and not joined[left - 1].isspace():
                left -= 1
            while right < len(joined) and not joined[right].isspace():
                right += 1
            if _ENCODED.search(joined, left, right):  # a part of the secret may be on the other side of %2F
                start, end = left, right
            spans.append((inside[start], inside[end - 1] + 1, mask))
    pieces, written = [], 0
    for start, end, mask in sorted(spans):
        if end > written:
            pieces += text[written:max(start, written)], mask
            written = end
    return ("".join(pieces) + text[written:]).replace(_SHARE, "%")


def _hides_behind_percents(word: str) -> bool:
    """A link or a file name has %40 for @, while «50%25%25%» is a yarn: such a word is only looked behind."""
    for _ in range(3):
        word = unquote(word)
        if _hides(word) or _hides(word := _Words.of(word)):  # <anna@example.org> looks like a tag and goes with them
            return True
    return False


def _hides(word: str) -> bool:
    word = normalize("NFKC", "".join(char for char in word if category(char) != "Cf" and char not in _BORDER + _BLOCK))
    return "@" in word or mask_shop_text(word) != word


def mask_shop_html(value: str) -> str:
    """`mask_shop_text` for what Bitrix keeps as HTML: its words only, never the markup, which may hide a contact
    or break it up."""
    text = value
    for _ in range(4):  # Bitrix may have encoded it more than once
        text = _Words.of(text)  # nothing is hidden before the last one: that would break the markup of the next
    words = " ".join(_hide_secrets(text).replace(_SOFT, "").split())  # as a browser shows it; the borders are spaces
    return _NEAR_AT.sub(EMAIL_MASK, mask_shop_text(words))


def mask_shop_text(text: str) -> str:
    """`mask_free_text` for the shop's own pages: it reads a date with an hour or a row of sizes as a phone.
    What goes past the mask says itself what it is: a date, an hour, ₽ or «мест» after it, «размеры» before it. One digit
    more next to them, and the whole run of numbers goes through the mask."""
    text = mask_emails(mask_credentials(normalize("NFKC", text)))  # whole, before a date cuts them
    pairs = [match.span() for match in _PAIRS.finditer(text)]
    rows = [match.span() for match in _ROW.finditer(text) if _is_row(match, text[:match.start()])]
    known = sorted(rows + [match.span() for match in _SHOP_NUMBERS.finditer(text)
                           if not any(match.start() < end and start < match.end() for start, end in rows + pairs)
                           and (match["price"] is None or _is_price(match["price"]))])
    pieces, written = [], 0
    for run in _NUMBERS.finditer(text):
        start = max(run.start() - text.startswith("+", max(run.start() - 1, 0)), written)
        inside = [span for span in known if span[0] < run.end() and span[1] > start]
        end = max([run.end(), *(right for _, right in inside)])
        left, right = start, end  # what is left of the run without the known numbers at its two ends
        while inside and not _digits(text[left:inside[0][0]]):
            left = inside.pop(0)[1]
        while inside and not _digits(text[inside[-1][1]:right]):
            right = inside.pop()[0]
        digits = _digits(text[left:right])
        whole = (_WHOLE_PHONE.fullmatch(digits) and _PHONE_LAYOUT.fullmatch(text[left:right])
                 and not _PHONE_TAIL.match(text[right:end]))
        if start < end and (not digits or whole):  # nothing, or one whole phone
            pieces += mask_free_text(text[written:start]), text[start:left], mask_free_text(text[left:right]), text[right:end]
            written = end
    return "".join(pieces) + mask_free_text(text[written:])


def _is_price(text: str) -> bool:
    """A few digits, or prices close to one another: «495 123-45-67 р.» is a phone."""
    whole = [_digits(part) for part in re.split("[–—/-]", re.sub(r"[.,]\d\d(?!\d)", "", text))]
    prices = [int(part) for part in whole]
    return len(_digits(text)) < 10 or (100 <= min(prices) and max(prices) <= 20 * min(prices)
                                       and not _WHOLE_PHONE.fullmatch("".join(whole))
                                       and not (len(whole) == 3 and re.fullmatch(r"[3489]\d{9}", "".join(whole))))


def _digits(text: str) -> str:
    return "".join(char for char in text if char.isdecimal())
