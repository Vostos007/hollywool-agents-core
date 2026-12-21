"""Клиент Jev: контракт ask/mock_ask на подложном HTTP, без живой сети."""
from pathlib import Path
import os
import subprocess
import sys

import pytest
import requests

from orchestration.jev import client

REPO = Path(__file__).resolve().parent.parent.parent


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        if self.status_code != 200:
            raise ValueError("not json")
        return self._payload


def _patch_post(monkeypatch, response=None, error=None, sent=None):
    monkeypatch.setenv("OPENROUTER_API_KEY", "unit-test-key")

    def fake_post(url, headers=None, json=None, timeout=None, allow_redirects=None):
        if sent is not None:
            sent.append({"url": url, "headers": headers, "json": json, "timeout": timeout,
                         "allow_redirects": allow_redirects})
        if error is not None:
            raise error
        return response

    monkeypatch.setattr(client.requests, "post", fake_post)


def test_client_module_is_compact():
    """Наряд jev-astra-fixes п.2: проверка формы ответа переехала в клиент;
    наряд jev-shared-key п.3/4: mock-отказ в backend_ask и потолок расхода —
    потолок поднят со 130 до 140 строк, чтобы не размазывать их по модулям.
    Наряд jev-skill-route: проверка choice по criteria (+probabilities) и
    равномерный choice-mock — потолок поднят со 140 до 150 по той же причине.
    Наряд jev-dispatch п.5: строка расхода JEV_COST_LOG в ask_full (учёт на
    задачу) — потолок поднят со 150 до 170, отдельного модуля учёт не стоит.
    Наряд jev-fit: latency_ms, actual_model, JEV_API_KEY_ENV — потолок 180.
    Круг 5 F2: ask_context (contextvars) вместо os.environ в registry.ask — потолок 220.
    Наряд jev-402-breaker: предохранитель мёртвого ключа (2 строки + пометка) — потолок 235."""
    count = len((REPO / "orchestration" / "jev" / "client.py").read_text(encoding="utf-8").splitlines())
    # r8: isolated subscription process boundary, strict parser (envelope and content parts) and
    # three-vote aggregation that fails closed. +1 (owner 10.11, count-on-create): a launch is
    # counted when the process is created, and a process left alive by any failure is reaped.
    assert count <= 373, f"client.py разросся: {count} строк"


def test_typesafe_key_selects_direct_endpoint_and_model(monkeypatch):
    sent = []
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_PROVIDER", raising=False)
    monkeypatch.setenv("PI_TYPESAFE_API_KEY", "fake-typesafe-key")
    _patch_post(monkeypatch, response=FakeResponse(payload={"answers": {}, "usage": {}}), sent=sent)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    client.ask("s", {}, model="~typesafe/jev-latest")
    assert sent[0]["url"] == "https://api.typesafe.ai/v1/systemone"
    assert sent[0]["json"]["model"] == "jev-latest"
    assert sent[0]["headers"]["Authorization"] == "Bearer fake-typesafe-key"


def test_both_keys_prefer_typesafe(monkeypatch):
    sent = []
    monkeypatch.setenv("PI_TYPESAFE_API_KEY", "fake-typesafe-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-openrouter-key")
    _patch_post(monkeypatch, response=FakeResponse(payload={"answers": {}, "usage": {}}), sent=sent)
    client.ask("s", {})
    assert sent[0]["url"] == "https://api.typesafe.ai/v1/systemone"
    assert sent[0]["headers"]["Authorization"] == "Bearer fake-typesafe-key"


def test_openrouter_key_keeps_openrouter(monkeypatch):
    sent = []
    monkeypatch.delenv("PI_TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_PROVIDER", raising=False)
    _patch_post(monkeypatch, response=FakeResponse(payload={"answers": {}, "usage": {}}), sent=sent)
    client.ask("s", {})
    assert sent[0]["url"] == "https://openrouter.ai/api/alpha/decisions"


def test_ask_returns_answers_and_sends_contract_body(monkeypatch):
    sent = []
    payload = {"answers": {"a": {"type": "noul", "noul": 0.83}},
               "usage": {"input_tokens": 313, "cost": 0.000013}, "id": "t1"}
    _patch_post(monkeypatch, response=FakeResponse(payload=payload), sent=sent)
    answers = client.ask("state-x", {"a": {"type": "noul"}}, timeout=5)
    assert answers == payload["answers"]
    assert len(sent) == 1
    assert sent[0]["url"] == client.URL
    assert sent[0]["headers"]["Authorization"].startswith("Bearer ")
    assert sent[0]["json"] == {"model": client.DEFAULT_MODEL, "state": "state-x",
                               "questions": {"a": {"type": "noul"}}}
    assert sent[0]["timeout"] == 5


