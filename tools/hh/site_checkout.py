"""site_checkout: listener-side config and runner for the read-only
`hh-ops site-checkout` probe.

The op is NOT an ssh op (it is not in ops_registry.SSH_READ_OPS): it runs
here, like restart-self, as a subprocess of the interpreter configured in
routes.toml ([site_checkout].python — the listener venv has no playwright).
The model can only name a site ALIAS and a city from the allowlist: this
module resolves them against routes.toml, so no URL, product or free text
ever comes from the model. A missing or broken [site_checkout] section
refuses the op everywhere (fail closed); adding `prod` later is a config
change only.

The subprocess contract lives in site_checkout_probe.py: it receives ONLY
the resolved base URL, the product path and the city as argv, prints one
JSON document on stdout, never places an order and clears the guest cart.
The subprocess runs in its own session and a timeout kills its process
group (workrun.CommandRunner, the site_shots move). Playwright starts the
browser in a session of its own, outside that group, so every run gets its
own temporary folder: whatever still refers to it is killed, and the folder
with the browser profile removed, before the slot is freed. One probe at a time: a second
concurrent call refuses fast ("probe-busy") instead of stacking a second
browser behind the socket's four connection slots.
compose() is the last border before the model: it enforces the fixed
result shape (rows name/price/error/note/unchecked, plus blocked_submit
and passed_module_ajax counters), clips every string (name 60, price 40,
errors and notes 200), collapses whitespace and passes the page text
through the existing PII masking — page text is data, like every other
ops payload.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import signal
import tempfile
import threading
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from tools.hh import workrun

DEFAULT_ROUTES_PATH = Path(__file__).resolve().parent / "routes.toml"
DEFAULT_PROBE_SCRIPT = Path(__file__).resolve().parent / "site_checkout_probe.py"

# Europe/Moscow, like the audit (one day convention for listener ops).
_MSK = ZoneInfo("Europe/Moscow")

SITE_WORD_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}", re.ASCII)
BASE_URL_RE = re.compile(r"https://[A-Za-z0-9.-]{1,100}/?", re.ASCII)

# Fixed result strings: clipped (name 60, price 40, errors 200), collapsed,
# PII-masked. Delivery rows: at most 20 services; anything more means the
# page did not render the delivery block the probe expects.
NAME_MAX = 60
PRICE_MAX = 40
ERROR_MAX = 200
MAX_DELIVERIES = 20

ROW_KEYS = frozenset({"name", "price", "error", "note", "unchecked"})
PAYLOAD_KEYS = frozenset({"ok", "deliveries", "page_error", "blocked_submit",
                          "passed_module_ajax", "cleanup", "elapsed_s"})

# The subprocess errors, one fixed kind each (the client translates them).
PROBE_ERRORS = ("probe-unavailable", "probe-busy", "probe-failed", "probe-timeout",
                "cap-reached")

IMPORT_CHECK_TIMEOUT_S = 20.0
# The probe's stdout is one small JSON document; anything past this is a
# wedged probe, and the bounded runner stops reading and kills the group.
STDOUT_MAX_BYTES = 1 << 20

# One probe at a time (opus review #8): the socket serves four connections,
# but every probe runs a browser; a second concurrent call refuses fast
# instead of queueing a second browser behind the first one's minutes.
_PROBE_SLOT = threading.Lock()


_SWEEP_S = 5.0


def _leftover_groups(run_dir: str) -> set[int]:
    """Process groups with a member started for run_dir. The browser wipes its environment
    but keeps the profile path, inside run_dir, on its command line; the others keep TMPDIR."""
    needle = os.fsencode(run_dir)
    groups = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if needle in (entry / "cmdline").read_bytes() or needle in (entry / "environ").read_bytes():
                groups.add(os.getpgid(int(entry.name)))
        except OSError:  # gone, or another user's
            continue
    return groups - {os.getpgrp()}


def _kill_leftovers(run_dir: str) -> None:
    """Kill what a finished run left behind; a zombie has neither file and drops out by itself."""
    deadline = time.monotonic() + _SWEEP_S
    while (groups := _leftover_groups(run_dir)) and time.monotonic() < deadline:
        for group in groups:
            try:
                os.killpg(group, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.05)


def probe_running() -> bool:
    """A probe is under way: a call now would only be refused."""
    return _PROBE_SLOT.locked()


def today_day() -> str:
    """The listener's day string (Europe/Moscow, like the audit files)."""
    return dt.datetime.now(_MSK).date().isoformat()


