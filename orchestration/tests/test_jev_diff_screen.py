"""diff_screen: парсер диффа, пороги, fail-closed, резка длинных ханков.

Всё на mock-бэкенде или подложном HTTP (requests.post подменён), живой сети нет.
"""
import pytest
import requests

from orchestration.jev import client, diff_screen, rules

DIFF_NEW_FILE = """diff --git a/orchestration/jev/new.py b/orchestration/jev/new.py
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/orchestration/jev/new.py
@@ -0,0 +1,3 @@
+import os
+
+print(os.environ.get("HOME"))
"""

DIFF_DELETED_FILE = """diff --git a/old.py b/old.py
deleted file mode 100644
index 1111111..0000000
--- a/old.py
+++ /dev/null
@@ -1,2 +0,0 @@
-print("a")
-print("b")
"""

DIFF_TWO_HUNKS = """diff --git a/mod.py b/mod.py
index 1111111..2222222 100644
--- a/mod.py
+++ b/mod.py
@@ -10,3 +10,4 @@
 context
-old
+new
 context
@@ -50,2 +51,3 @@
 ctx
+added
 ctx
"""


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        if self.status_code != 200:
            raise ValueError("not json")
        return self._payload


def _answers(**noul_by_axis):
    return {axis: {"type": "noul", "noul": value} for axis, value in noul_by_axis.items()}


def _all_axes(value):
    return _answers(**{axis: value for axis in rules.AXES})


def _patch_http(monkeypatch, *, payload=None, status_code=200, sent=None):
    monkeypatch.setenv("PI_TYPESAFE_API_KEY", "unit-test-typesafe-key")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)

    def fake_post(url, headers=None, json=None, timeout=None, allow_redirects=None):
        if sent is not None:
            sent.append(json)
        return FakeResponse(status_code=status_code,
                            payload=payload if payload is not None else
                            {"answers": _all_axes(0.0), "usage": {"input_tokens": 5, "cost": 0.00001}})

    monkeypatch.setattr(client.requests, "post", fake_post)


def test_parse_diff_new_file():
    hunks = diff_screen.parse_diff(DIFF_NEW_FILE)
    assert hunks == [("orchestration/jev/new.py", "1,3", '+import os\n+\n+print(os.environ.get("HOME"))')]


def test_parse_diff_deleted_file():
    hunks = diff_screen.parse_diff(DIFF_DELETED_FILE)
    assert hunks == [("old.py", "0,0", '-print("a")\n-print("b")')]


def test_parse_diff_two_hunks_same_file():
    hunks = diff_screen.parse_diff(DIFF_TWO_HUNKS)
    assert [h[0] for h in hunks] == ["mod.py", "mod.py"]
    assert [h[1] for h in hunks] == ["10,4", "51,3"]
    assert hunks[0][2].splitlines() == [" context", "-old", "+new", " context"]
    assert hunks[1][2].splitlines() == [" ctx", "+added", " ctx"]


def test_axis_at_or_above_threshold_is_suspicious_and_in_reasons(monkeypatch):
    payload = {"answers": _answers(correctness=0.9, secrets_pii=0.0, money_stock=0.0,
                                   tests_weakened=0.0, races=0.0, prod_paths=0.0),
               "usage": {"input_tokens": 5, "cost": 0.00001}}
    _patch_http(monkeypatch, payload=payload)
    report = diff_screen.screen(DIFF_TWO_HUNKS)
    assert not report.degraded
    assert report.suspicious == 2 and report.clean == 0
    for hunk in report.hunks:
        assert hunk.suspicious is True
        assert hunk.reasons == ["correctness"]
        assert hunk.scores["correctness"] == 0.9


def test_secrets_pii_05_is_suspicious_at_default_threshold(monkeypatch):
    """Мутационная цель: при THRESHOLD['secrets_pii']=0.95 ответ 0.5 обязан давать
    suspicious (порог по наряду 0.4); сдвиг порога красит этот тест."""
    payload = {"answers": _answers(secrets_pii=0.5, **{a: 0.0 for a in rules.AXES if a != "secrets_pii"}),
               "usage": {"input_tokens": 5, "cost": 0.00001}}
    _patch_http(monkeypatch, payload=payload)
    report = diff_screen.screen(DIFF_NEW_FILE)
    assert report.hunks[0].suspicious is True
    assert "secrets_pii" in report.hunks[0].reasons


def test_all_axes_below_threshold_is_clean(monkeypatch):
    _patch_http(monkeypatch, payload={"answers": _all_axes(0.39), "usage": {"input_tokens": 5, "cost": 0.00001}})
    report = diff_screen.screen(DIFF_TWO_HUNKS)
    assert report.suspicious == 0 and report.clean == 2
    assert all(not h.suspicious and h.reasons == [] for h in report.hunks)


