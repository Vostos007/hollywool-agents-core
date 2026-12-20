"""ops_registry: the ONE source of the hh-ops operation contract.

The prod-side dispatcher (reached through one ssh key whose authorized_keys
forces it) accepts exactly these read-only operation lines and answers with
one JSON document on stdout (exit 0 ok, 1 op failed, 2 refused):

  customer --site-user N | customer --customer UUID
  customer --phone DIGITS(10..11) | customer --phone-tail DIGITS(4..7)
  site-balance --site-user N
  site-order ORDER_NUMBER
  demand --number DIGITS(1..10) [--date YYYY-MM-DD] [--return]
  promo-code CODE
  trace --order N | trace --demand ID | trace --customer (N|UUID) [--window \\d{1,3}[mh]]
  journal --unit <allowlist> [--since \\d{1,3}[mh]]
  till-health [--window \\d{1,3}[mh]]
  site-checkout --site <allowlisted site word> [--city <allowlisted city word>]

This module is imported by BOTH borders that must agree: the PreToolUse
deny hook (exact argv shape, no duplicated regexes) and the listener-side
sayd.handle_ops (revalidation before the ssh run) — AND by the server-side
forced-command dispatcher on the remote host, which
revalidates the same words a third time before its read-only queries.
`validate` takes the already-split argument words and returns the operation
line plus an audit-safe argument summary (kinds, never customer values —
numeric ids, durations and unit names are not customer data; phone digits
NEVER travel in the audit summary), or None for anything outside the
contract. Every result carries `cls`: the ssh route class of the op. All
registry ops are class `read` (the core server dispatcher); the money class
exists only for the adjust route, which is deliberately OUTSIDE this
registry.

The money operation `adjust` is deliberately absent: no caller can even
build it, so the model cannot send it. The model may only PROPOSE one:
`propose-adjust --customer UUID --points ±N --reason CODE [--slot N]
[--thread TS]` never reaches the dispatcher (its `line` is None) — sayd
posts a code-built proposal with two buttons and stores it pending, and the
listener alone executes `adjust` after an approver clicks «Подтвердить»
(tools/hh/approvals.py).
`restart-self` is local (no ssh), and so is `site-checkout`: the checkout
probe runs listener-side (tools/hh/site_checkout.py + site_checkout_probe.py)
and never reaches the ssh route — it is deliberately NOT in SSH_READ_OPS,
so the read client and the server dispatcher both refuse it if some future
caller tried to ship it there. Its site and city are allowlist words
resolved against routes.toml ([site_checkout]): the model can never supply
a URL, product or free text. Read-only towards our data, it is allowed for
task and report turns alike (restart-self and propose-adjust are task-only,
and sayd enforces that on top of the registry). The ssh-bound read ops are exactly
SSH_READ_OPS: the read client refuses every other line client-side, and
the server dispatcher's allowlist is the same set, so `restart-self` and
`propose-adjust` are refused by the read route even if some future caller
tried to ship them.
"""
from __future__ import annotations

from datetime import date
import re

# Site user ids and till receipt numbers are plain digit strings.
DIGITS_RE = re.compile(r"\d{1,10}", re.ASCII)
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
PROMO_CODE_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9_-]{2,32}")
# Preserve the visible site number, including its suffix; its digits are not the Bitrix ID.
SITE_ORDER_RE = re.compile(r"[1-9][0-9]{0,9}(?:[A-Za-z]{1,4}_?)?")
# Canonical UUID (MoySklad ids and loyalty customer ids are UUIDs).
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
# A relative time window: 1..3 digits plus m/h (minutes/hours).
WINDOW_RE = re.compile(r"\d{1,3}[mh]", re.ASCII)
# A full customer phone in digit form (the core normalizes 10-digit 9… and
# 11-digit 8… prefixes to the 7XXXXXXXXXX form; the digits-only shape keeps
# letters and formatting out of every layer — PII never rides the op line).
PHONE_RE = re.compile(r"\d{10,11}", re.ASCII)
# The last 4..7 digits of a phone: enough for the staff's «телефон кончается
# на …4567» lookup, never a full number.
PHONE_TAIL_RE = re.compile(r"\d{4,7}", re.ASCII)

# Journal units the dispatcher knows. The allowlist lives here only: the
# hook, the listener and the README all read this frozenset.
JOURNAL_UNITS = frozenset({"hollywool-loyalty", "hollywool-loyalty-bot", "robert-agent-guard-audit"})

# The unit -> docker container map of the read server, used
# ONLY by the root log helper: a
# registry-validated unit resolves to exactly one container and the helper
# refuses everything else. loyalty-core/loyalty-postgres are the planned
# topology names; the two remaining names are the owner-confirmed mapping
# step of the server install.
SERVER_TARGETS = {
    "hollywool-loyalty": "loyalty-core",
    "hollywool-loyalty-bot": "loyalty-bot",
    "robert-agent-guard-audit": "robert-agent-guard",
}

