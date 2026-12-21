"""Сито диффа: unified diff -> ханки -> по одному запросу Jev на ханк."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import client, registry, rules

MAX_HUNK_CHARS = 6000
MAX_WORKERS = 4


@dataclass
class Hunk:
    file: str
    lines: str
    scores: dict = field(default_factory=dict)
    suspicious: bool = False
    reasons: list = field(default_factory=list)


@dataclass
class Report:
    clean: int = 0
    suspicious: int = 0
    cost_usd: float = 0.0
    tokens: int = 0
    hunks: list = field(default_factory=list)
    degraded: bool = False
    degraded_reason: str = ""
    masked: dict = field(default_factory=dict)  # суммы usage.masked (mask.py)


def _path(raw: str) -> str:
    raw = raw.split("\t")[0].strip()
    if raw.startswith('"') and raw.endswith('"'):
        raw = raw[1:-1]
    return raw[2:] if raw[:2] in ("a/", "b/") else raw


def _range(header: str) -> str:
    """Диапазон новой стороны из @@ -1,2 +3,4 @@; без неё — старой."""
    parts = header.split("@@", 2)
    if len(parts) < 2:
        return ""
    marker = parts[1]
    plus = marker.split("+", 1)[1].strip() if "+" in marker else ""
    if not plus:
        plus = marker.split("-", 1)[1].strip() if "-" in marker else ""
    return plus.split()[0] if plus else ""


def parse_diff(diff_text: str) -> list:
    """[(file, lines, text)] в порядке диффа; строки вне ханков не учитываются."""
    hunks, old_path, file_name, range_str, body = [], None, None, None, None

    def flush():
        if file_name is not None and body:
            hunks.append((file_name, range_str, "\n".join(body)))

    for line in diff_text.splitlines():
        if line.startswith(("diff --git ", "Index: ")):
            flush()
            old_path = file_name = range_str = None
            body = None
        elif line.startswith("--- "):
            old_path = _path(line[4:])
        elif line.startswith("+++ "):
            new_path = _path(line[4:])
            file_name = new_path if new_path != "/dev/null" else old_path
        elif line.startswith("@@"):
            flush()
            range_str = _range(line)
            body = []
        elif body is not None:
            body.append(line)
    flush()
    return hunks


def _chunks(text: str, limit: int = MAX_HUNK_CHARS) -> list:
    """Разрез длинного ханка: по границам строк, гигантская строка — жёстко."""
    parts, cur, size = [], [], 0
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                parts.append("\n".join(cur))
                cur, size = [], 0
            parts.append(line[:limit])
            line = line[limit:]
        extra = len(line) + 1
        if cur and size + extra > limit:
            parts.append("\n".join(cur))
            cur, size = [], 0
        cur.append(line)
        size += extra
    if cur:
        parts.append("\n".join(cur))
    return parts or [""]


def screen(diff_text: str, *, backend: str | None = None) -> Report:
    qs = rules.questions()
    raw = []
    for file_name, range_str, text in parse_diff(diff_text):
        for part in _chunks(text):
            raw.append((file_name, range_str, part))
    report = Report(hunks=[])
    if not raw:
        return report

    def one(item):
        file_name, range_str, part = item
        state = f"file: {file_name}\nlines: {range_str}\n{part}"
        try:
            answers, usage = registry.ask("diff_screen", state, qs, backend=backend)
            return {axis: client.answer_value(answers, axis) for axis in qs}, usage, ""
        except client.JevUnavailable as exc:
            from . import fallback
            return fallback.apply("diff_screen", exc)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        results = list(pool.map(one, raw))

    for (file_name, range_str, _), (scores, usage, error) in zip(raw, results):
        if error:
            report.degraded = True
            report.degraded_reason = error
            report.hunks.append(Hunk(file_name, range_str, {}, True, ["jev_unavailable"]))
            continue
        reasons = [axis for axis, value in scores.items()
                   if axis in rules.THRESHOLD and value >= rules.THRESHOLD[axis]]
        report.hunks.append(Hunk(file_name, range_str, scores, bool(reasons), reasons))
        report.cost_usd += float(usage.get("cost", 0.0))
        report.tokens += int(usage.get("input_tokens", 0))
        for kind, n in (usage.get("masked") or {}).items():  # наряд jev-mask-before-http
            report.masked[kind] = report.masked.get(kind, 0) + n
    report.suspicious = sum(1 for h in report.hunks if h.suspicious)
    report.clean = len(report.hunks) - report.suspicious
    return report