def test_no_key_degrades_fail_closed(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_BACKEND", raising=False)
    report = diff_screen.screen(DIFF_TWO_HUNKS)  # исключения наружу быть не должно
    assert report.degraded is True
    assert report.suspicious == 2 and report.clean == 0
    assert all(h.suspicious for h in report.hunks)


def test_http_429_degrades_fail_closed(monkeypatch):
    _patch_http(monkeypatch, status_code=429)
    report = diff_screen.screen(DIFF_TWO_HUNKS)
    assert report.degraded is True
    assert all(h.suspicious for h in report.hunks)
    assert report.suspicious == 2 and report.clean == 0


def test_long_hunk_is_split_in_order(monkeypatch):
    body_lines = [f"+line {i:05d} " + "x" * 50 for i in range(200)]  # > 12 000 символов
    diff_text = ("diff --git a/big.py b/big.py\n"
                 "--- a/big.py\n+++ b/big.py\n@@ -0,0 +1,200 @@\n" + "\n".join(body_lines) + "\n")
    sent = []
    _patch_http(monkeypatch, sent=sent)
    report = diff_screen.screen(diff_text)
    assert len(sent) > 1, "длинный ханк не разрезан"
    for request in sent:
        state = request["state"]
        hunk_part = state.split("\n", 2)[2]
        assert len(hunk_part) <= diff_screen.MAX_HUNK_CHARS
    files = [h.file for h in report.hunks]
    assert files == ["big.py"] * len(sent)
    # порядок сохранён: строки ханка идут по порядку запросов без потерь
    joined = "\n".join(r["state"].split("\n", 2)[2] for r in sent)
    assert all(line in joined for line in body_lines)
    assert len(report.hunks) == len(sent)


def test_cost_and_tokens_summed_over_requests(monkeypatch):
    _patch_http(monkeypatch)
    report = diff_screen.screen(DIFF_TWO_HUNKS)  # 2 ханка = 2 запроса
    assert report.cost_usd == pytest.approx(0.00002)
    assert report.tokens == 10


def test_mock_backend_marks_everything_suspicious(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    report = diff_screen.screen(DIFF_TWO_HUNKS, backend="mock")
    assert not report.degraded
    assert report.suspicious == 2
    for hunk in report.hunks:
        assert hunk.reasons == list(rules.AXES)


def test_empty_diff_is_empty_clean_report(monkeypatch):
    _patch_http(monkeypatch)
    report = diff_screen.screen("")
    assert report.hunks == [] and report.clean == 0 and report.suspicious == 0
    assert report.cost_usd == 0.0 and report.tokens == 0


# Наряд jev-astra-fixes п.2 (review A: `{}`, нет `noul`, NaN давали clean=1):
# неполный/недопустимый ответ — непроверенный ханк, не «чисто».

@pytest.mark.parametrize("answers", [
    {},                                            # пустой ответ
    {axis: {"type": "noul", "noul": 0.0} for axis in rules.AXES if axis != "races"},
    {"races": {"type": "noul", "noul": float("nan")},              # NaN
     **{axis: {"type": "noul", "noul": 0.0} for axis in rules.AXES if axis != "races"}},
    {"races": {"type": "noul", "noul": "0.0"},                      # строка
     **{axis: {"type": "noul", "noul": 0.0} for axis in rules.AXES if axis != "races"}},
])
def test_incomplete_answer_degrades_all_hunks_suspicious(monkeypatch, answers):
    """Неполный ответ: все ханки подозрительные, degraded=True (fail-closed)."""
    _patch_http(monkeypatch, payload={"answers": answers, "usage": {"input_tokens": 5, "cost": 0.00001}})
    report = diff_screen.screen(DIFF_TWO_HUNKS)
    assert report.degraded is True
    assert report.suspicious == 2 and report.clean == 0
    assert all(h.suspicious for h in report.hunks)


def test_one_failed_hunk_keeps_other_scores_and_names_failure(monkeypatch):
    calls = []

    def ask(state, questions, **kwargs):
        calls.append(state)
        if "file: a.py" in state:
            raise client.JevUnavailable("HTTP 403")
        return ({name: {"type": "noul", "noul": 0.0} for name in questions},
                {"cost": 0.01, "input_tokens": 10})

    monkeypatch.setattr(client, "backend_ask", ask)
    diff = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
            "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-old\n+new\n")
    report = diff_screen.screen(diff)
    assert len(calls) == 2
    assert report.degraded and report.degraded_reason == "HTTP 403"
    assert report.suspicious == 1 and report.clean == 1
    assert report.hunks[0].suspicious and not report.hunks[0].scores
    assert not report.hunks[1].suspicious and set(report.hunks[1].scores) == set(rules.questions())
    assert report.cost_usd == 0.01
