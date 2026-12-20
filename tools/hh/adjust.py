"""Pure validation and binding primitives for a proposed points adjustment.

These helpers do not propose, approve or execute operations. The listener
must verify the fingerprint again before handing a payload to the dispatcher.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import shlex

from tools.hh import roles
from tools.hh.ops_registry import UUID_RE

_POINTS = re.compile(r"[+-]?[1-9][0-9]*", re.ASCII)
_SLACK_TS = re.compile(r"\d{1,12}\.\d{1,6}", re.ASCII)

APPROVAL_TTL_S = 30 * 60
# The two buttons on a proposal message; their value is the op_id and nothing else.
APPROVE_ACTION = "hh-adjust-approve"
CANCEL_ACTION = "hh-adjust-cancel"
# The only reasons a proposal can carry: code -> its fixed public wording.
# No model-written text reaches Slack, the audit, the fingerprint or prod.
REASONS = {
    "till-spend-missing": "списание на кассе не отразилось в бонусах",
    "duplicate-earn": "повторное начисление",
    "goodwill": "компенсация клиенту",
    "error-fix": "исправление ошибки начисления",
}


def payload(customer: str, points: str, reason: str, *, cap: int) -> dict | None:
    """Parse external input once, returning a normalized payload or None."""
    if not isinstance(customer, str) or not UUID_RE.fullmatch(customer):
        return None
    if not isinstance(points, str) or not _POINTS.fullmatch(points) or len(points) > 12:
        return None
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1 or abs(int(points)) > cap:
        return None
    if not isinstance(reason, str) or reason not in REASONS:
        return None
    return {"customer": customer.lower(), "points": int(points), "reason": reason}


def proposal_args(words: object, *, cap: int) -> dict | None:
    """Validate the proposal verb's exact argument shape without executing it."""
    if (not isinstance(words, list) or len(words) != 6
            or words[0::2] != ["--customer", "--points", "--reason"]):
        return None
    return payload(words[1], words[3], words[5], cap=cap)


@dataclasses.dataclass(frozen=True)
class Click:
    """A well-formed button click on a message; who may click is decided elsewhere."""

    action: str
    user: str
    channel: str
    message_ts: str
    op_id: str


def click(payload: object) -> Click | None:
    """Parse a Socket Mode block_actions payload once; None for any other shape."""
    if not isinstance(payload, dict) or payload.get("type") != "block_actions":
        return None
    user, channel, container, actions = (payload.get(key) for key in ("user", "channel", "container", "actions"))
    if not (isinstance(user, dict) and isinstance(channel, dict) and isinstance(container, dict)
            and isinstance(actions, list) and len(actions) == 1 and isinstance(actions[0], dict)):
        return None
    if user.get("is_bot") or container.get("type") != "message" or container.get("is_ephemeral"):
        return None
    found = Click(actions[0].get("action_id"), user.get("id"), channel.get("id"), container.get("message_ts"),
                  actions[0].get("value"))
    if found.action not in (APPROVE_ACTION, CANCEL_ACTION) or not isinstance(found.channel, str) or not found.channel:
        return None
    if not all(isinstance(value, str) and pattern.fullmatch(value)
               for value, pattern in ((found.user, roles.USER_ID_RE), (found.op_id, UUID_RE),
                                      (found.message_ts, _SLACK_TS))):
        return None
    return found


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "plain_text", "text": text}}


def proposal_blocks(text: str, op_id: str) -> list[dict]:
    """The proposal message: the already guarded text and the two fixed buttons."""
    def button(action_id: str, label: str, style: str) -> dict:
        return {"type": "button", "action_id": action_id, "style": style, "value": op_id,
                "text": {"type": "plain_text", "text": label}}

    return [_section(text), {"type": "actions", "elements": [button(APPROVE_ACTION, "Подтвердить", "primary"),
                                                             button(CANCEL_ACTION, "Отменить", "danger")]}]


def result_blocks(text: str) -> list[dict]:
    """The proposal message after the outcome: the fixed result, no buttons."""
    return [_section(text)]


