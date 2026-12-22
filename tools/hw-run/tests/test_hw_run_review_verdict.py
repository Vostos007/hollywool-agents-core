"""Вердикт ревью у проверенного задания (#663): --reviews у review-задания разбирает
вердикт ревьюера (ПРИНЯТО/ВОЗВРАТ) из итога и сам дописывает kind: verdict к проверенному
заданию-правке (source: review) — без ручного `hw-run score`; сверка с PR не дублирует
записанный вердикт; stats показывает долю принятых по вердиктам и задания без вердикта.
Круг 4 — схема, согласованная с ревьюером Codex:
- привязка только по квитанциям, без живого git: полный SHA head_start ревью-задания равен
  head_end задания-цели; SHA в ответе ревьюера (если есть) — тот же head_end (префикс от 7
  знаков). Путь, remote и корневой коммит копии идентичностью не служат (ломали shallow-клоны
  и удалённые worktree). Метка репозитория для stats --repo пишется в квитанцию задания при
  запуске и служит одним источником и для записи run, и для вердикта;
- один вердикт на ключ (задание, SHA): файл вердикта в папке задания-цели публикуется
  атомарно (временный файл + link на итоговое имя), повтор видит файл и ничего не пишет;
  журнал оценок дополняется из файла идемпотентно (свёртка вносит запись, если файла в журнале
  нет — по ключу, без чтения всего журнала под блокировкой). Ручной score — тот же механизм.
  pr_merge и pr_sequence — факты о PR, не вердикты: не блокируют запись и не закрывают
  «задание без вердикта»; в оценках качества ревью главнее свёртки (одна оценка на задание);
- разбор ответа — hw_verdict.parse_verdict (формат review-brief);
- записи run без task_mode берут режим из request.json задания; нет квитанции — «неизвестно»;
- круг 4б, оговорка ревьюера Codex — два условия записи по квитанциям, без живого git: HEAD копии
  ревью не менялся за время ревью (head_end ревью-задания равен его head_start); рабочая копия
  цели на момент head_end чистая — по снимку git status в квитанции цели (check.dirty итога
  объявленной проверки); грязная или снимка нет — вердикта нет, с причиной. Форк с тем же SHA —
  принятый риск: вердикт удостоверяет коммит, а не репозиторий.
Круг 7 (#671, ADR 0002) — `--reviews JOB` объявляет ревю всегда: автор, его модель и риск правки
  берутся из квитанции JOB, заданные флаги обязаны с ней совпадать, ревьюер проходит ту же проверку
  семейства, что у явного объявления, отказ — до старта агента.
Всё офлайн: фейковый pi, задания и хранилище оценок во временных каталогах. Мир — review_env (roster и
реестр с семействами): ревьюер sol-pi (семейство sol), автор задания-правки glm-pi (семейство glm)."""

import datetime
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
import hw_scores  # noqa: E402
from test_hw_run import _pi_answer, fake, read  # noqa: E402, F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)
from test_hw_scores import env  # noqa: E402, F401  (env — фикстура мира review_env)
from test_review_pick import fake_sol_pi, review_env  # noqa: E402, F401  (review_env — фикстура)

SHA = "a" * 40
REVIEWER = "sol-pi"  # ревьюер маршрута --reviews: класс Codex без риска и при риске, семейство sol
REVIEWER_MODEL = "gpt-6.2-sol"  # его модель в ответе фейкового pi — та же, что запускает план
AUTHOR, AUTHOR_MODEL = "glm-pi", "glm-5.3"  # автор задания-правки в квитанциях (семейство glm)
OTHER_SHA = "b" * 40
URL = "https://example.com/org/repo.git"
OTHER_URL = "https://example.com/org/other.git"
REPO = "repo"  # метка репозитория в квитанции и хранилище — последний компонент URL origin
ACCEPT = f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA}\n"
RETURN = f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {SHA}\n- `hw_run.py:12` · **blocking** · тесты не покрывают случай\n"
REVIEW_FLAGS = ("--timeout", "10", "review it")
HEAD = object()  # head_end цели — HEAD рабочей копии ревью (head_start ревью-задания с ним совпадёт)
CHECK_CLEAN = object()  # квитанция цели со снимком конца: объявленная проверка зелёная, копия чистая
GIT_ID = "-c user.email=test@example.test -c user.name=test"  # коммит фейкового исполнителя/ревьюера


def git(path: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(path), "-c", "user.email=test@example.test", "-c", "user.name=test",
                          "-c", "advice.defaultBranchName=false", *args],
                         check=True, capture_output=True, text=True)
    return out.stdout.strip()


def worktree(path: Path, url: str = URL) -> Path:
    """Рабочая копия — настоящий git-репозиторий с одним коммитом и remote origin в .git/config
    (имя репозитория в квитанции задания и хранилище оценок)."""
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / "seed.txt").write_text(f"{path} {uuid.uuid4().hex}\n", encoding="utf-8")
    git(path, "add", "seed.txt")
    git(path, "commit", "-qm", "root")
    with open(path / ".git" / "config", "a", encoding="utf-8") as handle:
        handle.write(f'[remote "origin"]\n\turl = {url}\n')
    return path


def clone_of(source: Path, dest: Path, *, depth: int | None = None) -> Path:
    """Другая копия того же репозитория по другому пути (depth=1 — shallow-клон без корневого
    коммита в истории: HEAD тот же)."""
    subprocess.run(["git", "clone", "-q", *(["--depth", str(depth)] if depth else []), str(source), str(dest)],
                   check=True, capture_output=True)
    return dest


def head_of(path: Path) -> str:
    return git(path, "rev-parse", "HEAD")


def answer_for(path: Path, word: str = "ПРИНЯТО") -> str:
    """Ответ ревьюера, названный SHA — head_end цели, т.е. HEAD копии ревью."""
    return f"ВЕРДИКТ: {word}\nSHA: {head_of(path)}\n"


def job_id_now() -> str:
    """Id задания в настоящей форме job-YYYYMMDDTHHMMSS-xxxxxx — окно свёртки узнаёт его время."""
    return f"job-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"


def make_reviewed_job(job_id: str = "job-fix1", *, workdir: Path | None = None,
                      mode: str = "implementation", head_end=HEAD, repo: str | None = REPO,
                      check=CHECK_CLEAN, agent: str = AUTHOR, model: str = AUTHOR_MODEL,
                      key: str | None = None, risk: list | None = None) -> str:
    """Папка завершённого задания с квитанциями, годными для ключа вердикта: head_end — HEAD
    рабочей копии (объект HEAD), заданный SHA или None; repo — метка репозитория в квитанции
    (None — старая квитанция без метки); check — итог объявленной проверки в result.json с
    снимком git status на конце (check.dirty): CHECK_CLEAN — проверка зелёная, копия чистая, как
    у завершённого задания-правки; None — проверки не было (поля нет); dict — как задан.
    agent и model — автор правки в обеих квитанциях (agent; фактическая модель resolved_model_id),
    key — ключ модели (model_key), если отличается от фактического id (у agy уровень входит в id);
    risk — review_risk в request.json (None — поля нет, как у задания-правки: флаги ревю бывают
    только у задания-ревью)."""
    root = Path(os.environ["HW_RUN_JOBS"])
    # hw-run принимает корень заданий только приватным (0700). parents=True создал бы его
    # с правами umask: при 022 это 0755, и запуск ревью отказал бы до записи вердикта.
    root.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)
    job = root / job_id
    job.mkdir(mode=0o700)
    if head_end is HEAD:
        head_end = head_of(workdir) if workdir is not None else None
    common = {"agent": agent, "model_key": key or model, "requested_model": None,
              "resolved_model_id": model, "effort": "high", "task_type": "code"}
    folder = str(workdir) if workdir is not None else None
    label = {"repo": repo} if repo is not None else {}
    ended = {"check": {"status": "green", "dirty": False} if check is CHECK_CLEAN else check}
    result = {**common, "job_id": job_id, "mode": mode, "status": "ok", "rc": 0,
              "head_start": "c0", "head_end": head_end, "workdir": folder, **label,
              **(ended if check is not None else {})}
    request = {**common, "task_mode": mode, "workdir": folder, **label,
               **({"review_risk": list(risk)} if risk is not None else {})}
    (job / "result.json").write_text(json.dumps(result), encoding="utf-8")
    (job / "request.json").write_text(json.dumps(request), encoding="utf-8")
    return job_id


def set_head_end(job_id: str, sha: str) -> None:
    """Квитанция задания обновилась (повтор попытки): head_end другой."""
    path = Path(os.environ["HW_RUN_JOBS"]) / job_id / "result.json"
    result = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**result, "head_end": sha}), encoding="utf-8")


def verdicts() -> list[dict]:
    path = hw_scores.scores_path()
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if row.get("kind") == "verdict"]


def job_folders() -> list[str]:
    root = Path(os.environ["HW_RUN_JOBS"])
    return sorted(p.name for p in root.glob("job-*")) if root.is_dir() else []


def decision_files(job_id: str) -> list[str]:
    path = hw_scores.decision_path(job_id)
    return [path.name] if path.is_file() else []


def _reviewer_says(text: str) -> str:
    """Фейковый pi ревьюера sol-pi: сборка test_hw_run._pi_answer (уровень — из --thinking запуска),
    модель в ответе — gpt-6.2-sol, как у плана запуска."""
    return _pi_answer(text, escape_quotes=True).replace("glm-5.3-flash", REVIEWER_MODEL)


def _reviewer_says_raw(text: str) -> str:
    """То же для ответов с бэктиками: без экранирования кавычек."""
    return _pi_answer(text, escape_quotes=False).replace("glm-5.3-flash", REVIEWER_MODEL)


def review(capsys, workdir: Path, *flags: str, agent: str = REVIEWER) -> tuple[int, dict]:
    code = hw_run.main(["task", "--agent", agent, "--workdir", str(workdir), *flags])
    return code, json.loads(capsys.readouterr().out)


def review_ok(capsys, workdir: Path, *flags: str, agent: str = REVIEWER) -> dict:
    """Ревью-задание через CLI с фейковым pi: код 0 и разобранный итог."""
    code, out = review(capsys, workdir, *flags, agent=agent)
    assert code == 0
    return out


def _pi_says_model(text: str, model: str) -> str:
    """Фейковый pi с чужой моделью в ответе: задание не проходит проверку модели."""
    message = {"role": "assistant", "model": model, "content": [{"type": "text", "text": text}]}
    line = json.dumps({"type": "message_end", "message": message}, ensure_ascii=False)
    assert "'" not in line
    return f"echo '{line}'\n" + 'echo \'{"type":"agent_end"}\'\n'


def review_result(job_id: str, answer: str, workdir: Path, *, head_start=HEAD, head_end=HEAD) -> dict:
    """Итог ревью-задания для прямой записи: head_start — HEAD копии ревью на старте (объект HEAD),
    SHA или None; head_end — HEAD на конце (объект HEAD — тот же, что head_start: копия за время
    ревью не менялась), SHA или None."""
    if head_start is HEAD:
        head_start = head_of(workdir)
    if head_end is HEAD:
        head_end = head_start
    return {"job_id": job_id, "status": "ok", "answer": answer, "workdir": str(workdir),
            "head_start": head_start, "head_end": head_end, "repo": REPO}


# --- маршрут ревью записывает вердикт сам --------------------------------------------------------


def test_accept_verdict_is_recorded_to_the_reviewed_job(review_env, tmp_path, capsys):
    wt = worktree(tmp_path / "wt")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job(workdir=wt)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept" and out["status"] == "ok"
    assert out["head_end"] == out["head_start"] == head_of(wt)  # HEAD копии ревью за время ревью не менялся
    (record,) = verdicts()  # ровно одна запись, без ручного шага
    assert record["job_id"] == reviewed and record["verdict"] == "accept"
    assert record["source"] == "review" and record["owner"] is None
    assert record["sha"] == head_of(wt)  # вердикт привязан к head_end проверанного задания
    assert (record["agent"], record["model"], record["effort"], record["task_type"], record["repo"]) == \
        (AUTHOR, AUTHOR_MODEL, "high", "code", REPO)