# The op words the READ ssh route may carry: exactly the dispatcher's
# server-side allowlist. `adjust` was never in the registry at all;
# restart-self and propose-adjust are local-only and refused by the route.
SSH_READ_OPS = frozenset({"customer", "site-balance", "site-order", "demand", "promo-code", "trace", "journal", "till-health"})

OP_NAMES = SSH_READ_OPS | {"restart-self", "propose-adjust", "site-checkout"}

# Ops the report authority may not run (everything else is a read for both).
TASK_ONLY_OPS = frozenset({"restart-self", "propose-adjust"})

# The bot-side ceiling of one proposed adjustment (the prod service default;
# the dispatcher enforces its own cap again).
ADJUST_CAP = 5000
# A Slack thread ts exactly as Slack prints it (hh-say --thread, proposals).
THREAD_TS_RE = re.compile(r"\d{10}\.\d{6}", re.ASCII)
SLOT_RE = re.compile(r"[1-9]\d?", re.ASCII)


def _numeric(value: str) -> bool:
    return bool(DIGITS_RE.fullmatch(value))


def _uuid(value: str) -> bool:
    return bool(UUID_RE.fullmatch(value))


def _demand_id(value: str) -> bool:
    """A MoySklad demand id: its UUID, or the plain number form."""
    return _uuid(value) or _numeric(value)


def _customer_ref(value: str) -> bool:
    """trace --customer accepts the site-user number or the loyalty UUID."""
    return _numeric(value) or _uuid(value)


def _window(value: str) -> bool:
    return bool(WINDOW_RE.fullmatch(value))


def _phone(value: str) -> bool:
    return bool(PHONE_RE.fullmatch(value))


def _phone_tail(value: str) -> bool:
    return bool(PHONE_TAIL_RE.fullmatch(value))


def validate(words: list[str]) -> dict | None:
    """The operation line for split hh-ops arguments, or None.

    Returns {"op", "line", "audit", "task_only", "cls"}: `line` is the exact
    string handed to the dispatcher (one argument, never a shell), `audit`
    is the argument summary for the audit line (identifier kinds only,
    no identifier values or phone digits),
    `task_only` marks ops the report authority may not run, `cls` is the
    ssh route class ("read" for every registry op; the money class exists
    only outside the registry, for the adjust route).
    """
    if not words or not all(isinstance(word, str) and word and "\n" not in word for word in words):
        return None
    op, args = words[0], words[1:]
    task_only = op in TASK_ONLY_OPS
    if op == "customer":
        if len(args) == 2 and args[0] == "--site-user" and _numeric(args[1]):
            return {"op": op, "line": f"customer --site-user {args[1]}",
                    "audit": ["--site-user", "numeric-id"], "task_only": False, "cls": "read"}
        if len(args) == 2 and args[0] == "--customer" and _uuid(args[1]):
            return {"op": op, "line": f"customer --customer {args[1].lower()}",
                    "audit": ["--customer", "uuid"], "task_only": False, "cls": "read"}
        # Phone lookup (task hh-ops-dispatcher): digits only, and the audit
        # carries the KIND ("digits"), never the digits — a phone is PII.
        if len(args) == 2 and args[0] == "--phone" and _phone(args[1]):
            return {"op": op, "line": f"customer --phone {args[1]}",
                    "audit": ["--phone", "digits"], "task_only": False, "cls": "read"}
        if len(args) == 2 and args[0] == "--phone-tail" and _phone_tail(args[1]):
            return {"op": op, "line": f"customer --phone-tail {args[1]}",
                    "audit": ["--phone-tail", "digits"], "task_only": False, "cls": "read"}
        return None
    if op == "site-balance":
        if len(args) == 2 and args[0] == "--site-user" and _numeric(args[1]):
            return {"op": op, "line": f"site-balance --site-user {args[1]}",
                    "audit": ["--site-user", "numeric-id"], "task_only": False, "cls": "read"}
        return None
    if op == "site-order":
        if len(args) == 1 and SITE_ORDER_RE.fullmatch(args[0]):
            return {"op": op, "line": f"site-order {args[0]}",
                    "audit": ["site-order-number"], "task_only": False, "cls": "read"}
        return None

    if op == "demand":
        if len(args) < 2 or args[0] != "--number" or not _numeric(args[1]):
            return None
        rest = args[2:]
        audit = ["--number", "numeric-id"]
        if rest[:1] == ["--date"]:
            if len(rest) < 2 or not DATE_RE.fullmatch(rest[1]):
                return None
            try:
                date.fromisoformat(rest[1])
            except ValueError:
                return None
            audit += ["--date", "calendar-date"]
            rest = rest[2:]
        if rest in ([], ["--return"]):
            return {"op": op, "line": " ".join(words), "audit": audit + rest,
                    "task_only": False, "cls": "read"}
        return None
    if op == "promo-code":
        if len(args) == 1 and "\r" not in args[0] and PROMO_CODE_RE.fullmatch(args[0].strip()):
            # Core src/services/promo_codes.py::normalize_code.
            return {"op": op, "line": f"promo-code {args[0].strip().upper()}",
                    "audit": ["promo-code"], "task_only": False, "cls": "read"}
        return None
    if op == "trace":
        if len(args) >= 2 and args[0] == "--order" and _numeric(args[1]):
            head, audit_head = ("--order", "numeric-id")
        elif len(args) >= 2 and args[0] == "--demand" and _demand_id(args[1]):
            head, audit_head = ("--demand", "uuid" if _uuid(args[1]) else "numeric-id")
        elif len(args) >= 2 and args[0] == "--customer" and _customer_ref(args[1]):
            head, audit_head = ("--customer", "uuid" if _uuid(args[1]) else "numeric-id")
        else:
            return None
        line = f"trace {head} {args[1].lower() if _uuid(args[1]) else args[1]}"
        audit = [head, audit_head]
        rest = args[2:]
        if rest:
            if len(rest) == 2 and rest[0] == "--window" and _window(rest[1]):
                line += f" --window {rest[1]}"
                audit += ["--window", rest[1]]
            else:
                return None
        return {"op": op, "line": line, "audit": audit, "task_only": False, "cls": "read"}
    if op == "journal":
        if len(args) < 2 or args[0] != "--unit" or args[1] not in JOURNAL_UNITS:
            return None
        line = f"journal --unit {args[1]}"
        audit = ["--unit", args[1]]
        rest = args[2:]
        if rest:
            if len(rest) == 2 and rest[0] == "--since" and _window(rest[1]):
                line += f" --since {rest[1]}"
                audit += ["--since", rest[1]]
            else:
                return None
        return {"op": op, "line": line, "audit": audit, "task_only": False, "cls": "read"}
    if op == "till-health":
        # The till health check (task hh-ops-dispatcher): core logs + DB only,
        # no HTTP. The window defaults to 2h at the dispatcher; anything but
        # the exact optional --window shape is refused here.
        if not args:
            return {"op": op, "line": "till-health", "audit": [], "task_only": False, "cls": "read"}
        if len(args) == 2 and args[0] == "--window" and args[1] in {"30m", "2h"}:
            return {"op": op, "line": f"till-health --window {args[1]}",
                    "audit": ["--window", args[1]], "task_only": False, "cls": "read"}
        return None
    if op == "restart-self":
        if args:
            return None
        return {"op": op, "line": "restart-self", "audit": [], "task_only": True, "cls": "read"}
    if op == "site-checkout":
        return _site_checkout_op(args)
    if op == "propose-adjust":
        return _propose_adjust(args)
    return None


