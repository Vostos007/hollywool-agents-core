"""Квитанция отказа запуска (_launch_failed): причина HwRunError сохраняется в
stderr_tail result.json задания; OSError по-прежнему даёт только тип и errno —
его сообщение несёт пути и значения аргументов (дефект 11.11)."""
import errno
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hw_run  # noqa: E402


def _receipt(exc, tmp_path, monkeypatch):
    """Квитанция отказа: возврат _launch_failed и result.json в каталоге задания."""
    jobs = tmp_path / "jobs"
    monkeypatch.setenv("HW_RUN_JOBS", str(jobs))
    job = jobs / "job-20260101T000001-aaaaaa"
    # Каждая папка создаётся сама с 0700: при umask 022 (как в CI) parents=True дал бы 0755,
    # и private_directory отказал бы молча под suppress(OSError).
    jobs.mkdir(mode=0o700)
    job.mkdir(mode=0o700)
    result = hw_run._launch_failed(
        job, job_id=job.name, agent_id="glm-pi", effort=None, started=0.0,
        exc=exc, task_id=None, owner=None,
    )
    receipt = json.loads((job / "result.json").read_text(encoding="utf-8"))
    return result, receipt


def test_hwrun_error_reason_is_kept_in_stderr_tail(tmp_path, monkeypatch):
    text = "review refused (confinement: refused): не удалось проверить /x: 13"
    result, receipt = _receipt(hw_run.HwRunError(text), tmp_path, monkeypatch)
    assert text in receipt["stderr_tail"]
    assert receipt["stderr_tail"] == result["stderr_tail"]
    assert receipt["status"] == "failed" and receipt["reason"] == "launch_error"


def test_oserror_stderr_tail_stays_type_and_errno_only(tmp_path, monkeypatch):
    result, receipt = _receipt(OSError(errno.EACCES, "secret /path"), tmp_path, monkeypatch)
    # OSError(errno.EACCES, ...) — Python даёт подкласс PermissionError: имя типа + errno,
    # сообщение не попадает; это закрепление текущего поведения (правка его не трогает).
    assert receipt["stderr_tail"] == "PermissionError EACCES"
    assert "secret" not in json.dumps(receipt) and "/path" not in receipt["stderr_tail"]


def test_hwrun_error_stderr_tail_is_capped_to_last_300_chars(tmp_path, monkeypatch):
    # Слова через пробел: сплошной длинный ряд символов чистка секретов скрывает целиком.
    message = "отказ " * 165 + "TAIL-END"
    assert len(message) == 998
    result, receipt = _receipt(hw_run.HwRunError(message), tmp_path, monkeypatch)
    assert len(receipt["stderr_tail"]) <= 300
    assert receipt["stderr_tail"] == message[-300:]


def test_hwrun_error_stderr_tail_scrubs_secret_values(tmp_path, monkeypatch):
    fake = "".join(["gh", "p_"]) + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab"  # без литерала для no_secrets
    result, receipt = _receipt(hw_run.HwRunError(f"model registry unusable: token {fake}"), tmp_path, monkeypatch)
    assert fake not in json.dumps(receipt, ensure_ascii=False)
    assert fake not in json.dumps(result, ensure_ascii=False)
    assert "[скрыто]" in receipt["stderr_tail"]


def test_hwrun_error_scrubs_before_cutting_secret_on_the_boundary(tmp_path, monkeypatch):
    # Секрет лежит на границе последних 300 знаков: обрезка до чистки оставила бы его
    # хвост без префикса, и шаблон чистки его бы уже не узнал. Порядок: чистка, потом обрезка.
    fake = "".join(["gh", "p_"]) + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab"  # без литерала для no_secrets
    message = "слово " * 60 + fake + " " + "конец " * 46
    assert fake[:4] not in message[-300:] and fake[-16:] in message[-300:]
    result, receipt = _receipt(hw_run.HwRunError(message), tmp_path, monkeypatch)
    assert fake[-16:] not in receipt["stderr_tail"]
    assert fake[-16:] not in json.dumps(result, ensure_ascii=False)
