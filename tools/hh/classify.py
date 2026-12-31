"""Deterministic complaint classifier for H_H: code, never the model.

`classify(text)` is a PURE function over one message's text with fixed
Russian/English keyword dictionaries in the cardinal-regex style of
roles.ACTION_ASK_RE. It returns one risk class:

    money | data | access | promo | prod | safe

`money` (points/cash movements) is the strictest class, then `data`
(customer data), `access` (auth/roles/permissions), `promo`, `prod`
(deploy/infrastructure) and `safe`. Mixed text resolves to the STRICTEST
matching class — a false positive only moves an item to a stricter gate,
never past one (fail closed); a false negative can cost at most a
heads-up, because the class never grants authority by itself.

`safe` is POSITIVE: the text must match the safe dictionary (plain
complaint wording) AND no protected entry. Text that matches nothing —
empty, whitespace-only or unknown junk — is NOT `safe`: it fails closed
to `prod`, the strictest sensible tier that still routes the item through
the production gates without inventing money/data/access facts the text
does not state.

Nothing here feeds authority (roles.authority_for is unchanged); PR-1b's
dispatcher uses the class to gate which work a limited author may spawn.
"""
from __future__ import annotations

import re
import unicodedata

# Strictness order: the first matching class wins (strictest first).
CLASSES: tuple[str, ...] = ("money", "data", "access", "promo", "prod", "safe")
# The fail-closed answer for text with no decision basis (see module docstring).
DEFAULT_CLASS = "prod"


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower().replace("ё", "е")
    return " ".join(text.split())


def _pattern(expression: str) -> re.Pattern[str]:
    # Dictionary regexes use lowercase escapes only.
    return re.compile(normalize_text(expression))


def _ru(stems: str) -> re.Pattern[str]:
    """Russian stems: a word must START with the stem (open ending).

    Cyrillic \b on the left plus an open right side covers the morphology
    («доступ» matches «доступа», «доступе») without matching mid-word
    («реакция» does not match «акци»).
    """
    return _pattern(rf"\b(?:{stems})")


def _en(words: str) -> re.Pattern[str]:
    """English words: bounded on both sides («auth» must not match «author»)."""
    return _pattern(rf"\b(?:{words})\b")


# --- fixed dictionaries (one place, like CARDINAL_ACTIONS) -------------------
_MONEY = (
    _ru("начисл|списа|балл|бонус|деньг|рубл|оплат|платеж|возврат|выплат|кэшбэк|кэшбек"),
    _en(r"refund|refunds|payment|payments|bonus|bonuses|points?|cash|money"),
)
_DATA = (
    _ru("персональн|выгруз|дамп|экспорт|сведени"),
    _en(r"pii|dump|dumps|export|exports"),
    # «данные клиентов» and the reverse order, a few words apart.
    _pattern(r"\b(?:данн\w*|сведени\w*)(?:\s+[^\s]+){0,3}\s+(?:клиент|покупател|пользовател|заказчик)"),
    _pattern(r"\b(?:клиент|покупател|пользовател|заказчик)\w*(?:\s+[^\s]+){0,3}\s+(?:данн\w*|сведени\w*)"),
    _en(r"customer\s+data|personal\s+data"),
)
_ACCESS = (
    _ru("доступ|права|право|прав|правам|правах|роль|роли|ролей|ролях|разрешени|парол|логин|авторизац"),
    _en(r"auth|login|logins|permission|permissions|role|roles|password|passwords|credentials|access"),
)
_PROMO = (
    _ru("промо|акци|скидк|купон|промокод|промо-код|розыгр"),
    _en(r"promo|promos|promotion|discount|discounts|coupon|coupons|giveaway"),
)
_PROD = (
    _ru("деплой|задеплой|выкат|релиз|откат|миграц|инцидент|инфраструктур|сервер|упал|упала|упало|падает|падал"
        "|код|коммит|закоммит|скрипт|хотфикс"),
    _en(r"deploy|deploys|deployment|release|releases|rollback|incident|incidents|infra|server|servers|outage|crash|crashes|down"
        r"|code|codes|commit|commits|hotfix|hotfixes|pull\s+requests?"),
)
# The POSITIVE safe dictionary: plain complaint wording that names no
# cardinal risk. `safe` requires a hit here — unknown text never passes.
_SAFE = (
    _ru("страниц|открыв|уведомл|заказ|корзин|чек|доставк|трек|сайт|кнопк|форм|загруз"),
    _en(r"page|pages|site|app|apps|cart|checkout|orders?|notifications?|loading|slow|blank"),
)

