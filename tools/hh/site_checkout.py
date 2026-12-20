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
compose() is the last border before the model: it enforces the fixed
result shape (rows name/price/error/note, plus blocked_submit and
passed_module_ajax counters), clips every string (name 60, price 40,
errors and notes 200), collapses whitespace and passes the page text
through the existing PII masking — page text is data, like every other
ops payload.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
from pathlib import Path
from zoneinfo import ZoneInfo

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

ROW_KEYS = frozenset({"name", "price", "error", "note"})
PAYLOAD_KEYS = frozenset({"ok", "deliveries", "page_error", "blocked_submit",
                          "passed_module_ajax", "cleanup", "elapsed_s"})

# The subprocess errors, one fixed kind each (the client translates them).
PROBE_ERRORS = ("probe-unavailable", "probe-failed", "probe-timeout", "cap-reached")

IMPORT_CHECK_TIMEOUT_S = 20.0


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


def _run_bounded(argv: list[str], timeout_s: float, run=subprocess.run) -> dict:
    """One bounded subprocess: {"returncode", "stdout", "stderr", "timeout"}."""
    try:
        proc = run(argv, capture_output=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        return {"returncode": None,
                "stdout": exc.stdout or b"", "stderr": exc.stderr or b"",
                "timeout": True}
    except (OSError, subprocess.SubprocessError):
        return {"returncode": None, "stdout": b"", "stderr": b"", "timeout": False}
    return {"returncode": proc.returncode,
            "stdout": proc.stdout or b"", "stderr": proc.stderr or b"",
            "timeout": False}


def run_probe(cfg: dict, site: str, city: str, *, run=subprocess.run,
              script_path: Path = DEFAULT_PROBE_SCRIPT) -> dict:
    """One probe run: interpreter check, then the script under its timeout.

    {"ok": True, "result": <fixed shape>} or {"ok": False, "error": kind} —
    probe-unavailable (no playwright in the interpreter), probe-timeout,
    probe-failed (non-zero exit, garbage or a wrong-shape payload).
    """
    base = (cfg.get("sites") or {}).get(site)
    if not base or not _path_ok(cfg.get("product_path")):
        return {"ok": False, "error": "probe-failed"}
    argv = [cfg["python"], "-B", "-c", "import playwright"]
    check = _run_bounded(argv, IMPORT_CHECK_TIMEOUT_S, run=run)
    if check["timeout"] or check["returncode"] != 0:
        return {"ok": False, "error": "probe-unavailable"}
    outcome = _run_bounded(
        [cfg["python"], "-B", str(script_path), base, cfg["product_path"], city],
        float(cfg["timeout_s"]), run=run)
    if outcome["timeout"]:
        return {"ok": False, "error": "probe-timeout"}
    if outcome["returncode"] != 0:
        return {"ok": False, "error": "probe-failed"}
    try:
        payload = json.loads(outcome["stdout"].decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "error": "probe-failed"}
    result = compose(site, city, payload)
    if result is None:
        return {"ok": False, "error": "probe-failed"}
    return {"ok": True, "result": result}


def _clean(value: str, limit: int) -> str:
    """Collapse whitespace, mask PII (existing masking), then clip."""
    from tools.hh.pii import mask_free_text  # page text is data: mask before the model

    text = mask_free_text(" ".join(str(value).split()))
    return text[:limit]


def compose(site: str, city: str, payload: object) -> dict | None:
    """The fixed-shape result from the probe's JSON document, or None.

    The exact key set is enforced on every level: a wrong-shape payload is
    a failed probe, never a partially trusted document.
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
        })
    page_error = payload["page_error"]
    if page_error is not None and not isinstance(page_error, str):
        return None
    return {"site": site, "city": city, "ok": ok, "deliveries": deliveries,
            "page_error": _clean(page_error, ERROR_MAX) if page_error else None,
            "blocked_submit": blocked, "passed_module_ajax": passed, "cleanup": cleanup,
            "elapsed_s": round(float(elapsed), 2)}
