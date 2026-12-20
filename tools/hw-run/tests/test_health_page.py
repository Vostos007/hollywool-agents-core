"""Страница здоровья агентной системы (health_page, задача TruthSource #192).

Только внешнее поведение: argv `hw-run health …` → код выхода, stdout и файлы
(index.html, health.json). Настоящие карточка Orca и сеть не вызываются: долг
заметок и карточка — подставные скрипты, протоколирующие вызовы; ~/.claude и
XDG_STATE_HOME — временные. Все имена вымышленные.
"""

import contextlib
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import health_page  # noqa: E402
import hw_duties  # noqa: E402
import hw_run  # noqa: E402

REPOS = "repo-a,repo-b,repo-c"


def now_iso(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat(timespec="seconds")


def state_home() -> Path:
    return Path(os.environ["XDG_STATE_HOME"])


def write_state_json(relpath: str, record: dict) -> Path:
    path = state_home() / "hw-run" / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def review_record(**over) -> dict:
    base = {
        "measured_at": now_iso(), "verdicts": 99,
        "return_share": 0.74, "blocking_share_of_returns": 0.12, "copies_3plus": 26,
        "median_returns_per_copy": 1.5, "post_merge_breaks": 2,
        "alert": None,
    }
    base.update(over)
    return base


def gbrain_record(**over) -> dict:
    base = {"time": now_iso(), "page_count": {"before": 3591, "after": 3591},
            "missing_embeddings": 5408}
    base.update(over)
    return base


@pytest.fixture
def home(tmp_path) -> Path:
    """~/.claude для теста: одна папка памяти над пределом, одна под ним; журнал наблюдений."""
    root = tmp_path / "home"
    big = root / ".claude" / "projects" / "-proj-big" / "memory"
    big.mkdir(parents=True)
    (big / "MEMORY.md").write_text(
        "\n".join(f"- [ ] заметка {i}" for i in range(62)) + "\n", encoding="utf-8")
    small = root / ".claude" / "projects" / "-proj-small" / "memory"
    small.mkdir(parents=True)
    (small / "MEMORY.md").write_text("- [x] одна\n- [ ] две\n", encoding="utf-8")
    log = root / ".claude" / "skill-observations" / "observation-log"
    log.mkdir(parents=True)
    (log / "a.md").write_text("запись\n", encoding="utf-8")
    (log / "b.md").write_text("запись\n", encoding="utf-8")
    (log / "c.txt").write_text("не md\n", encoding="utf-8")
    return root


def script(tmp_path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


LOG_LINE = "printf '%s\\n' \"$*\" >> \"$0.log\"\n"


def notes_ok(tmp_path) -> str:
    return script(tmp_path, "notes.sh", LOG_LINE + "echo '{\"open\": 3, \"issue\": 42}'\n")


def notes_value(tmp_path, value: int) -> str:
    """Подставной notes_debt count: у каждого репозитория открытое = value."""
    return script(tmp_path, f"notes-{value}.sh", LOG_LINE + f"echo '{{\"open\": {value}, \"issue\": 7}}'\n")


def notes_partial(tmp_path) -> str:
    """repo-b отвечает кодом 1, repo-c — не-числом, repo-a — числом."""
    body = LOG_LINE + '''case "$*" in
  *repo-b*) exit 1;;
  *repo-c*) echo '{"open": "3"}';;
  *) echo '{"open": 7, "issue": 5}'
esac
'''
    return script(tmp_path, "notes.sh", body)


def pyscript(tmp_path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def card_ok(tmp_path) -> str:
    """Подставное «orca worktree set»: пишет argv в лог, а текст — в хранилище карточки,
    которое читает card_show (как настоящая карточка после записи)."""
    data = tmp_path / "card-show.json"
    return pyscript(tmp_path, "card.sh", f"""import json, sys
open(sys.argv[0] + ".log", "a", encoding="utf-8").write(" ".join(sys.argv[1:]) + "\\n")
comment = sys.argv[-1]  # card_argv: текст — последний аргумент
open({str(data)!r}, "w", encoding="utf-8").write(json.dumps({{"result": {{"worktree": {{"comment": comment}}}}}}))
""")


def card_show(tmp_path, comment="") -> str:
    """Подставное «orca worktree show --json»: отдаёт комментарий карточки."""
    data = tmp_path / "card-show.json"
    data.write_text(json.dumps({"result": {"worktree": {"comment": comment}}}), encoding="utf-8")
    return script(tmp_path, "card-show.sh", f"cat '{data}'\n")


def card_fail(tmp_path) -> str:
    return script(tmp_path, "card.sh", LOG_LINE + "exit 1\n")


def write_registry(tmp_path, duties, accumulators=None) -> Path:
    path = tmp_path / "duties.yaml"
    doc = {"sink": {"cmd": ["true"]}, "duties": duties}
    if accumulators is not None:
        doc["accumulators"] = accumulators
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    return path


def notes_debt_accumulator(consumer="reader") -> dict:
    return {"name": "notes-debt", "where": "задачи GitHub с меткой review-notes-debt",
            "limit": {"max_open": 40}, "consumer": consumer}


def run_health(tmp_path, home, notes_cmd, card_argv=("--no-card",),
               registry_duties=("alpha-late",), settled=(), accumulators=None) -> tuple[int, str]:
    """argv → (код, stderr). Реестр — временный; дела из settled получают свежий успех,
    остальные без состояния → тревога overdue."""
    duties = [{"name": name, "every": "1d", "command": ["true"]} for name in registry_duties]
    registry = write_registry(tmp_path, duties, accumulators=accumulators)
    now = datetime.now(timezone.utc).timestamp()
    ok_state = {"last_started": now, "last_finished": now, "last_rc": 0, "last_timeout": False,
                "last_ok": True, "last_success": now}
    for name in settled:
        path = state_home() / "hw-run" / "duties" / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(ok_state), encoding="utf-8")
    argv = ["health", "--registry", str(registry), "--notes-cmd", notes_cmd,
            "--repos", REPOS, "--home", str(home), *card_argv]
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = hw_run.main(argv)
    return code, err.getvalue()


def health_json() -> dict:
    return json.loads((state_home() / "hw-run" / "health" / "health.json").read_text(encoding="utf-8"))


def index_html() -> str:
    return (state_home() / "hw-run" / "health" / "index.html").read_text(encoding="utf-8")


def source_by_key(report: dict, key: str) -> dict:
    return next(s for s in report["sources"] if s["key"] == key)


def test_full_run(capfd, tmp_path, home):
    """Все источники есть: дайджест и HTML с цифрами, карточка вызвана с дайджестом без --unread."""
    write_state_json("review-measure/last.json", review_record(alert="поломок 2 против 0"))
    write_state_json("gbrain-maintain/last.json", gbrain_record())
    write_scores_lines([{"ts": datetime.now(timezone.utc).timestamp(), "kind": "run",
                          "agent": "quiet-agent", "status": "ok"}])
    card = card_ok(tmp_path)
    code, err = run_health(tmp_path, home, notes_ok(tmp_path), card_argv=("--card-cmd", card, "--card-show-cmd", card_show(tmp_path)),
                           registry_duties=("quiet-duty",), settled=("quiet-duty",))
    assert code == 0, err
    out = capfd.readouterr().out
    index = state_home() / "hw-run" / "health" / "index.html"
    assert out.startswith("Здоровье агентов на ") and "Paris" in out.splitlines()[0]
    for fragment in ("доля возвратов 74%", "блокирующие среди них 12%",
                     "копий с 3+ возвратами 26", "медиана возвратов на копию 1.5",
                     "поломок после слияния 2", "тревога: поломок 2 против 0",
                     "repo-a — 3", "repo-b — 3", "repo-c — 3",
                     "тревог нет",
                     "папок памяти 2, над пределом 60 строк 1, самая большая 62",
                     "журнал наблюдений: 2 файлов",
                     "страниц 3591, без эмбеддингов 5408"):
        assert fragment in out, fragment
    assert "нет данных" not in out
    assert len(out.rstrip("\n")) <= 1500
    assert f"подробно: {index}" in out
    assert index.is_file() and "<table>" in index.read_text(encoding="utf-8")

    report = health_json()
    assert len(report["sources"]) == 6
    assert all(s["status"] == "ok" for s in report["sources"])
    assert source_by_key(report, "review")["fields"]["copies_3plus"] == 26

    log = Path(card + ".log").read_text(encoding="utf-8")
    assert report["digest"] in log
    assert "--unread" not in log


def test_review_missing_is_nodata_not_zero(capfd, tmp_path, home):
    """Файла замера нет: «нет данных», а не 0% (критерий задачи)."""
    write_state_json("gbrain-maintain/last.json", gbrain_record())
    code, err = run_health(tmp_path, home, notes_ok(tmp_path))
    assert code == 0, err
    out = capfd.readouterr().out
    assert "Возвраты ревью: нет данных (last.json: файла нет)" in out
    assert "0%" not in out
    assert source_by_key(health_json(), "review")["status"] == "nodata"


def test_notes_partial_failure(capfd, tmp_path, home):
    """Сбой одного репозитория — «нет данных» у него, числа у других."""
    write_state_json("review-measure/last.json", review_record())
    code, err = run_health(tmp_path, home, notes_partial(tmp_path))
    assert code == 0, err
    out = capfd.readouterr().out
    assert "repo-a — 7" in out
    assert "repo-b — нет данных (код 1)" in out
    assert "repo-c — нет данных (нет числа open)" in out
    notes = source_by_key(health_json(), "notes")
    assert notes["reason"] == "не ответили: repo-b, repo-c"
    assert notes["fields"]["repo-b"] == {"open": None, "issue": None, "error": "код 1"}
    assert notes["fields"]["repo-a"]["open"] == 7


def test_gbrain_stale(capfd, tmp_path, home):
    """gbrain старше 8 дней: значение остаётся, статус «устарело»."""
    write_state_json("gbrain-maintain/last.json", gbrain_record(time=now_iso(days=-9)))
    write_state_json("review-measure/last.json", review_record())
    code, err = run_health(tmp_path, home, notes_ok(tmp_path))
    assert code == 0, err
    out = capfd.readouterr().out
    assert "страниц 3591, без эмбеддингов 5408" in out
    assert "устарело с" in out
    assert source_by_key(health_json(), "gbrain")["status"] == "stale"
    assert source_by_key(health_json(), "review")["status"] == "ok"


def test_html_escapes_script(capfd, tmp_path, home):
    """`<script>` из данных (поле alert замера) не попадает в HTML неотэкранированным."""
    write_state_json("review-measure/last.json",
                     review_record(alert='<script>alert("x")</script>'))
    code, err = run_health(tmp_path, home, notes_ok(tmp_path))
    assert code == 0, err
    page = index_html()
    assert "<script>" not in page
    assert "&lt;script&gt;" in page


def test_digest_cap_and_pointer_kept(capfd, tmp_path, home):
    """Длинное значение срезается; потолок 1500 держится, указатель на страницу остаётся."""
    long_alert = "Т" * 500
    write_state_json("review-measure/last.json", review_record(alert=long_alert))
    code, err = run_health(tmp_path, home, notes_ok(tmp_path))
    assert code == 0, err
    out = capfd.readouterr().out.rstrip("\n")
    assert len(out) <= 1500
    index = state_home() / "hw-run" / "health" / "index.html"
    assert out.endswith(f"подробно: {index}")
    assert long_alert not in out  # длинная строка срезана, не прошла целиком


def test_no_card_skips_card(capfd, tmp_path, home):
    """--no-card: команда карточки не вызывается вовсе."""
    card = card_ok(tmp_path)
    code, err = run_health(tmp_path, home, notes_ok(tmp_path), card_argv=("--no-card",))
    assert code == 0, err
    assert not Path(card + ".log").exists()
    assert health_json()["card"] == {"attempted": False, "ok": True, "error": None}


def test_card_failure_rc1_files_written(capfd, tmp_path, home):
    """Карточка отказала: код 1, но HTML и health.json уже записаны с данными."""
    write_state_json("review-measure/last.json", review_record())
    card = card_fail(tmp_path)
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--card-cmd", card, "--card-show-cmd", card_show(tmp_path)))
    assert code == 1, err
    assert "код 1" in err  # причина сбоя карточки видна в stderr
    assert "<table>" in index_html()
    report = health_json()
    assert report["card"] == {"attempted": True, "ok": False, "error": "код 1"}
    assert len(report["sources"]) == 6  # данные на месте


def test_card_failure_reason_keeps_stderr_tail(capfd, tmp_path, home):
    """Сбой записи карточки: причина несёт код возврата и хвост stderr команды —
    последнюю непустую строку, без секретов, обрезанную, а не только код (#639)."""
    write_state_json("review-measure/last.json", review_record())
    card = script(tmp_path, "card-fail-msg.sh",
                  LOG_LINE + "echo 'лишняя строка stderr' >&2\n"
                             "echo 'orca: карточка занята, TOKEN=zzz' >&2\nexit 7\n")
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--card-cmd", card, "--card-show-cmd", card_show(tmp_path)))
    assert code == 1, err
    assert "карточка не принята: код 7, orca: карточка занята, [скрыто]" in err
    assert "zzz" not in err            # значение секретного присваивания не утекло
    assert "лишняя строка" not in err  # в причину идёт только последняя непустая строка
    assert health_json()["card"]["error"] == "код 7, orca: карточка занята, [скрыто]"
    long_card = pyscript(tmp_path, "card-fail-long.sh",
                         "import sys\nsys.stderr.write('у' * 400 + '\\n')\nsys.exit(7)\n")
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--card-cmd", long_card, "--card-show-cmd", card_show(tmp_path)))
    assert code == 1, err
    assert health_json()["card"]["error"] == "код 7, " + "у" * 120  # хвост обрезан


def test_registry_source_lists_overdue(capfd, tmp_path, home):
    """Дело реестра без состояния — тревога overdue, имя в дайджесте."""
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           registry_duties=("alpha-late", "beta-fine"), settled=("beta-fine",))
    assert code == 0, err
    out = capfd.readouterr().out
    assert "дел с тревогами 1: alpha-late" in out
    assert source_by_key(health_json(), "registry")["fields"]["duties_with_alerts"] == ["alpha-late"]


def test_real_registry_accepts_health_page():
    """Реестр чекаута с делом health-page проходит load_registry (только чтение)."""
    registry = hw_duties.load_registry()
    duty = next(d for d in registry["duties"] if d["name"] == "health-page")
    assert duty["every_s"] == 86400
    assert duty["command"] == ["python3", "tools/hw-run/hw_run.py", "health"]
    assert duty["expect_rc"] == 0
    assert duty["prod"] is False
    assert duty["timeout_s"] == 300.0
    assert duty["limit"] is None and duty["consumer"] is None


def test_registry_error_is_nodata(capfd, tmp_path, home):
    """Битый реестр — источник «нет данных», остальные источники не теряются."""
    broken = tmp_path / "broken.yaml"
    broken.write_text("duties: {не список}\n", encoding="utf-8")
    argv = ["health", "--registry", str(broken), "--notes-cmd", notes_ok(tmp_path),
            "--repos", REPOS, "--home", str(home), "--no-card"]
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = hw_run.main(argv)
    assert code == 0, err
    out = capfd.readouterr().out
    assert "Реестр дел: нет данных (" in out
    assert "repo-a — 3" in out


HEALTH_BEGIN = "▼ сводка здоровья (hw-run health)"
HEALTH_END = "▲ конец сводки"


def test_card_keeps_foreign_text_and_replaces_own_section(capfd, tmp_path, home):
    """Чужой текст карточки сохраняется, старая сводка заменяется, а не копится (находка Codex)."""
    write_state_json("review-measure/last.json", review_record())
    old = f"заметка владельца\n{HEALTH_BEGIN}\nстарая сводка\n{HEALTH_END}\nхвост другого автора"
    card = card_ok(tmp_path)
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--card-cmd", card, "--card-show-cmd", card_show(tmp_path, old)))
    assert code == 0, err
    log = Path(card + ".log").read_text(encoding="utf-8")
    assert "заметка владельца" in log and "хвост другого автора" in log
    assert "старая сводка" not in log
    assert log.count(HEALTH_BEGIN) == 1 and health_json()["digest"] in log


def test_card_unreadable_does_not_write(capfd, tmp_path, home):
    """Комментарий карточки не прочитан: не пишем вслепую, код 1."""
    card = card_ok(tmp_path)
    show = script(tmp_path, "show-bad.sh", "exit 3\n")
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--card-cmd", card, "--card-show-cmd", show))
    assert code == 1
    assert not Path(card + ".log").exists()
    assert "чтение карточки: код 3" in err


def test_card_overflow_does_not_cut_foreign_text(capfd, tmp_path, home):
    """Чужой текст плюс сводка больше 4000 знаков: не пишем, код 1."""
    card = card_ok(tmp_path)
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--card-cmd", card, "--card-show-cmd", card_show(tmp_path, "Ж" * 3900)))
    assert code == 1
    assert not Path(card + ".log").exists()
    assert "> 4000" in err


def test_notes_over_limit_marks_and_alerts(capfd, tmp_path, home):
    """Открытых 41 при max_open 40 из накопителя notes-debt: пометка «над пределом 40»
    и статус источника alert."""
    code, err = run_health(tmp_path, home, notes_value(tmp_path, 41),
                           registry_duties=("reader",), settled=("reader",),
                           accumulators=[notes_debt_accumulator()])
    assert code == 0, err
    out = capfd.readouterr().out
    assert "repo-a — 41, над пределом 40" in out
    assert source_by_key(health_json(), "notes")["status"] == "alert"


def test_notes_at_limit_no_mark(capfd, tmp_path, home):
    """Ровно 40 открытых при пределе 40 — без пометки, статус прежний."""
    code, err = run_health(tmp_path, home, notes_value(tmp_path, 40),
                           registry_duties=("reader",), settled=("reader",),
                           accumulators=[notes_debt_accumulator()])
    assert code == 0, err
    out = capfd.readouterr().out
    assert "repo-a — 40" in out and "над пределом 40" not in out
    assert source_by_key(health_json(), "notes")["status"] == "ok"


def test_notes_registry_unreadable_keeps_lines_reason_names_cause(capfd, tmp_path, home):
    """Реестр не читается: прежние строки без предела, причина — в reason."""
    write_state_json("gbrain-maintain/last.json", gbrain_record())
    broken = tmp_path / "broken-notes.yaml"
    broken.write_text("duties: {не список}\n", encoding="utf-8")
    argv = ["health", "--registry", str(broken), "--notes-cmd", notes_value(tmp_path, 41),
            "--repos", REPOS, "--home", str(home), "--no-card"]
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = hw_run.main(argv)
    assert code == 0, err
    out = capfd.readouterr().out
    assert "repo-a — 41" in out and "над пределом 41" not in out
    notes = source_by_key(health_json(), "notes")
    assert notes["status"] == "ok"
    assert "реестр не читается" in notes["reason"]
    assert source_by_key(health_json(), "registry")["status"] == "nodata"


def test_notes_without_issue_is_not_zero(capfd, tmp_path, home):
    """Задачи долга нет ({"open": 0, "issue": null}) — не «0 открытых»."""
    notes = script(tmp_path, "notes0.sh", "echo '{\"open\": 0, \"issue\": null}'\n")
    code, err = run_health(tmp_path, home, notes)
    assert code == 0, err
    out = capfd.readouterr().out
    assert "repo-a — задачи долга нет" in out
    assert "repo-a — 0" not in out
    assert source_by_key(health_json(), "notes")["fields"]["repo-a"]["open"] is None


def test_review_zero_verdicts_is_nodata(capfd, tmp_path, home):
    """Вердиктов в окне нет: не «копий 0» и не «0%»."""
    write_state_json("review-measure/last.json",
                     review_record(verdicts=0, return_share=None, copies_3plus=0))
    code, err = run_health(tmp_path, home, notes_ok(tmp_path))
    assert code == 0, err
    out = capfd.readouterr().out
    assert "вердиктов в окне нет" in out
    assert "копий с 3+ возвратами 0" not in out and "0%" not in out
    assert source_by_key(health_json(), "review")["status"] == "nodata"


def test_review_zero_verdicts_old_measure_is_stale(capfd, tmp_path, home):
    """Ноль вердиктов при старом замере — «устарело»: остановившийся сбор должен быть
    виден; строка «вердиктов в окне нет» остаётся (#639, заметка к #839)."""
    write_state_json("review-measure/last.json",
                     review_record(verdicts=0, return_share=None, copies_3plus=0,
                                   measured_at=now_iso(days=-30)))
    code, err = run_health(tmp_path, home, notes_ok(tmp_path))
    assert code == 0, err
    out = capfd.readouterr().out
    assert "вердиктов в окне нет" in out
    assert "устарело с" in out
    assert source_by_key(health_json(), "review")["status"] == "stale"
    write_state_json("review-measure/last.json",
                     review_record(measured_at=now_iso(days=-30)))
    code, err = run_health(tmp_path, home, notes_ok(tmp_path))
    assert code == 0, err
    out = capfd.readouterr().out
    assert "устарело с" in out
    assert source_by_key(health_json(), "review")["status"] == "stale"


def test_memory_empty_is_nodata(capfd, tmp_path):
    """Нет ни одного MEMORY.md и журнал пуст — «нет данных», а не порядок."""
    root = tmp_path / "empty-home"
    (root / ".claude" / "skill-observations" / "observation-log").mkdir(parents=True)
    code, err = run_health(tmp_path, root, notes_ok(tmp_path))
    assert code == 0, err
    assert source_by_key(health_json(), "memory")["status"] == "nodata"


def test_review_not_utf8_is_nodata(capfd, tmp_path, home):
    """Битый last.json (не UTF-8) — «нет данных», а не падение."""
    path = state_home() / "hw-run" / "review-measure" / "last.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe{")
    code, err = run_health(tmp_path, home, notes_ok(tmp_path))
    assert code == 0, err
    assert "Возвраты ревью: нет данных (last.json: не UTF-8)" in capfd.readouterr().out


