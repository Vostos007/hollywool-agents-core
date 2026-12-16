"""Список долга: выкачено без полного набора.

Правка, выкаченная днём после лёгкой проверки, записывается в список долга с
точным SHA. Запись снимает только зелёный полный набор на том же SHA: зелёный
на другом SHA, красный полный или зелёная лёгкая запись не снимают. Днём долг
не ждёт ночи, а уходит в облако, пока бюджет позволяет; при исчерпанном бюджете
запись ждёт ночного окна и тогда идёт полным набором на своём сервере.

Числа (ночное окно 22:00-07:00 из night_window, реэкспорт в ci_decision;
потолок бюджета 15 долларов) и правило «облако, пока расход ниже потолка»
не дублируются, а берутся из модуля решения ci_decision: одно решение живёт
в одном месте. Всё внешнее приходит
аргументами: часы, сети и файлов модуль не трогает, состояние передаётся
списком записей [{"repo": ..., "sha": ...}] и возвращается новым списком;
исходный список не меняется, повторная запись того же долга ничего не делает.

repo: непустая строка без слэшей. SHA: полный идентификатор git-объекта,
40 или 64 шестнадцатеричных знака в нижнем регистре (сокращения запрещены:
сниматься должен ровно тот коммит, что выкачан). Плохой вход ValueError.
"""
from __future__ import annotations

import math

if __package__:
    from .ci_decision import BUDGET_LIMIT_USD, NIGHT_END, NIGHT_START
else:
    from ci_decision import BUDGET_LIMIT_USD, NIGHT_END, NIGHT_START

SUITES = ("full", "light")


def _repo_ok(repo):
    return (
        isinstance(repo, str) and repo != ""
        and "/" not in repo and "\\" not in repo
    )


def _sha_ok(sha):
    return (
        isinstance(sha, str) and len(sha) in (40, 64)
        and all(c in "0123456789abcdef" for c in sha)
    )


def _entries_ok(entries):
    if not isinstance(entries, (list, tuple)):
        return False
    return all(
        isinstance(e, dict) and set(e) == {"repo", "sha"}
        and _repo_ok(e["repo"]) and _sha_ok(e["sha"])
        for e in entries
    )


def _check(entries, repo, sha):
    if not _entries_ok(entries):
        raise ValueError("список долга непонятный")
    if not _repo_ok(repo):
        raise ValueError(f"плохое имя репозитория: {repo!r}")
    if not _sha_ok(sha):
        raise ValueError(f"SHA не полный идентификатор: {sha!r}")


def record(entries, repo, sha):
    """Записывает долг: точный SHA выкачен без полного набора. Идемпотентно."""
    _check(entries, repo, sha)
    if any(e["repo"] == repo and e["sha"] == sha for e in entries):
        return list(entries)
    return list(entries) + [{"repo": repo, "sha": sha}]


def settle(entries, repo, sha, suite, green):
    """Снимает запись только за зелёный полный набор на том же SHA."""
    _check(entries, repo, sha)
    if suite not in SUITES:
        raise ValueError(f"неизвестный набор: {suite!r}")
    if not isinstance(green, bool):
        raise ValueError("зелёность должна быть bool")
    if suite != "full" or not green:
        return list(entries)
    return [
        e for e in entries
        if not (e["repo"] == repo and e["sha"] == sha)
    ]


def plan(hour, spend_usd):
    """Куда идёт долг: облако днём при бюджете, иначе ночное окно на своём."""
    if type(hour) is not int or not 0 <= hour <= 23:
        raise ValueError("час должен быть целым 0-23")
    if (
        isinstance(spend_usd, bool) or not isinstance(spend_usd, (int, float))
        or not math.isfinite(spend_usd) or spend_usd < 0
    ):
        raise ValueError("расход должен быть неотрицательным числом")
    if hour >= NIGHT_START or hour < NIGHT_END:
        return {
            "action": "run", "place": "own",
            "reason": "ночь: полный набор на своём сервере",
        }
    if spend_usd < BUDGET_LIMIT_USD:
        return {
            "action": "run", "place": "cloud",
            "reason": f"день, расход {spend_usd:g} ниже потолка: долг идёт в облако",
        }
    return {
        "action": "wait_night", "place": "own",
        "reason": "день, бюджет исчерпан: запись ждёт ночи",
    }