def _base_url_ok(url: object) -> bool:
    return isinstance(url, str) and BASE_URL_RE.fullmatch(url) is not None


def _path_ok(path: object) -> bool:
    return (isinstance(path, str) and path.startswith("/") and ".." not in path
            and not any(ch.isspace() for ch in path) and len(path) <= 200)


def load_config(path: Path = DEFAULT_ROUTES_PATH) -> dict | None:
    """The validated [site_checkout] section of routes.toml, or None.

    Fail closed: any missing or ill-shaped field refuses the op everywhere
    (the registry, the hook and this runner all read the same section).
    A later `prod = "https://shop.example.invalid"` in [site_checkout.sites] is all
    it takes to enable another site — nothing in the code names one.
    """
    import tomllib

    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    section = data.get("site_checkout")
    if not isinstance(section, dict):
        return None
    raw_sites = section.get("sites")
    if not isinstance(raw_sites, dict) or not raw_sites:
        return None
    sites: dict[str, str] = {}
    for word, url in raw_sites.items():
        if not isinstance(word, str) or SITE_WORD_RE.fullmatch(word) is None:
            return None
        if not _base_url_ok(url):
            return None
        sites[word] = url.rstrip("/")  # the probe joins paths onto it
    product_path = section.get("product_path")
    if not _path_ok(product_path):
        return None
    cities = section.get("cities")
    if not isinstance(cities, list) or not cities:
        return None
    seen: list[str] = []
    for city in cities:
        if not isinstance(city, str) or not city or any(ch.isspace() for ch in city):
            return None
        if city in seen:
            return None
        seen.append(city)
    default_city = section.get("default_city", cities[0])
    if default_city not in cities:
        return None
    python = section.get("python")
    if not isinstance(python, str) or not python or any(ch.isspace() for ch in python):
        return None
    timeout_s = section.get("timeout_s", 120)
    if not isinstance(timeout_s, int) or isinstance(timeout_s, bool) or not 30 <= timeout_s <= 300:
        return None
    daily_cap = section.get("daily_cap", 20)
    if not isinstance(daily_cap, int) or isinstance(daily_cap, bool) or not 1 <= daily_cap <= 1000:
        return None
    return {"sites": sites, "product_path": product_path, "cities": list(cities),
            "default_city": default_city, "python": python,
            "timeout_s": timeout_s, "daily_cap": daily_cap}


