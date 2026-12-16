"""Ночная смена: копия, полный набор, починка или откат, запись в бэклог.

Порядок шагов один на каждую ночь: резервная копия, полный набор, починка
или откат, запись в бэклог. Каждый исполненный шаг оставляет квитанцию,
словарь с именем шага, репозиторием, SHA и итогом; итог True значит успех,
всё остальное отказ. Квитанция принимается только при совпадении имени
шага, репозитория и SHA со сменой: квитанция без репозитория, с пустым или
чужим репозиторием это отказ, как при отсутствии квитанции. Шаги читают
квитанции предыдущих: без квитанции об успешной копии своей смены
починка и откат на боевом не запускаются вовсе. Починка ровно одна попытка,
при неудаче откат; для рискованной правки починки нет, только откат.
Зелёный полный набор снимает запись из списка долга через ci_debt, и только
на том же репозитории и SHA: зелёная квитанция с чужим SHA или из чужого
репозитория не считается зелёной.

Всю работу делают исполнители, переданные аргументами: копия, полный набор,
починка и откат вызываются без аргументов, запись в бэклог одним вызовом
со списком подготовленных текстов и списком исходов всех шагов смены
в её порядке, по записи на шаг: успех, отказ или пропуск. Модуль сам не
зовёт сеть, gh, git и часы и не пишет файлы. Исполнитель возвращает квитанцию своего шага с именем
шага, репозиторием и SHA этой смены; чужое имя, чужой репозиторий, чужой
SHA, несловарь или исключение считаются
отказом шага, смена переживает и идёт дальше по правилам. Плохой вход
отвергается ValueError до вызова первого исполнителя.

Режим наблюдения включён по умолчанию: исполнители починки, отката и записи
не вызываются, вместо этого в результате перечислено, что было бы сделано;
копия и полный набор идут как обычно, список долга не меняется. О каждом
исходе готовится запись для бэклога: тексты лежат в результате, сам бэклог
модуль не трогает; отказ копии попадает в бэклог и при зелёном наборе,
а исход каждого шага — успех, отказ или пропуск — уходит в запись
и отдельным списком исходов, так что успех копии виден записи рядом
с исходом набора.
"""
from __future__ import annotations

# Правила «что такое repo, SHA и запись долга» живут в ci_debt, вторых
# экземпляров этих правил здесь нет.
from ci_debt import _entries_ok, _repo_ok, _sha_ok, settle

STEP_BACKUP, STEP_FULL, STEP_REPAIR, STEP_ROLLBACK, STEP_RECORD = (
    "backup", "full", "repair", "rollback", "record")
_RECEIPT_KEYS = {"step", "repo", "sha", "result"}


def _receipt(executor, step, repo, sha, *args):
    """Квитанция шага: проверяет ответ исполнителя, переживает исключение."""
    try:
        raw = executor(*args)
    except Exception as e:  # отказ исполнителя не роняет смену, отказ закрыто
        return {"step": step, "repo": repo, "sha": sha,
                "result": f"исключение: {e}"}
    if (isinstance(raw, dict) and set(raw) == _RECEIPT_KEYS
            and raw["step"] == step and raw["repo"] == repo
            and raw["sha"] == sha):
        return raw
    return {"step": step, "repo": repo, "sha": sha,
            "result": "нет квитанции от исполнителя"}


def _ok(receipt):
    return receipt["result"] is True


def run_shift(repo, sha, risky, backup, run_full, repair, rollback, record,
              debt_entries=(), observe=True):
    """Прогон одной ночи, возвращает {repo, sha, observe, steps, debt,
    backlog, would}: квитанции шагов, список долга после смены, тексты для
    бэклога и что было бы сделано в режиме наблюдения."""
    for step, executor in ((STEP_BACKUP, backup), (STEP_FULL, run_full),
                           (STEP_REPAIR, repair), (STEP_ROLLBACK, rollback),
                           (STEP_RECORD, record)):
        if not callable(executor):
            raise ValueError(f"исполнитель шага {step} не вызываемый")
    if not isinstance(risky, bool):
        raise ValueError("признак рискованности должен быть bool")
    if not isinstance(observe, bool):
        raise ValueError("режим наблюдения должен быть bool")
    if not _repo_ok(repo):
        raise ValueError(f"плохое имя репозитория: {repo!r}")
    if not _sha_ok(sha):
        raise ValueError(f"SHA не полный идентификатор: {sha!r}")
    if not _entries_ok(debt_entries):
        raise ValueError("список долга непонятный")

    steps, backlog, would = [], [], []
    copy_rcpt = _receipt(backup, STEP_BACKUP, repo, sha)
    steps.append(copy_rcpt)
    full_rcpt = _receipt(run_full, STEP_FULL, repo, sha)
    steps.append(full_rcpt)
    green = _ok(full_rcpt)

    debt_after = list(debt_entries)
    if green:
        if observe:
            if any(e["repo"] == repo and e["sha"] == sha for e in debt_entries):
                would.append(f"снята запись долга {repo}@{sha}")
        else:
            debt_after = settle(debt_entries, repo, sha, "full", True)

    if not _ok(copy_rcpt):
        backlog.append(f"{repo}@{sha}: копия не удалась: {copy_rcpt['result']}")
    if green:
        backlog.append(f"{repo}@{sha}: ночной полный набор зелёный")
    elif not _ok(copy_rcpt):
        backlog.append(f"{repo}@{sha}: полный набор красный, квитанции об"
                       " успешной копии нет, починка и откат не запускались")
        if observe:
            would.append("без квитанции об успешной копии"
                         " починка и откат не запускаются")
    elif risky:
        if observe:
            would.append("откат без попытки починки: рискованный класс")
            backlog.append(f"{repo}@{sha}: наблюдение, полный набор красный,"
                           " рискованный класс, был бы откат без попытки починки")
        else:
            rollback_rcpt = _receipt(rollback, STEP_ROLLBACK, repo, sha)
            steps.append(rollback_rcpt)
            note = "" if _ok(rollback_rcpt) else ", откат не удался"
            backlog.append(f"{repo}@{sha}: полный набор красный, рискованный"
                           f" класс, откат без попытки починки{note}")
    else:
        if observe:
            would.append("одна попытка починки, при неудаче откат")
            backlog.append(f"{repo}@{sha}: наблюдение, полный набор красный,"
                           " была бы одна попытка починки, при неудаче откат")
        else:
            repair_rcpt = _receipt(repair, STEP_REPAIR, repo, sha)
            steps.append(repair_rcpt)
            if _ok(repair_rcpt):
                backlog.append(f"{repo}@{sha}: полный набор красный,"
                               " починка удалась с одной попытки")
            else:
                rollback_rcpt = _receipt(rollback, STEP_ROLLBACK, repo, sha)
                steps.append(rollback_rcpt)
                note = "выполнен" if _ok(rollback_rcpt) else "не удался"
                backlog.append(f"{repo}@{sha}: полный набор красный, починка"
                               f" не удалась, откат {note}")

    if observe:
        would.append(f"запись в бэклог: {len(backlog)}")
    else:
        executed = {r["step"]: r for r in steps}
        outcomes = [
            {"step": s, "outcome": (
                "пропуск" if s not in executed
                else "успех" if _ok(executed[s]) else "отказ")}
            for s in (STEP_BACKUP, STEP_FULL, STEP_REPAIR, STEP_ROLLBACK)
        ]
        steps.append(_receipt(record, STEP_RECORD, repo, sha,
                              backlog, outcomes))

    return {"repo": repo, "sha": sha, "observe": observe, "steps": steps,
            "debt": debt_after, "backlog": backlog, "would": would}
