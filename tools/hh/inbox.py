"""Coordinator inbox: the one sink for bot escalations that must not reach the owner.

Owner decision 17.12.2026: the bot decides itself or escalates to the
coordinator — never the owner. Every former owner-DM path hands its record
here. One issue per escalation case in the work repo with label
`hh:coordinator`; the body ends with a hidden dedupe marker line
(`hh-coordinator-key:`), the text is code-built only and follows the
hh-ticket PII rules (contacts masked, no mentions; a Slack permalink is
fine). The listener's existing gh runner is reused — no second credential
and no second queue.

Durability first: every submit APPENDS the record to
`<state_dir>/coordinator-inbox.jsonl` (0600, fsync) BEFORE any gh call; a
successful issue create then rewrites the file without the delivered
record. A gh failure (or a missing gh) leaves the record in the file and
the next `drain()` — the listener runs one every idle loop pass — retries
it. Nothing is ever silently dropped.

The whole file (append, search, create, rewrite) runs under one exclusive
flock on `<fallback>.lock`: the listener, the watchdog and the OnFailure
unit share the file, so unsynchronized read-modify-write cycles could lose
a record or create a duplicate issue. Process death releases the flock, a
crash between the append and the create is healed by the next drain.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path

LABEL = "hh:coordinator"
MARKER_PREFIX = "hh-coordinator-key:"
DEFAULT_REPO = "Vostos007/hollywool-agents"
FALLBACK_NAME = "coordinator-inbox.jsonl"
GH_TIMEOUT_S = 40.0

# https://<host>/<owner>/<repo>/issues/<number>, exactly like sayd's ticket path.
_ISSUE_URL_RE = re.compile(rb"https://[^/\s]+/[^/\s]+/[^/\s]+/issues/([1-9][0-9]{0,17})")
# Code-built permalink lines pass the sanitizer unchanged (hh-ticket rules:
# the thread permalink is fine); every other line is case-masked.
_PERMALINK_LINE_RE = re.compile(r"^https://slack\.com/archives/[CG][A-Z0-9]+/p\d+$")
# Code-built <permalink|label> markup: the URL survives, the label is masked
# (a label from an old record may carry contacts).
_PERMALINK_MARKUP_RE = re.compile(
    r"<(https://slack\.com/archives/[CG][A-Z0-9]+/p\d+(?:\.\d+)?)\|([^<>]{0,80})>")


def default_state_dir() -> Path:
    """The documented listener state dir (wrapup.py and install.sh use it too)."""
    return Path.home() / ".local" / "state" / "hh"


def content_key(*parts: str) -> str:
    """A stable short dedupe key from code-built parts (never raw user text)."""
    digest = hashlib.sha256(" ".join(parts).encode()).hexdigest()[:12]
    return f"{MARKER_PREFIX} c{digest}"


_URL_RE = re.compile(r"(?i)(?<!\w)(?:https?://|www\.)\S+")
# @handle-style mentions (Slack and GitHub forms) are identities: masked.
_HANDLE_RE = re.compile(r"(?<![\w@])@[A-Za-z0-9][A-Za-z0-9._-]{1,60}")
# International phone shapes the RU-focused mask may miss (+49 30 123456...).
_INTL_PHONE_RE = re.compile(r"(?<!\d)\+\d[\d\s().\-]{7,}\d")
# Code-built Slack permalinks survive the mask (hh-ticket rule).
_SLACK_PERMALINK_RE = re.compile(r"https://slack\.com/archives/[CG][A-Z0-9]+/p\d+")
# Same labeled-contact rule as the staff case mask (фио:/клиент:/адрес:/...).
# Labeled contact: the value on the SAME line, or entirely on the next one
# (a digest line break between «Клиент:» and the name must not leak it).
# The colon may sit on the next line after the label (CRLF variants of
# «Клиент\n: значение»): join label and colon before the rules run.
_LABEL_LINEBREAK_RE = re.compile(
    r"(?iu)((?:фио|клиент|имя(?:\s+клиента)?|адрес(?:\s+доставки)?|name|client|address|"
    r"телефон|почта)[ \t]*)\n[ \t]*([:=])")
# A span holding an ACTUAL permalink (not just the substring) loses its
# angle brackets: GitHub would autolink a broken <masked|link> form.
_SLACK_SPAN_RE = re.compile(r"<[^<>\r\n]*slack\.com/archives/[CG][A-Z0-9]+/p\d+[^<>\r\n]*>")
# Permalinks (fractional ts suffix included) are swapped for private-use
# sentinels while the rules run: no rule can destroy or glue a link, and no
# attacker-chosen text can look like one (PUA chars do not occur in Slack text).
_SLACK_PERMALINK_RE = re.compile(r"https://slack\.com/archives/[CG][A-Z0-9]+/p\d+(?:\.\d+)?")
_SENTINEL_RE = re.compile("\ue000(\\d+)\ue001")
# Labeled contact: the value on the SAME line, or entirely on the next one
# (a digest line break between «Клиент:» and the name must not leak it).
# The value may be interleaved with permalink sentinels: they survive, the
# text around them masks to «[контакт скрыт]».
_CONTACT_RE = re.compile(
    r"(?iu)((?:фио|клиент|имя(?:\s+клиента)?|адрес(?:\s+доставки)?|name|client|address|"
    r"телефон|почта)[ \t]*[:=][ \t]*\n?)((?:\ue000\d+\ue001|[^\ue000\r\n])+)")


def _mask_rules(text: str) -> str:
    """The rules over permalink-free text (permalinks are sentinels here):
    leftover markup spans, labeled contacts, handles, emails, URLs, phones
    and cards mask; the sentinels pass through untouched."""
    from tools.hh import pii  # lazy: sayd imports this module at load time

    out = re.sub(r"<[^<>\r\n]*>", "[метка скрыто]", text)

    def _contact(match: re.Match) -> str:
        chunks = re.split(r"(\ue000\d+\ue001)", match.group(2))
        masked = "".join(
            chunk if _SENTINEL_RE.fullmatch(chunk)
            else ("[контакт скрыт]" if chunk.strip() else chunk)
            for chunk in chunks)
        return match.group(1) + masked

    out = _CONTACT_RE.sub(_contact, out)
    out = _HANDLE_RE.sub("[упоминание скрыто]", out)
    out = pii.mask_emails(pii.mask_credentials(out))
    out = _URL_RE.sub("[ссылка скрыта]", out)
    out = _INTL_PHONE_RE.sub("[телефон скрыт]", out)
    for _ in range(3):
        out = pii.mask_phones(out)
        if not next(pii._phone_candidates(out), None):
            break
    else:
        return "[сообщение скрыто]"
    return pii.mask_cards(out)


def _sanitize_line(line: str, _depth: int = 0) -> str:
    """hh-ticket PII rules for one body line: labeled contacts, emails,
    phones, cards and credentials masked, mentions and Slack markup
    neutralized, URLs cut — code-built Slack permalinks stay intact
    (hh-ticket rule: the thread permalink is fine), inline included.

    Structure: convert the <permalink|label> markup (the label is masked
    recursively), reduce spans holding a permalink to the permalinks
    themselves, swap every permalink for a private-use sentinel, run the
    rules, restore. No rule can destroy a link or glue text onto one.
    Slimmer than the staff case mask on purpose: code-built words like
    `hh-listener.service` are not links and must survive."""
    if _SLACK_PERMALINK_RE.fullmatch(line) or _depth > 3:
        if _SLACK_PERMALINK_RE.fullmatch(line):
            return line
        return "[сообщение скрыто]"
    # NBSP plays a plain space and CRLF breaks the label-value matching:
    # normalize both before the rules run (\r never reaches a value regex).
    line = line.replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n")
    line = _LABEL_LINEBREAK_RE.sub(lambda m: m.group(1) + m.group(2), line)
    line = _PERMALINK_MARKUP_RE.sub(
        lambda m: m.group(1) + " (" + _sanitize_line(m.group(2), _depth + 1) + ")", str(line))
    # A span holding an actual permalink is reduced to the permalink(s):
    # its brackets would break gh autolinking, its remaining text masks.
    def _span(match: re.Match) -> str:
        links_inner = _SLACK_PERMALINK_RE.findall(match.group(0)[1:-1])
        rest = _mask_rules(_SLACK_PERMALINK_RE.sub("", match.group(0)[1:-1])).strip()
        return ("[метка скрыто] " if rest else "") + " ".join(links_inner)

    line = _SLACK_SPAN_RE.sub(_span, line)
    links: list[str] = []

    def _sent(match: re.Match) -> str:
        links.append(match.group(0))
        return f"\ue000{len(links) - 1}\ue001"

    line = _SLACK_PERMALINK_RE.sub(_sent, line)
    out = _mask_rules(line)
    for i, url in enumerate(links):
        out = out.replace(f"\ue000{i}\ue001", url)
    return out


class Inbox:
    """GitHub-issue sink with a local fallback file. `gh` is duck-typed to
    sayd.GhRunner (`run(argv) -> {exit, stdout, ...}`); None disables gh and
    keeps everything in the file."""

    def __init__(self, *, state_dir: Path | None = None, gh=None, repo: str = DEFAULT_REPO,
                 audit=None, now: Callable[[], float] = time.time,
                 run: Callable[[list[str]], dict] | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self._gh = gh
        self._run = run  # tests inject a fake gh call directly
        self.repo = repo
        self.audit = audit
        self._now = now

    # -- the fallback file -------------------------------------------------------
    @property
    def path(self) -> Path:
        return self.state_dir / FALLBACK_NAME

    @property
    def lock_path(self) -> Path:
        return self.state_dir / (FALLBACK_NAME + ".lock")

    @contextlib.contextmanager
    def _exclusive(self, *, blocking: bool = True) -> Iterator[bool]:
        """One writer at a time across the listener/watchdog/OnFailure units.

        The listener, the watchdog and the OnFailure unit run on the same host
        as the same user, so a flock serializes them; process death releases
        it. A broken lock file (a directory where the file must be) fails the
        submit visibly — the caller's OSError path. blocking=False yields
        False when another process holds the lock (its gh drain may take a
        while) instead of waiting; the caller takes its raw-append path.
        """
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                # Only EWOULDBLOCK/EAGAIN mean "another process holds the
                # lock"; any other error (ENOLCK...) is real and raises.
                if blocking or exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                    raise
                yield False  # busy: the caller skips and retries next tick
                return
            try:
                yield True
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _read_records(self) -> tuple[list[dict], list[str]]:
        """(records, broken lines to preserve). Lines split on "\\n" only (a
        U+2028 inside a record is data, not a separator); records are deduped
        by key. A line that does not parse — an unterminated crash tail or a
        broken line — comes back in `broken` so the next rewrite keeps it as
        its own line instead of swallowing or silently dropping it."""
        try:
            # errors="replace": a crash mid-MULTIBYTE character must not blind
            # the whole queue — the damaged line becomes a kept broken line.
            text = self.path.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            return [], []
        lines = text.split("\n")
        records: list[dict] = []
        broken: list[str] = []
        seen: set[str] = set()
        for line in lines:
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                broken.append(line)  # a torn tail or damaged line: kept, never fatal
                continue
            if not isinstance(record, dict) or not isinstance(record.get("key"), str):
                broken.append(line)
                continue
            if record["key"] in seen:  # a retried record never doubles
                continue
            seen.add(record["key"])
            records.append(record)
        return records, broken

    def _rewrite(self, records: list[dict], broken: list[str]) -> None:
        """Atomically replace the file: the broken lines first (their own
        lines, preserved verbatim), then the records. Caller holds the lock."""
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for line in broken:
                handle.write(line + "\n")
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        self.path.chmod(0o600)

    # -- gh ------------------------------------------------------------------------
    def marker(self, key: str) -> str:
        return key if key.startswith(MARKER_PREFIX) else f"{MARKER_PREFIX} {key}"

    def _gh_ok(self, result: dict) -> bool:
        return not result.get("timeout") and result.get("exit") == 0

    def _run_gh(self, argv: list[str]) -> dict:
        if self._run is not None:
            return self._run(argv)
        if self._gh is None:
            return {"exit": 1, "stdout": b"", "stderr": b"", "timeout": True}
        return self._gh.run(argv)

    def _marker_issues(self, marker: str) -> list[int] | None:
        """Issue numbers of this label carrying the marker line; None = read failed.

        Only this label is searched and only the LAST body line counts: the
        drain puts the record's own marker there, so a marker inside the text
        of another record cannot confirm a delivery."""
        endpoint = f"repos/{self.repo}/issues?labels={LABEL}&state=all&sort=created&direction=asc"
        page, size, numbers = 1, 100, set()
        while True:
            result = self._run_gh(["api", f"{endpoint}&per_page={size}&page={page}"])
            if not self._gh_ok(result):
                return None
            try:
                items = json.loads(result.get("stdout", b""))
            except ValueError:
                return None
            if not isinstance(items, list) or len(items) > size:
                return None
            for item in items:
                if not isinstance(item, dict) or "pull_request" in item:
                    continue
                body = item.get("body")
                if isinstance(body, str) and body.rstrip().splitlines()[-1:] == [marker]:
                    numbers.add(item.get("number"))
            if len(items) < size:
                return sorted(n for n in numbers if isinstance(n, int))
            page += 1

    def _issue_number(self, result: dict) -> int | None:
        if not self._gh_ok(result):
            return None
        match = _ISSUE_URL_RE.fullmatch(result.get("stdout", b"").strip())
        return int(match[1]) if match else None

    def _record(self, kind: str, **fields: object) -> None:
        """Audit is auxiliary: a broken audit file must not turn a durable notice
        into a failed one (that would re-page the same incident every tick)."""
        if self.audit is None:
            return
        try:
            self.audit.record(kind, **fields)
        except OSError:
            pass

    # -- the one entry point ---------------------------------------------------------
    def submit(self, key: str, title: str, body_lines: list[str], *, drain_now: bool = True,
               blocking: bool = True) -> bool:
        """Record the escalation durably, then try to deliver it now.

        True = the record is durable (file row written); delivery may still
        be pending in the fallback file when gh fails — the next drain
        retries it. The caller may treat True as "notice is not lost".
        Title and body are case-masked at this choke point (hh-ticket rules);
        only code-built Slack permalinks stay intact. drain_now=False leaves
        the delivery to the caller's own drain pass (the watchdog: a backlog
        must not run under its health-check lock).
        """
        if not isinstance(key, str) or not key or not isinstance(title, str) or not title.strip():
            return False
        joined = "\n".join(str(line) for line in body_lines
                           if isinstance(line, str) and line.strip())
        # Mask the BLOB before splitting: a contact label may hold the value
        # on the next line, and only a whole-text pass sees them together.
        masked = _sanitize_line(joined)
        lines = [part[:1000] for part in masked.split("\n") if part.strip()]
        if len(lines) > 60:
            lines = lines[:59] + ["… ещё пункты в hh-queue"]
        record = {
            "key": self.marker(key),
            "title": _sanitize_line(title.strip())[:200],
            "body": lines,
            "queued_at": self._now(),
        }
        with self._exclusive(blocking=blocking) as held:
            if not held:
                # The lock is busy (a foreign gh drain): appending here would
                # race that drain's read-rewrite cycle and could be lost with
                # the snapshot. Honest "not durable": the caller audits and
                # retries next tick.
                self._record("inbox-lock-busy", key=record["key"])
                return False
            # Heal a torn tail first: an append onto a line without its
            # trailing newline would glue two records into one invalid line.
            separator = ""
            try:
                size = self.path.stat().st_size
                if size:
                    with open(self.path, "rb") as tail:
                        tail.seek(size - 1)
                        separator = "" if tail.read(1) == b"\n" else "\n"
            except OSError:
                separator = ""
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(separator + json.dumps(record, ensure_ascii=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(self.path, 0o600)
            self._record("inbox-recorded", key=record["key"], title=record["title"][:80])
            if drain_now:
                self._drain_locked()
        return True

    def pending(self) -> int:
        with self._exclusive():
            records, _broken = self._read_records()
        return len(records)

    def drain(self, *, blocking: bool = True) -> int:
        """Try to create issues for every pending record; returns delivered count.

        A record whose issue already exists (the marker search finds it) is
        delivered without a second create. Records stay in the file on any
        gh failure and are retried by the next drain. blocking=False gives up
        immediately when another process is draining (it delivers anyway).
        """
        with self._exclusive(blocking=blocking) as held:
            if not held:
                return 0
            return self._drain_locked()

    def _drain_locked(self) -> int:
        records, broken = self._read_records()
        if not records or (self._run is None and self._gh is None):
            return 0
        delivered: set[str] = set()
        for record in records:
            key, title, body = record["key"], record.get("title", "H_H"), record.get("body", [])
            try:
                existing = self._marker_issues(key)
            except Exception:  # noqa: BLE001 - gh misbehaves in any way; the file keeps the record
                existing = None
            if existing is None:
                self._record("inbox-drain-failed", key=key)
                continue  # gh read failed: retry next drain
            if not existing:
                # The mask runs here too, blob-wise like submit: a record
                # written by an older version of this module must not leak
                # through the send boundary.
                safe_title = _sanitize_line(str(title))[:200]
                blob = _sanitize_line("\n".join(str(line) for line in body))
                safe_body = [part[:1000] for part in blob.split("\n") if part.strip()][:60]
                result = self._run_gh(["issue", "create", "--repo", self.repo, "--title", safe_title,
                                       "--body", "\n".join([*safe_body, key]), "--label", LABEL])
                number = self._issue_number(result)
                if number is None:
                    self._record("inbox-drain-failed", key=key)
                    continue
            else:
                # The issue survived an interrupted create: still emit the
                # audit event the relay relies on for its status delivery.
                number = existing[0]
            self._record("inbox-issue", repo=self.repo, issue=number, key=key)
            delivered.add(key)
        if delivered:
            remaining, broken = self._read_records()
            try:
                self._rewrite([r for r in remaining if r["key"] not in delivered], broken)
            except OSError:
                return len(delivered)  # rows stay; the next drain dedupes by marker
        return len(delivered)