def test_ask_full_returns_usage(monkeypatch):
    payload = {"answers": {}, "usage": {"input_tokens": 7, "cost": 0.000002}}
    _patch_post(monkeypatch, response=FakeResponse(payload=payload))
    answers, usage = client.ask_full("s", {})
    assert answers == {}
    assert usage["input_tokens"] == 7 and usage["requested_model"] == client.DEFAULT_MODEL
    assert usage["actual_model"] is None


def test_ask_without_key_raises(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("PI_TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    with pytest.raises(client.JevUnavailable):
        client.ask("s", {})


@pytest.mark.parametrize("code", [401, 402, 429])
def test_ask_http_refusals_raise(monkeypatch, code):
    _patch_post(monkeypatch, response=FakeResponse(status_code=code))
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    with pytest.raises(client.JevUnavailable):
        client.ask("s", {})


def test_transient_http_refusal_retries_and_recovers(monkeypatch):
    responses = iter([FakeResponse(status_code=529), FakeResponse(status_code=403),
                      FakeResponse(payload={"answers": {}, "usage": {}})])
    calls = []
    _patch_post(monkeypatch)
    monkeypatch.setattr(client.requests, "post", lambda *a, **k: calls.append(1) or next(responses))
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    assert client.ask("s", {}) == {}
    assert len(calls) == 3


def test_429_retries_on_direct_endpoint(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("PI_TYPESAFE_API_KEY", "fake-typesafe-key")
    responses = iter([FakeResponse(status_code=429), FakeResponse(payload={"answers": {}, "usage": {}})])
    calls = []
    monkeypatch.setattr(client.requests, "post", lambda url, **kwargs:
                        calls.append((url, kwargs["json"]["model"])) or next(responses))
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    assert client.ask("s", {}) == {}
    assert calls == [(client.TYPESAFE_URL, "jev-latest"), (client.TYPESAFE_URL, "jev-latest")]


def test_permanent_http_refusal_does_not_retry(monkeypatch):
    calls = []
    _patch_post(monkeypatch)
    monkeypatch.setattr(client.requests, "post", lambda *a, **k: calls.append(1) or FakeResponse(status_code=401))
    with pytest.raises(client.JevUnavailable, match="HTTP 401"):
        client.ask("s", {})
    assert len(calls) == 1


def test_402_breaker_skips_further_requests(monkeypatch):
    """(+) jev-402-breaker: после HTTP 402 ключ помечен мёртвым — второй вызов
    падает без единого HTTP. Мутация «убрать _dead_keys.add» красит тест."""
    calls = []
    _patch_post(monkeypatch)
    monkeypatch.setattr(client.requests, "post",
                        lambda *a, **k: calls.append(1) or FakeResponse(status_code=402))
    with pytest.raises(client.JevUnavailable, match="HTTP 402"):
        client.ask("s", {})
    with pytest.raises(client.JevUnavailable, match="отключён"):
        client.ask("s", {})
    assert len(calls) == 1


def test_transient_refusal_does_not_poison_key(monkeypatch):
    """(-) 403/429 — временные: ключ НЕ помечается мёртвым, следующий вызов идёт."""
    _patch_post(monkeypatch)
    monkeypatch.setattr(client.time, "sleep", lambda _: None)
    responses = iter([FakeResponse(status_code=403),
                      FakeResponse(payload={"answers": {}, "usage": {}})])
    monkeypatch.setattr(client.requests, "post", lambda *a, **k: next(responses))
    assert client.ask("s", {}) == {}
    assert not client._dead_keys


@pytest.mark.parametrize("error", [requests.Timeout("t"), requests.ConnectionError("c")])
def test_ask_network_errors_raise(monkeypatch, error):
    _patch_post(monkeypatch, error=error)
    with pytest.raises(client.JevUnavailable):
        client.ask("s", {})


def test_mock_ask_noul_choice_score():
    questions = {
        "n": {"type": "noul"},
        # Наряд jev-skill-route: живая форма choice — criteria-запись {имя: описание};
        # mock равномерно по ключам criteria, choice = первый ключ.
        "c": {"type": "choice", "criteria": {"first": "делает первое", "second": "делает второе"}},
        "s": {"type": "score", "criteria": [str(i) for i in range(10)]},  # форма API: ступени, балл = индекс
        "s_default": {"type": "score"},
    }
    answers = client.mock_ask("state", questions)
    assert answers["n"] == {"type": "noul", "noul": 1.0}
    assert answers["c"]["choice"] == "first"
    assert answers["c"]["probabilities"] == {"first": 0.5, "second": 0.5}
    assert answers["s"]["score"] == 9
    assert answers["s_default"]["score"] == 1.0


def test_backend_ask_env_and_param(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("JEV_BACKEND", "mock")
    answers, usage = client.backend_ask("s", {"n": {"type": "noul"}})
    assert answers["n"]["noul"] == 1.0 and usage["cost"] == 0.0
    monkeypatch.setenv("JEV_BACKEND", "real")
    with pytest.raises(client.JevUnavailable):
        client.backend_ask("s", {"n": {"type": "noul"}})
    answers, _ = client.backend_ask("s", {"n": {"type": "noul"}}, backend="mock")
    assert answers["n"]["noul"] == 1.0


# Наряд jev-shared-key п.3: mock — не рабочее разрешение вне pytest.

def test_backend_ask_mock_without_allow_mock_raises(monkeypatch):
    """(-) backend=mock без JEV_ALLOW_MOCK=1 — JevUnavailable (degraded у потребителей)."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_ALLOW_MOCK", raising=False)
    monkeypatch.setenv("JEV_BACKEND", "mock")
    with pytest.raises(client.JevUnavailable, match="JEV_ALLOW_MOCK"):
        client.backend_ask("s", {"n": {"type": "noul"}})
    with pytest.raises(client.JevUnavailable, match="JEV_ALLOW_MOCK"):
        client.backend_ask("s", {"n": {"type": "noul"}}, backend="mock")


# Наряд jev-shared-key п.4: потолок расхода за процесс.

def test_cost_cap_second_request_raises(monkeypatch):
    """(+) подложные ответы с usage.cost=0.03 дважды: второй запрос —
    JevUnavailable «лимит расхода» (умолчание $0.05)."""
    monkeypatch.setattr(client, "_spent", 0.0)
    payload = {"answers": {"n": {"type": "noul", "noul": 0.5}},
               "usage": {"input_tokens": 1, "cost": 0.03}}
    _patch_post(monkeypatch, response=FakeResponse(payload=payload))
    answers, _ = client.ask_full("s", {"n": {"type": "noul"}})
    assert answers["n"]["noul"] == 0.5
    with pytest.raises(client.JevUnavailable, match="лимит расхода"):
        client.ask_full("s", {"n": {"type": "noul"}})


def test_cost_cap_env_override_and_garbage(monkeypatch):
    """(+) JEV_MAX_COST_PER_RUN переопределяет потолок; мусорное значение —
    умолчание 0.05, не исключение при чтении."""
    monkeypatch.setattr(client, "_spent", 0.0)
    monkeypatch.setenv("JEV_MAX_COST_PER_RUN", "1.0")
    assert client._max_cost() == 1.0
    monkeypatch.setenv("JEV_MAX_COST_PER_RUN", "не-число")
    assert client._max_cost() == 0.05


# Наряд jev-astra-fixes п.2: клиент проверяет форму ответа после HTTP.

QUESTIONS = {"guard": {"type": "noul"}, "score": {"type": "score", "min": 0, "max": 10}}


def _answers_payload(answers):
    return {"answers": answers, "usage": {}}


def test_missing_answer_raises_unavailable(monkeypatch):
    """Пустой answers и отсутствующее поле — JevUnavailable, не тихий ноль."""
    for payload in ({}, {"guard": {"type": "noul", "noul": 0.5}}):
        _patch_post(monkeypatch, response=FakeResponse(payload=_answers_payload(payload)))
        with pytest.raises(client.JevUnavailable, match="ответ неполный"):
            client.ask_full("s", QUESTIONS)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), "0.5", True, None, 1.5, -0.1])
def test_bad_noul_value_raises_unavailable(monkeypatch, value):
    """NaN, inf, строка, bool, вне 0..1 — JevUnavailable (review A: раньше давали clean)."""
    payload = _answers_payload({
        "guard": {"type": "noul", "noul": value},
        "score": {"type": "score", "score": 5},
    })
    _patch_post(monkeypatch, response=FakeResponse(payload=payload))
    with pytest.raises(client.JevUnavailable, match="ответ неполный"):
        client.ask_full("s", QUESTIONS)


@pytest.mark.parametrize("value", [float("nan"), 11.0, -1.0, "7"])
def test_bad_score_value_raises_unavailable(monkeypatch, value):
    payload = _answers_payload({
        "guard": {"type": "noul", "noul": 0.5},
        "score": {"type": "score", "score": value},
    })
    _patch_post(monkeypatch, response=FakeResponse(payload=payload))
    with pytest.raises(client.JevUnavailable, match="ответ неполный"):
        client.ask_full("s", QUESTIONS)


def test_type_mismatch_and_foreign_choice_raise_unavailable(monkeypatch):
    """Ответ другим типом и выбор вне criteria — JevUnavailable."""
    questions = {"g": {"type": "noul"},
                 "c": {"type": "choice", "criteria": {"a": "делает a", "b": "делает b"}}}
    bad = [
        {"g": {"type": "score", "score": 3}, "c": {"type": "choice", "choice": "a"}},
        {"g": {"type": "noul", "noul": 0.5}, "c": {"type": "choice", "choice": "z"}},
        {"g": {"type": "noul", "noul": 0.5}, "c": {"type": "noul", "noul": 1.0}},
    ]
    for answers in bad:
        _patch_post(monkeypatch, response=FakeResponse(payload=_answers_payload(answers)))
        with pytest.raises(client.JevUnavailable, match="ответ неполный"):
            client.ask_full("s", questions)


# Наряд jev-skill-route п.2: probabilities вне criteria — JevUnavailable.

def test_choice_probabilities_outside_criteria_raise_unavailable(monkeypatch):
    """(+) ответ choice с probabilities вне criteria — JevUnavailable; корректные
    probabilities (choice ∈ criteria, ключи ⊆ criteria) проходят."""
    questions = {"c": {"type": "choice", "criteria": {"a": "делает a", "b": "делает b"}}}
    bad = [
        {"c": {"type": "choice", "choice": "a", "probabilities": {"a": 0.6, "z": 0.4}}},
        {"c": {"type": "choice", "choice": "a", "probabilities": "a"}},
        {"c": {"type": "choice", "choice": "a"}},  # probabilities нет вовсе
    ]
    for answers in bad:
        _patch_post(monkeypatch, response=FakeResponse(payload=_answers_payload(answers)))
        with pytest.raises(client.JevUnavailable, match="ответ неполный"):
            client.ask_full("s", questions)
    good = {"c": {"type": "choice", "choice": "b",
                  "probabilities": {"a": 0.3, "b": 0.7}}}
    _patch_post(monkeypatch, response=FakeResponse(payload=_answers_payload(good)))
    answers, _ = client.ask_full("s", questions)
    assert answers["c"]["probabilities"]["b"] == 0.7


@pytest.mark.parametrize("probabilities", [{}, {"a": 0.0}, {"a": float("nan")},
                                             {"a": 1.1}, {"a": True}, {"z": 1.0}])
def test_choice_probability_values_and_selected_mass_are_strict(monkeypatch, probabilities):
    questions = {"c": {"type": "choice", "criteria": {"a": "A", "b": "B"}}}
    payload = _answers_payload({"c": {"type": "choice", "choice": "a", "probabilities": probabilities}})
    _patch_post(monkeypatch, response=FakeResponse(payload=payload))
    with pytest.raises(client.JevUnavailable, match="ответ неполный"):
        client.ask_full("s", questions)


def test_choice_selected_criterion_must_have_probability(monkeypatch):
    questions = {"c": {"type": "choice", "criteria": {"a": "A", "b": "B"}}}
    payload = _answers_payload({"c": {"type": "choice", "choice": "b", "probabilities": {"a": 1.0}}})
    _patch_post(monkeypatch, response=FakeResponse(payload=payload))
    with pytest.raises(client.JevUnavailable, match="ответ неполный"):
        client.ask_full("s", questions)


def test_valid_answers_pass_checked(monkeypatch):
    payload = _answers_payload({
        "guard": {"type": "noul", "noul": 0.0},
        "score": {"type": "score", "score": 10},
    })
    _patch_post(monkeypatch, response=FakeResponse(payload=payload))
    answers, _ = client.ask_full("s", QUESTIONS)
    assert answers["guard"]["noul"] == 0.0 and answers["score"]["score"] == 10


def test_answer_value_returns_checked_number():
    """answer_value: число из ответа; мусор — JevUnavailable с именем вопроса."""
    answers = {"guard": {"type": "noul", "noul": 0.83}, "criterion": {"type": "score", "score": 3}}
    assert client.answer_value(answers, "guard") == 0.83
    assert client.answer_value(answers, "criterion") == 3.0
    for bad in ({}, {"guard": {}}, {"guard": {"type": "noul", "noul": "x"}},
                {"guard": {"type": "noul", "noul": float("nan")}}, None):
        with pytest.raises(client.JevUnavailable, match="guard"):
            client.answer_value(bad, "guard")
