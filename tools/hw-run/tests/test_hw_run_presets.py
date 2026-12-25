"""Школы hw-run (docs/HW_RUN_PRESETS.md; прежде — пресеты): без флага — ecc, и текст ub-mode
едет только при школе ub; `--preset` — псевдоним `--school` на переходный период; школа пишется
в квитанции, список и хранилище оценок; preset-suggest отвечает именами школ и ничего не запускает."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
from test_hw_run import _pi_says, agent_with, fake, plain_env, read  # noqa: E402, F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)
from test_hw_run_premature import REFUSAL, fake_turns, git_repo as repo_with_tests  # noqa: E402, F401

SCHOOLS = ("ecc", "matt", "poteto", "ub")
REPO = Path(hw_run.__file__).resolve().parents[2]


def _preamble(school: str, timeout_s: float | None = 10.0) -> str:
    """Ожидаемая преамбула из одних существующих констант: заголовок, текст закреплённого
    файла школы, строка приоритета правил проекта, ponytail каждого комплекта (решение
    владельца 28.11), гардрейлы каждого комплекта (спека #659), рантайм-блок, разделитель."""
    path, skill_id, _sha = hw_run._school_skill(school)
    text = path.read_text(encoding="utf-8")
    ponytail = hw_run.PONYTAIL_SKILL.read_text(encoding="utf-8")
    guardrails = hw_run.KIT_GUARDRAILS.read_text(encoding="utf-8")
    runtime = hw_run._runtime_context_block(timeout_s, hw_run.STALL_TIMEOUT_S)
    return (f"{school}-mode skill, vendored as {skill_id}:\n\n"
            f"{text.strip()}\n\n{hw_run.SCHOOL_PRIORITY}\n\n"
            f"ponytail skill, vendored as {hw_run.PONYTAIL_SKILL_ID}:\n\n"
            f"{ponytail.strip()}\n\n"
            f"{hw_run.KIT_GUARDRAILS_ID.split('@')[0]}, vendored as {hw_run.KIT_GUARDRAILS_ID}:\n\n"
            f"{guardrails.strip()}\n\n{runtime}---\n\n")


def _pi_echoes_last_arg(seen: Path) -> str:
    """Фейковый pi: последний argv-аргумент (промпт) пишется в файл, дальше обычный ответ."""
    return (f'for a in "$@"; do last="$a"; done\nprintf "%s" "$last" > {seen}\n' + _pi_says("ok"))


def _run_task_main(capsys, *flags: str) -> tuple[dict, object]:
    """`hw-run task` через CLI; возвращаются разобранный итог и перехваченный вывод."""
    assert hw_run.main(["task", "--agent", "glm-pi", *flags]) == 0
    captured = capsys.readouterr()
    return json.loads(captured.out), captured


def _plan(capsys, *flags: str) -> dict:
    """План запуска через CLI (`--plan-only --json`): ни CLI, ни папки задания."""
    assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json", *flags]) == 0
    return json.loads(capsys.readouterr().out)


def git_repo(tmp_path: Path) -> Path:
    """Минимальный git-репозиторий с коммитом, чтобы снимок до запуска существовал."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True, capture_output=True)
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True, capture_output=True)
    return repo


class TestEccIsTheDefault:
    def test_plan_without_a_school_carries_ecc_and_no_ub_mode_text(self, plain_env, capsys):
        plan = _plan(capsys, "TASK-TEXT")
        ecc_id = hw_run.ECC_MODE_SKILL_ID
        assert ecc_id == "ecc-mode@" + hw_run.ECC_MODE_SKILL_SHA256[:7]
        assert plan["preamble"].startswith(f"ecc-mode skill, vendored as {ecc_id}:\n\n")
        assert hw_run.ECC_MODE_SKILL.read_text(encoding="utf-8").strip() in plan["preamble"]
        assert "First Make it Work" not in plan["preamble"]  # текст ub-mode едет только школе ub
        assert "ub-mode" not in plan["preamble"]
        assert hw_run.SCHOOL_PRIORITY in plan["preamble"] and plan["preamble"].endswith("---\n\n")
        assert plan["argv"][-1] == plan["preamble"] + "TASK-TEXT"
        journal = plan["journal"]
        assert journal["school"] == journal["preset"] == "ecc"  # preset — прежнее имя поля
        assert journal["skills"] == [ecc_id, hw_run.PONYTAIL_SKILL_ID]  # ponytail — в каждом комплекте
        assert journal["prompt"] == "TASK-TEXT"

    def test_launch_without_a_school_sends_ecc_text_to_the_process(self, plain_env, tmp_path, capsys):
        seen = tmp_path / "prompt.txt"
        fake(plain_env, "pi", _pi_echoes_last_arg(seen))
        out, _captured = _run_task_main(capsys, "--timeout", "10", "TASK-TEXT")
        assert seen.read_text(encoding="utf-8") == _preamble("ecc") + "TASK-TEXT"
        request = read(Path(out["job_dir"]), "request.json")
        assert request["skills"] == [hw_run.ECC_MODE_SKILL_ID, hw_run.PONYTAIL_SKILL_ID]
        assert request["school"] == request["preset"] == "ecc" and request["prompt"] == "TASK-TEXT"
        assert read(Path(out["job_dir"]), "result.json")["school"] == "ecc"
        assert read(Path(out["job_dir"]), "status.json")["school"] == "ecc"

    @pytest.mark.parametrize("cli", ["pi", "opencode2", "agy", "cursor-agent"])
    def test_every_program_gets_ecc_by_default(self, plain_env, tmp_path, capsys, cli):
        workdir = tmp_path / "wt"
        workdir.mkdir()
        mode = ["--task-mode", "implementation", "--workdir", str(workdir)] if cli == "opencode2" else []
        assert hw_run.main(["task", "--agent", agent_with(cli), "--plan-only", "--json", *mode, "T"]) == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["argv"][0] == cli and plan["journal"]["school"] == "ecc"
        assert plan["preamble"].startswith("ecc-mode skill, vendored as ") and "ub-mode" not in plan["preamble"]
        # у правки (opencode2) к заданию едет граница ответа (владелец 24.12.2026)
        task = "T" + ("\n\n" + hw_run.ANSWER_LIMIT_NOTE if mode else "")
        assert plan["argv"][-1] == plan["preamble"] + task

    @pytest.mark.parametrize("school", SCHOOLS)
    def test_priority_line_and_gbrain_rule_stay_in_every_school(self, plain_env, capsys, school):
        plan = _plan(capsys, "--school", school, "T")
        assert hw_run.SCHOOL_PRIORITY in plan["preamble"]
        assert plan["journal"]["skills"] == [hw_run._school_skill(school)[1], hw_run.PONYTAIL_SKILL_ID]



class TestPresetFlagIsAnAliasOfSchool:
    @pytest.mark.parametrize("school", SCHOOLS)
    def test_preset_flag_gives_the_plan_of_the_school_with_the_same_name(self, plain_env, capsys, school):
        via_alias = _plan(capsys, "--preset", school, "--timeout", "10", "T")
        via_school = _plan(capsys, "--school", school, "--timeout", "10", "T")
        assert via_alias == via_school
        assert via_school["journal"]["school"] == via_school["journal"]["preset"] == school

    @pytest.mark.parametrize("flag", ["--school", "--preset"])
    @pytest.mark.parametrize("value", ["bogus", "", "sk-live-secret-DEMO-0001"])
    def test_unknown_school_is_refused_without_a_job_folder(self, plain_env, capsys, flag, value):
        assert hw_run.main(["task", "--agent", "glm-pi", flag, value, "hi"]) == 2
        out = capsys.readouterr().out
        assert json.loads(out) == {"error": "неизвестная школа", "known": ["ecc", "matt", "poteto", "ub"]}
        assert not value or value not in out  # значение не повторяется: опечатка может быть секретом
        assert list(hw_run.jobs_root().glob("job-*")) == []

    def test_unknown_school_refuses_the_plan_too(self, plain_env, capsys):
        assert hw_run.main(["task", "--agent", "glm-pi", "--plan-only", "--json", "--school", "bogus", "hi"]) == 2
        assert json.loads(capsys.readouterr().out)["error"] == "неизвестная школа"
        assert not hw_run.jobs_root().exists()


class TestUbSchoolKeepsItsFormerPrompt:
    def test_ub_prompt_is_byte_identical_to_the_former_default(self, plain_env, tmp_path, capsys):
        seen = tmp_path / "prompt.txt"
        fake(plain_env, "pi", _pi_echoes_last_arg(seen))
        out, _captured = _run_task_main(capsys, "--school", "ub", "--timeout", "10", "TASK-TEXT")
        assert seen.read_text(encoding="utf-8") == _preamble("ub") + "TASK-TEXT"
        request = read(Path(out["job_dir"]), "request.json")
        assert request["skills"] == [hw_run.UB_MODE_SKILL_ID, hw_run.PONYTAIL_SKILL_ID]
        assert request["school"] == request["preset"] == "ub" and request["prompt"] == "TASK-TEXT"
        assert read(Path(out["job_dir"]), "result.json")["school"] == "ub"

    def test_changed_ub_skill_still_warns_and_runs(self, plain_env, monkeypatch, capsys):
        monkeypatch.setattr(hw_run, "UB_MODE_SKILL_SHA256", "0" * 64)
        fake(plain_env, "pi", _pi_says("ok"))
        out, captured = _run_task_main(capsys, "--school", "ub", "--timeout", "10", "hi")
        assert "ub-mode skill differs" in captured.err
        result = read(Path(out["job_dir"]), "result.json")
        assert result["status"] == "ok" and any("differs" in w for w in result["warnings"])


class TestSchoolPicksItsSkill:
    # У ub и ecc путь и sha — константы модуля (запись в таблице — функция): их подмена видна
    # сразу; у matt и poteto — литерал в таблице.
    _CONSTANT_SCHOOLS = {"ub": "UB_MODE", "ecc": "ECC_MODE"}

    @pytest.mark.parametrize("school", SCHOOLS)
    def test_own_text_and_own_id_reach_the_prompt_and_request(self, plain_env, tmp_path, capsys, school):
        seen = tmp_path / "prompt.txt"
        fake(plain_env, "pi", _pi_echoes_last_arg(seen))
        out, _captured = _run_task_main(capsys, "--school", school, "--timeout", "10", "TASK-TEXT")
        path, skill_id, _sha = hw_run._school_skill(school)
        text = seen.read_text(encoding="utf-8")
        assert text == _preamble(school) + "TASK-TEXT"
        assert text.startswith(f"{school}-mode skill, vendored as {skill_id}:\n\n")
        assert path.read_text(encoding="utf-8").strip() in text and text.endswith("TASK-TEXT")
        for other in set(SCHOOLS) - {school}:  # текст чужой школы не едет
            assert hw_run._school_skill(other)[0].read_text(encoding="utf-8").strip()[:60] not in text, other
        request = read(Path(out["job_dir"]), "request.json")
        assert request["skills"] == [skill_id, hw_run.PONYTAIL_SKILL_ID] and request["school"] == school

    def test_school_lands_in_request_result_and_list(self, plain_env, capsys):
        fake(plain_env, "pi", _pi_says("ok"))
        out, _captured = _run_task_main(capsys, "--school", "matt", "--timeout", "10", "hi")
        job = Path(out["job_dir"])
        assert read(job, "request.json")["school"] == "matt"
        assert read(job, "result.json")["school"] == "matt"
        assert read(job, "status.json")["school"] == "matt"
        assert hw_run.main(["list"]) == 0
        listed = json.loads(capsys.readouterr().out)["jobs"]
        entry = next(e for e in listed if e["job_id"] == job.name)
        assert entry["school"] == entry["preset"] == "matt"
        assert hw_run.main(["status", job.name]) == 0
        assert json.loads(capsys.readouterr().out)["school"] == "matt"

    def test_old_job_without_the_field_reads_as_ub(self, plain_env, capsys):
        """До пресетов текст ub-mode шёл в каждый запуск: более старого поля, чем preset, нет."""
        job = hw_run.jobs_root() / "job-old"
        job.mkdir(parents=True)
        (job / "status.json").write_text(
            json.dumps({"state": "done", "reason": None, "rc": 0}), encoding="utf-8")
        assert hw_run.main(["list"]) == 0
        listed = json.loads(capsys.readouterr().out)["jobs"]
        assert next(e for e in listed if e["job_id"] == "job-old")["school"] == "ub"

    def test_old_job_written_by_a_preset_reads_as_the_school_of_that_preset(self, plain_env, capsys):
        job = hw_run.jobs_root() / "job-preset"
        job.mkdir(parents=True)
        (job / "status.json").write_text(
            json.dumps({"state": "done", "reason": None, "rc": 0, "preset": "poteto"}), encoding="utf-8")
        assert hw_run.main(["list"]) == 0
        listed = json.loads(capsys.readouterr().out)["jobs"]
        entry = next(e for e in listed if e["job_id"] == "job-preset")
        assert entry["school"] == entry["preset"] == "poteto"

    def test_old_result_receipt_written_by_a_preset_reads_as_its_school(self, plain_env, capsys):
        """`result` читает старую квитанцию (школы ещё не было, только preset) так же,
        как list и status: школа подставляется из прежнего имени поля (ревью #665)."""
        job = hw_run.jobs_root() / "job-old-result"
        job.mkdir(parents=True)
        (job / "status.json").write_text(
            json.dumps({"state": "done", "reason": None, "rc": 0, "preset": "matt"}), encoding="utf-8")
        (job / "result.json").write_text(
            json.dumps({"status": "ok", "reason": None, "rc": 0, "preset": "matt"}), encoding="utf-8")
        assert hw_run.main(["result", job.name]) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["school"] == receipt["preset"] == "matt"

    def test_old_result_receipt_without_the_field_reads_as_ub(self, plain_env, capsys):
        """Квитанция result без обоих полей (запись до пресетов) — школа ub, как у status/list."""
        job = hw_run.jobs_root() / "job-older-result"
        job.mkdir(parents=True)
        (job / "status.json").write_text(
            json.dumps({"state": "done", "reason": None, "rc": 0}), encoding="utf-8")
        (job / "result.json").write_text(
            json.dumps({"status": "ok", "reason": None, "rc": 0}), encoding="utf-8")
        assert hw_run.main(["result", job.name]) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["school"] == receipt["preset"] == "ub"

    def _unpin(self, monkeypatch, school: str) -> str:
        """Подменить закреплённый sha школы на неверный; возвращает id скилла."""
        path, skill_id, _sha = hw_run._school_skill(school)
        if school in self._CONSTANT_SCHOOLS:
            monkeypatch.setattr(hw_run, self._CONSTANT_SCHOOLS[school] + "_SKILL_SHA256", "0" * 64)
        else:
            entry = hw_run.SCHOOLS[school]
            monkeypatch.setitem(hw_run.SCHOOLS, school, {**entry, "skill": (path, skill_id, "0" * 64)})
        return skill_id

    @pytest.mark.parametrize("school", SCHOOLS)
    def test_changed_school_skill_warns_and_the_job_runs(self, plain_env, monkeypatch, capsys, school):
        skill_id = self._unpin(monkeypatch, school)
        fake(plain_env, "pi", _pi_says("ok"))
        out, captured = _run_task_main(capsys, "--school", school, "--timeout", "10", "hi")
        assert f"{school}-mode skill differs" in captured.err
        result = read(Path(out["job_dir"]), "result.json")
        assert result["status"] == "ok" and any("differs" in w for w in result["warnings"])
        assert read(Path(out["job_dir"]), "request.json")["skills"] == [skill_id, hw_run.PONYTAIL_SKILL_ID]

    @pytest.mark.parametrize("school", SCHOOLS)
    def test_missing_school_skill_warns_and_runs_without_the_school_text(self, plain_env, monkeypatch, capsys, school):
        entry = hw_run.SCHOOLS[school]
        _path, skill_id, sha = hw_run._school_skill(school)
        absent = plain_env.parent / "absent.md"
        if school in self._CONSTANT_SCHOOLS:
            monkeypatch.setattr(hw_run, self._CONSTANT_SCHOOLS[school] + "_SKILL", absent)
        else:
            monkeypatch.setitem(hw_run.SCHOOLS, school, {**entry, "skill": (absent, skill_id, sha)})
        fake(plain_env, "pi", _pi_says("ok"))
        out, captured = _run_task_main(capsys, "--school", school, "--timeout", "10", "hi")
        assert f"{school}-mode skill unusable" in captured.err
        result = read(Path(out["job_dir"]), "result.json")
        assert result["status"] == "ok" and any("unusable" in w for w in result["warnings"])
        # школы нет — преамбула из одного ponytail: он едет в каждом комплекте (решение 28.11)
        assert read(Path(out["job_dir"]), "request.json")["skills"] == [hw_run.PONYTAIL_SKILL_ID]


class TestSchoolInTheScoresStore:
    def test_run_record_carries_the_school(self, plain_env, capsys):
        fake(plain_env, "pi", _pi_says("ok"))
        _run_task_main(capsys, "--school", "matt", "--timeout", "10", "hi")
        _run_task_main(capsys, "--timeout", "10", "hi")  # без флага — ecc
        assert [r["school"] for r in hw_run.hw_scores.read_records()] == ["matt", "ecc"]


class TestChooseSchool:
    @pytest.mark.parametrize("features,expected", [
        ({"uncertain": True}, "matt"),
        ({"needs_adr": True}, "matt"),
        ({"multi_zone": True}, "matt"),
        ({"sessions": 2}, "matt"),
        ({"new_boundary": True}, "poteto"),
        ({"contested_design": True}, "poteto"),
        ({}, "ecc"),
        ({"sessions": 1}, "ecc"),
        ({"risk": ["security"]}, "ecc"),
    ])
    def test_each_rule_branch(self, features, expected):
        assert hw_run.choose_school(features)[0] == expected

    def test_risk_adds_a_gate_without_changing_the_school(self):
        school, reason = hw_run.choose_school({"needs_adr": True, "risk": ["security", "money"]})
        assert school == "matt" and reason.endswith("; +гейт security, money")

    def test_first_match_wins(self):
        assert hw_run.choose_school({"uncertain": True, "new_boundary": True})[0] == "matt"

    def test_unknown_risk_is_refused(self):
        with pytest.raises(hw_run.HwRunError):
            hw_run.choose_school({"risk": ["bogus"]})


class TestSchoolInvariants:
    def test_codex_reviews_first_and_roasts_exist(self):
        assert set(hw_run.SCHOOLS) == set(SCHOOLS) and hw_run.DEFAULT_SCHOOL == "ecc"
        for name, entry in hw_run.SCHOOLS.items():
            assert entry["reviewers"][0] == "codex", name
            assert entry["roasts"] >= 1, name
        assert hw_run.SCHOOLS["poteto"]["roasts"] >= 2

    def test_every_school_pins_an_existing_skill_file(self):
        for name in SCHOOLS:
            path, skill_id, sha = hw_run._school_skill(name)
            assert path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == sha, name
            assert skill_id.startswith(f"{name}-mode@"), name


class TestMattDocsGate:
    def _matt_impl(self, plain_env, repo: Path) -> dict:
        fake(plain_env, "pi", _pi_says("ok"))
        return hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=repo,
                               school="matt", timeout_s=30, start_timeout_s=10)

    def test_implementation_without_doc_changes_warns_but_stays_ok(self, plain_env, tmp_path):
        result = self._matt_impl(plain_env, git_repo(tmp_path))
        assert result["status"] == "ok"
        assert "preset_docs_missing" in result["warnings"]

    def test_a_new_adr_file_silences_the_gate(self, plain_env, tmp_path):
        repo = git_repo(tmp_path)
        adr = repo / "docs" / "adr"
        fake(plain_env, "pi",
             f'mkdir -p "{adr}"\nprintf "решение\\n" > "{adr}/0001-выбор.md"\n' + _pi_says("ok"))
        result = hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=repo,
                                 school="matt", timeout_s=30, start_timeout_s=10)
        assert result["status"] == "ok"
        assert "preset_docs_missing" not in result.get("warnings", [])

    def test_doc_dirty_before_launch_and_untouched_still_warns(self, plain_env, tmp_path):
        """Файл, грязный до запуска и нетронутый исполнителем, — не изменение исполнителя (review prev-rev #1)."""
        repo = git_repo(tmp_path)
        adr = repo / "docs" / "adr"
        adr.mkdir(parents=True)
        (adr / "0000-старое.md").write_text("было\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adr"], check=True, capture_output=True)
        (adr / "0000-старое.md").write_text("грязно ещё до запуска\n", encoding="utf-8")
        result = self._matt_impl(plain_env, repo)
        assert result["status"] == "ok"
        assert "preset_docs_missing" in result["warnings"]

    @pytest.mark.parametrize("action", ["restore", "delete"])
    def test_restored_or_deleted_adr_silences_the_gate(self, plain_env, tmp_path, action):
        repo = git_repo(tmp_path)
        adr = repo / "docs" / "adr" / "decision.md"
        adr.parent.mkdir(parents=True)
        adr.write_text("original\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adr"], check=True, capture_output=True)
        if action == "restore":
            adr.write_text("dirty\n", encoding="utf-8")
            command = 'git restore -- docs/adr/decision.md\n'
        else:
            command = 'rm docs/adr/decision.md\n'
        fake(plain_env, "pi", command + _pi_says("ok"))
        result = hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=repo,
                                 school="matt", timeout_s=30, start_timeout_s=10)
        assert result["status"] == "ok"
        assert "preset_docs_missing" not in result.get("warnings", [])

    def test_executor_committed_adr_silences_the_gate(self, plain_env, tmp_path):
        """Закоммиченный исполнителем ADR считается: рабочее дерево чистое, но коммит есть (review prev-rev #2)."""
        repo = git_repo(tmp_path)
        adr = repo / "docs" / "adr"
        fake(plain_env, "pi",
             f'mkdir -p "{adr}"\n'
             f'printf "решение\\n" > "{adr}/0001-коммит.md"\n'
             'git add -A\n'
             'git commit -qm adr\n' + _pi_says("ok"))
        result = hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=repo,
                                 school="matt", timeout_s=30, start_timeout_s=10)
        assert result["status"] == "ok"
        assert "preset_docs_missing" not in result.get("warnings", [])

    def test_other_schools_are_not_checked(self, plain_env, tmp_path):
        fake(plain_env, "pi", _pi_says("ok"))
        for school in ("ecc", "ub", "poteto"):
            result = hw_run.run_task("glm-pi", "hi", task_mode="implementation", workdir=git_repo(tmp_path / school),
                                     school=school, timeout_s=30, start_timeout_s=10)
            assert result["status"] == "ok" and "preset_docs_missing" not in result.get("warnings", []), school


