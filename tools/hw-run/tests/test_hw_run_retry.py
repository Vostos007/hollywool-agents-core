"""Автоповтор живёт в той же рабочей папке, что и попытка 1 (#755, остаток #741).

Алиас-симлинк рабочей папки резолвится один раз на входе задания; повтор получает
уже резолвнутый путь, поэтому переправленная между попытками ссылка не уводит
повтор в другую папку (квитанция request.json и запуск остаются в одной папке).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
from test_hw_run import plain_env  # noqa: E402, F401


def _first_attempt_result(job: Path, workdir: Path) -> dict:
    return {"status": "failed", "reason": "premature_finish", "job_dir": str(job),
            "workdir": str(workdir), "task_type": "fix", "mode": "implementation",
            "agent": "glm-pi", "model_key": None, "elapsed_s": 1.0, "answer": "",
            "started_at": 1.0}


def test_retry_receives_the_resolved_workdir_not_the_alias(plain_env, tmp_path, monkeypatch):
    """Повтор (#755): _run_task резолвит workdir один раз на входе, и обе попытки получают
    резолвнутый путь. Кодекс-факт PR #751: повтор получал исходный алиас, и ссылка,
    переправленная между попытками, меняла папку повтора при старом request.json."""
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(first)
    job = tmp_path / "job"
    job.mkdir()
    calls: list[Path] = []

    def stub_once(agent_id, prompt, **kwargs):
        calls.append(Path(kwargs["workdir"]).resolve())
        if len(calls) == 1:
            second.mkdir()
            alias.unlink()
            alias.symlink_to(second)  # ссылка переправлена между попытками
            return _first_attempt_result(job, first)
        return {"status": "ok", "reason": None, "job_dir": str(job), "workdir": str(first)}

    monkeypatch.setattr(hw_run, "_run_task_once", stub_once)
    result = hw_run._run_task("glm-pi", "TASK", workdir=alias, timeout_s=30)
    assert result["status"] == "ok"
    assert calls == [first, first]  # обе попытки — в папке попытки 1, алиас повторно не резолвится