def run_probe(cfg: dict, site: str, city: str, *, runner=None,
              script_path: Path | None = None) -> dict:
    """One probe run: interpreter check, then the script under its timeout.

    {"ok": True, "result": <fixed shape>} or {"ok": False, "error": kind} —
    probe-unavailable (no playwright in the interpreter), probe-busy (a
    probe is already running: one browser at a time), probe-timeout,
    probe-failed (non-zero exit, garbage or a wrong-shape payload). The
    subprocess runs in its own session and every failure path (timeout,
    output cap) kills its process group (workrun.CommandRunner); the
    detached browser is then found by the run's temporary folder.
    """
    if not _PROBE_SLOT.acquire(blocking=False):
        return {"ok": False, "error": "probe-busy"}
    run_dir = None
    try:
        base = (cfg.get("sites") or {}).get(site)
        if not base or not _path_ok(cfg.get("product_path")):
            return {"ok": False, "error": "probe-failed"}
        run = runner or workrun.CommandRunner().run
        script = DEFAULT_PROBE_SCRIPT if script_path is None else script_path
        check = run([cfg["python"], "-B", "-c", "import playwright"],
                    timeout=IMPORT_CHECK_TIMEOUT_S)
        if check.get("timeout") or check.get("exit") != 0:
            return {"ok": False, "error": "probe-unavailable"}
        run_dir = tempfile.mkdtemp(prefix="hh-checkout-")
        outcome = run([cfg["python"], "-B", str(script), base, cfg["product_path"], city],
                      timeout=float(cfg["timeout_s"]), output_limit=STDOUT_MAX_BYTES,
                      env={**os.environ, "TMPDIR": run_dir})
        if outcome.get("timeout"):
            return {"ok": False, "error": "probe-timeout"}
        if outcome.get("exit") != 0:
            return {"ok": False, "error": "probe-failed"}
        try:
            payload = json.loads(outcome.get("stdout", b"").decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {"ok": False, "error": "probe-failed"}
        result = compose(site, city, payload)
        if result is None:
            return {"ok": False, "error": "probe-failed"}
        return {"ok": True, "result": result}
    finally:
        try:
            if run_dir is not None:
                _kill_leftovers(run_dir)
                shutil.rmtree(run_dir, ignore_errors=True)
        finally:
            _PROBE_SLOT.release()


def _clean(value: str, limit: int) -> str:
    """Collapse whitespace, mask PII (existing masking), then clip."""
    from tools.hh.pii import mask_free_text  # page text is data: mask before the model

    text = mask_free_text(" ".join(str(value).split()))
    return text[:limit]


def compose(site: str, city: str, payload: object) -> dict | None:
    """The fixed-shape result from the probe's JSON document, or None.

    The exact key set is enforced on every level: a wrong-shape payload is
    a failed probe, never a partially trusted document. A row's unchecked
    flag (the probe itself did not finish that row: out of time or an
    exception) passes through as a bool, so «не успел проверить» never
    reads as «сайт не показал».
    """
    if not isinstance(payload, dict) or set(payload) != PAYLOAD_KEYS:
        return None
    ok = payload["ok"]
    cleanup = payload["cleanup"]
    blocked = payload["blocked_submit"]
    passed = payload["passed_module_ajax"]
    elapsed = payload["elapsed_s"]
    if not isinstance(ok, bool) or not isinstance(cleanup, bool):
        return None
    if not isinstance(blocked, int) or isinstance(blocked, bool) or not 0 <= blocked <= 1000:
        return None
    if not isinstance(passed, int) or isinstance(passed, bool) or not 0 <= passed <= 1000:
        return None
    if (not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool)
            or not 0 <= float(elapsed) <= 3600):
        return None
    rows = payload["deliveries"]
    if not isinstance(rows, list) or len(rows) > MAX_DELIVERIES:
        return None
    deliveries = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != ROW_KEYS:
            return None
        if not isinstance(row["name"], str):
            return None
        if not isinstance(row["unchecked"], bool):
            return None
        name = _clean(row["name"], NAME_MAX)
        if not name:
            return None
        for value in (row["price"], row["error"], row["note"]):
            if value is not None and not isinstance(value, str):
                return None
        deliveries.append({
            "name": name,
            "price": _clean(row["price"], PRICE_MAX) if row["price"] else None,
            "error": _clean(row["error"], ERROR_MAX) if row["error"] else None,
            "note": _clean(row["note"], ERROR_MAX) if row["note"] else None,
            "unchecked": row["unchecked"],
        })
    page_error = payload["page_error"]
    if page_error is not None and not isinstance(page_error, str):
        return None
    return {"site": site, "city": city, "ok": ok, "deliveries": deliveries,
            "page_error": _clean(page_error, ERROR_MAX) if page_error else None,
            "blocked_submit": blocked, "passed_module_ajax": passed, "cleanup": cleanup,
            "elapsed_s": round(float(elapsed), 2)}