def _site_checkout_op(args: list[str]) -> dict | None:
    """The probe shape: --site WORD (allowlist) then optional --city WORD.

    The allowlists live only in routes.toml ([site_checkout]); until a site
    word is listed there it is refused (prod stays refused today). The
    default city resolves here, so the line and the audit always name the
    city that will actually be probed. Site and city are allowlist words,
    not customer data — they may travel in the audit summary.
    """
    from tools.hh import site_checkout  # lazy: no import cycle, no cost for other ops

    cfg = site_checkout.load_config()
    if cfg is None or not args or args[0] != "--site" or len(args) not in (2, 4):
        return None
    site = args[1]
    if site not in cfg["sites"]:
        return None
    city = cfg["default_city"]
    rest = args[2:]
    if rest:
        if rest[0] != "--city" or len(rest) != 2 or rest[1] not in cfg["cities"]:
            return None
        city = rest[1]
    return {"op": "site-checkout", "line": f"site-checkout --site {site} --city {city}",
            "audit": ["--site", site, "--city", city], "task_only": False,
            "cls": "read", "site": site, "city": city}


def _propose_adjust(args: list[str]) -> dict | None:
    """The proposal shape: the six payload words, then optional --slot, --thread."""
    from tools.hh import adjust  # adjust imports this module

    proposal = adjust.proposal_args(args[:6], cap=ADJUST_CAP)
    if proposal is None:
        return None
    rest, slot, thread = args[6:], None, None
    if rest[:1] == ["--slot"]:
        if len(rest) < 2 or not SLOT_RE.fullmatch(rest[1]):
            return None
        slot, rest = int(rest[1]), rest[2:]
    if rest[:1] == ["--thread"]:
        if len(rest) < 2 or not THREAD_TS_RE.fullmatch(rest[1]):
            return None
        thread, rest = rest[1], rest[2:]
    if rest:
        return None
    return {"op": "propose-adjust", "line": None, "task_only": True, "cls": "read",
            "audit": ["--customer", "uuid", "--points", "int", "--reason", "code"],
            "proposal": proposal, "slot": slot, "thread": thread}
