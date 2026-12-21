"""Маска секретов/PII до HTTP (наряд jev-mask-before-http), без живой сети.

Подложные значения собраны конкатенацией там, где литерал в исходнике ловил
бы сторож no_secrets.py (префиксы токенов); sk-or- — разрешённая заглушка.
"""
import pytest

from orchestration.jev import client
from orchestration.jev.mask import mask, mask_payload

SK_OR = "sk-or-v1-" + "0" * 40
SK_PLAIN = "sk-" + "9" * 30
GHP_TOK = "gh" + "p_" + "1" * 36
AWS_TOK = "AK" + "IA" + "0123456789ABCDEF"
XOX_TOK = "xoxa-" + "2" * 24
JWT_TOK = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
           ".eyJzdWIiOiIxMjM0NTY3ODkwIn0"
           ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")
BEARER_WORD = "Bear" + "er "
BEARER_LINE = "auth: " + BEARER_WORD + "e" * 40
B64_BLOB = "QUJDREVGR0hJSktMTU5PUFFSU1RWVldYWVphYmNkZWZnaGlqa2xtbg=="
URL_CRED = "https://user:topsecret@apiprovider.example/v1"
EMAIL = "mail@example.com"
PHONE = "+372 5555 1234"


@pytest.fixture(autouse=True)
def _jev_mask_client_env(monkeypatch):
    """client.ask_full здесь — OpenRouter-путь; не тянуть TypeSafe из других тестов."""
    monkeypatch.delenv("JEV_API_PROVIDER", raising=False)
    monkeypatch.delenv("JEV_API_KEY_ENV", raising=False)
    monkeypatch.delenv("PI_TYPESAFE_API_KEY", raising=False)


CLEAN_DIFF = """diff --git a/app/settings.py b/app/settings.py
--- a/app/settings.py
+++ b/app/settings.py
@@ -1,3 +1,6 @@
 import os
-PORT=8000
+PORT=8080
+MAX_RETRIES=3
+LAST_GOOD_REF=abc1234f
+LONG_HASH=a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0
"""


# (+) каждая форма п.1 наряда: подложная строка -> отметка, значения нет.

@pytest.mark.parametrize("kind,dirty,secret", [
    ("env_assignment", "MY_PASSWORD=hunter2secret", "hunter2secret"),
    ("env_assignment", f"OPENROUTER_API_KEY={SK_OR}", SK_OR),
    ("bearer", BEARER_LINE, "e" * 40),
    ("sk_key", f"key: {SK_OR}", SK_OR),
    ("sk_key", f"plain {SK_PLAIN} tail", SK_PLAIN),
    ("sk_key", f"github {GHP_TOK} end", GHP_TOK),
    ("sk_key", f"aws {AWS_TOK}", AWS_TOK),
    ("sk_key", f"slack {XOX_TOK}", XOX_TOK),
    ("jwt", f"jwt {JWT_TOK}", JWT_TOK),
    ("base64_long", f"blob {B64_BLOB}", B64_BLOB),
    ("email", f"contact {EMAIL} ok", EMAIL),
    ("phone", f"call {PHONE} now", PHONE),
    ("url_userinfo", f"db {URL_CRED}", "topsecret"),
])
def test_each_form_is_masked_with_marker_and_count(kind, dirty, secret):
    out, counts = mask(dirty)
    assert secret not in out, out
    assert f"<masked:{kind}>" in out
    assert counts == {kind: 1}


def test_url_userinfo_keeps_host():
    out, counts = mask(URL_CRED)
    assert out == "https://<masked:url_userinfo>@apiprovider.example/v1"
    assert counts == {"url_userinfo": 1}


def test_env_masks_value_only_not_name():
    out, _ = mask("MY_PASSWORD=hunter2secret")
    assert out == "MY_PASSWORD=<masked:env_assignment>"


# (-) дифф с путями, хешем abc1234f, PORT=8080, MAX_RETRIES=3 — без изменений.

def test_clean_diff_and_hash_stay_visible():
    out, counts = mask(CLEAN_DIFF)
    assert out == CLEAN_DIFF
    assert counts == {}
    for keep in ("a/app/settings.py", "abc1234f", "PORT=8080", "MAX_RETRIES=3",
                 "LONG_HASH=a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0"):
        assert keep in out


def test_marker_text_itself_is_not_remasked():
    """Фраза оси secrets_pii содержит <masked:KIND> литералом — mask её не трогает."""
    out, counts = mask("a <masked:KIND> marker means a value of that kind")
    assert out == "a <masked:KIND> marker means a value of that kind"
    assert counts == {}


# (+) идемпотентность: второй проход ничего не меняет.

