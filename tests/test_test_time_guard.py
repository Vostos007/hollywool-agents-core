"""TEST-02 (rest of FAIL-02): a script or module that carries a fixed epoch deadline must be
exercised with substituted time, never with the live clock.

The guard scans `root-scripts/` and `tools/hw-run/` for constants named like `*_EPOCH`,
`*_DEADLINE`, `*_AT_EPOCH` whose value is an epoch after 1.7e9 (2023-11). Every test that
names such a carrier in its text must pass `FAKE_NOW` (or patch the time function); a test
that reads `time.time()`, `datetime.now()`, `date.today()` itself needs the same substitution.
Otherwise a date-driven script silently starts testing a different branch when the real clock
crosses its deadline (the `sale-priority` failure in FAIL-02).

Exceptions live in ALLOWED with a written reason; they are per carrier, not per test run.
"""

import ast
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCAN_ROOTS = (REPO / "root-scripts", REPO / "tools" / "hw-run")
TEST_ROOTS = (REPO / "tests", REPO / "tools" / "hw-run" / "tests")
SUFFIXES = (".py", ".sh")
DEADLINE_NAME = re.compile(r"^[A-Za-z_]\w*(?:_EPOCH|_DEADLINE|_AT_EPOCH)$")
EPOCH_MIN = 1.7e9
SHELL_CONST = re.compile(r"^\s*(?:export\s+)?([A-Za-z_]\w*)=(\d+)\b", re.M)
LIVE_CLOCK = ("time.time(", "datetime.now(", "date.today(", "date -u +%s", "date +%s")
SUBSTITUTION = (re.compile(r"""["']FAKE_NOW["']"""),
                re.compile(r"monkeypatch\.setattr\(\s*(?:\w+\.)*time\s*,"))

# Carrier path (relative to REPO) -> why its tests may use the live clock. Empty on purpose:
# add an entry only with a reason and a date, never to silence a real deadline.
ALLOWED: dict[str, str] = {}


def _deadline_constants(text: str, suffix: str) -> list[str]:
    """Names of fixed epoch deadlines in one file (Python or shell)."""
    if suffix == ".py":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
        names: list[str] = []
        for node in ast.walk(tree):
            targets: tuple = ()
            value = None
            if isinstance(node, ast.Assign):
                targets, value = tuple(node.targets), node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = (node.target,), node.value
            if not isinstance(value, ast.Constant) or not isinstance(value.value, (int, float)):
                continue
            if isinstance(value.value, bool) or value.value <= EPOCH_MIN:
                continue
            names.extend(t.id for t in targets
                         if isinstance(t, ast.Name) and DEADLINE_NAME.match(t.id))
        return sorted(set(names))
    return sorted({m.group(1) for m in SHELL_CONST.finditer(text)
                   if DEADLINE_NAME.match(m.group(1)) and float(m.group(2)) > EPOCH_MIN})


def _carriers() -> list[Path]:
    """Files with a fixed epoch deadline; tests are data, not carriers."""
    found = []
    for root in SCAN_ROOTS:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in SUFFIXES:
                continue
            if "tests" in path.relative_to(REPO).parts or "__pycache__" in path.parts:
                continue
            if _deadline_constants(path.read_text(encoding="utf-8", errors="replace"),
                                   path.suffix):
                found.append(path)
    return sorted(found)


def _tests() -> list[Path]:
    return sorted(path for root in TEST_ROOTS for path in root.rglob("test_*.py")
                  if path.resolve() != Path(__file__).resolve())


def _references(text: str, carrier: Path) -> bool:
    """The test names the script/module: `sale-priority` (or `hw_run`) in its text."""
    return carrier.stem in text


def _problems(carrier: Path) -> list[str]:
    rel = carrier.relative_to(REPO).as_posix()
    if rel in ALLOWED:
        return []
    script_text = carrier.read_text(encoding="utf-8", errors="replace")
    script_live = [token for token in LIVE_CLOCK if token in script_text]
    problems = []
    for test in _tests():
        text = test.read_text(encoding="utf-8", errors="replace")
        if not _references(text, carrier):
            continue
        live = [token for token in LIVE_CLOCK if token in text]
        if not (live or script_live):
            continue
        if any(pattern.search(text) for pattern in SUBSTITUTION):
            continue
        problems.append(
            f"{rel} carries a fixed deadline ({', '.join(_deadline_constants(script_text, carrier.suffix))})"
            f" and uses the live clock ({', '.join(live or script_live)}), but"
            f" {test.relative_to(REPO).as_posix()} neither sets FAKE_NOW nor patches time")
    return problems


def test_every_deadline_carrier_has_a_deterministic_test():
    problems = [problem for carrier in _carriers() for problem in _problems(carrier)]
    assert not problems, "\n".join(problems)


def test_the_guard_sees_the_known_carrier():
    """The scan is not vacuous: it finds the fixed deadline of sale-priority.sh."""
    assert REPO / "root-scripts" / "sale-priority.sh" in _carriers()


def test_python_deadline_constant_is_detected():
    assert _deadline_constants("RESTORE_AT_EPOCH = 1794776430\n", ".py") == ["RESTORE_AT_EPOCH"]
    assert _deadline_constants("WAIT_DEADLINE = 5.0\n", ".py") == []


def test_shell_deadline_constant_is_detected():
    assert _deadline_constants("RESTORE_AT_EPOCH=1794776430  # comment\n", ".sh") == [
        "RESTORE_AT_EPOCH"]
    assert _deadline_constants("WAIT_DEADLINE=30\n", ".sh") == []