class TestSchoolSurvivesLaunchFailure:
    """Отказ запуска не теряет школу: result.json, status.json и list показывают её (review prev-rev #3)."""

    def test_launch_error_keeps_the_school_everywhere(self, plain_env, monkeypatch, capsys):
        monkeypatch.setenv("PATH", str(plain_env))  # pi отсутствует: отказ запуска
        assert hw_run.main(["task", "--agent", "glm-pi", "--school", "poteto",
                            "--timeout", "10", "hi"]) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["reason"] == "launch_error" and out["school"] == out["preset"] == "poteto"
        job = Path(out["job_dir"])
        assert read(job, "result.json")["school"] == "poteto"
        assert read(job, "status.json")["school"] == "poteto"
        assert hw_run.main(["list"]) == 0
        listed = json.loads(capsys.readouterr().out)["jobs"]
        assert next(e for e in listed if e["job_id"] == job.name)["school"] == "poteto"

    def test_school_survives_the_retry_window_and_a_lost_runner(self, plain_env, monkeypatch, tmp_path):
        """Между попытками повтора status.json живёт и показывает школу; итог повтора и
        квитанция, восстановленная после гибели раннера, — тоже."""
        repo = repo_with_tests(tmp_path)
        state = tmp_path / "turns"
        fake_turns(plain_env, state, [
            _pi_says(REFUSAL), 'git add -A && git commit -qm "fix"\n' + _pi_says("Готово. Коммит сделан.")])
        real_retry, observed = hw_run._retry_prompt, {}

        def inspect_retry(original, answer, cwd):
            job = next(p for p in hw_run.jobs_root().iterdir() if (p / "status.json").exists())
            observed.update(read(job, "status.json"))
            return real_retry(original, answer, cwd)

        monkeypatch.setattr(hw_run, "_retry_prompt", inspect_retry)
        result = hw_run.run_task("glm-pi", "fix the bug", task_mode="implementation", workdir=repo,
                                 school="matt", timeout_s=30, start_timeout_s=10)
        assert result["status"] == "ok" and result["school"] == result["preset"] == "matt"
        assert observed["state"] == "running" and observed["school"] == observed["preset"] == "matt"
        lost = tmp_path / "lost-job"
        lost.mkdir()
        recovered = hw_run._recovered_result(lost, {**observed, "state": "lost"})
        assert recovered["school"] == recovered["preset"] == "matt"
        assert read(Path(result["job_dir"]) / "attempt-1", "result.json")["school"] == "matt"


class TestPresetSuggest:
    def test_text_line_names_school_and_gate(self, capsys):
        assert hw_run.main(["preset-suggest", "--needs-adr", "--risk", "security"]) == 0
        assert capsys.readouterr().out == "matt: нужна спека или ADR; +гейт security\n"

    def test_json_names_the_school_and_keeps_reason_and_gates_apart(self, capsys):
        assert hw_run.main(["preset-suggest", "--uncertain", "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out == {"school": "matt", "preset": "matt",
                       "reason": "требования не до конца ясны", "gates": []}

    def test_sessions_flag_and_empty_features(self, capsys):
        assert hw_run.main(["preset-suggest", "--sessions", "3", "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["school"] == "matt" and "сесси" in out["reason"]
        assert hw_run.main(["preset-suggest"]) == 0
        assert capsys.readouterr().out.startswith("ecc: ")  # иначе — школа по умолчанию, не ub

    def test_unknown_risk_exits_2(self, capsys):
        assert hw_run.main(["preset-suggest", "--risk", "bogus"]) == 2
        assert "security, money" in capsys.readouterr().out