def test_return_verdict_is_recorded_to_the_reviewed_job(review_env, tmp_path, capsys):
    wt = worktree(tmp_path / "wt")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt, "ВОЗВРАТ") +
                                       "- `hw_run.py:12` · **blocking** · тесты не покрывают случай\n"))
    reviewed = make_reviewed_job(workdir=wt)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] == "return"
    (record,) = verdicts()
    assert record["job_id"] == reviewed and record["verdict"] == "return"
    assert record["source"] == "review" and record["sha"] == head_of(wt)


def test_unparsed_answer_records_no_verdict(review_env, tmp_path, capsys):
    """Ответ без вердикта — записи нет: задание остаётся без вердикта, не возвратом."""
    fake(review_env, "pi", _reviewer_says("ok"))
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] is None and "не разобран" in out["review_verdict_note"]
    assert verdicts() == [] and decision_files(reviewed) == []


def test_failed_review_records_no_verdict(review_env, tmp_path, capsys):
    """Незавершённое ревью вердикта не пишет, даже если в ответе есть слово."""
    fake(review_env, "pi", _pi_says_model(ACCEPT, "other-model"))
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    code, out = review(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert code == 1
    assert out["status"] != "ok" and out["review_verdict"] is None
    assert "не завершилось" in out["review_verdict_note"] and verdicts() == []


# --- отказ до запуска: неверный флаг не тратит задание -------------------------------------------


def test_reviews_with_implementation_mode_is_refused(review_env, tmp_path, capsys):
    fake(review_env, "pi", _reviewer_says("ok"))
    wt = worktree(tmp_path / "wt")
    make_reviewed_job(workdir=wt)
    before = job_folders()
    for mode in (("--task-mode", "implementation"), ("--write",)):
        code, refusal = review(capsys, wt, "--reviews", "job-fix1", *mode, "x")
        assert code == 2 and refusal["status"] == "refused" and "--reviews" in refusal["reason"]
    assert job_folders() == before  # отказ до папки задания


def test_reviews_unknown_job_is_refused(review_env, capsys):
    code, refusal = review(capsys, Path.cwd(), "--reviews", "job-none", "x")
    assert code == 2 and "job-none" in refusal["reason"]
    assert job_folders() == []


# --- цель --reviews: задание-правка с head_end ----------------------------------------------------


def test_reviews_target_must_be_an_implementation_job(review_env, tmp_path, capsys):
    """Ревью-задание целью не бывает — значит, и само ревью не может оценивать себя."""
    fake(review_env, "pi", _reviewer_says_raw(ACCEPT))
    wt = worktree(tmp_path / "wt")
    make_reviewed_job("job-rev1", workdir=wt, mode="review")
    make_reviewed_job("job-fix1", workdir=wt)
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", "job-rev1", "x")
    assert code == 2 and refusal["status"] == "refused"
    assert "задание-правка" in refusal["reason"] and "review" in refusal["reason"]
    assert job_folders() == before and verdicts() == []


def test_reviews_target_without_head_end_is_refused(review_env, tmp_path, capsys):
    fake(review_env, "pi", _reviewer_says_raw(ACCEPT))
    wt = worktree(tmp_path / "wt")
    make_reviewed_job(workdir=wt, head_end=None)
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", "job-fix1", "x")
    assert code == 2 and "head_end" in refusal["reason"]
    assert job_folders() == before and verdicts() == []


def test_reviews_unfinished_target_is_refused(review_env, tmp_path, capsys):
    """Задание ещё не завершилось (result.json не записан): вердикт не к чему записать — отказ
    до запуска ревью, без папки задания и без записи."""
    fake(review_env, "pi", _reviewer_says_raw(ACCEPT))
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    (Path(os.environ["HW_RUN_JOBS"]) / reviewed / "result.json").unlink()
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", reviewed, "x")
    assert code == 2 and refusal["status"] == "refused" and "не завершилось" in refusal["reason"]
    assert job_folders() == before and verdicts() == []


def test_reviews_target_of_an_old_receipt_without_repo_label_is_accepted(review_env, tmp_path, capsys):
    """Старая квитанция без метки репозитория — цель как прежде: метка для хранилища берётся из
    пути копии, вердикт записывается."""
    wt = worktree(tmp_path / "wt")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job(workdir=wt, repo=None)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept"
    (record,) = verdicts()
    assert record["repo"] == REPO


# --- привязка — SHA из квитанций, без живого git (круг 4) ------------------------------------------


def test_reviews_from_another_clone_of_the_same_repository_records_the_verdict(review_env, tmp_path, capsys):
    """Другой путь копии ревью — не препятствие: важен только SHA. HEAD клона равен head_end
    цели — вердикт записывается; путь, remote и корневой коммит не сравниваются."""
    source = worktree(tmp_path / "wt-a")
    other = clone_of(source, tmp_path / "wt-b")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(other)))
    reviewed = make_reviewed_job(workdir=source)
    out = review_ok(capsys, other, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept" and [r["job_id"] for r in verdicts()] == [reviewed]
    assert verdicts()[0]["repo"] == REPO  # метка — из квитанции цели, не из копии ревью


def test_reviews_from_a_shallow_clone_record_the_verdict(review_env, tmp_path, capsys):
    """Shallow-клон без корневого коммита в истории: HEAD тот же — вердикт записывается
    (сравнение корневых коммитов такие копии ломало)."""
    source = worktree(tmp_path / "wt-a")
    shallow = clone_of(source, tmp_path / "wt-shallow", depth=1)
    fake(review_env, "pi", _reviewer_says_raw(answer_for(shallow)))
    reviewed = make_reviewed_job(workdir=source)
    assert git(shallow, "rev-list", "--max-parents=0", "HEAD") == head_of(source)  # в shallow-истории один коммит
    out = review_ok(capsys, shallow, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept" and [r["job_id"] for r in verdicts()] == [reviewed]


def test_reviews_record_the_verdict_after_the_target_worktree_is_gone(review_env, tmp_path, capsys):
    """Копия задания-цели уже удалена: её квитанция хранит head_end и метку репозитория —
    вердикт записывается, метка в хранилище — из квитанции, а не «unknown»."""
    source = worktree(tmp_path / "wt-a")
    other = clone_of(source, tmp_path / "wt-b")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(other)))
    reviewed = make_reviewed_job(workdir=source)
    shutil.rmtree(source)
    out = review_ok(capsys, other, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept"
    (record,) = verdicts()
    assert (record["job_id"], record["repo"], record["sha"]) == (reviewed, REPO, head_of(other))


def test_verdict_key_and_run_record_take_the_repo_label_from_the_receipt(review_env, tmp_path, capsys):
    """Один источник метки для run и для вердикта — квитанция задания (поле repo, пишется в план
    запуска, пока копия доступна); у старой квитанции без метки — как прежде, по пути копии."""
    fake(review_env, "pi", _reviewer_says("ok"))
    wt = worktree(tmp_path / "wt")
    out = review_ok(capsys, wt, "--timeout", "10", "review it")
    job = Path(out["job_dir"])
    assert read(job, "request.json")["repo"] == REPO and read(job, "result.json")["repo"] == REPO
    (run,) = [r for r in hw_scores.read_records() if r["kind"] == "run"]
    assert run["repo"] == REPO
    shutil.rmtree(wt)  # копия удалена — метка остаётся в квитанции
    reviewed = make_reviewed_job(workdir=wt, repo=REPO, head_end=SHA)  # квитанция с меткой, копии уже нет
    assert hw_scores.verdict_key(Path(os.environ["HW_RUN_JOBS"]) / reviewed)["repo"] == REPO
    legacy = make_reviewed_job("job-legacy", workdir=wt, repo=None, head_end=SHA)  # старая квитанция без метки
    assert hw_scores.verdict_key(Path(os.environ["HW_RUN_JOBS"]) / legacy)["repo"] == "unknown"  # как прежде


# --- привязка к head_end: чужой SHA, sha: null и пример в блоке кода — не вердикт ----------------


@pytest.mark.parametrize("answer", [
    f"ВЕРДИКТ: ПРИНЯТО\nSHA: {OTHER_SHA}",  # приёмка другого коммита
    f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {OTHER_SHA}",  # возврат на чужом SHA — не вердикт этого задания
    f"ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA[:6]}",  # префикс короче 7 знаков — не привязка
    '{"verdict": "ПРИНЯТО", "sha": null, "reasons": ["ок"]}',  # JSON-контракт hw_accept — не форма маршрута
    '{"verdict": "ВОЗВРАТ", "sha": null, "reasons": ["баг"]}',
    '    {"verdict": "ПРИНЯТО", "sha": null, "reasons": ["пример"]}',  # JSON-пример с отступом 4
    '\t{"verdict": "ПРИНЯТО", "sha": null, "reasons": ["пример"]}',
    '> {"verdict": "ПРИНЯТО", "sha": null, "reasons": ["пример"]}',  # цитата
    "> ВЕРДИКТ: ПРИНЯТО",
    "```json\n" + '{"verdict": "ПРИНЯТО", "sha": "' + SHA + '", "reasons": ["пример"]}' + "\n```",
    f"    ВЕРДИКТ: ПРИНЯТО\nSHA: {SHA}",  # заголовок с отступом — строка SHA без отступа отдельно стоящая
    f"ВЕРДИКТ: ВОЗВРАТ\nпричина: слабое покрытие\nSHA: {OTHER_SHA}",  # чужой SHA не рядом с вердиктом
    f"ВЕРДИКТ: ПРИНЯТО\n\n```\nВЕРДИКТ: ПРИНЯТО\n",  # незакрытая ограда
    f"ВЕРДИКТ: ВОЗВРАТ\nВЕРДИКТ: ПРИНЯТО\nSHA: {SHA}",  # два вердикта
])
def test_answer_not_bound_to_head_end_records_no_verdict(review_env, tmp_path, capsys, answer):
    fake(review_env, "pi", _reviewer_says_raw(answer))
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["status"] == "ok" and out["review_verdict"] is None
    assert out["review_verdict_note"] and verdicts() == [] and decision_files(reviewed) == []


@pytest.mark.parametrize(("answer", "expected"), [
    ("ВЕРДИКТ: ПРИНЯТО\nSHA: {head}", "accept"),
    ("ВЕРДИКТ: ПРИНЯТО\nSHA: {head7}", "accept"),  # префикс head_end от 7 знаков — привязка
    ("ВЕРДИКТ: ВОЗВРАТ\nSHA: {head}", "return"),
])
def test_verdict_bound_to_head_end_is_recorded(review_env, tmp_path, capsys, answer, expected):
    wt = worktree(tmp_path / "wt")
    fake(review_env, "pi", _reviewer_says_raw(answer.format(head=head_of(wt), head7=head_of(wt)[:7])))
    reviewed = make_reviewed_job(workdir=wt)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] == expected
    (record,) = verdicts()
    assert (record["verdict"], record["sha"], record["source"]) == (expected, head_of(wt), "review")
    assert decision_files(reviewed) == [f"{reviewed}.json"]


# --- правило привязки одно: head_start ревью-задания == head_end цели --------------------------------


@pytest.mark.parametrize(("answer", "expected"), [("ВЕРДИКТ: ПРИНЯТО", "accept"), ("ВЕРДИКТ: ВОЗВРАТ", "return")])
def test_answer_without_sha_counts_when_review_saw_the_head_end(review_env, tmp_path, capsys, answer, expected):
    """Документированный ответ без строки SHA: HEAD копии ревью (head_start ревью-задания в его
    квитанции) — это head_end цели, единственный кандидат; вердикт засчитывается на нём."""
    fake(review_env, "pi", _reviewer_says_raw(answer))
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] == expected and out["head_start"] == head_of(wt)
    (record,) = verdicts()
    assert (record["verdict"], record["sha"], record["source"]) == (expected, head_of(wt), "review")