# --- event card content (#1262) ---------------------------------------------
# «Поменяйте на сайте в карточке мероприятия стоимость на 500 рублей» edits a
# text, it moves no money. The rule is closed: EVERY word must come from these
# five groups or the connectors, and every group must be named. One unknown
# word (a title, a customer, a certificate, a prepayment) keeps it money.
_EVENT_COST_GROUPS = tuple(re.compile(words) for words in (
    r"стоимост(?:ь|и|ью)",
    r"сайт(?:а|е|у)?",
    r"карточк(?:а|и|е|у|ой|ах)|раздел(?:а|е|ах)?|блок(?:а|е|ах)?|афиш(?:а|и|е|у|ей)",
    r"событи(?:е|я|ю|й|ем|и|ях)|мероприяти(?:е|я|ю|й|ем|и|ях)|мастер-класс(?:а|е|у|ы|ов|ах)?"
    r"|встреч(?:а|и|е|у|ей|ах)?|лекци(?:я|и|ю|й|ей|ях)|семинар(?:а|е|у|ы|ов|ах)?|афиш(?:а|и|е|у|ей)"
    r"|календар(?:ь|я|е|ю)",
    r"(?:по|из|с)?меня(?:й|йте|ть)|(?:из|с)мени(?:те|ть)?|замени(?:те|ть)?|(?:ис|по)прав(?:ь|ьте|ить)"
    r"|обнови(?:те|ть)?|постав(?:ь|ьте|ить)|отредактир(?:уй|уйте|овать)",
))
_EVENT_COST_OTHER = re.compile(
    r"в|во|на|с|со|и|там|нужно|надо|пожалуйста|пол[ея]|текст(?:а|е)?|руб(?:л(?:ь|я|ей|и))?|р|[0-9]+")
_EVENT_COST_MARKS = re.compile(r"[\w\s.,:;!?()₽–—-]*")

_DICTIONARIES: dict[str, tuple[re.Pattern[str], ...]] = {
    "money": _MONEY,
    "data": _DATA,
    "access": _ACCESS,
    "promo": _PROMO,
    "prod": _PROD,
}


def _is_event_cost_text(text: str) -> bool:
    """The whole text is a request to edit the cost shown in an event card; a doubt stays money."""
    if not _EVENT_COST_MARKS.fullmatch(text):
        return False
    words = re.findall(r"\w+(?:-\w+)*", text)
    return (all(any(group.fullmatch(word) for group in (*_EVENT_COST_GROUPS, _EVENT_COST_OTHER)) for word in words)
            and all(any(group.fullmatch(word) for word in words) for group in _EVENT_COST_GROUPS))


def _is_money(text: str) -> bool:
    return any(pattern.search(text) for pattern in _MONEY) and not _is_event_cost_text(text)


def classify(text: object) -> str:
    """The strictest risk class of `text`; unknown/empty → DEFAULT_CLASS (never `safe`).

    `safe` only when the text matches at least one POSITIVE safe-dictionary
    entry AND no protected entry — a plain complaint like «страница не
    открывается» names no cardinal risk. Everything else (empty,
    whitespace-only, non-string or simply unknown to every dictionary)
    fails closed to the documented default. Never raises.
    """
    if not isinstance(text, str):
        return DEFAULT_CLASS
    text = normalize_text(text)
    if _is_money(text):
        return "money"
    for cls in CLASSES[1:-1]:  # protected classes next: strictest wins
        for pattern in _DICTIONARIES[cls]:
            if pattern.search(text):
                return cls
    if any(pattern.search(text) for pattern in _SAFE):
        return "safe"
    return DEFAULT_CLASS