def test_mask_is_idempotent():
    dirty = "\n".join(["MY_PASSWORD=hunter2secret", BEARER_LINE,
                       f"key: {SK_OR}", f"mail {EMAIL}", URL_CRED, PHONE])
    once, counts = mask(dirty)
    twice, counts2 = mask(once)
    assert once == twice
    assert counts2 == {}
    assert counts == {"env_assignment": 1, "bearer": 1, "sk_key": 1,
                      "email": 1, "url_userinfo": 1, "phone": 1}


# (+) тело запроса: подменённый requests.post, state с sk-or-v1-… и e-mail.

class FakeResponse:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


def _patch_post(monkeypatch, sent):
    monkeypatch.setenv("OPENROUTER_API_KEY", "unit-test-key")
    monkeypatch.delenv("PI_TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_PROVIDER", raising=False)
    monkeypatch.delenv("JEV_MASK", raising=False)
    payload = {"answers": {"q": {"type": "noul", "noul": 0.5}},
               "usage": {"input_tokens": 5, "cost": 0.0}}

    def fake_post(url, headers=None, json=None, timeout=None, allow_redirects=None):
        sent.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        return FakeResponse(payload)

    monkeypatch.setattr(client.requests, "post", fake_post)


def test_request_body_masked_and_usage_masked_counted(monkeypatch):
    sent = []
    _patch_post(monkeypatch, sent)
    state = f"config line: {SK_OR}\ncontact: {EMAIL}"
    answers, usage = client.ask_full(state, {"q": {"type": "noul"}})
    body = sent[0]["json"]
    assert SK_OR not in body["state"]
    assert "<masked:sk_key>" in body["state"]
    assert EMAIL not in body["state"]
    assert "<masked:email>" in body["state"]
    assert usage["masked"] == {"sk_key": 1, "email": 1}
    assert answers["q"]["noul"] == 0.5


def test_request_masks_strings_inside_questions(monkeypatch):
    sent = []
    _patch_post(monkeypatch, sent)
    questions = {"q": {"type": "noul", "instructions": f"check {SK_OR}",
                       "criteria": ["step 0", f"step 1 {EMAIL}"]}}
    client.ask_full("plain state", questions)
    body = sent[0]["json"]
    assert SK_OR not in body["questions"]["q"]["instructions"]
    assert "<masked:sk_key>" in body["questions"]["q"]["instructions"]
    assert body["questions"]["q"]["type"] == "noul"  # не-строки не тронуты
    assert EMAIL not in body["questions"]["q"]["criteria"][1]
    assert "<masked:email>" in body["questions"]["q"]["criteria"][1]


# (+) JEV_MASK=off — только отладка: тело уходит как есть.

def test_jev_mask_off_sends_body_as_is(monkeypatch):
    sent = []
    _patch_post(monkeypatch, sent)
    monkeypatch.setenv("JEV_MASK", "off")
    state = f"config line: {SK_OR}\ncontact: {EMAIL}"
    answers, usage = client.ask_full(state, {"q": {"type": "noul"}})
    body = sent[0]["json"]
    assert body["state"] == state
    assert usage["masked"] == {}
    assert answers["q"]["noul"] == 0.5


def test_mask_payload_off_returns_input_unchanged(monkeypatch):
    monkeypatch.setenv("JEV_MASK", "off")
    questions = {"q": {"type": "noul", "instructions": SK_OR}}
    state, qs, counts = mask_payload(SK_OR, questions)
    assert state == SK_OR and qs == questions and counts == {}


# (+) сито суммирует usage.masked в поле masked отчёта (живая проба п.6 опирается на него).

def test_diff_screen_report_sums_masked(monkeypatch):
    from orchestration.jev import diff_screen, rules

    monkeypatch.setenv("PI_TYPESAFE_API_KEY", "unit-test-typesafe-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_MASK", raising=False)
    # Наряд agents-tests-no-paid-sieve: conftest ставит JEV_BACKEND=mock на всю
    # сессию; этот тест проверяет настоящий клиентский путь с подложным HTTP —
    # как соседние тесты сита диффа, снимает выключатель явно.
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    payload = {"answers": {axis: {"type": "noul", "noul": 0.1} for axis in rules.AXES},
               "usage": {"cost": 0.0}}

    def fake_post(url, headers=None, json=None, timeout=None, allow_redirects=None):
        payload["usage"]["masked"] = {"sk_key": 1, "email": 1}
        return FakeResponse(payload)

    monkeypatch.setattr(client.requests, "post", fake_post)
    report = diff_screen.screen(f"diff --git a/c.py b/c.py\n--- a/c.py\n+++ b/c.py\n"
                                f"@@ -1,1 +1,2 @@\n ctx\n+t {SK_OR} {EMAIL}\n")
    assert report.masked == {"sk_key": 1, "email": 1}
    assert report.degraded is False
