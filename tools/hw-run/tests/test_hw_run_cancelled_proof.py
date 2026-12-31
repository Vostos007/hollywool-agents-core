"""Отменённое задание с работавшим агентом сохраняет доказательство автора (#978).

`hw-run cancel` на задании-правке с коммитами раньше оставлял result.json без runtime_proof,
и hw_review_runtime.authors() отказывал («native author model unavailable»). Теперь финал
failed/cancelled собирает доказательство из собственного сохранившегося stdout задания тем же
парсером, что и живой разбор; ничего не наблюдено — доказательство пустое, отказ остаётся
(fail closed). Плюс разовый пересбор: `hw-run result JOB --recollect-proof`. Фейки как в
test_hw_run; часы не мокаются — тесты от реального времени не зависят.
"""

import contextlib
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
import hw_review_runtime  # noqa: E402
from test_hw_run import _pi_says, env, fake, plain_env, read  # noqa: E402, F401

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def real_registry(monkeypatch):
    """Канонический реестр репозитория: у glm-5.3-flash есть семейство и вендор. С
    синтетическим остовом authors() отказал бы ещё до доказательства («unrecognized author»)."""
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))


def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True, capture_output=True)
    (repo / "f.txt").write_text("seed\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "seed"], check=True, capture_output=True)
    return repo


def run_in_background(func) -> tuple[dict, threading.Thread]:
    box: dict = {}
    worker = threading.Thread(target=lambda: box.update(r=func()), daemon=True)
    worker.start()
    return box, worker


def pi_turn(model_line: str, tail: str = "sleep 30") -> str:
    """Тело фейкового pi: строка с ходом модели и хвост (по умолчанию — висим до отмены)."""
    return model_line.strip() + "\n" + tail + "\n"


def cancel_when_listed(settle_s: float = 3.0) -> Path:
    """Дождаться появления задания, дать агенту дописать ход и отменить: имитация
    `hw-run cancel` координатора."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not hw_run.list_jobs():
        time.sleep(0.05)
    job = hw_run.jobs_root() / hw_run.list_jobs()[0]["job_id"]
    time.sleep(settle_s)
    hw_run.cancel_job(job)
    return job


class TestCancelledProof:
    def test_cancelled_job_with_native_output_keeps_author_proof(self, env, real_registry, tmp_path):
        """Отмена задания, агент которого успел отработать: в квитанции наблюдённая модель,
        authors() принимает задание как задание-автор."""
        fake(env, "pi", pi_turn(_pi_says("Готово.")))
        repo = git_repo(tmp_path)
        box, worker = run_in_background(lambda: hw_run.run_task(
            "glm-pi", "fix", task_mode="implementation", workdir=repo, timeout_s=30, start_timeout_s=5))
        job = cancel_when_listed()
        worker.join(timeout=30)
        result = box["r"]
        assert result["reason"] == "cancelled" and result["status"] == "failed"
        assert read(job, "status.json")["state"] == "cancelled"
        proof = result["runtime_proof"]
        assert proof["observed_models"] == ["glm-5.3-flash"]
        assert proof["observed_model"] == "glm-5.3-flash"
        assert proof["proof_source"] == "retained_stdout"
        assert read(job, "result.json")["runtime_proof"] == proof
        record = hw_review_runtime.authors([job.name])[0]
        assert record["job_id"] == job.name and record["head_end"] == result["head_end"]
        assert record["families"] == ["glm"] and record["risks"] == []
        saved = read(job, "result.json")
        assert record["uncommitted_at"] == int(read(job, "status.json")["finished_at"])  # коммита не делало (#1256, #1258)
        (job / "result.json").write_text(json.dumps({**saved, "head_start": "a" * 40}), encoding="utf-8")
        assert hw_review_runtime.authors([job.name])[0]["uncommitted_at"] is None

    def test_cancelled_before_native_start_keeps_proof_empty_and_authors_refuse(self, env, real_registry, tmp_path):
        """Отмена до старта агента (в stdout нет ни одного хода модели): доказательство
        пустое, authors() отказывает — fail closed."""
        fake(env, "pi", "echo '{\"type\":\"session\",\"id\":\"s1\"}'\nsleep 30\n")
        repo = git_repo(tmp_path)
        box, worker = run_in_background(lambda: hw_run.run_task(
            "glm-pi", "hi", task_mode="implementation", workdir=repo, timeout_s=30, start_timeout_s=5))
        job = cancel_when_listed()
        worker.join(timeout=30)
        result = box["r"]
        assert result["reason"] == "cancelled"
        assert "runtime_proof" not in result
        assert "runtime_proof" not in read(job, "result.json")
        with pytest.raises(ValueError):
            hw_review_runtime.authors([job.name])

    def test_failed_after_agent_ran_collects_proof(self, env, real_registry):
        """Провал после работы агента (ход оборван stopReason aborted) — доказательство
        собирается тем же сборщиком: «failed после реально работавшего агента» идёт так же."""
        turn = (_pi_says("Готово.").strip()
                + '\necho \'{"type":"message_end","message":{"role":"assistant",'
                  '"model":"glm-5.3-flash","content":[],"stopReason":"aborted"}}\'')
        fake(env, "pi", pi_turn(turn, tail=""))
        result = hw_run.run_task("glm-pi", "hi", timeout_s=20, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "stop_aborted"
        assert result["runtime_proof"]["observed_models"] == ["glm-5.3-flash"]

    def test_plan_only_evidence_is_never_proof(self, env, real_registry, tmp_path):
        """Только план (stdout называет модель вне полей хода) доказательством не служит:
        пустое доказательство, authors() отказывает."""
        fake(env, "pi", "echo 'request: glm-5.3-flash (planned model)'\nsleep 30\n")
        repo = git_repo(tmp_path)
        box, worker = run_in_background(lambda: hw_run.run_task(
            "glm-pi", "hi", task_mode="implementation", workdir=repo, timeout_s=30, start_timeout_s=5))
        job = cancel_when_listed()
        worker.join(timeout=30)
        assert box["r"]["reason"] == "cancelled"
        assert "runtime_proof" not in box["r"]
        with pytest.raises(ValueError):
            hw_review_runtime.authors([job.name])

    def test_tampered_proof_shapes_are_refused_by_authors(self, env, real_registry, tmp_path):
        """Битые формы доказательства в квитанции authors() не проводит: строка вместо списка,
        не-строки в списке, чужой тип observed_model, пустой proof."""
        fake(env, "pi", pi_turn(_pi_says("Готово.")))
        repo = git_repo(tmp_path)
        box, worker = run_in_background(lambda: hw_run.run_task(
            "glm-pi", "fix", task_mode="implementation", workdir=repo, timeout_s=30, start_timeout_s=5))
        job = cancel_when_listed()
        worker.join(timeout=30)
        assert box["r"]["reason"] == "cancelled"
        receipt = read(job, "result.json")
        assert receipt["runtime_proof"]["observed_models"] == ["glm-5.3-flash"]
        for tampered in (
                {"observed_models": "glm-5.3-flash"},
                {"observed_models": ["glm-5.3-flash", 7]},
                {"observed_model": {"model": "glm-5.3-flash"}},
                {}):
            (job / "result.json").write_text(json.dumps({**receipt, "runtime_proof": tampered}), encoding="utf-8")
            with pytest.raises(ValueError):
                hw_review_runtime.authors([job.name])

    def test_big_stdout_still_yields_proof(self, env, real_registry, tmp_path):
        """Журнал крупнее обычного образца (50 МБ) не теряет доказательство: строки длиннее
        1 МБ пропускаются, ходы модели читаются (#978: живой случай с stdout 77 МБ)."""
        pad = "x" * (2 * 1024 * 1024)
        fake(env, "pi", "echo '" + pad + "'\n" + pi_turn(_pi_says("Готово.")))
        repo = git_repo(tmp_path)
        box, worker = run_in_background(lambda: hw_run.run_task(
            "glm-pi", "fix", task_mode="implementation", workdir=repo, timeout_s=30, start_timeout_s=5))
        job = cancel_when_listed()
        worker.join(timeout=30)
        assert box["r"]["reason"] == "cancelled"
        assert box["r"]["runtime_proof"]["observed_models"] == ["glm-5.3-flash"]


class TestRecollectProof:
    def _cancelled_job(self, env, tmp_path) -> Path:
        """Отменённое задание-правка с работавшим агентом в виде ДО правки (#978): квитанция
        без runtime_proof — как у заданий, отменённых старым раннером (живой случай
        реальный сбой). Правку имитирует вычёркивание доказательства из итога."""
        fake(env, "pi", pi_turn(_pi_says("Готово.")))
        repo = git_repo(tmp_path)
        box, worker = run_in_background(lambda: hw_run.run_task(
            "glm-pi", "fix", task_mode="implementation", workdir=repo, timeout_s=30, start_timeout_s=5))
        job = cancel_when_listed()
        worker.join(timeout=30)
        assert box["r"]["reason"] == "cancelled"
        receipt = read(job, "result.json")
        receipt.pop("runtime_proof", None)
        (job / "result.json").write_text(json.dumps(receipt), encoding="utf-8")
        return job

    def test_recollect_collects_proof_from_retained_stdout(self, env, real_registry, tmp_path, capsys, monkeypatch):
        """Разовый пересбор собирает наблюдённые модели из сохранившегося stdout и записывает
        пометку recollected; hw-review после пересбора принимает; повторный пересбор отказ."""
        job = self._cancelled_job(env, tmp_path)
        written = []
        monkeypatch.setattr(hw_run.hw_events, "append_event", lambda result: written.append(result) or True)
        assert hw_run.main(["result", job.name, "--recollect-proof"]) == 1  # задание failed — код 1
        assert written == []  # итоговое событие уже есть: второе посчитало бы задание дважды (#982)
        out = json.loads(capsys.readouterr().out)
        proof = out["runtime_proof"]
        assert proof["observed_models"] == ["glm-5.3-flash"] and proof["recollected"] is True
        assert read(job, "result.json")["runtime_proof"] == proof
        assert read(job, "status.json")["state"] == "cancelled"  # статус задания не меняется
        assert hw_review_runtime.authors([job.name])[0]["job_id"] == job.name
        assert hw_run.main(["result", job.name, "--recollect-proof"]) == 2  # доказательство уже есть
        assert "refused" in capsys.readouterr().out

    def test_recollect_refuses_without_observations(self, env, real_registry, tmp_path, capsys):
        """Нет наблюдений в stdout — пересбор отказывает и ничего не пишет (fail closed)."""
        fake(env, "pi", "echo '{\"type\":\"session\",\"id\":\"s1\"}'\nsleep 30\n")
        box, worker = run_in_background(lambda: hw_run.run_task(
            "glm-pi", "hi", timeout_s=30, start_timeout_s=5))
        job = cancel_when_listed()
        worker.join(timeout=30)
        before = read(job, "result.json")
        assert hw_run.main(["result", job.name, "--recollect-proof"]) == 2
        assert "refused" in capsys.readouterr().out
        assert read(job, "result.json") == before

    def test_recollect_refuses_a_running_job(self, env, real_registry, tmp_path, capsys, monkeypatch):
        """Идущее задание пересбор не трогает: только терминальный failed."""
        job = self._cancelled_job(env, tmp_path)
        monkeypatch.setattr(hw_run, "job_lock", lambda _: contextlib.nullcontext())
        (job / "status.json").write_text(json.dumps({"state": "running"}), encoding="utf-8")
        assert hw_run.main(["result", job.name, "--recollect-proof"]) == 2
        assert "refused" in capsys.readouterr().out