def dispatch_line(data: object, *, op_id: str, approver: str, cap: int) -> str | None:
    """Encode validated stored values for the dispatcher's shlex parser."""
    if not isinstance(data, dict) or set(data) != {"customer", "points", "reason"}:
        return None
    points = data["points"]
    if not isinstance(points, int) or isinstance(points, bool):
        return None
    if payload(data["customer"], str(points), data["reason"], cap=cap) != data:
        return None
    if not isinstance(op_id, str) or not UUID_RE.fullmatch(op_id):
        return None
    if not isinstance(approver, str) or not roles.USER_ID_RE.fullmatch(approver):
        return None
    return shlex.join(["adjust", "--customer", data["customer"], "--points", str(points),
                       "--reason", REASONS[data["reason"]], "--op-id", op_id, "--approver", approver])


def fingerprint(*, op_id: str, customer: str, points: int, reason: str,
                channel: str, thread_ts: str) -> str:
    """Bind the exact stored payload, operation and Slack destination."""
    data = {"op_id": op_id, "customer": customer, "points": points, "reason": reason,
            "channel": channel, "thread_ts": thread_ts}
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def ts_key(ts: object) -> tuple[int, int] | None:
    """A Slack ts as a comparable pair, or None for anything else."""
    if not isinstance(ts, str) or not _SLACK_TS.fullmatch(ts):
        return None
    seconds, fraction = ts.split(".")
    return int(seconds), int(fraction.ljust(6, "0"))


def short_code(op_id: str) -> str:
    return op_id[:8]


def _amount(data: dict) -> str:
    points = data["points"]
    customer = f"…{data['customer'][-4:]}"
    if points < 0:
        return f"{-points} бонусов у клиента {customer}"
    return f"{points} бонусов клиенту {customer}"


def proposal_text(data: dict, op_id: str) -> str:
    verb = "Списать" if data["points"] < 0 else "Начислить"
    return (f"{verb} {_amount(data)}, причина: {REASONS[data['reason']]}. "
            f"Код операции {short_code(op_id)}. "
            "Подтвердить или отменить — кнопкой под этим сообщением; нажать может только Светлана "
            "или другой уполномоченный, срок — 30 минут. Пока здесь не появился результат, баллы не меняются.")


RESULT_TEXTS = {
    "ok": "Готово: {done} {amount}. Код операции {code}.",
    "replayed": "Готово: {done} {amount} (операция уже была проведена, повтор не создал новой записи). "
                "Код операции {code}.",
    "conflict": "Операция {code} не выполнена: этот код уже использован с другими данными. "
                "Повторно бот её не запускает.",
    "refused": "Операция {code} не выполнена: сервер отказал. Повторно бот её не запускает.",
    "unknown": "Операция {code}: связь с сервером прервалась, результат неизвестен. "
               "Повторно бот её не запускает — проверьте баланс клиента.",
    "not-configured": "Операция {code} не выполнена: операции не настроены.",
    "tampered": "Операция {code} не выполнена: сохранённые данные не совпадают с предложением.",
    "expired": "Срок подтверждения операции {code} истёк — ничего не выполнено. "
               "Если она ещё нужна, попросите бота предложить её заново.",
    "cancelled": "Операция {code} отменена — ничего не выполнено.",
}


def result_text(kind: str, data: object, op_id: str) -> str:
    """Only a success names the amount; every other text needs just the code."""
    fields = {"code": short_code(op_id)}
    if kind in ("ok", "replayed"):
        fields |= {"done": "списано" if data["points"] < 0 else "начислено", "amount": _amount(data)}
    return RESULT_TEXTS[kind].format(**fields)


def outcome(result: dict) -> str:
    """One fixed outcome of a dispatcher `adjust` run; anything unclear is unknown."""
    if result.get("not_configured"):
        return "not-configured"
    if result.get("timeout") or result.get("truncated") or result.get("exit") not in (0, 1, 2):
        return "unknown"
    try:
        document = json.loads(result.get("stdout") or b"")
    except (ValueError, TypeError):
        return "unknown"
    if not isinstance(document, dict):
        return "unknown"
    if result["exit"] == 0:
        if document.get("ok") is True and document.get("op") == "adjust":
            replayed = isinstance(document.get("result"), dict) and document["result"].get("replayed") is True
            return "replayed" if replayed else "ok"
        return "unknown"
    if document.get("ok") is False:
        error = document.get("error")
        return "conflict" if isinstance(error, dict) and error.get("code") == "conflict" else "refused"
    return "unknown"
