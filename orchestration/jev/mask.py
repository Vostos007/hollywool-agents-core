"""Очистка секретов и PII до отправки в Jev (наряд jev-mask-before-http).

Перечень форм ограничен и только он: env_assignment (NAME=значение, NAME
содержит KEY/TOKEN/SECRET/PASSWORD/PASS/PWD/AUTH/CREDENTIAL/DSN — маскируется
только значение), bearer (`Bear` + `er <токен>`), sk_key (sk-…, sk-or-…,
gh[p]_…, xox[abp]-…, AKI[A]…), jwt (три base64url-части через точки),
base64_long (≥ 40 символов base64 подряд), email, phone (международный номер
от 10 цифр), url_userinfo (user:pass@хост — хост остаётся). НЕ маскируются:
имена переменных, пути, короткие числа, хеши коммитов (7–40 hex) — сито
обязано видеть, ЧТО менялось. mask идемпотентен; JEV_MASK=off — выключатель
только для отладки (client._post). Универсальный распознаватель «любых
секретов» не строится.
"""
import os
import re

MARKER = "<masked:{}>"

_ENV_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASS", "PWD",
              "AUTH", "CREDENTIAL", "DSN")
_ENV = re.compile(r"(?<!\w)([A-Za-z_][A-Za-z0-9_]*)=(\S+)")
_URL_USER = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^\s/@:<]+):([^\s/@]*)(?=@)")
_BEARER = re.compile(r"(?<![A-Za-z0-9_-])(Bearer[ \t]+)([A-Za-z0-9._~+/=-]{8,})",
                     re.IGNORECASE)
_SK = re.compile(r"(?<![A-Za-z0-9_-])((?:sk-|gh[p]_|xox[abp]-|AKI[A])"
                 r"[A-Za-z0-9_-]{6,})")
_JWT = re.compile(r"(?<![A-Za-z0-9_.-])"
                  r"(ey[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})"
                  r"(?![A-Za-z0-9_.-])")
_B64 = re.compile(r"(?<![A-Za-z0-9+/=])([A-Za-z0-9+/]{40,}={0,2})(?![A-Za-z0-9+/=])")
_HEX = re.compile(r"[0-9a-fA-F]+")
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])"
                    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_PHONE = re.compile(r"(?<!\w)(\+[\d ().-]*\d)(?!\d)")


def mask(text: str) -> tuple[str, dict[str, int]]:
    """(текст с отметками <masked:KIND>, счётчик {KIND: n}); идемпотентен."""
    counts: dict[str, int] = {}

    def hit(kind):
        counts[kind] = counts.get(kind, 0) + 1

    def env_repl(m):
        name, value = m.group(1), m.group(2)
        if value.startswith("<masked:") or not any(w in name.upper() for w in _ENV_WORDS):
            return m.group(0)
        hit("env_assignment")
        return f"{name}=" + MARKER.format("env_assignment")

    def b64_repl(m):
        token = m.group(1)
        # Не секрет: хеш коммита (7–40 hex) и однородный заполнитель (x*50) —
        # настоящий base64-блоб ≥ 40 символов содержит и цифры, и буквы.
        if _HEX.fullmatch(token) or not (any(c.isdigit() for c in token)
                                         and any(c.isalpha() for c in token)):
            return token
        hit("base64_long")
        return MARKER.format("base64_long")

    def phone_repl(m):
        token = m.group(1)
        if not 10 <= sum(c.isdigit() for c in token) <= 15:
            return token
        hit("phone")
        return MARKER.format("phone")

    def mark(kind, prefix_group=None):
        def repl(m):
            hit(kind)
            return (m.group(prefix_group) if prefix_group else "") + MARKER.format(kind)
        return repl

    text = _ENV.sub(env_repl, text)
    text = _URL_USER.sub(mark("url_userinfo", 1), text)
    text = _BEARER.sub(mark("bearer", 1), text)
    text = _SK.sub(mark("sk_key"), text)
    text = _JWT.sub(mark("jwt"), text)
    text = _B64.sub(b64_repl, text)
    text = _EMAIL.sub(mark("email"), text)
    text = _PHONE.sub(phone_repl, text)
    return text, counts


def _merge(counts: dict, add: dict):
    for kind, n in add.items():
        counts[kind] = counts.get(kind, 0) + n


def _mask_obj(obj, counts: dict):
    """Строки внутри questions (вложения dict/list) — через mask, остальное как есть."""
    if isinstance(obj, str):
        text, part = mask(obj)
        _merge(counts, part)
        return text
    if isinstance(obj, dict):
        return {k: _mask_obj(v, counts) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_obj(v, counts) for v in obj]
    return obj


def mask_payload(state, questions):
    """(state, questions, счётчик) — единственная точка для client._post;
    JEV_MASK=off (только отладка) возвращает вход без изменений."""
    if os.environ.get("JEV_MASK", "").lower() == "off":
        return state, questions, {}
    counts: dict[str, int] = {}
    if isinstance(state, str):
        state, part = mask(state)
        _merge(counts, part)
    return state, _mask_obj(questions, counts), counts