@pytest.mark.parametrize("answer", ["ВЕРДИКТ: ПРИНЯТО", "ВЕРДИКТ: ВОЗВРАТ", f"ВЕРДИКТ: ПРИНЯТО\nSHA: {OTHER_SHA}\n",
                                    f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {OTHER_SHA[:7]}\n"])
def test_review_of_another_head_records_no_verdict_even_with_a_named_sha(review_env, tmp_path, capsys, answer):
    """Ревью другого HEAD — не head_end цели: какое бы слово и какой бы SHA ответ ни называл
    (даже верный head_end), вердикта нет: ревью смотрело не тот коммит. Правило одно — по
    квитанциям, без живого git."""
    fake(review_env, "pi", _reviewer_says_raw(answer))
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt, head_end=OTHER_SHA)  # не HEAD копии ревью
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["status"] == "ok" and out["review_verdict"] is None
    assert "head_end" in out["review_verdict_note"] and verdicts() == [] and decision_files(reviewed) == []


def test_review_head_not_recorded_records_no_verdict(review_env, tmp_path):
    """HEAD ревью не записан в квитанции ревью-задания (git не ответил): неизвестно, что смотрело
    ревью — вердикта нет, с причиной."""
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    out = hw_scores.record_review_verdict(reviewed, review_result("job-r1", ACCEPT, wt, head_start=None))
    assert out["review_verdict"] is None and "не записан" in out["review_verdict_note"]
    assert verdicts() == [] and decision_files(reviewed) == []


def test_review_binding_uses_the_full_sha_equality(review_env, tmp_path):
    """Полный SHA: head_start ревью — префикс head_end или иной регистр — не совпадение."""
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    head = head_of(wt)
    for saw in (head[:39], head.upper(), head[:-1] + ("0" if head[-1] != "0" else "1")):
        out = hw_scores.record_review_verdict(reviewed, review_result("job-r1", ACCEPT, wt, head_start=saw))
        assert out["review_verdict"] is None and "head_end" in out["review_verdict_note"], saw
    assert verdicts() == []


# --- круг 4б: два условия записи — HEAD ревью неизменен, цель на конце чистая ------------------------


def bound_answers(path: Path) -> list[str]:
    """Ответы ревьюера, верные для head_end = HEAD копии path: оба слова с названным SHA и одно без."""
    return [f"ВЕРДИКТ: ПРИНЯТО\nSHA: {head_of(path)}\n", f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {head_of(path)}\n", "ВЕРДИКТ: ПРИНЯТО"]


def test_review_that_moved_its_head_during_the_review_records_no_verdict(review_env, tmp_path, capsys):
    """Условие (а): HEAD копии ревью менялся за время ревью (head_end ревью-задания не равен
    head_start) — ревью могло смотреть не тот коммит к концу; слово и SHA ответа верные, а
    вердикта нет, с причиной в итоге ревью, без файла и записи."""
    wt = worktree(tmp_path / "wt")
    sha = head_of(wt)
    fake(review_env, "pi", f"git {GIT_ID} commit -q --allow-empty -m moved\n" + _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job(workdir=wt)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["status"] == "ok" and out["head_start"] == sha
    assert out["head_end"] == head_of(wt) != sha  # ревьюер сменил HEAD своей копии за время ревью
    assert out["review_verdict"] is None and "head_start" in out["review_verdict_note"]
    assert sha[:7] in out["review_verdict_note"] and out["head_end"][:7] in out["review_verdict_note"]
    assert verdicts() == [] and decision_files(reviewed) == []


def test_review_receipt_with_a_moved_head_end_records_no_verdict(review_env, tmp_path):
    """Условие (а) по квитанциям: head_end ревью-задания — другой SHA (HEAD менялся) — вердикта
    нет с причиной, какое бы слово и какой бы SHA ответ ни назвал."""
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    for answer in bound_answers(wt):
        out = hw_scores.record_review_verdict(reviewed, review_result("job-r1", answer, wt, head_end=OTHER_SHA))
        assert out["review_verdict"] is None, answer
        assert "head_start" in out["review_verdict_note"] and OTHER_SHA[:7] in out["review_verdict_note"]
    assert verdicts() == [] and decision_files(reviewed) == []


@pytest.mark.parametrize("drop", [False, True], ids=["null", "absent"])
def test_review_receipt_without_head_end_records_no_verdict(review_env, tmp_path, drop):
    """Условие (а): head_end ревью-задания не записан (git на конце не ответил) или поля нет —
    неизвестно, менялась ли копия за время ревью; вердикта нет, с причиной."""
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    for answer in bound_answers(wt):
        result = review_result("job-r1", answer, wt, head_end=None)
        if drop:
            result.pop("head_end")
        out = hw_scores.record_review_verdict(reviewed, result)
        assert out["review_verdict"] is None and "не записан" in out["review_verdict_note"], answer
    assert verdicts() == [] and decision_files(reviewed) == []


@pytest.mark.parametrize("check", [
    {"status": "green", "dirty": True},  # исполнитель оставил незакоммиченное
    {"status": "red", "dirty": True},
    None,  # поля check нет: задание кончилось не ok (failed/partial) — проверки не было
    {"status": "skipped"},  # --no-check: снимка на конце нет
    {"status": "none"},  # объявления проверки в базе нет
    {"status": "green"},  # старая квитанция без поля dirty
    {"status": "green", "dirty": None},  # git на конце не ответил
    {"status": "green", "dirty": "no"},  # не логическое значение — не снимок
], ids=["dirty", "dirty_red", "no_check", "skipped", "no_declaration", "old_receipt", "git_failed", "not_bool"])
def test_target_dirty_or_without_an_end_snapshot_records_no_verdict(review_env, tmp_path, check):
    """Условие (б): рабочая копия задания-цели на момент head_end грязная или снимок git status на
    конце (check.dirty в result.json) не записан — вердикт удостоверял бы не тот коммит; вердикта
    нет, с причиной, без файла и записи, при любом слове ответа. Живой git не зовётся: копия цели
    здесь чистая, решение принято по квитанции."""
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt, check=check)
    for answer in bound_answers(wt):
        out = hw_scores.record_review_verdict(reviewed, review_result("job-r1", answer, wt))
        assert out["review_verdict"] is None, (check, answer)
        assert head_of(wt)[:7] in out["review_verdict_note"] and "вердикт не записан" in out["review_verdict_note"]
    assert verdicts() == [] and decision_files(reviewed) == []


def test_no_verdict_reason_tells_a_dirty_copy_from_a_missing_snapshot(review_env, tmp_path):
    """Причина различает грязную копию (исполнитель не закоммитил) и отсутствие снимка (нет
    check.dirty): у них разные исправления."""
    wt = worktree(tmp_path / "wt")
    dirty = make_reviewed_job("job-dirty", workdir=wt, check={"status": "green", "dirty": True})
    out = hw_scores.record_review_verdict(dirty, review_result("job-r1", answer_for(wt), wt))
    assert "грязная" in out["review_verdict_note"] and "снимок" not in out["review_verdict_note"]
    noshot = make_reviewed_job("job-noshot", workdir=wt, check={"status": "skipped"})
    out = hw_scores.record_review_verdict(noshot, review_result("job-r2", answer_for(wt), wt))
    assert "check.dirty" in out["review_verdict_note"] and "не записан" in out["review_verdict_note"].split(" — ")[0]
    # не логическое значение — не снимок грязи, а отсутствие снимка
    nobool = make_reviewed_job("job-nobool", workdir=wt, check={"status": "green", "dirty": "no"})
    out = hw_scores.record_review_verdict(nobool, review_result("job-r3", answer_for(wt), wt))
    assert "грязная" not in out["review_verdict_note"] and "check.dirty" in out["review_verdict_note"]
    assert verdicts() == []


def commit_check(wt: Path) -> None:
    """Объявленная проверка в базе копии, как у настоящего репозитория: одна пустая команда — итог
    проверки в квитанции задания несёт снимок git status на конце (check.dirty)."""
    (wt / ".hw-run").mkdir()
    (wt / ".hw-run" / "check.json").write_text(json.dumps({"commands": [["true"]], "timeout_s": 10}),
                                                 encoding="utf-8")
    git(wt, "add", ".")
    git(wt, "commit", "-qm", "decl")


def _pi_says_at(text: str, thinking: str = "high") -> str:
    """Фейковый pi с доказательством уровня (message.thinkingLevel): задание с --effort без него
    кончается effort_unverified, а без уровня ключ вердикта не берётся."""
    message = {"role": "assistant", "model": AUTHOR_MODEL, "thinkingLevel": thinking,
               "content": [{"type": "text", "text": text}]}
    line = json.dumps({"type": "message_end", "message": message}, ensure_ascii=False)
    assert "'" not in line
    return f"echo '{line}'\n" + 'echo \'{"type":"agent_end"}\'\n'


def fix_job(review_env, capsys, wt: Path, body: str) -> dict:
    """Задание-правка через CLI с фейковым pi (уровень задан: без него ключ вердикта не берётся):
    настоящие квитанции, в том числе итог проверки."""
    fake(review_env, "pi", body)
    code = hw_run.main(["task", "--agent", "glm-pi", "--task-mode", "implementation", "--effort", "high",
                        "--workdir", str(wt), "--timeout", "10", "правь"])
    out = json.loads(capsys.readouterr().out)
    why = (code, out.get("status"), out.get("reason"), out.get("notes"), out.get("stderr_tail"))
    assert code == 0 and out.get("status") == "ok", why
    return out


def test_verdict_is_recorded_for_a_real_implementation_receipt(review_env, tmp_path, capsys):
    """Настоящие квитанции (условия (а) и (б) выполнены): задание-правка с объявленной проверкой
    закоммитило правку, копия на конце чистая (check.dirty: false); ревью того же head_end, не
    менявшее свою копию, записывает вердикт — условия не мешают обычному пути."""
    wt = worktree(tmp_path / "wt")
    commit_check(wt)
    fix = fix_job(review_env, capsys, wt, f"echo fix >> seed.txt\ngit {GIT_ID} add -A\n"
                 f"git {GIT_ID} commit -qm fix\n" + _pi_says_at("готово"))
    assert fix["head_end"] != fix["head_start"] and fix["check"]["dirty"] is False
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    out = review_ok(capsys, wt, "--reviews", fix["job_id"], *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept"
    (record,) = verdicts()
    assert (record["job_id"], record["sha"], record["source"]) == (fix["job_id"], fix["head_end"], "review")


def test_dirty_target_from_a_real_implementation_receipt_records_no_verdict(review_env, tmp_path, capsys):
    """Условие (б) на настоящих квитанциях: исполнитель оставил в копии незакоммиченный файл —
    check.dirty: true в result.json цели; ревью того же HEAD, не менявшее свою копию, вердикта не
    пишет, с причиной, без файла и записи."""
    wt = worktree(tmp_path / "wt")
    commit_check(wt)
    fix = fix_job(review_env, capsys, wt, "echo leftover > leftover.txt\n" + _pi_says_at("готово"))
    assert fix["head_end"] == fix["head_start"] and fix["check"]["dirty"] is True
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    out = review_ok(capsys, wt, "--reviews", fix["job_id"], *REVIEW_FLAGS)
    assert out["status"] == "ok" and out["review_verdict"] is None
    assert "грязная" in out["review_verdict_note"]
    assert verdicts() == [] and decision_files(fix["job_id"]) == []


def test_end_snapshot_is_read_from_the_receipt_not_from_live_git(review_env, tmp_path):
    """Решение — по квитанции цели, без живого git: копия цели удалена или загрязнена уже после
    задания, а снимок check.dirty в result.json говорит «чистая на head_end» — вердикт записывается."""
    gone = worktree(tmp_path / "wt-gone")
    sha = head_of(gone)
    reviewed = make_reviewed_job("job-gone", workdir=gone)
    shutil.rmtree(gone)
    out = hw_scores.record_review_verdict(reviewed, review_result("job-r1", f"ВЕРДИКТ: ПРИНЯТО\nSHA: {sha}\n",
                                                                   gone, head_start=sha))
    assert out["review_verdict"] == "accept"
    later = worktree(tmp_path / "wt-later")
    (later / "after.txt").write_text("грязь уже после задания\n", encoding="utf-8")
    reviewed = make_reviewed_job("job-later", workdir=later)
    out = hw_scores.record_review_verdict(reviewed, review_result("job-r2", f"ВЕРДИКТ: ПРИНЯТО\nSHA: {head_of(later)}\n",
                                                                   later))
    assert out["review_verdict"] == "accept"
    assert [r["job_id"] for r in verdicts()] == ["job-gone", "job-later"]


# --- один вердикт на ключ (задание, SHA): файл в папке задания, запись журнала из него --------------


def test_repeated_review_of_the_same_sha_writes_one_verdict(review_env, tmp_path, capsys):
    wt = worktree(tmp_path / "wt")
    sha = head_of(wt)
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job(workdir=wt)
    first = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    published = hw_scores.decision_path(reviewed).read_bytes()
    second = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert first["review_verdict"] == second["review_verdict"] == "accept"
    assert "уже записан" in second["review_verdict_note"]
    (record,) = verdicts()
    assert record["verdict"] == "accept" and record["sha"] == sha
    assert hw_scores.decision_path(reviewed).read_bytes() == published
    assert json.loads(published) == record


def test_review_of_a_new_head_end_by_a_review_of_the_old_head_records_nothing(review_env, tmp_path, capsys):
    """Квитанция цели обновилась (другой head_end), а копия ревью — всё ещё на прежнем HEAD:
    это ревью смотрело не новый коммит — вердикта нет, прежняя запись в силе."""
    wt = worktree(tmp_path / "wt")
    sha = head_of(wt)
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job(workdir=wt)
    review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    set_head_end(reviewed, OTHER_SHA)
    fake(review_env, "pi", _reviewer_says_raw(f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {OTHER_SHA}\n"))
    out = review(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)[1]
    assert out["review_verdict"] is None and "head_end" in out["review_verdict_note"]
    assert [(r["verdict"], r["sha"]) for r in verdicts()] == [("accept", sha)]
    assert decision_files(reviewed) == [f"{reviewed}.json"]


def test_review_of_a_new_head_end_by_a_review_that_saw_it_starts_a_new_round(review_env, tmp_path):
    """Новый круг — когда новое ревью смотрело новый head_end: второй файл verdict-<sha>.json и вторая
    запись журнала."""
    wt = worktree(tmp_path / "wt")
    sha = head_of(wt)
    reviewed = make_reviewed_job(workdir=wt)
    assert hw_scores.record_review_verdict(
        reviewed, review_result("job-r1", answer_for(wt), wt))["review_verdict"] == "accept"
    set_head_end(reviewed, OTHER_SHA)
    out = hw_scores.record_review_verdict(
        reviewed, review_result("job-r2", f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {OTHER_SHA}\n", wt, head_start=OTHER_SHA))
    assert out["review_verdict"] == "return" and "уже записан" in out.get("review_verdict_note", "")
    assert [(r["verdict"], r.get("sha")) for r in verdicts()] == [("accept", sha)]
    assert decision_files(reviewed) == [f"{reviewed}.json"]


def test_manual_score_after_review_verdict_is_refused(review_env, tmp_path, capsys):
    """Ручной `hw-run score` для задания с вердиктом ревью не пишет второй вердикт молча: отказ
    с причиной (код 2), запись остаётся одна."""
    wt = worktree(tmp_path / "wt")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job(workdir=wt)
    review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert hw_run.main(["score", reviewed, "--verdict", "return"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "refused" and "уже" in refusal["reason"] and "review" in refusal["reason"]
    assert [r["verdict"] for r in verdicts()] == ["accept"] and decision_files(reviewed) == [f"{reviewed}.json"]


def test_manual_score_publishes_a_verdict_file_and_the_journal_record(review_env, tmp_path):
    """Ручной score — тот же механизм: файл verdict.json в папке задания и запись журнала из него;
    второй — отказ с причиной."""
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    record = hw_scores.cmd_score(reviewed, "accept", owner="good", chain="c1")
    published = json.loads(hw_scores.decision_path(reviewed).read_text(encoding="utf-8"))
    assert published == record and record["verdict"] == "accept" and record["repo"] == REPO
    assert verdicts() == [record]
    with pytest.raises(hw_scores.ScoresError, match="уже записан вердикт"):
        hw_scores.cmd_score(reviewed, "return")
    assert verdicts() == [record]


def test_manual_score_after_a_pr_merge_verdict_is_written(review_env, tmp_path):
    """pr_merge — факт о PR, не вердикт: ручной score после свёртки записывается (файл и журнал)."""
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    hw_scores.append_record({"ts": time.time(), "kind": "verdict", "job_id": reviewed, "chain": None,
                             "repo": REPO, "agent": "glm-pi", "model": "glm-5.3-flash", "effort": "high",
                             "task_type": "code", "verdict": "accept", "owner": None, "source": "pr_merge"})
    record = hw_scores.cmd_score(reviewed, "return")
    assert record["verdict"] == "return" and decision_files(reviewed) == [f"{reviewed}.json"]
    assert [(v["verdict"], v.get("source")) for v in verdicts()] == [("accept", "pr_merge"), ("return", None)]


def test_review_verdict_after_a_pr_merge_verdict_is_written(review_env, tmp_path):
    """Находка 2 ревью #663, круг 4: pr_merge не блокирует запись вердикта ревью — в журнале обе
    записи, в оценках качества ревью главнее (одна оценка на задание, test_stats_...)."""
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    sha = head_of(wt)
    hw_scores.append_record({"ts": time.time(), "kind": "verdict", "job_id": reviewed, "chain": None,
                             "repo": REPO, "agent": "glm-pi", "model": "glm-5.3-flash", "effort": "high",
                             "task_type": "code", "verdict": "accept", "owner": None, "source": "pr_merge"})
    out = hw_scores.record_review_verdict(reviewed, review_result("job-r1", f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {sha}\n", wt))
    assert out["review_verdict"] == "return" and out.get("review_verdict_note") in (None, "")
    assert [(v["verdict"], v.get("source")) for v in verdicts()] == [("accept", "pr_merge"), ("return", "review")]
    assert decision_files(reviewed) == [f"{reviewed}.json"]


def test_verdict_file_without_a_journal_record_is_caught_up_by_reconcile_skipped():
    pass  # v2: catch_up removed


def test_repeat_sees_the_verdict_file_without_the_journal(review_env, tmp_path, monkeypatch):
    """Повтор с тем же ключом видит файл в папке задания и ничего не пишет — даже если чтение
    журнала возвращает устаревший пустой снимок: файл и есть индекс ключа."""
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    result = review_result("job-r1", answer_for(wt), wt)
    assert hw_scores.record_review_verdict(reviewed, result)["review_verdict"] == "accept"
    monkeypatch.setattr(hw_scores, "read_records", lambda *args, **kwargs: [])
    second = hw_scores.record_review_verdict(reviewed, result)
    assert "уже записан" in second["review_verdict_note"]
    assert len(verdicts()) == 1
    with pytest.raises(hw_scores.ScoresError, match="уже записан вердикт"):
        hw_scores.cmd_score(reviewed, "return")
    assert len(verdicts()) == 1


def test_verdict_published_while_the_store_is_locked_is_journaled_by_the_next_reconcile_skipped():
    pass  # v2: catch_up removed


def test_journal_record_is_not_duplicated_when_the_catch_up_races_the_recording_skipped():
    pass  # v2: catch_up removed


# --- stats: группы с вердиктом и без --------------------------------------------------------------
SCORING_ROSTER = "models: []\nscoring:\n  min_samples: 5\n  threshold: 0.7\n"


def _scoring_roster(tmp_path: Path, monkeypatch) -> None:
    """roster с блоком scoring: compute_stats читает только записи, не проверяя roster."""
    roster = tmp_path / "scoring-roster.yaml"
    roster.write_text(SCORING_ROSTER, encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))


def _seed_run(job_id: str, task_type: str = "code", task_mode: str | None = None, ts: float | None = None,
              effort: str = "high") -> None:
    hw_scores.append_record({"ts": ts if ts is not None else time.time(), "kind": "run", "job_id": job_id,
                             "repo": "repo", "agent": "glm-pi", "model": "glm-5.3-flash", "effort": effort,
                             "task_type": task_type, **({"task_mode": task_mode} if task_mode else {}),
                             "status": "ok", "rc": 0, "elapsed_s": 60})


def _seed_verdict(job_id: str, verdict: str, source: str | None = None, effort: str = "high") -> None:
    hw_scores.append_record({"ts": time.time(), "kind": "verdict", "job_id": job_id, "chain": None,
                             "repo": "repo", "agent": "glm-pi", "model": "glm-5.3-flash", "effort": effort,
                             "task_type": "code", "verdict": verdict, "owner": None,
                             **({"source": source} if source else {})})


def test_stats_groups_jobs_with_and_without_verdict(review_env, tmp_path, monkeypatch):
    """Задание с вердиктом и без вердикта дают правильные группы: доля принятых — только
    по вердиктам, задания без вердикта считаются отдельно, review-задание не в счёт."""
    _seed_run("job-v", task_mode="implementation")
    _seed_run("job-n", task_mode="implementation")
    _seed_run("job-r", task_type="review", task_mode="review")  # ревью сам вердикт не получает
    _seed_verdict("job-v", "accept", "review")
    _scoring_roster(tmp_path, monkeypatch)
    data = hw_scores.cmd_stats(as_json=True)
    rows = {row["key"]: row for row in data["keys"]}
    assert rows["glm-pi/glm-5.3-flash/high/code"]["accept_share"] == 1.0
    assert rows["glm-pi/glm-5.3-flash/high/code"]["no_verdict"] == 1  # job-n без вердикта
    assert rows["glm-pi/glm-5.3-flash/high/review"]["no_verdict"] is None  # у ревью не бывает
    assert data["jobs_without_verdict"] == 1
    text = hw_scores.render_stats(data)
    assert "без верд." in text and "заданий без вердикта: 1" in text


def test_stats_counts_review_mode_from_the_receipt_not_the_type(review_env, tmp_path, monkeypatch):
    """Находка 5: ревью по режиму квитанции (task_mode), а не по типу: ревью с --task-type check
    не попадает в «задания без вердикта», правка с типом check — попадает; запись без режима
    (старая) без папки задания — режим неизвестен: не попадает ни туда, ни туда, каким бы ни был тип."""
    _seed_run("job-impl-check", task_type="check", task_mode="implementation")
    _seed_run("job-review-check", task_type="check", task_mode="review")
    _seed_run("job-old-review", task_type="review")  # старые записи без режима — папок заданий нет,
    _seed_run("job-old-check", task_type="check")  # режим неизвестен: не попадают ни в правки,
    _seed_run("job-old-code", task_type="code")  # ни в ревью
    _scoring_roster(tmp_path, monkeypatch)
    data = hw_scores.cmd_stats(as_json=True)
    rows = {row["key"]: row for row in data["keys"]}
    assert rows["glm-pi/glm-5.3-flash/high/check"]["no_verdict"] == 1  # только правка с известным режимом
    assert rows["glm-pi/glm-5.3-flash/high/review"]["no_verdict"] is None  # одно неизвестное задание — прочерк
    assert rows["glm-pi/glm-5.3-flash/high/code"]["no_verdict"] is None  # тоже неизвестное, не «правка»
    assert data["jobs_without_verdict"] == 1
    assert "заданий без вердикта: 1" in hw_scores.render_stats(data)


def test_stats_takes_the_mode_of_old_records_from_the_job_receipt(review_env, tmp_path, monkeypatch):
    """Круг 4: у старой записи run без task_mode режим берётся из request.json задания (папка
    есть — правка или ревью); нет папки или в квитанции нет режима — «неизвестно», в счётчик
    правок без вердикта не входит."""
    jobs = Path(os.environ["HW_RUN_JOBS"])
    for job_id, mode in (("job-old-fix", "implementation"), ("job-old-rev", "review"), ("job-old-none", None)):
        (jobs / job_id).mkdir(parents=True)
        (jobs / job_id / "request.json").write_text(
            json.dumps({"task_mode": mode} if mode else {"task_type": "code"}), encoding="utf-8")
    _seed_run("job-old-fix")  # без task_mode, как записи до #663
    _seed_run("job-old-rev")
    _seed_run("job-old-none")
    _scoring_roster(tmp_path, monkeypatch)
    data = hw_scores.cmd_stats(as_json=True)
    assert data["jobs_without_verdict"] == 1  # только правка с режимом из квитанции
    assert "заданий без вердикта: 1" in hw_scores.render_stats(data)
    assert all("task_mode" not in r for r in hw_scores.read_records())  # журнал не переписывается


def test_stats_without_verdict_counter_keeps_the_days_window(review_env, tmp_path, monkeypatch):
    """Находка 6 (круг 3): «заданий без вердикта» — за то же окно --days, что и сводка задач:
    задание-правка старше окна не считается ни в столбце, ни в счётчике."""
    _seed_run("job-fresh", task_mode="implementation")
    _seed_run("job-old", task_mode="implementation", ts=time.time() - 40 * 86_400)
    _scoring_roster(tmp_path, monkeypatch)
    data = hw_scores.cmd_stats(as_json=True)  # окно по умолчанию — 30 дней
    assert data["jobs_without_verdict"] == 1 and data["keys"][0]["no_verdict"] == 1
    data = hw_scores.cmd_stats(as_json=True, days=90)
    assert data["jobs_without_verdict"] == 2 and data["keys"][0]["no_verdict"] == 2
    assert "заданий без вердикта: 2" in hw_scores.render_stats(data)


def test_stats_counts_a_job_with_only_a_pr_verdict_as_without_verdict(review_env, tmp_path, monkeypatch):
    """pr_merge и pr_sequence — факты о PR, не вердикты: задание с такой записью остаётся «без
    вердикта» в счётчике; ручной score закрывает вопрос."""
    _seed_run("job-pr", task_mode="implementation")
    _seed_run("job-seq", task_mode="implementation")
    _seed_run("job-manual", task_mode="implementation")
    _seed_verdict("job-pr", "accept", "pr_merge")
    _seed_verdict("job-seq", "return", "pr_sequence")
    _seed_verdict("job-manual", "accept")
    _scoring_roster(tmp_path, monkeypatch)
    data = hw_scores.cmd_stats(as_json=True)
    assert data["jobs_without_verdict"] == 2 and data["keys"][0]["no_verdict"] == 2
    assert data["verdict_sources"] == {"manual": 1, "pr_merge": 1, "pr_sequence": 1}
    assert "заданий без вердикта: 2" in hw_scores.render_stats(data)


def test_stats_counts_one_assessment_when_review_and_pr_merge_are_both_recorded(review_env, tmp_path, monkeypatch):
    """Приоритет для оценок качества задокументован один: вердикт ревью главнее свёртки с PR
    (и ручной score главнее свёртки). Правка с обеими записями даёт одну оценку — ревью; перепись
    источников показывает обе записи как они есть."""
    _seed_run("job-both", task_mode="implementation")
    _seed_verdict("job-both", "accept", "pr_merge")
    _seed_verdict("job-both", "return", "review")
    _seed_run("job-manual", task_mode="implementation", effort="low")
    _seed_verdict("job-manual", "accept", "pr_merge", effort="low")
    _seed_verdict("job-manual", "return", effort="low")
    _scoring_roster(tmp_path, monkeypatch)
    data = hw_scores.cmd_stats(as_json=True)
    rows = {row["key"]: row for row in data["keys"]}
    for key in ("glm-pi/glm-5.3-flash/high/code", "glm-pi/glm-5.3-flash/low/code"):
        row = rows[key]
        assert row["n"] >= 2, key
        assert row["accept_share"] == 0.0, key  # effective_verdict: ревью/ручной score, не pr_merge
    assert data["jobs_without_verdict"] == 0
    assert data["verdict_sources"] == {"pr_merge": 2, "review": 1, "manual": 1}


def test_review_run_with_check_type_is_not_a_job_without_verdict(review_env, tmp_path, monkeypatch, capsys):
    """Ревью-задание с явным --task-type check: запись run носит режим квитанции, и stats не
    считает его заданием-правкой без вердикта. Явный тип check — объявление ревью правки (#671,
    ADR 0002): без автора — отказ; с автором другого семейства и ревьюером маршрута ADR (sol-pi,
    автор glm-pi — мир review_env с семействами в реестре) задание запускается как прежде."""
    wt = worktree(tmp_path / "wt")
    flags = ["--agent", "sol-pi", "--workdir", str(wt), "--task-type", "check", "--timeout", "10", "check it"]
    assert hw_run.main(["task", *flags]) == 2
    assert "reviews-author" in json.loads(capsys.readouterr().out)["reason"]
    fake_sol_pi(review_env)
    code = hw_run.main(["task", *flags[:4], "--reviews-author", "glm-pi", *flags[4:]])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["mode"] == "review"
    _scoring_roster(tmp_path, monkeypatch)
    (run,) = [r for r in hw_scores.read_records() if r["kind"] == "run"]
    assert (run["task_type"], run["task_mode"], run["repo"]) == ("check", "review", REPO)
    data = hw_scores.cmd_stats(as_json=True)
    assert data["jobs_without_verdict"] == 0
    assert data["keys"][0]["no_verdict"] is None
    assert "заданий без вердикта: 0" in hw_scores.render_stats(data)


def test_review_verdict_shows_in_sources(review_env, tmp_path, monkeypatch, capsys):
    """Записанный вердикт виден в stats по источникам как review, не manual."""
    wt = worktree(tmp_path / "wt")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job(workdir=wt)
    review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    _scoring_roster(tmp_path, monkeypatch)
    data = hw_scores.cmd_stats(as_json=True)
    assert data["verdict_sources"] == {"review": 1}
    assert "review 1" in hw_scores.render_stats(data)


# --- круг 7 #671: --reviews JOB — ревю объявлено всегда, автор — из квитанции цели (ADR 0002) ---------------


def unstarted_pi(bin_dir: Path, marker: Path) -> None:
    """Фейковый pi ревьюера, которому нечего сказать: оставляет след и падает. Следа нет — агент не стартовал."""
    fake(bin_dir, "pi", f"touch '{marker}'\nexit 1\n")


def rewrite_receipt(job_id: str, name: str, **fields) -> None:
    """Квитанция задания в его папке — как есть, с заменёнными полями (None — поле убрать)."""
    path = Path(os.environ["HW_RUN_JOBS"]) / job_id / name
    receipt = json.loads(path.read_text(encoding="utf-8"))
    for field, value in fields.items():
        if value is None:
            receipt.pop(field, None)
        else:
            receipt[field] = value
    path.write_text(json.dumps(receipt), encoding="utf-8")


def test_reviews_refuses_a_reviewer_of_the_authors_family_before_the_start(review_env, tmp_path, capsys):
    """Находка круга 7: `--reviews JOB` без флагов автора — ревю объявлено самим флагом, автор и его
    модель — из квитанции JOB. Автор JOB (sol-pi, gpt-6.2-sol) и ревьюер sol-pi — одно семейство:
    отказ до старта агента с причиной, без папки задания, записи и файла вердикта (ADR 0002)."""
    wt = worktree(tmp_path / "wt")
    marker = tmp_path / "pi-started"
    unstarted_pi(review_env, marker)
    reviewed = make_reviewed_job(head_end=SHA, agent=REVIEWER, model=REVIEWER_MODEL)
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert code == 2 and refusal["status"] == "refused"
    assert "то же семейство" in refusal["reason"] and "sol" in refusal["reason"]
    assert not marker.exists() and job_folders() == before
    assert verdicts() == [] and decision_files(reviewed) == []


def test_reviews_runs_a_reviewer_of_another_family_and_declares_the_review_by_the_receipt(
        review_env, tmp_path, capsys):
    """Автор JOB из квитанции — glm-pi (семейство glm), ревьюер sol-pi (sol), флагов автора нет: проверка
    пройдена, запуск идёт, вердикт пишется; объявление ревю (автор, риск, модель автора из квитанции)
    лежит в request.json ревью-задания — его читают смена модели и повтор с заменой."""
    wt = worktree(tmp_path / "wt")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job(workdir=wt)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept" and out["status"] == "ok"
    (record,) = verdicts()
    assert (record["job_id"], record["verdict"], record["source"]) == (reviewed, "accept", "review")
    request = read(Path(out["job_dir"]), "request.json")
    assert (request["reviews_author"], request["reviews_author_model"], request["review_risk"]) == \
        (AUTHOR, AUTHOR_MODEL, [])


@pytest.mark.parametrize("owner", ["codex:coordinator", None])
def test_review_plan_journals_target_without_inheriting_task(review_env, tmp_path, capsys, monkeypatch, owner):
    wt = worktree(tmp_path / "wt")
    reviewed = make_reviewed_job(workdir=wt)
    root = Path(os.environ["HW_RUN_JOBS"])
    for filename in ("request.json", "result.json"):
        path = root / reviewed / filename
        path.write_text(json.dumps({**json.loads(path.read_text()), "task_id": "work-123", "owner": "pi:author"}))
    monkeypatch.delenv("HW_RUN_OWNER", raising=False)
    monkeypatch.setattr(hw_run, "auto_owner", lambda: None)
    flags = ["--owner", owner] if owner else []
    code, plan = review(capsys, wt, "--reviews", reviewed, "--plan-only", *flags, "review it")
    assert code == 0
    assert plan["journal"]["task_id"] is None
    assert plan["journal"]["owner"] == owner
    assert plan["journal"]["reviewed_job_id"] == reviewed


def test_cross_owner_review_does_not_hold_or_handoff_author_task(review_env, tmp_path, capsys, monkeypatch):
    wt = worktree(tmp_path / "wt")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job(workdir=wt)
    root = Path(os.environ["HW_RUN_JOBS"])
    author_fields = {"task_id": "work-123", "owner": "pi:author"}
    for filename in ("request.json", "result.json"):
        path = root / reviewed / filename
        path.write_text(json.dumps(json.loads(path.read_text()) | author_fields))
    active = root / "job-active-author"
    active.mkdir(mode=0o700)
    author_dir = tmp_path / "author"
    author_dir.mkdir()
    hw_run.write_json(active / "request.json", author_fields | {
        "workdir": str(author_dir), "task_mode": "implementation", "agent": AUTHOR})
    hw_run.write_json(active / "status.json", author_fields | {
        "state": "running", "runner_pid": os.getpid(), "runner_start": hw_run.start_ticks(os.getpid())})
    handoffs = []
    supervise = hw_run._supervise

    def while_review_runs(proc, job, *args, **kwargs):
        assert read(job, "request.json")["reviewed_job_id"] == reviewed
        assert read(job, "status.json")["state"] == "running"
        handoffs.append(hw_run.handoff_task("work-123", "orca:next", "pi:author", None, None,
                                            check_interrupt=lambda: None))
        assert not (job / "owner.json").exists()
        assert hw_run._busy_task_or_folder(task_id="work-123", owner="orca:next",
                                           task_mode="implementation", workdir=author_dir / "next") is None
        return supervise(proc, job, *args, **kwargs)

    monkeypatch.setattr(hw_run, "_supervise", while_review_runs)
    out = review_ok(capsys, wt, "--reviews", reviewed, "--owner", "codex:coordinator", *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept"
    assert out["task_id"] is None and out["owner"] == "codex:coordinator"
    assert [handoff["job_ids"] for handoff in handoffs] == [[active.name]]
    assert read(active, "owner.json")["owner"] == "orca:next"


def test_exact_review_has_no_unverified_task_attribution_flag():
    with pytest.raises(SystemExit) as exc:
        hw_run.build_parser().parse_args(["task", "--agent", REVIEWER, "--review-author-families", "glm",
                                         "--review-task-id", "work-123", "review it"])
    assert exc.value.code == 2


def test_reviews_plan_only_declares_the_review_by_the_receipt(review_env, tmp_path, capsys):
    """План (--plan-only) объявляет ревю той же квитанцией: у ревьюера другого семейства план показывает
    автора и модель автора из квитанции JOB; того же семейства — отказ и в плане, без папки задания."""
    wt = worktree(tmp_path / "wt")
    other = make_reviewed_job("job-glm", workdir=wt)
    code, plan = review(capsys, wt, "--reviews", other, "--plan-only", "review it")
    assert code == 0
    assert (plan["journal"]["reviews_author"], plan["journal"]["reviews_author_model"]) == (AUTHOR, AUTHOR_MODEL)
    own = make_reviewed_job("job-sol", workdir=wt, agent=REVIEWER, model=REVIEWER_MODEL)
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", own, "--plan-only", "review it")
    assert code == 2 and "то же семейство" in refusal["reason"] and job_folders() == before


@pytest.mark.parametrize("flags", [
    ["--reviews-author", "terra-pi"],  # другой автор
    ["--reviews-author", "sol-pi", "--reviews-author-model", "gpt-6.2-sol"],  # другой автор со своей моделью
    ["--reviews-author", AUTHOR, "--reviews-author-model", "gemini-flash-high"],  # автор верен, модель чужая
])
def test_reviews_author_flags_must_match_the_receipt(review_env, tmp_path, capsys, flags):
    """Заданные флаги автора и его модели обязаны совпадать с квитанцией JOB: иное значение — отказ с
    причиной до старта агента, без папки задания и вердикта; значением флага семейство автора не подменить,
    само значение причина не повторяет."""
    wt = worktree(tmp_path / "wt")
    marker = tmp_path / "pi-started"
    unstarted_pi(review_env, marker)
    reviewed = make_reviewed_job(head_end=SHA)
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", reviewed, *flags, *REVIEW_FLAGS)
    assert code == 2 and refusal["status"] == "refused"
    assert "--reviews-author" in refusal["reason"] and "расходится" in refusal["reason"]
    assert not {"terra-pi", "sol-pi", "gemini-flash-high"} & set(refusal["reason"].split())
    assert not marker.exists() and job_folders() == before and verdicts() == []


@pytest.mark.parametrize("named", ["gemini-flash-high", "gemini-flash"])
def test_reviews_author_flags_matching_the_receipt_pass(review_env, tmp_path, capsys, named):
    """Совпадающие флаги — запуск как без флагов. Автор agy: модель автора названа фактическим id уровня
    (gemini-flash-high — как resolved_model_id) или ключом (gemini-flash — как model_key): обе формы —
    та же запись рецепта; ревьюер sol-pi другого семейства пишет вердикт."""
    wt = worktree(tmp_path / "wt")
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    reviewed = make_reviewed_job("job-agy", workdir=wt, agent="agy", model="gemini-flash-high", key="gemini-flash")
    out = review_ok(capsys, wt, "--reviews", reviewed, "--reviews-author", "agy", "--reviews-author-model", named,
                    *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept"
    (record,) = verdicts()
    assert (record["job_id"], record["agent"], record["model"]) == (reviewed, "agy", "gemini-flash")


@pytest.mark.parametrize(("damage", "why"), [
    ("no_author", "автора"),  # в обеих квитанциях нет агента
    ("conflicting_author", "расходятся"),  # result.json и request.json называют разных авторов
    ("unknown_author", "roster"),  # автора нет в текущем roster
    ("launch_string_author", "не через hw-run"),  # автор запускается строкой launch — семейство не проверить
    ("foreign_model", "модель автора"),  # фактическая модель — не из моделей автора: чужое семейство не приписать
    ("broken_risk", "признак риска"),  # риск правки в квитанции нераспознан
    ("corrupt_request", "не читается"),  # request.json повреждён — тихий пропуск риска/конфликта запрещён
])
def test_reviews_with_an_unreadable_author_receipt_is_refused(review_env, tmp_path, capsys, damage, why):
    """Нечитаемая квитанция JOB — отказ до старта, а не тихий пропуск проверки: без автора, с расходящимися
    квитанциями, с автором вне roster или вне hw-run, с моделью, которую автор не запускает, с нераспознанным
    риском — независимость ревьюера не проверить (ADR 0002); значения квитанции причина не повторяет."""
    wt = worktree(tmp_path / "wt")
    marker = tmp_path / "pi-started"
    unstarted_pi(review_env, marker)
    reviewed = make_reviewed_job(head_end=SHA)
    for name in ("result.json", "request.json"):
        if damage == "no_author":
            rewrite_receipt(reviewed, name, agent=None)
        elif damage == "unknown_author":
            rewrite_receipt(reviewed, name, agent="fictional-nobody")
        elif damage == "launch_string_author":
            rewrite_receipt(reviewed, name, agent="sol")
        elif damage == "foreign_model":
            rewrite_receipt(reviewed, name, model_key="gpt-6.2-sol", resolved_model_id="gpt-6.2-sol")
    if damage == "conflicting_author":
        rewrite_receipt(reviewed, "request.json", agent="terra-pi")
    if damage == "broken_risk":
        rewrite_receipt(reviewed, "request.json", review_risk=["fictional-risk"])
    if damage == "corrupt_request":
        (Path(os.environ["HW_RUN_JOBS"]) / reviewed / "request.json").write_text("{not-json", encoding="utf-8")
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS)
    assert code == 2 and refusal["status"] == "refused", refusal
    assert why in refusal["reason"] and "fictional" not in refusal["reason"]
    assert not marker.exists() and job_folders() == before and verdicts() == []


def test_reviews_takes_the_risk_from_the_receipt_or_from_the_flag(review_env, tmp_path, capsys):
    """Риск правки — из квитанции JOB, если он там записан, иначе из --review-risk: с признаком риска ревьюер
    только класс Codex — agy отказано до старта в обоих случаях, sol-pi идёт; риск попадает в объявление
    ревью-задания."""
    wt = worktree(tmp_path / "wt")
    marker = tmp_path / "pi-started"
    unstarted_pi(review_env, marker)
    risky = make_reviewed_job("job-risky", workdir=wt, risk=["prod"])
    plain = make_reviewed_job("job-plain", workdir=wt)
    before = job_folders()
    for reviewed, flags in ((risky, []), (plain, ["--review-risk", "prod"])):
        code, refusal = review(capsys, wt, "--reviews", reviewed, *flags, *REVIEW_FLAGS, agent="agy")
        assert code == 2 and "класс Codex" in refusal["reason"], (reviewed, flags)
    assert not marker.exists() and job_folders() == before
    fake(review_env, "pi", _reviewer_says_raw(answer_for(wt)))
    out = review_ok(capsys, wt, "--reviews", risky, *REVIEW_FLAGS)
    assert out["review_verdict"] == "accept"
    request = read(Path(out["job_dir"]), "request.json")
    assert (request["reviews_author"], request["review_risk"]) == (AUTHOR, ["prod"])


def test_limit_retry_of_a_reviews_job_filters_the_replacement_by_the_receipt_author(review_env, tmp_path, monkeypatch):
    """Повтор после лимита знает объявление --reviews JOB: замена проходит ту же проверку ревьюера с автором
    из квитанции цели — terra-pi вне набора ADR отсеяна, берётся agy, как у явного объявления."""
    wt = worktree(tmp_path / "wt")
    fake_sol_pi(review_env, "готово")
    reviewed = make_reviewed_job(workdir=wt)
    quota_key = hw_run.resolve_plan(REVIEWER, task_mode="review")["quota_key"]
    real = hw_run._run_task_once
    retry = {}

    def once(agent, prompt, **kwargs):
        if kwargs.get("job") is not None:  # повтор: важны его план и автор, не сам запуск agy
            retry.update(plan=kwargs.get("replacement_plan"), author=kwargs.get("reviews_author"))
            return {"status": "failed", "reason": "launch_error", "job_dir": str(kwargs["job"]),
                    "agent": (kwargs.get("replacement_plan") or {}).get("agent")}
        result = real(agent, prompt, **kwargs)
        result.update(status="failed", reason="limit", limit_retry_safe=True)
        job = Path(result["job_dir"])
        hw_run.write_json(job / "result.json", result)
        hw_run.write_json(job / "status.json", {"state": "failed", "reason": "limit"})
        hw_run.hw_limits.remember(quota_key, datetime.date.today() + datetime.timedelta(days=10), "job-source")
        return result
    monkeypatch.setattr(hw_run, "_run_task_once", once)
    result = hw_run.run_task(REVIEWER, "hi", timeout_s=10, start_timeout_s=5, workdir=wt, reviewed_job_id=reviewed)
    assert retry["author"] == AUTHOR and retry["plan"]["agent"] == "agy"
    assert json.loads((Path(result["job_dir"]) / "request.json").read_text())["reviews_author"] == AUTHOR


# --- круг 8 #671: семейство ревьюера сверяется со всеми моделями автора, включая смены -----------


def _fake_agy_verdict(bin_dir: Path, tmp_path: Path, monkeypatch, answer: str) -> None:
    """Фейковый agy для офлайн-ревью третьего семейства (gemini-flash) с метаданными в gen_metadata."""
    from test_hw_run import _agy_db, _agy_gen_row

    monkeypatch.setenv("HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path, "gen_metadata", _agy_gen_row("gemini-flash-high"))))
    payload = json.dumps({"status": "SUCCESS", "response": answer, "conversation_id": "c1"}, ensure_ascii=False)
    assert "'" not in payload
    fake(bin_dir, "agy", f"echo '{payload}'\n")


def _make_switched_job(job_id: str = "job-switched", *, workdir: Path | None = None,
                       agent: str = AUTHOR, start_model: str = REVIEWER_MODEL,
                       end_model: str = AUTHOR_MODEL, switch_agent: str = AUTHOR) -> str:
    """Задание-правка, начавшее на start_model и переключившееся на end_model (квитанции как у hw-run)."""
    reviewed = make_reviewed_job(job_id, workdir=workdir, agent=agent, model=end_model)
    switch_record = {
        "state": "подтверждена",
        "from": start_model,
        "to": end_model,
        "plan": {"agent": switch_agent, "model_key": end_model, "resolved_model_id": end_model},
    }
    rewrite_receipt(reviewed, "result.json", switched_from=start_model, model_switches=[switch_record])
    return reviewed


def test_reviews_refuses_a_reviewer_whose_family_ran_before_a_model_switch(review_env, tmp_path, capsys):
    """Круг 8 (1): автор начал на модели семейства X (gpt-6.2-sol), переключился на Y (glm-5.3).
    Ревьюер семейства X (sol-pi) — отказ до старта (и в --plan-only), без папки задания, записи и
    файла вердикта; оба семейства (sol и glm) учтены в проверке автора (ADR 0002)."""
    wt = worktree(tmp_path / "wt")
    marker = tmp_path / "pi-started"
    unstarted_pi(review_env, marker)
    reviewed = _make_switched_job(workdir=wt)
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS, agent=REVIEWER)
    assert code == 2 and refusal["status"] == "refused"
    assert "то же семейство" in refusal["reason"] and "sol" in refusal["reason"]
    code, plan_refusal = review(capsys, wt, "--reviews", reviewed, "--plan-only", "review it", agent=REVIEWER)
    assert code == 2 and "то же семейство" in plan_refusal["reason"]
    assert hw_scores.author_families(AUTHOR, (AUTHOR_MODEL, REVIEWER_MODEL), switched=True) == {"glm", "sol"}
    assert not marker.exists() and job_folders() == before
    assert verdicts() == [] and decision_files(reviewed) == []


def test_reviews_allows_a_reviewer_of_a_third_family_after_a_model_switch(
        review_env, tmp_path, monkeypatch, capsys):
    """Круг 8 (2): автор начал на модели семейства X (gpt-6.2-sol), переключился на Y (glm-5.3);
    ревьюер третьего семейства (agy, gemini-flash) — допуск, запуск идёт, вердикт пишется."""
    wt = worktree(tmp_path / "wt")
    _fake_agy_verdict(review_env, tmp_path, monkeypatch, answer_for(wt))
    reviewed = _make_switched_job(workdir=wt)
    out = review_ok(capsys, wt, "--reviews", reviewed, *REVIEW_FLAGS, agent="agy")
    assert out["status"] == "ok" and out["review_verdict"] == "accept"
    (record,) = verdicts()
    assert (record["job_id"], record["verdict"], record["source"]) == (reviewed, "accept", "review")
    request = read(Path(out["job_dir"]), "request.json")
    assert request["reviews_author"] == AUTHOR
    assert set(request["reviews_author_models"]) >= {AUTHOR_MODEL, REVIEWER_MODEL}


def test_reviews_author_model_flag_matches_any_model_of_a_switched_job_and_keeps_all_families(
        review_env, tmp_path, monkeypatch, capsys):
    """Явные флаги --reviews-author-model сверяются со всем набором моделей задания:
    и стартовая (gpt-6.2-sol), и итоговая (glm-5.3) принимаются, но не сужают проверку до одного
    семейства — sol-pi всё равно отклонён, третье семейство agy проходит; чужая модель — отказ."""
    wt = worktree(tmp_path / "wt")
    marker = tmp_path / "pi-started"
    unstarted_pi(review_env, marker)
    reviewed = _make_switched_job(workdir=wt)
    before = job_folders()
    for named in (REVIEWER_MODEL, AUTHOR_MODEL):
        code, refusal = review(capsys, wt, "--reviews", reviewed, "--reviews-author", AUTHOR,
                               "--reviews-author-model", named, *REVIEW_FLAGS, agent=REVIEWER)
        assert code == 2 and "то же семейство" in refusal["reason"], named
    code, mismatch = review(capsys, wt, "--reviews", reviewed, "--reviews-author-model",
                            "gemini-flash-high", *REVIEW_FLAGS, agent="agy")
    assert code == 2 and "расходится" in mismatch["reason"]
    assert not marker.exists() and job_folders() == before and verdicts() == []
    _fake_agy_verdict(review_env, tmp_path, monkeypatch, answer_for(wt))
    out = review_ok(capsys, wt, "--reviews", reviewed, "--reviews-author-model", REVIEWER_MODEL,
                    *REVIEW_FLAGS, agent="agy")
    assert out["review_verdict"] == "accept"


def test_reviews_checks_models_from_switched_from_alone_or_multihop_model_switches(review_env, tmp_path, capsys):
    """Проверка охватывает и один switched_from (без model_switches), и одну/несколько записей
    model_switches (без switched_from): любое задействованное семейство отклоняет ревьюера до старта."""
    wt = worktree(tmp_path / "wt")
    marker = tmp_path / "pi-started"
    unstarted_pi(review_env, marker)
    only_from = make_reviewed_job("job-only-from", workdir=wt)
    rewrite_receipt(only_from, "result.json", switched_from=REVIEWER_MODEL)
    multihop = make_reviewed_job("job-multihop", workdir=wt)
    rewrite_receipt(multihop, "result.json", model_switches=[
        {"from": "gpt-6.1-terra", "to": REVIEWER_MODEL},
        {"from": REVIEWER_MODEL, "to": AUTHOR_MODEL},
    ])
    for job_id in (only_from, multihop):
        code, refusal = review(capsys, wt, "--reviews", job_id, *REVIEW_FLAGS, agent=REVIEWER)
        assert code == 2 and "то же семейство" in refusal["reason"], job_id
    assert not marker.exists() and verdicts() == []


def test_reviews_refuses_corrupt_switch_fields_in_receipt_before_start(review_env, tmp_path, capsys):
    """Битые switched_from / model_switches в квитанции — отказ до старта, а не тихий пропуск."""
    wt = worktree(tmp_path / "wt")
    marker = tmp_path / "pi-started"
    unstarted_pi(review_env, marker)
    fake(review_env, "agy", f"touch '{marker}'\nexit 1\n")
    for idx, fields in enumerate([
        {"switched_from": "bad model!"},
        {"model_switches": "not-a-list"},
        {"model_switches": ["not-a-dict"]},
        {"model_switches": [{"from": "bad model!", "to": AUTHOR_MODEL}]},
        {"switched_from": "fictional-unknown-model"},
    ]):
        job_id = make_reviewed_job(f"job-bad-sw-{idx}", workdir=wt)
        rewrite_receipt(job_id, "result.json", **fields)
        before = job_folders()
        code, refusal = review(capsys, wt, "--reviews", job_id, *REVIEW_FLAGS, agent="agy")
        assert code == 2 and refusal["status"] == "refused", (idx, refusal)
        assert job_folders() == before
    assert not marker.exists() and verdicts() == []


def test_reviews_after_real_hw_switch_blocks_the_starting_family_and_allows_a_third_family(
        review_env, tmp_path, monkeypatch, capsys):
    """Настоящие квитанции hw-run + hw-run switch: glm-pi (с само-алиасом в копии ростера) начал
    правку на gpt-6.2-sol, на ходу сменил модель на glm-5.3 и завершился чисто; sol-pi отказан
    до старта, а третье семейство agy допускается и записывает вердикт к правке."""
    import threading
    import yaml
    from test_hw_switch import FAKE_PI, log_rows

    wt = worktree(tmp_path / "wt")
    commit_check(wt)
    roster_path = Path(os.environ["HW_RUN_ROSTER"])
    roster = yaml.safe_load(roster_path.read_text(encoding="utf-8"))
    roster["hw_run_aliases"]["glm-pi"] = "glm-pi"
    roster_path.write_text(yaml.safe_dump(roster, allow_unicode=True, sort_keys=False), encoding="utf-8")

    monkeypatch.setattr(hw_run, "WORKER_ENV_ALLOW",
                        hw_run.WORKER_ENV_ALLOW + ("FAKE_PI_DELAY", "FAKE_PI_LOG", "FAKE_PI_TURNS"))
    monkeypatch.setenv("FAKE_PI_LOG", str(tmp_path / "pi.log"))
    monkeypatch.setenv("FAKE_PI_TURNS", "4")
    monkeypatch.setenv("FAKE_PI_DELAY", "0.25")
    monkeypatch.delenv("HW_RUN_PI_ONESHOT", raising=False)
    pi_bin = review_env / "pi"
    pi_bin.write_text(FAKE_PI, encoding="utf-8")
    pi_bin.chmod(0o755)

    holder: dict = {}

    def run_fix():
        holder["result"] = hw_run.run_task(
            AUTHOR, "правь", task_mode="implementation", model=REVIEWER_MODEL, effort="high",
            workdir=wt, timeout_s=30, start_timeout_s=10)

    thread = threading.Thread(target=run_fix, daemon=True)
    thread.start()
    deadline = time.time() + 10
    fix_job_dir = None
    while time.time() < deadline:
        jobs = list(hw_run.jobs_root().glob("job-*"))
        if jobs and (jobs[0] / "status.json").exists() and sum(
                r.get("kind") == "turn" for r in log_rows(tmp_path)) >= 1:
            fix_job_dir = jobs[0]
            break
        time.sleep(0.05)
    assert fix_job_dir is not None
    assert hw_run.main(["switch", fix_job_dir.name, "--model-key", AUTHOR_MODEL]) == 0
    capsys.readouterr()
    thread.join(30)
    fix = holder["result"]
    assert fix["status"] == "ok" and fix["model_key"] == AUTHOR_MODEL and fix["switched_from"] == REVIEWER_MODEL

    marker = tmp_path / "pi-review-started"
    unstarted_pi(review_env, marker)
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", fix["job_id"], *REVIEW_FLAGS, agent=REVIEWER)
    assert code == 2 and refusal["status"] == "refused" and "то же семейство" in refusal["reason"]
    assert not marker.exists() and job_folders() == before

    _fake_agy_verdict(review_env, tmp_path, monkeypatch, answer_for(wt))
    out = review_ok(capsys, wt, "--reviews", fix["job_id"], *REVIEW_FLAGS, agent="agy")
    assert out["status"] == "ok"
    req = read(Path(out["job_dir"]), "request.json")
    assert set(req["reviews_author_models"]) >= {AUTHOR_MODEL, REVIEWER_MODEL}


# --- круг 9 #671: авторы правки — модели всех попыток задания (attempt*, substituted_from) ----------


def _fake_attempt_pi(bin_dir: Path, wt: Path, *, first_mode: str, future_date: str = "") -> None:
    """Фейковый pi для реального автоповтора: попытка 1 (gpt-6.2-sol) падает с premature_finish или
    датированным лимитом квоты без изменений в git; попытка 2 (glm-5.3) коммитит правку и завершается ok."""
    script = f"""#!{sys.executable}
import json, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
model = args[args.index('--model') + 1] if '--model' in args else ''
thinking = args[args.index('--thinking') + 1] if '--thinking' in args else 'high'
if model == {REVIEWER_MODEL!r}:
    if {first_mode!r} == 'limit':
        print("ActionRequiredError: You've hit your usage limit. Your usage limits will reset when your monthly cycle ends on {future_date}.", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({{'type': 'session', 'id': 's1'}}))
    print(json.dumps({{'type': 'message_end', 'message': {{
        'role': 'assistant', 'model': model, 'thinkingLevel': thinking,
        'content': [{{'type': 'text', 'text': 'Задача не выполнена: реализация не изменена'}}]}}}}))
    print(json.dumps({{'type': 'agent_end'}}))
    sys.exit(0)
Path({str(wt / 'seed.txt')!r}).write_text('changed\\n', encoding='utf-8')
subprocess.run(['git', '-C', {str(wt)!r}, 'add', '-A'], check=True)
subprocess.run(['git', '-C', {str(wt)!r}, '-c', 'user.email=test@example.test',
                '-c', 'user.name=test', 'commit', '-qm', 'fix'], check=True)
print(json.dumps({{'type': 'session', 'id': 's2'}}))
print(json.dumps({{'type': 'message_end', 'message': {{
    'role': 'assistant', 'model': model, 'thinkingLevel': thinking,
    'content': [{{'type': 'text', 'text': 'Готово.'}}]}}}}))
print(json.dumps({{'type': 'agent_end'}}))
"""
    path = bin_dir / "pi"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def test_reviews_refuses_first_attempt_family_after_premature_ladder_and_allows_third_family(
        review_env, tmp_path, monkeypatch, capsys):
    """Круг 9 (1, 3): попытка 1 на модели семейства X (sol-pi / gpt-6.2-sol) даёт premature_finish,
    лестница переводит правку на модель семейства Y (glm-pi / glm-5.3), квитанция попытки 1 лежит в
    attempt-1/result.json. Ревьюер семейства X (sol-pi) — отказ до старта, вердикт не записан;
    ревьюер третьего семейства (agy / gemini-flash) — допуск и запись вердикта. То же при наличии
    только attempt-1/result.json или attempt-1/request.json без substituted_from."""
    import yaml

    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    roster_path = Path(os.environ["HW_RUN_ROSTER"])
    roster = yaml.safe_load(roster_path.read_text(encoding="utf-8"))
    roster["scoring"]["ladder"] = {"code": [REVIEWER_MODEL, AUTHOR_MODEL]}
    roster_path.write_text(yaml.safe_dump(roster, allow_unicode=True, sort_keys=False), encoding="utf-8")

    wt = worktree(tmp_path / "wt")
    commit_check(wt)
    _fake_attempt_pi(review_env, wt, first_mode="premature")
    fix = hw_run.run_task(REVIEWER, "правь", task_mode="implementation", effort="high",
                          workdir=wt, timeout_s=30, start_timeout_s=10)
    assert fix["status"] == "ok" and fix["agent"] == AUTHOR and fix["model_key"] == AUTHOR_MODEL
    assert fix["substituted_from"] == {"agent": REVIEWER, "model": REVIEWER_MODEL}
    attempt1 = Path(fix["job_dir"]) / "attempt-1" / "result.json"
    assert attempt1.is_file() and json.loads(attempt1.read_text(encoding="utf-8"))["model_key"] == REVIEWER_MODEL

    marker = tmp_path / "pi-review-started"
    unstarted_pi(review_env, marker)
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", fix["job_id"], *REVIEW_FLAGS, agent=REVIEWER)
    assert code == 2 and refusal["status"] == "refused"
    assert "то же семейство" in refusal["reason"] and "sol" in refusal["reason"]
    code, plan_refusal = review(capsys, wt, "--reviews", fix["job_id"], "--plan-only", "review it", agent=REVIEWER)
    assert code == 2 and "то же семейство" in plan_refusal["reason"]
    assert not marker.exists() and job_folders() == before
    assert verdicts() == [] and decision_files(fix["job_id"]) == []

    # Отдельно проверяем обход attempt*/result.json и attempt*/request.json без substituted_from в корне:
    only_attempt = make_reviewed_job("job-attempt-only", workdir=wt, agent=AUTHOR, model=AUTHOR_MODEL)
    attempt_dir = Path(os.environ["HW_RUN_JOBS"]) / only_attempt / "attempt-1"
    attempt_dir.mkdir(mode=0o700)
    (attempt_dir / "result.json").write_text(json.dumps({
        "job_id": only_attempt, "agent": REVIEWER, "model_key": REVIEWER_MODEL,
        "resolved_model_id": REVIEWER_MODEL, "status": "failed", "reason": "premature_finish",
    }), encoding="utf-8")
    code, refusal2 = review(capsys, wt, "--reviews", only_attempt, *REVIEW_FLAGS, agent=REVIEWER)
    assert code == 2 and "то же семейство" in refusal2["reason"]

    only_attempt_req = make_reviewed_job("job-attempt-req", workdir=wt, agent=AUTHOR, model=AUTHOR_MODEL)
    req_dir = Path(os.environ["HW_RUN_JOBS"]) / only_attempt_req / "attempt-2"
    req_dir.mkdir(mode=0o700)
    (req_dir / "request.json").write_text(json.dumps({
        "agent": REVIEWER, "model_key": REVIEWER_MODEL, "resolved_model_id": REVIEWER_MODEL,
    }), encoding="utf-8")
    code, refusal3 = review(capsys, wt, "--reviews", only_attempt_req, *REVIEW_FLAGS, agent=REVIEWER)
    assert code == 2 and "то же семейство" in refusal3["reason"]
    assert not marker.exists() and verdicts() == []

    _fake_agy_verdict(review_env, tmp_path, monkeypatch, answer_for(wt))
    out = review_ok(capsys, wt, "--reviews", fix["job_id"], *REVIEW_FLAGS, agent="agy")
    assert out["status"] == "ok" and out["review_verdict"] == "accept", out.get("review_verdict_note")
    (record,) = verdicts()
    assert (record["job_id"], record["verdict"], record["source"]) == (fix["job_id"], "accept", "review")


def _fake_cursor_limit_and_pi_ok(bin_dir: Path, wt: Path, *, future_date: str) -> None:
    """Фейковый cursor-agent для попытки 1 (лимит квоты с датой без правок) и фейковый pi для
    попытки 2 (коммит правки и ok)."""
    cursor_script = f"""#!{sys.executable}
import sys
if '--list-models' in sys.argv:
    print('gpt-6.2-sol-high - gpt-6.2-sol-high')
    sys.exit(0)
print("ActionRequiredError: You've hit your usage limit. Switch to a different model or set a Spend Limit. Your usage limits will reset when your monthly cycle ends on {future_date}.", file=sys.stderr)
sys.exit(1)
"""
    cursor_path = bin_dir / "cursor-agent"
    cursor_path.write_text(cursor_script, encoding="utf-8")
    cursor_path.chmod(0o755)
    _fake_attempt_pi(bin_dir, wt, first_mode="ok")


def test_reviews_refuses_first_attempt_family_after_quota_retry_and_cross_cli_substitution(
        review_env, tmp_path, monkeypatch, capsys):
    """Круг 9 (2, 3): замена по квоте (monthly_retry) пишет attempt-1/result.json и переводит с
    cursor-agent (семейство sol) на pi (семейство glm). Ревьюер семейства первой попытки (sol-pi)
    отказан до старта по «тому же семейству», вердикт не записан; третье семейство (agy) допускается."""
    import yaml

    monkeypatch.setattr(hw_run.live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    reg_path = Path(os.environ["HW_MODEL_REGISTRY"])
    reg = yaml.safe_load(reg_path.read_text(encoding="utf-8"))
    reg["families"]["sol"]["recipes"]["cursor-agent"] = {
        "default_model": REVIEWER_MODEL,
        "models": {REVIEWER_MODEL: {"efforts": {"high": f"{REVIEWER_MODEL}-high"}, "default_effort": "high"}},
    }
    reg_path.write_text(yaml.safe_dump(reg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    roster_path = Path(os.environ["HW_RUN_ROSTER"])
    roster = yaml.safe_load(roster_path.read_text(encoding="utf-8"))
    roster["models"].append({
        "id": "sol-cursor", "can": ["worker"], "cost": "expensive",
        "hw_run": {"cli": "cursor-agent", "provider": "cursor", "quota_pool": "cursor-premium", "family": "sol"},
    })
    roster["scoring"]["fallback"] = {"code": [AUTHOR]}
    roster_path.write_text(yaml.safe_dump(roster, allow_unicode=True, sort_keys=False), encoding="utf-8")

    wt = worktree(tmp_path / "wt")
    commit_check(wt)
    future = (datetime.date.today() + datetime.timedelta(days=10)).strftime("%m/%d/%Y")
    _fake_cursor_limit_and_pi_ok(review_env, wt, future_date=future)
    fix = hw_run.run_task("sol-cursor", "правь", task_mode="implementation", effort="high",
                          workdir=wt, timeout_s=30, start_timeout_s=10)
    assert fix["status"] == "ok" and fix["agent"] == AUTHOR and fix["model_key"] == AUTHOR_MODEL
    assert fix["substituted_from"] == {"agent": "sol-cursor", "model": REVIEWER_MODEL}
    attempt1 = Path(fix["job_dir"]) / "attempt-1" / "result.json"
    assert attempt1.is_file() and json.loads(attempt1.read_text(encoding="utf-8"))["reason"] == "limit"

    marker = tmp_path / "pi-review-started"
    unstarted_pi(review_env, marker)
    before = job_folders()
    code, refusal = review(capsys, wt, "--reviews", fix["job_id"], *REVIEW_FLAGS, agent=REVIEWER)
    assert code == 2 and refusal["status"] == "refused"
    assert "то же семейство" in refusal["reason"] and "sol" in refusal["reason"]
    assert not marker.exists() and job_folders() == before and verdicts() == []

    # Предблокированная замена без attempt-1/ (только substituted_from в квитанциях) также учитывается:
    preblocked = make_reviewed_job("job-preblocked", workdir=wt, agent=AUTHOR, model=AUTHOR_MODEL)
    rewrite_receipt(preblocked, "result.json",
                    substituted_from={"agent": "sol-cursor", "model": REVIEWER_MODEL},
                    substitution_reason="limit")
    rewrite_receipt(preblocked, "request.json",
                    substituted_from={"agent": "sol-cursor", "model": REVIEWER_MODEL},
                    substitution_reason="limit")
    code2, refusal2 = review(capsys, wt, "--reviews", preblocked, *REVIEW_FLAGS, agent=REVIEWER)
    assert code2 == 2 and "то же семейство" in refusal2["reason"]
    assert not marker.exists() and verdicts() == []

    _fake_agy_verdict(review_env, tmp_path, monkeypatch, answer_for(wt))
    out = review_ok(capsys, wt, "--reviews", fix["job_id"], *REVIEW_FLAGS, agent="agy")
    assert out["status"] == "ok" and out["review_verdict"] == "accept", out.get("review_verdict_note")
    out_pre = review_ok(capsys, wt, "--reviews", preblocked, *REVIEW_FLAGS, agent="agy")
    assert out_pre["status"] == "ok" and out_pre["review_verdict"] == "accept"


def test_reviews_refuses_unreadable_or_corrupt_attempt_receipts_and_substitutions(
        review_env, tmp_path, capsys):
    """Нечитаемая или битая квитанция попытки (attempt*/result.json, attempt*/request.json, пустая
    attempt-папка, битый substituted_from) — отказ до старта, а не тихий пропуск."""
    wt = worktree(tmp_path / "wt")
    marker = tmp_path / "pi-started"
    unstarted_pi(review_env, marker)
    fake(review_env, "agy", f"touch '{marker}'\nexit 1\n")

    cases = [
        "corrupt_attempt_result",
        "empty_attempt_result",
        "symlink_attempt_result",
        "corrupt_attempt_request",
        "empty_attempt_dir",
        "unreadable_attempt_dir",
        "no_author_in_attempt",
        "bad_substituted_from_type",
        "foreign_substituted_model",
    ]
    for idx, case in enumerate(cases):
        job_id = make_reviewed_job(f"job-bad-att-{idx}", workdir=wt)
        job_dir = Path(os.environ["HW_RUN_JOBS"]) / job_id
        att = job_dir / "attempt-1"
        if case == "corrupt_attempt_result":
            att.mkdir(mode=0o700)
            (att / "result.json").write_text("{not-json", encoding="utf-8")
        elif case == "empty_attempt_result":
            att.mkdir(mode=0o700)
            (att / "result.json").write_text("{}", encoding="utf-8")
        elif case == "symlink_attempt_result":
            att.mkdir(mode=0o700)
            (att / "result.json").symlink_to(job_dir / "result.json")
        elif case == "corrupt_attempt_request":
            att.mkdir(mode=0o700)
            (att / "result.json").write_text(json.dumps({
                "agent": AUTHOR, "model_key": AUTHOR_MODEL, "resolved_model_id": AUTHOR_MODEL}), encoding="utf-8")
            (att / "request.json").write_text("{not-json", encoding="utf-8")
        elif case == "empty_attempt_dir":
            att.mkdir(mode=0o700)
        elif case == "unreadable_attempt_dir":
            att.mkdir(mode=0o700)
            (att / "result.json").write_text(json.dumps({
                "agent": AUTHOR, "model_key": AUTHOR_MODEL, "resolved_model_id": AUTHOR_MODEL}), encoding="utf-8")
            att.chmod(0o000)
        elif case == "no_author_in_attempt":
            att.mkdir(mode=0o700)
            (att / "result.json").write_text(json.dumps({"status": "failed", "reason": "limit"}), encoding="utf-8")
        elif case == "bad_substituted_from_type":
            rewrite_receipt(job_id, "result.json", substituted_from="bad")
        elif case == "foreign_substituted_model":
            rewrite_receipt(job_id, "result.json", substituted_from={"agent": "agy", "model": REVIEWER_MODEL})

        before = job_folders()
        try:
            code, refusal = review(capsys, wt, "--reviews", job_id, *REVIEW_FLAGS, agent="agy")
        finally:
            if case == "unreadable_attempt_dir":
                att.chmod(0o700)
        assert code == 2 and refusal["status"] == "refused", (case, refusal)
        assert job_folders() == before
    assert not marker.exists() and verdicts() == []