def test_card_quoted_markers_are_not_a_section(capfd, tmp_path, home):
    """Маркеры, процитированные внутри строк заметки, секцией не считаются: текст между ними цел."""
    old = f"см. «{HEALTH_BEGIN}» выше\nважная строка владельца\nи «{HEALTH_END}» тоже"
    card = card_ok(tmp_path)
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--card-cmd", card, "--card-show-cmd", card_show(tmp_path, old)))
    assert code == 0, err
    written = json.loads((tmp_path / "card-show.json").read_text(encoding="utf-8"))
    assert written["result"]["worktree"]["comment"].endswith(old)


def test_card_edit_during_build_is_kept(capfd, tmp_path, home):
    """Владелец правит карточку сразу после первого чтения: сборка повторяется, правка цела."""
    data = tmp_path / "card-show.json"
    edited = json.dumps({"result": {"worktree": {"comment": "правка владельца в окне"}}})
    data.write_text(json.dumps({"result": {"worktree": {"comment": "старый текст"}}}), encoding="utf-8")
    flag = tmp_path / "edited.flag"
    show = pyscript(tmp_path, "show-race.sh", f"""import sys, os
sys.stdout.write(open({str(data)!r}, encoding="utf-8").read())
if not os.path.exists({str(flag)!r}):
    open({str(flag)!r}, "w").close()
    open({str(data)!r}, "w", encoding="utf-8").write({edited!r})
""")
    card = card_ok(tmp_path)
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--card-cmd", card, "--card-show-cmd", show))
    assert code == 0, err
    comment = json.loads(data.read_text(encoding="utf-8"))["result"]["worktree"]["comment"]
    assert comment.endswith("правка владельца в окне")
    assert comment.startswith(HEALTH_BEGIN)


