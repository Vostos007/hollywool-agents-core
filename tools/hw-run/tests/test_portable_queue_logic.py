"""Портативные unit-тесты логики очереди hw-run (issue #923).

Изолированные тесты трёх модулей без внешнего мира: только stdlib + pytest.
provider_slots — безопасная ёмкость провайдера (ключ аккаунта, предел,
счёт идущих, ожидание слота); notes_pass — разбор заметок (записи долга,
отметки, запретные пути, ответ модели); review_inbox — записи без владельца
(квитанции без принципала ничего не снимают, владелец «не установлен»).

Всё синтетическое: имена (own/demo, quota-x, job-a, alice), пути либо
временные (tmp_path), либо фиктивные (/synthetic-jobs — существует только
в памяти подставных колбэков, на диск не пишется). Настоящий roster, живые
задания, сеть, внешние команды, реальные часы и паузы не используются:
время, сон, чтение/запись JSON и источники владельцев — подставные колбэки
или monkeypatch.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notes_debt  # noqa: E402
import notes_pass  # noqa: E402
import provider_slots  # noqa: E402
import review_inbox  # noqa: E402


# --- provider_slots: безопасная ёмкость провайдера -------------------------------------------------

SYNTH_JOBS = Path("/synthetic-jobs")  # фиктивный корень: на диск не пишется


class SlotEnv:
    """Подставной мир для wait_for_slot: задания и JSON в памяти, сон и замок
    записываются, часы двигает сам тест (реального времени и пауз нет)."""

    def __init__(self, jobs, requests, status=None, clock=100.0):
        self.jobs = jobs
        self.requests = requests
        self.status = {"state": "starting"} if status is None else status
        self.clock = float(clock)
        self.sleeps: list[float] = []
        self.lock_count = 0
        self.written: list[tuple[Path, dict]] = []

    def job_path(self, job_id):
        return SYNTH_JOBS / job_id

    def list_jobs(self):
        return self.jobs

    def jobs_root(self):
        return SYNTH_JOBS

    def legacy_account(self, provider):
        return None

    def cancelled(self):
        return False

    def now(self):
        return self.clock

    def sleep(self, step):
        self.sleeps.append(step)
        self.clock += step

    def read_json(self, path):
        if path.name == "status.json":
            return self.status
        value = self.requests.get(path.parent.name)
        if value is None:
            raise OSError("request.json нет")
        if isinstance(value, Exception):
            raise value
        return value

    def write_json(self, path, data):
        self.written.append((path, data))
        if path.name == "status.json":
            self.status = data

    def status_lock(self):
        self.lock_count += 1
        return contextlib.nullcontext()


def call_wait_for_slot(env, account, job_id, slot_wait_s, *, cancelled=None, sleep=None, log=None):
    return provider_slots.wait_for_slot(
        account, env.job_path(job_id), job_id, slot_wait_s,
        cancelled=cancelled or env.cancelled, sleep=sleep or env.sleep,
        list_jobs=env.list_jobs, jobs_root=env.jobs_root, read_json=env.read_json,
        write_json=env.write_json, legacy_account=env.legacy_account,
        status_lock=env.status_lock, now=env.now, log=log)


def run_count(jobs, requests, account, *, exclude_job=None, legacy=None):
    def read_json(path):
        value = requests.get(path.parent.name)
        if value is None:
            raise OSError("request.json нет")
        if isinstance(value, Exception):
            raise value
        return value

    return provider_slots.running_on_account(
        account, exclude_job=exclude_job, list_jobs=lambda: jobs,
        jobs_root=lambda: SYNTH_JOBS, read_json=read_json,
        legacy_account=legacy or (lambda provider: None))


def test_account_key_quota_provider_and_none():
    # квота аккаунта сильнее provider; «none» и пустота — откат на provider
    assert provider_slots.account_key("quota-x", "prov-b") == "quota-x"
    assert provider_slots.account_key(provider_slots.NO_QUOTA, "prov-b") == "prov-b"
    assert provider_slots.account_key(None, "prov-b") == "prov-b"
    assert provider_slots.account_key("quota-x", None) == "quota-x"
    assert provider_slots.account_key(None, None) is None
    assert provider_slots.account_key("", "") is None


def test_limit_for_default_and_unknown():
    assert provider_slots.limit_for("zcode") == provider_slots.DEFAULT_CONCURRENT["zcode"]
    assert provider_slots.limit_for("made-up-account") is None
    assert provider_slots.limit_for(None) is None
    assert provider_slots.limit_for("") is None


def test_limit_for_env_override(monkeypatch):
    monkeypatch.setenv("HW_RUN_QUOTA_X_CONCURRENT", "3")  # дефис → подчёркивание
    assert provider_slots.limit_for("quota-x") == 3
    monkeypatch.setenv("HW_RUN_ZCODE_CONCURRENT", "1")
    assert provider_slots.limit_for("zcode") == 1  # переопределение сильнее дефолта
    # невалидные значения не считаются пределом — остаётся дефолт
    for raw in ("нечисло", "0", "-2", ""):
        monkeypatch.setenv("HW_RUN_ZCODE_CONCURRENT", raw)
        assert provider_slots.limit_for("zcode") == provider_slots.DEFAULT_CONCURRENT["zcode"]


def test_request_account_new_and_legacy_format():
    def legacy(provider):
        return "quota-legacy-" + str(provider)

    assert provider_slots.request_account({"quota": "quota-x", "provider": "prov"}, legacy) == "quota-x"
    assert provider_slots.request_account({"quota": "none", "provider": "prov"}, legacy) == "prov"
    assert provider_slots.request_account({"quota": None, "provider": "prov"}, legacy) == "prov"
    # запись старого формата без поля quota — ключ через roster
    assert provider_slots.request_account({"provider": "prov-old"}, legacy) == "quota-legacy-prov-old"


def test_running_on_account_counts_only_running_same_account():
    jobs = [
        {"job_id": "job-a", "state": "running"},                 # считается
        {"job_id": "job-b", "state": "running", "preparing": False},  # считается
        {"job_id": "job-c", "state": "starting"},                # ожидание не слот
        {"job_id": "job-d", "state": "running", "preparing": True},   # подготовка не слот
        {"job_id": "job-e", "state": "running"},                 # чужая квота
        {"job_id": "job-f", "state": "running"},                 # битый JSON пропускается
        {"job_id": "job-g", "state": "running"},                 # не словарь пропускается
    ]
    requests = {
        "job-a": {"quota": "quota-x"},
        "job-b": {"quota": "quota-x", "provider": "prov-b"},
        "job-c": {"quota": "quota-x"},
        "job-d": {"quota": "quota-x"},
        "job-e": {"quota": "quota-y"},
        "job-f": ValueError("битый JSON"),
        "job-g": ["не", "словарь"],
    }
    assert run_count(jobs, requests, "quota-x") == 2
    assert run_count(jobs, requests, "quota-y") == 1


def test_running_on_account_exclude_and_legacy_requests():
    jobs = [
        {"job_id": "job-a", "state": "running"},
        {"job_id": "job-old", "state": "running"},   # старый формат: ключ квоты из roster
    ]
    requests = {"job-a": {"quota": "quota-x"}, "job-old": {"provider": "prov-old"}}

    def legacy(provider):
        return "quota-x" if provider == "prov-old" else None

    assert run_count(jobs, requests, "quota-x", legacy=legacy) == 2
    # своё задание не занимает собственный слот
    assert run_count(jobs, requests, "quota-x", exclude_job="job-a", legacy=legacy) == 1


def test_wait_for_slot_free_starts_immediately(monkeypatch):
    monkeypatch.setenv("HW_RUN_QUOTA_X_CONCURRENT", "2")
    jobs = [{"job_id": "job-a", "state": "running"}]
    env = SlotEnv(jobs, {"job-a": {"quota": "quota-x"}})
    result = call_wait_for_slot(env, "quota-x", "job-under-test", 10.0)
    assert result == {"ok": True, "waited_s": 0.0, "concurrent_at_start": 1,
                      "limit": 2, "account": "quota-x"}
    assert env.sleeps == [] and env.written == [] and env.lock_count == 0


def test_wait_for_slot_unlimited_account_never_waits():
    jobs = [{"job_id": "job-a", "state": "running"}]
    env = SlotEnv(jobs, {"job-a": {"quota": "made-up-account"}})
    # без предела ожидания нет — счёт идущих даже не смотрится
    result = call_wait_for_slot(env, "made-up-account", "job-under-test", 10.0)
    assert result == {"ok": True, "waited_s": 0.0, "concurrent_at_start": None}
    assert env.sleeps == [] and env.written == []


def test_wait_for_slot_waits_until_a_slot_frees(monkeypatch):
    monkeypatch.setenv("HW_RUN_QUOTA_X_CONCURRENT", "2")
    jobs = [{"job_id": "job-a", "state": "running"},
            {"job_id": "job-b", "state": "running"}]
    env = SlotEnv(jobs, {"job-a": {"quota": "quota-x"}, "job-b": {"quota": "quota-x"}})

    def sleep_then_free(step):
        env.sleep(step)
        jobs.remove(jobs[1])  # первая же пауза освобождает слот

    result = call_wait_for_slot(env, "quota-x", "job-under-test", 10.0, sleep=sleep_then_free)
    assert result == {"ok": True, "waited_s": 0.5, "concurrent_at_start": 1,
                      "limit": 2, "account": "quota-x"}
    assert env.sleeps == [0.5]
    # запись ожидания в status.json — под замком, до первого сна
    assert env.lock_count == 1
    path, data = env.written[0]
    assert path == env.job_path("job-under-test") / "status.json"
    assert data["provider_slot_wait"] == {"account": "quota-x", "limit": 2,
                                          "running_on_account": 2, "waited_s": 0.0}


def test_wait_for_slot_timeout_after_deadline(monkeypatch):
    monkeypatch.setenv("HW_RUN_QUOTA_X_CONCURRENT", "2")
    jobs = [{"job_id": "job-a", "state": "running"},
            {"job_id": "job-b", "state": "running"}]
    env = SlotEnv(jobs, {"job-a": {"quota": "quota-x"}, "job-b": {"quota": "quota-x"}})
    result = call_wait_for_slot(env, "quota-x", "job-under-test", 1.0)
    assert result == {"ok": False, "reason": "provider_slot_timeout",
                      "waited_s": 1.0, "concurrent_at_start": 2,
                      "limit": 2, "account": "quota-x"}
    assert env.sleeps == [0.5, 0.5]  # шаги не длиннее 0.5 с и не дальше дедлайна
    assert len(env.written) == 2     # ожидание отмечалось перед каждой паузой


def test_wait_for_slot_zero_refuses_immediately(monkeypatch):
    """0 — отказ сразу, если аккаунт занят: ни паузы, ни записи ожидания."""
    monkeypatch.setenv("HW_RUN_QUOTA_X_CONCURRENT", "2")
    jobs = [{"job_id": "job-a", "state": "running"},
            {"job_id": "job-b", "state": "running"}]
    env = SlotEnv(jobs, {"job-a": {"quota": "quota-x"}, "job-b": {"quota": "quota-x"}})
    result = call_wait_for_slot(env, "quota-x", "job-under-test", 0.0)
    assert result == {"ok": False, "reason": "provider_slot_timeout",
                      "waited_s": 0.0, "concurrent_at_start": 2,
                      "limit": 2, "account": "quota-x"}
    assert env.sleeps == [] and env.written == []


def test_wait_for_slot_reports_progress_at_most_once_a_minute(monkeypatch):
    """Строка ожидания: одна в начале и не чаще раза в минуту (по часам, не по шагам сна):
    аккаунт, занято/предел, сколько жду, сколько осталось."""
    monkeypatch.setenv("HW_RUN_QUOTA_X_CONCURRENT", "2")
    jobs = [{"job_id": "job-a", "state": "running"},
            {"job_id": "job-b", "state": "running"}]
    env = SlotEnv(jobs, {"job-a": {"quota": "quota-x"}, "job-b": {"quota": "quota-x"}}, clock=1000.0)
    lines = []
    result = call_wait_for_slot(env, "quota-x", "job-under-test", 300.0, log=lines.append)
    assert result == {"ok": False, "reason": "provider_slot_timeout",
                      "waited_s": 300.0, "concurrent_at_start": 2,
                      "limit": 2, "account": "quota-x"}
    # строки: в начале (прошло 0, осталось 300) и дальше не чаще раза в минуту;
    # шаги спора 0.5 с — пауз 600, строк 5: каждая минута ожидания одна
    assert lines == [
        "hw-run: слот аккаунта quota-x занят (2/2), жду: прошло 0 с, осталось 300 с",
        "hw-run: слот аккаунта quota-x занят (2/2), жду: прошло 60 с, осталось 240 с",
        "hw-run: слот аккаунта quota-x занят (2/2), жду: прошло 120 с, осталось 180 с",
        "hw-run: слот аккаунта quota-x занят (2/2), жду: прошло 180 с, осталось 120 с",
        "hw-run: слот аккаунта quota-x занят (2/2), жду: прошло 240 с, осталось 60 с",
    ]


def test_wait_for_slot_cancelled_before_wait(monkeypatch):
    monkeypatch.setenv("HW_RUN_QUOTA_X_CONCURRENT", "1")
    jobs = [{"job_id": "job-a", "state": "running"}]
    env = SlotEnv(jobs, {"job-a": {"quota": "quota-x"}})
    result = call_wait_for_slot(env, "quota-x", "job-under-test", 10.0,
                                cancelled=lambda: True)
    assert result == {"ok": False, "reason": "cancelled", "waited_s": 0.0}
    assert env.sleeps == [] and env.written == []


def test_wait_for_slot_cancelled_status_is_not_overwritten(monkeypatch):
    monkeypatch.setenv("HW_RUN_QUOTA_X_CONCURRENT", "1")
    jobs = [{"job_id": "job-a", "state": "running"}]
    env = SlotEnv(jobs, {"job-a": {"quota": "quota-x"}}, status={"state": "cancelled"})
    result = call_wait_for_slot(env, "quota-x", "job-under-test", 10.0)
    # поверх cancelled запись не ставится: агент не запускается
    assert result == {"ok": False, "reason": "cancelled", "waited_s": 0.0,
                      "account": "quota-x"}
    assert env.written == [] and env.sleeps == []
    assert env.lock_count == 1


def test_is_senior_1302_positive_and_negative():
    senior = provider_slots.GLM_1302_SENIOR
    assert provider_slots.is_senior_1302(f"prefix/{senior}")
    assert provider_slots.is_senior_1302(senior)
    assert not provider_slots.is_senior_1302("prefix/glm-other")
    assert provider_slots.is_senior_1302({"resolved_model_id": f"x/{senior}"})
    assert provider_slots.is_senior_1302({"model_key": senior})
    assert not provider_slots.is_senior_1302({"model_key": "glm-other"})
    assert not provider_slots.is_senior_1302({})


def test_is_large_downgrade_1302_positive_and_negative():
    assert provider_slots.is_large_downgrade_1302({"effort": "high"})
    assert provider_slots.is_large_downgrade_1302({"task_type": "large"})
    assert provider_slots.is_large_downgrade_1302({"work_kind": "refactor"})
    assert not provider_slots.is_large_downgrade_1302(
        {"effort": "low", "task_type": "small", "work_kind": "fix"})
    assert not provider_slots.is_large_downgrade_1302({})


def test_rate_limit_1302_replacement_plan_passes_context():
    def roster_entry(agent):
        assert agent == "agent-senior"
        return {"hw_run": {"cli": "pi"}}

    def resolve_plan(agent, model, effort, **kwargs):
        return {"agent": agent, "model": model, "effort": effort, **kwargs}

    result = provider_slots.rate_limit_1302_replacement_plan(
        {"agent": "agent-senior", "mode": "review", "model_key": "prov/model-x",
         "requested_model": "req-model"},
        roster_entry=roster_entry, resolve_plan=resolve_plan, error_cls=RuntimeError,
        effort="high", effort_reason="причина-теста")
    # режим review: шаг вниз идёт на модель с ролью ревьюера (модель задана)
    assert result["model"] is not None
    assert result["task_mode"] == "review"
    assert result["effort"] == "high"
    assert result["effort_reason"] == "причина-теста"
    # исходная связка и причина подстановки доезжают до плана
    assert result["requested_model"] == "req-model"
    assert result["substituted_from"] == {"agent": "agent-senior", "model": "prov/model-x"}
    assert result["substitution_reason"] == "rate_limit 1302"


def test_rate_limit_1302_replacement_plan_rejects_unknown_bundles():
    def plan_of(cli):
        def roster_entry(agent):
            return {"hw_run": {"cli": cli}}
        return provider_slots.rate_limit_1302_replacement_plan(
            {"agent": "agent-senior", "mode": "implementation"},
            roster_entry=roster_entry, resolve_plan=lambda *a, **k: {},
            error_cls=RuntimeError)

    with pytest.raises(RuntimeError):
        plan_of("cli-unknown")          # нет шага вниз для этой связки
    with pytest.raises(RuntimeError):   # нет записи roster — нет шага вниз
        provider_slots.rate_limit_1302_replacement_plan(
            {"agent": "agent-senior", "mode": "implementation"},
            roster_entry=lambda agent: (_ for _ in ()).throw(RuntimeError("нет записи")),
            resolve_plan=lambda *a, **k: {}, error_cls=RuntimeError)


# --- notes_pass: разбор заметок --------------------------------------------------------------------

ND_KEY = hashlib.sha256(b"unused variable").hexdigest()[:12]
ND_KEY2 = hashlib.sha256(b"resolved comment").hexdigest()[:12]


def sample_body():
    return "\n".join([
        "# Долг заметок",
        "",
        f"- [ ] `src/demo.py:12` · лишняя переменная · PR #7 (abc1234) <!-- nd:{ND_KEY} -->",
        f"- [x] `src/demo.py:30` · уже закрытая · PR #7 (abc1234) <!-- nd:{ND_KEY2} -->",
        "- [ ] `src/demo.py:40` · запись без ключа · PR #7 (abc1234)",
        "- [ ] `src/demo.py:50` · открытая с хвостом · PR #8 (bbb9876) хвост",
        "просто строка без формата",
    ])


def test_open_entries_only_open_with_key():
    entries = notes_pass.open_entries(sample_body())
    assert entries == [notes_pass.Entry(file="src/demo.py", line="12",
                                        text="лишняя переменная", pr=7, key=ND_KEY)]


def test_open_entries_no_machine_readable_lines():
    assert notes_pass.open_entries("без формата\n- [ ] не запись долга\n") == []
    assert notes_pass.open_entries("") == []


def test_apply_marks_ticks_only_requested_keys():
    body = sample_body()
    marked = notes_pass.apply_marks(body, {ND_KEY: "закрыто PR #9"})
    lines = marked.split("\n")
    # галочка и хвост-пометка; ключ и текст записи не меняются
    assert (f"- [x] `src/demo.py:12` · лишняя переменная · PR #7 (abc1234) "
            f"<!-- nd:{ND_KEY} --> — закрыто PR #9") in lines
    # закрытая запись и записи без ключа проходят как были
    assert f"- [x] `src/demo.py:30` · уже закрытая · PR #7 (abc1234) <!-- nd:{ND_KEY2} -->" in lines
    assert "- [ ] `src/demo.py:40` · запись без ключа · PR #7 (abc1234)" in lines
    assert marked.count("- [ ]") == body.count("- [ ]") - 1
    # пустые отметки — тело без изменений
    assert notes_pass.apply_marks(body, {}) == body


def test_valid_repo_synthetic_names():
    assert notes_pass.valid_repo("own/demo-repo.name")
    assert notes_pass.valid_repo("o/d")
    assert not notes_pass.valid_repo("../demo")        # git-путь вида ..
    assert not notes_pass.valid_repo("./demo")
    assert not notes_pass.valid_repo("demo")           # нет разделителя
    assert not notes_pass.valid_repo("a/b/c")          # больше двух сегментов
    assert not notes_pass.valid_repo("a/" + "b" * 101)  # сегмент длиннее 100
    assert not notes_pass.valid_repo("")
    assert not notes_pass.valid_repo(None)
    assert not notes_pass.valid_repo(123)


def test_is_test_path():
    assert notes_pass.is_test_path("tests/test_demo.py")
    assert notes_pass.is_test_path("pkg/test_demo.py")
    assert notes_pass.is_test_path("pkg/demo_test.py")
    assert notes_pass.is_test_path("pkg/demo.test.js")
    assert notes_pass.is_test_path("pkg/DEMO.SPEC.TS")
    assert not notes_pass.is_test_path("src/demo.py")
    assert not notes_pass.is_test_path("testsuite/demo.py")  # сегмент именно tests


def test_is_ci_path():
    assert notes_pass.is_ci_path(".github/workflows/ci.yml")
    assert notes_pass.is_ci_path(".circleci/config.yml")
    assert notes_pass.is_ci_path("dir/.gitlab-ci.yml")
    assert notes_pass.is_ci_path("dir/Jenkinsfile")
    assert not notes_pass.is_ci_path("src/demo.py")
    assert not notes_pass.is_ci_path("")


def test_forbidden_paths_flags_strict_tests_ci_and_dots():
    rules = {"paths": ["secret/**"], "words": []}
    paths = ["secret/token.py", "src/demo.py", "tests/test_demo.py",
             ".github/workflows/ci.yml", "dir/.gitlab-ci.yml", ".", ".."]
    assert notes_pass.forbidden_paths(paths, rules) == [
        "secret/token.py (строгий путь: secret/token.py → secret/**)",
        "tests/test_demo.py (файл тестов)",
        ".github/workflows/ci.yml (конфиг CI)",
        "dir/.gitlab-ci.yml (конфиг CI)",
        ". (запрещённый путь)",
        ".. (запрещённый путь)",
    ]


def test_forbidden_paths_clean_diff_is_empty():
    rules = {"paths": ["secret/**"], "words": []}
    assert notes_pass.forbidden_paths(["src/demo.py", "docs/readme.md"], rules) == []


def test_build_prompt_lists_entries_and_rules():
    entries = [notes_pass.Entry(file="src/demo.py", line="12",
                                text="лишняя переменная", pr=7, key=ND_KEY)]
    prompt = notes_pass.build_prompt(entries)
    lines = prompt.splitlines()
    assert f"- `src/demo.py:12` · лишняя переменная · nd:{ND_KEY}" in lines
    assert "тесты, CI и обязательные проверки не ослаблять и не трогать" in prompt
    assert prompt.endswith("\n")
    empty = notes_pass.build_prompt([])
    assert "nd:" not in empty   # записей нет — ключей в промпте нет


def test_closed_re_claims_from_model_answer():
    answer = "\n".join([
        "разобрал заметки",
        f"ЗАКРЫТО: {ND_KEY}",
        f"- закрыто: {ND_KEY2}",
        "НЕ ЗАКРЫТО: ffffffffffff",                       # не подтверждение
        "в тексте упоминаю ЗАКРЫТО: не в начале строки",  # тоже не подтверждение
    ])
    assert notes_pass.CLOSED_RE.findall(answer) == [ND_KEY, ND_KEY2]


def test_json_list_parses_and_rejects():
    assert notes_pass._json_list('[{"n": 1}]', "gh demo") == [{"n": 1}]
    with pytest.raises(notes_debt.GhError):
        notes_pass._json_list("{не json}", "gh demo")
    with pytest.raises(notes_debt.GhError):
        notes_pass._json_list('{"a": 1}', "gh demo")  # не список


def test_save_report_writes_atomically_with_private_mode(tmp_path):
    target = tmp_path / "nested" / "last.json"
    record = {"status": "pr", "repos": [{"repo": "own/demo"}]}
    notes_pass.save_report(str(target), record)
    assert json.loads(target.read_text(encoding="utf-8")) == record
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    # повторная запись заменяет файл; своих tmp-остатков не остаётся
    notes_pass.save_report(str(target), {"status": "skip"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"status": "skip"}
    assert sorted(p.name for p in target.parent.iterdir()) == ["last.json"]


# --- review_inbox: записи без владельца ------------------------------------------------------------

RIBODY = "текст замечания"
RISHA = "a" * 40


@pytest.fixture
def fixed_now(monkeypatch):
    stamp = "2026-12-01T10:00:00+00:00"
    monkeypatch.setattr(review_inbox, "_now_iso", lambda: stamp)
    return stamp


def make_item(**over):
    base = {
        "repo": "own/demo", "pr": 12, "comment_id": 34, "kind": "issue",
        "body": RIBODY, "body_hash": review_inbox.body_hash(RIBODY),
        "revision": 1, "pr_sha": RISHA, "receipts": {}, "request_id": None,
    }
    base.update(over)
    return base


def make_receipt(**over):
    base = {"revision": 1, "revision_hash": review_inbox.body_hash(RIBODY),
            "sha": RISHA, "role": "reviewer", "principal": "principal-name",
            "verdict": "снято"}
    base.update(over)
    return base


def empty_state():
    return {"items": {}, "notifications": [], "cursor": {}, "replies": {}}


def test_parse_iso_positive_and_negative():
    assert review_inbox._parse_iso("2026-12-01T10:00:00Z") == \
        datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    assert review_inbox._parse_iso("2026-12-01T10:00:00").tzinfo == timezone.utc  # без смещения — UTC
    assert review_inbox._parse_iso("2026-12-01T10:00:00+03:00").utcoffset() == timedelta(hours=3)
    assert review_inbox._parse_iso("мусор") is None
    assert review_inbox._parse_iso("") is None
    assert review_inbox._parse_iso(None) is None


def test_keys_deterministic_and_owner_scoped():
    assert review_inbox.item_key("own/demo", 12, 34) == "own/demo#12#34"
    assert review_inbox.body_hash(RIBODY) == \
        hashlib.sha256(RIBODY.encode("utf-8")).hexdigest()
    rid_a = review_inbox.request_id("own/demo", 12, 34, "alice")
    rid_b = review_inbox.request_id("own/demo", 12, 34, "bob")
    assert len(rid_a) == 16
    assert rid_a != rid_b                                   # другой адресат — другой ID
    assert rid_a == review_inbox.request_id("own/demo", 12, 34, "alice")
    assert review_inbox._short("abcdef123456") == "abcdef12"
    assert review_inbox._short(None) == "—"


def test_verdict_of_line_start_only():
    assert review_inbox.verdict_of("Снято\nпроверил") == "снято"
    assert review_inbox.verdict_of("- остаётся: причина") == "остаётся"
    assert review_inbox.verdict_of("Проверил: снято") is None  # не в начале строки
    assert review_inbox.verdict_of("ничего") is None


def test_receipt_in_force_positive():
    assert review_inbox.receipt_in_force(make_item(), make_receipt()) is True
    # живой HEAD совпадает с SHA квитанции — действует и по живому HEAD
    assert review_inbox.receipt_in_force(make_item(), make_receipt(), pr_head=RISHA) is True


def test_receipt_in_force_ownerless_or_stale():
    item = make_item()
    # без явного принципала или роли квитанция ничего не снимает (ownerless)
    assert review_inbox.receipt_in_force(item, make_receipt(principal=None)) is False
    assert review_inbox.receipt_in_force(item, make_receipt(principal="   ")) is False
    assert review_inbox.receipt_in_force(item, make_receipt(role=None)) is False
    # чужая редакция или чужой SHA — не действует
    assert review_inbox.receipt_in_force(item, make_receipt(revision=2)) is False
    assert review_inbox.receipt_in_force(item, make_receipt(sha="b" * 40)) is False
    # живой HEAD неизвестен или расходится — fail-closed
    assert review_inbox.receipt_in_force(item, make_receipt(), pr_head=None) is False
    assert review_inbox.receipt_in_force(item, make_receipt(), pr_head="  ") is False
    assert review_inbox.receipt_in_force(item, make_receipt(), pr_head="b" * 40) is False
    # не словарь — не квитанция вовсе
    assert review_inbox.receipt_in_force(item, None) is False
    assert review_inbox.receipt_in_force(item, "receipt") is False


def test_item_state_progression():
    assert review_inbox.item_state(make_item()) == "published"
    assert review_inbox.item_state(make_item(request_id="rid-1")) == "delivered"
    assert review_inbox.item_state(make_item(
        request_id="rid-1", receipts={"read": make_receipt(role="owner")})) == "read"
    assert review_inbox.item_state(make_item(
        request_id="rid-1", receipts={"answer": make_receipt(role="owner")})) == "answered"
    assert review_inbox.item_state(make_item(
        request_id="rid-1", receipts={"retest": make_receipt(role="reviewer")})) == "verified"


def test_item_state_ownerless_receipt_does_not_advance():
    # квитанция без принципала хранится, но состояние не поднимает
    item = make_item(request_id="rid-1",
                     receipts={"retest": make_receipt(role="reviewer", principal=None)})
    assert review_inbox.item_state(item) == "delivered"


def test_resolve_owner_unknown_kept_explicit(fixed_now):
    state = empty_state()
    item = make_item()
    calls = []

    def lookup(repo, pr):
        calls.append((repo, pr))
        return None

    review_inbox._resolve_owner(state, item, lookup)
    # неизвестен — записано явно, без подстановки; напоминание не тратится
    assert item["owner"] is None
    assert item["owner_note"] == review_inbox.OWNER_UNKNOWN
    assert item["owner_checked_at"] == fixed_now
    assert item["request_id"] is None
    assert state["notifications"] == []
    assert calls == [("own/demo", 12)]


def test_resolve_owner_lookup_failure_is_not_an_error(fixed_now):
    state = empty_state()
    item = make_item()

    def lookup(repo, pr):
        raise RuntimeError("сбой источника")

    review_inbox._resolve_owner(state, item, lookup)
    assert item["owner"] is None
    assert review_inbox.OWNER_UNKNOWN in item["owner_note"]
    assert "RuntimeError" in item["owner_note"]
    assert state["notifications"] == []


def test_resolve_owner_known_schedules_notification(fixed_now):
    state = empty_state()
    item = make_item()
    review_inbox._resolve_owner(state, item, lambda repo, pr: "alice")
    rid = review_inbox.request_id("own/demo", 12, 34, "alice")
    assert item["owner"] == "alice"
    assert item["owner_note"] is None
    assert item["request_id"] == rid
    assert state["notifications"] == [
        {"request_id": rid, "kind": "notify", "repo": "own/demo", "pr": 12,
         "comment_id": 34, "owner": "alice", "created_at": fixed_now}]


def test_resolve_owner_change_resets_counters(fixed_now):
    state = empty_state()
    item = make_item(owner="old", request_id="rid-old", reminder_sent=True,
                     passes_without_read=2, unattended=True)
    review_inbox._resolve_owner(state, item, lambda repo, pr: "new-owner")
    # смена владельца — новое уведомление новому адресату, счётчики с нуля
    assert item["owner"] == "new-owner"
    assert item["request_id"] != "rid-old"
    assert item["reminder_sent"] is False
    assert item["passes_without_read"] == 0
    assert item["unattended"] is False
    assert len(state["notifications"]) == 1


def test_resolve_owner_same_owner_no_duplicate(fixed_now):
    rid = review_inbox.request_id("own/demo", 12, 34, "alice")
    state = empty_state()
    item = make_item(owner="alice", request_id=rid, reminder_sent=True)
    review_inbox._resolve_owner(state, item, lambda repo, pr: "alice")
    assert state["notifications"] == []
    assert item["reminder_sent"] is True  # счётчики не сбрасываются


def test_resolve_owner_skipped_for_deleted_or_read(fixed_now):
    calls = []

    def lookup(repo, pr):
        calls.append((repo, pr))
        return "alice"

    deleted = make_item(deleted=True)
    review_inbox._resolve_owner(empty_state(), deleted, lookup)
    assert deleted.get("owner") is None and calls == []

    read_item = make_item(receipts={"read": make_receipt(role="owner")}, owner="alice")
    review_inbox._resolve_owner(empty_state(), read_item, lookup)
    # «Прочитано» действует — владелец отреагировал, сверка не нужна
    assert read_item["owner"] == "alice" and calls == []


def test_blocker_view_unconfirmed_and_deleted():
    body = "не выкатывать до проверки оплаты"
    assert review_inbox.blocker_view(make_item(body=body)) == \
        {"status": "не подтверждён", "lift": None, "detail": None}
    assert review_inbox.blocker_view(make_item(body=body, deleted=True)) == \
        {"status": "удалено, блокер не снят", "lift": None, "detail": None}
    assert review_inbox.blocker_view(make_item(body="обычное замечание")) is None


def test_blocker_view_lifted_only_by_in_force_retest():
    body = "не выкатывать до проверки оплаты"
    lifted = review_inbox.blocker_view(
        make_item(body=body, receipts={"retest": make_receipt(verdict="снято")}),
        pr_head=RISHA)
    assert lifted["status"] == "снят"
    assert lifted["lift"] == "retest"
    # квитанция без принципала блокер не снимает: он остаётся стоять
    ownerless = review_inbox.blocker_view(
        make_item(body=body, receipts={"retest": make_receipt(verdict="снято", principal=None)}),
        pr_head=RISHA)
    assert ownerless["lift"] is None
    assert ownerless["status"] == "подтверждён"


def test_reply_body_thread_kinds():
    text = "проверил, снято"
    assert review_inbox.reply_body("own/demo", 12, 34, "review", text) == text
    issue = review_inbox.reply_body("own/demo", 12, 34, "issue", text)
    assert issue.startswith(text + "\n\n")
    assert f"(в ответ на #34: https://github.com/own/demo/pull/12#issuecomment-34)" in issue


def test_parse_event_issue_comment_positive():
    text = json.dumps({
        "action": "created",
        "repository": {"full_name": "own/demo"},
        "issue": {"number": 12, "pull_request": {}},
        "comment": {"id": 34, "body": "замечание", "user": {"login": "reviewer-a"},
                    "created_at": "2026-12-01T10:00:00Z",
                    "updated_at": "2026-12-01T10:00:00Z"},
    })
    rec = review_inbox.parse_event(text)
    assert rec["repo"] == "own/demo"
    assert rec["pr"] == 12
    assert rec["comment_id"] == 34
    assert rec["kind"] == "issue"
    assert rec["body"] == "замечание"
    assert rec["author"] == "reviewer-a"
    assert rec["pr_sha"] is None


def test_parse_event_review_comment_carries_head_sha():
    text = json.dumps({
        "action": "created",
        "repository": {"full_name": "own/demo"},
        "pull_request": {"number": 12, "head": {"sha": RISHA}},
        "comment": {"id": 34, "body": "замечание"},
    })
    rec = review_inbox.parse_event(text)
    assert rec["kind"] == "review"
    assert rec["pr_sha"] == RISHA


def test_parse_event_negative_cases():
    with pytest.raises(review_inbox.UsageError):
        review_inbox.parse_event("не JSON")
    with pytest.raises(review_inbox.UsageError):
        review_inbox.parse_event(json.dumps([1, 2]))  # не объект
    with pytest.raises(review_inbox.UsageError):
        review_inbox.parse_event(json.dumps({"action": "closed"}))  # действие не поддерживается
    plain_issue = json.dumps({
        "action": "created",
        "repository": {"full_name": "own/demo"},
        "issue": {"number": 12},
        "comment": {"id": 34, "body": "текст"},
    })
    with pytest.raises(review_inbox.UsageError):
        review_inbox.parse_event(plain_issue)  # комментарий не в PR


def test_read_regular_text_roundtrip(tmp_path):
    note = tmp_path / "note.txt"
    note.write_text("текст ответа", encoding="utf-8")
    assert review_inbox.read_regular_text(str(note), 100) == "текст ответа"


def test_read_regular_text_rejects_bad_files(tmp_path):
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * 11)
    with pytest.raises(review_inbox.UsageError):
        review_inbox.read_regular_text(str(big), 10)  # больше лимита
    with pytest.raises(review_inbox.UsageError):
        review_inbox.read_regular_text(str(tmp_path / "nope.txt"), 100)  # нет файла
    real = tmp_path / "real.txt"
    real.write_text("данные", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    with pytest.raises(review_inbox.UsageError):
        review_inbox.read_regular_text(str(link), 100)  # симлинк не обычный файл
    binary = tmp_path / "bin.bin"
    binary.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(review_inbox.UsageError):
        review_inbox.read_regular_text(str(binary), 100)  # не UTF-8