def test_card_readback_mismatch_is_rc1(capfd, tmp_path, home):
    """Запись прошла кодом 0, но карточка не изменилась: код 1, а не тихий успех."""
    card = script(tmp_path, "card-noop.sh", "exit 0\n")
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--card-cmd", card, "--card-show-cmd", card_show(tmp_path, "x")))
    assert code == 1
    assert "не совпал с отправленным" in err


def test_card_command_output_does_not_pollute_json(capfd, tmp_path, home):
    """Команда карточки печатает свой текст (как orca): stdout с --json остаётся чистым JSON."""
    data = tmp_path / "card-show.json"
    card = pyscript(tmp_path, "card-noisy.sh", f"""import json, sys
print("id: шум orca worktree set")
open({str(data)!r}, "w", encoding="utf-8").write(json.dumps({{"result": {{"worktree": {{"comment": sys.argv[-1]}}}}}}))
""")
    code, err = run_health(tmp_path, home, notes_ok(tmp_path),
                           card_argv=("--json", "--card-cmd", card, "--card-show-cmd", card_show(tmp_path, "")))
    assert code == 0, err
    out = capfd.readouterr().out
    assert json.loads(out)["card"]["ok"] is True


def test_stderr_tail_scrubs_multiline_secret_before_picking_last_line():
    """Ревью #839: последняя строка PEM-блока без заголовка не должна уйти в причину."""
    kind = "PRIVATE " + "KEY"  # заголовок собирается из частей: no_secrets не любит литерал
    stderr = f"boom\n-----BEGIN {kind}-----\nAAAAsecretline\n-----END {kind}-----\n".encode()
    import health_page  # noqa: PLC0415
    tail = health_page._stderr_tail(stderr)
    assert "AAAAsecretline" not in tail
    assert "END PRIVATE KEY" not in tail


# --- агенты со сбоем входа (auth) без успеха: источник страницы здоровья --------------------------


def write_scores_lines(records: list[dict]) -> Path:
    path = state_home() / "hw-run" / "scores.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)  # read_records требует личный каталог хранилища (S6)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def test_auth_source_lists_excluded_agents_with_failure_time(tmp_path):
    """Агент со свежим сбоем входа (auth) без успеха — в источнике с именем и временем
    сбоя, статус тревоги; соседний успешный агент не попадает."""
    now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc).timestamp()
    write_scores_lines([
        {"ts": now - 600, "kind": "run", "agent": "sol-pi", "status": "failed", "reason": "auth"},
        {"ts": now - 3600, "kind": "run", "agent": "ok-pi", "status": "ok"},
    ])
    source = health_page.auth_source(state_home() / "hw-run", now)
    assert source["status"] == "alert"
    assert "sol-pi" in source["lines"][0] and "ok-pi" not in source["lines"][0]
    assert source["fields"]["excluded"] == ["sol-pi"]
    assert source["fields"]["failed_sol-pi"] == now - 600


@pytest.mark.parametrize("alias_failure", [False, True])
def test_auth_source_groups_aliases_and_uses_latest_group_failure(tmp_path, monkeypatch, alias_failure):
    now = 1_800_000_000.0
    roster = tmp_path / "roster.yaml"
    roster.write_text("hw_run_aliases:\n  pi: glm-pi\n", encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    records = [
        {"ts": now - 300, "kind": "run", "agent": "pi", "status": "ok"},
        {"ts": now - 100, "kind": "run", "agent": "glm-pi", "status": "failed", "reason": "auth"},
    ]
    if alias_failure:
        records.append({"ts": now - 50, "kind": "run", "agent": "pi", "status": "failed", "reason": "auth"})
    write_scores_lines(records)
    source = health_page.auth_source(state_home() / "hw-run", now)
    assert source["fields"]["excluded"] == ["glm-pi"]
    assert source["fields"]["failed_glm-pi"] == now - (50 if alias_failure else 100)
    assert "1970" not in source["lines"][0]


def test_auth_source_ok_when_nobody_excluded(tmp_path):
    """Записи есть, исключённых нет — статус ок одной строкой; явное now."""
    now = 1_000_000.0
    write_scores_lines([{"ts": now - 60, "kind": "run", "agent": "a", "status": "ok"}])
    source = health_page.auth_source(state_home() / "hw-run", now)
    assert source["status"] == "ok"
    assert source["lines"] == ["агентов со сбоем входа нет"]
    assert source["fields"]["excluded"] == []


def test_auth_source_missing_store_is_nodata(tmp_path):
    """scores.jsonl нет — «нет данных» с причиной, не пустой список и не падение."""
    source = health_page.auth_source(state_home() / "hw-run", 1_000_000.0)
    assert source["status"] == "nodata"
    assert "scores.jsonl" in (source["reason"] or "")


def test_auth_source_tolerates_broken_and_non_dict_lines_like_the_picker(tmp_path):
    """Битая строка и корректный JSON не-словарь (null) не скрывают исключение и не роняют
    страницу (ревью кругл 2, заметка 6): журнал читает тот же читатель, что подбор
    (hw_scores.read_records), а не своя копия парсера."""
    now = 1_000_000.0
    path = state_home() / "hw-run" / "scores.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)  # read_records требует личный каталог хранилища (S6)
    path.write_text(
        json.dumps({"ts": now - 600, "kind": "run", "agent": "sol-pi",
                    "status": "failed", "reason": "auth"}) + "\n"
        + "{битая строка\n" + "null\n",
        encoding="utf-8")
    source = health_page.auth_source(state_home() / "hw-run", now)
    assert source["status"] == "alert"
    assert source["fields"]["excluded"] == ["sol-pi"]
    assert "sol-pi" in source["lines"][0]
