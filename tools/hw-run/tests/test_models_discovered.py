"""Обзор моделей hw-run: `models --refresh` и `models --probe` с программами-подделками в PATH.

Каталоги и ответы программ — подделки во временном PATH; состояние обзора, HOME и задания —
во временных каталогах. Настоящие программы не запускаются."""

import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from test_hw_run import env, plain_env  # noqa: F401 — фикстуры этого набора
import hw_run
import models_discovered

REAL_REQUIRE_SANDBOX = hw_run.require_sandbox

OC3, OC4, OC5 = ("zai-coding-plan/glm-5." + n for n in "345")
PI3, PI4 = ("glm-5." + n for n in "34")
CN3, CN4 = ("zai-coding-cn/glm-5." + n for n in "34")
A4, A5 = "probe-argon-4", "probe-argon-5"
A4L, A4M, A4H = (A4 + tail for tail in ("-low", "-medium", "-high"))
A5L, A5H = A5 + "-low", A5 + "-high"
REGISTRY = """\
models:
  glm-5.3:
    runtimes: [pi]
  zai-coding-plan/glm-5.3:
    runtimes: [opencode2]
  gpt-6-luna:
    runtimes: [pi]
    cost: paid
families:
  glm:
    latest: glm-5.3
    recipes:
      opencode2:
        default_model: 'zai-coding-plan/{latest}'
        models:
          'zai-coding-plan/{latest}':
            efforts: {low: low, high: high, max: max}
            default_effort: high
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low, high: high, max: max}
            default_effort: max
  luna:
    latest: gpt-6-luna
    paid_runtimes: [pi]
    recipes:
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low}
            default_effort: low
  argon:
    latest: probe-argon-4
    recipes:
      agy:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts:
              low: '{latest}-low'
              medium: '{latest}-medium'
              high: '{latest}-high'
            default_effort: high
  orphan:
    # рецепт в models.yaml есть, агента в ростере нет: ручную пробу такой модели запустить нечем
    latest: probe-orphan-4
    recipes:
      cursor-agent:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {}
"""
ROSTER = """\
models:
  - id: glm-oc
    hw_run: {cli: opencode2, provider: zai-coding-plan, family: glm}
  - id: glm-pi
    hw_run: {cli: pi, provider: zai-coding-cn, family: glm}
  - id: luna-pi
    hw_run: {cli: pi, provider: openai-codex, family: luna}
  - id: argon-agy
    hw_run: {cli: agy, family: argon}
scoring:
  min_samples: 5
  half_life_days: 14.0
  promote_margin: 0.05
"""
FAKE = '''
import json, os, sys, time
from pathlib import Path
name = Path(sys.argv[0]).name
config = json.loads(Path(CONFIG).read_text())
state = Path(STATE)
if name == "opencode2" and sys.argv[1:3] == ["session", "export"]:
    assert sys.argv[3:] == ['--standalone', 'ses_1']
    model, _, variant = json.loads(state.read_text())["last"].partition("#")
    provider, _, model_id = model.partition("/")
    # the real opencode 2.4.1 session export shape: flat type=assistant messages with the
    # nested model object; per-message session ids are not written
    gen = {"type": "assistant", "id": "msg_probe_assistant",
           "model": {"providerID": provider, "id": model_id, "variant": variant or None}}
    print(json.dumps({"info": {"id": "ses_1", "model": {"id": model_id, "providerID": provider,
                                                        "variant": variant or None}},
                      "messages": [] if config["default_only"] else [gen]}))
    sys.exit(0)
listed = {"pi": "--list-models", "opencode2": "models", "cursor-agent": "models", "agy": "models"}[name]
if sys.argv[1:2] == [listed]:
    if config.get("fail_list") == name:
        print("listing failed", file=sys.stderr)
        sys.exit(1)
    # формат каталога каждой программы — как его разбирает check_roster_live.catalog_ids
    for mid in config["catalogs"].get(name, []):
        print({"pi": mid.replace("/", " ", 1) + " 200k", "cursor-agent": mid + " - Model " + mid,
               "agy": mid + "\tModel"}.get(name, mid))
    sys.exit(0)
if name in ("cursor-agent", "agy"):
    sys.exit(3)  # здесь эти программы только перечисляют модели
flag = "--model" if name == "pi" else "-m"
model = sys.argv[sys.argv.index(flag) + 1]
bare = model.partition("#")[0].rpartition("/")[2] if name == "pi" else model.partition("#")[0]
state.write_text(json.dumps({"last": model}))
with Path(CALLS).open("a") as log:
    log.write(json.dumps([name, *sys.argv[1:]]) + "\\n")
if bare in config.get("hang", []):
    Path(CALLS).with_name("hang.pid").write_text(str(os.getpid()))  # проверка уборки группы
    time.sleep(60)
    sys.exit(7)
if any(word in bare for word in config.get("broken", [])):
    if name == "pi":
        print(json.dumps({"type": "message_end", "message": {"role": "assistant", "model": model,
              "stopReason": "error", "errorMessage": "404 model " + model + " not found"}}))
    else:
        print(json.dumps({"type": "error", "error": {"type": "unknown", "message": "model " + model + " not found"}}))
    sys.exit(1)
if name == "pi":
    thinking = sys.argv[sys.argv.index("--thinking") + 1] if "--thinking" in sys.argv else None
    provider = sys.argv[sys.argv.index("--provider") + 1]
    print(json.dumps({"type": "message_end", "message": {"role": "assistant", "model": model,
          "provider": provider, "thinkingLevel": thinking, "content": [{"type": "text", "text": "OK"}]}}))
    print(json.dumps({"type": "agent_end"}))
else:
    print(json.dumps({"type": "text", "part": {"text": "OK", "sessionID": "ses_1"}}))
    print(json.dumps({"type": "step_finish", "part": {"reason": "stop"}}))
'''


class Rig:
    """Программы-подделки и их настройка: каталоги, какие модели падают или виснут."""

    def __init__(self, tmp_path, bin_dir):
        self.state = tmp_path / "review" / "models_discovered.json"
        self.config = tmp_path / "config.json"
        self.calls = tmp_path / "calls.jsonl"
        self.catalogs = {"opencode2": [OC3], "pi": [CN3], "cursor-agent": [], "agy": []}  # id каталога
        self.broken, self.hang, self.fail_list, self.default_only = [], [], None, False
        for cli in ("pi", "opencode2", "cursor-agent", "agy"):
            path = bin_dir / cli
            path.write_text(f"#!{sys.executable}\n" + FAKE.replace("CONFIG", repr(str(self.config)))
                            .replace("CALLS", repr(str(self.calls))).replace("STATE", repr(str(tmp_path / "last.json"))),
                            encoding="utf-8")
            path.chmod(0o755)
        self.flush()

    def flush(self):
        self.config.write_text(json.dumps({"catalogs": self.catalogs, "broken": self.broken,
                                           "hang": self.hang, "fail_list": self.fail_list,
                                           "default_only": self.default_only}), encoding="utf-8")

    def runs(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def data(self):
        return json.loads(self.state.read_text())

    def record_probe(self, cli, model_id, status="ok", reason=None):
        """Итог пробы в файл обзора напрямую, без запуска программы."""
        data = self.data()
        at = datetime.now(timezone.utc)
        data["probes"].setdefault(cli, {})[model_id] = {
            "status": status, "at": at.isoformat(), "at_epoch": at.timestamp(), "reason": reason}
        self.state.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def rig(env, monkeypatch, tmp_path):
    roster, registry = tmp_path / "roster.yaml", tmp_path / "models.yaml"
    roster.write_text(ROSTER, encoding="utf-8")
    registry.write_text(REGISTRY, encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    monkeypatch.setenv("HW_RUN_MODELS_DISCOVERED", str(tmp_path / "review" / "models_discovered.json"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    # Registry/selection tests use a deterministic fake launcher. probe_cli exercises the real boundary below.
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    code = "import os,sys; os.environ.update(HOME=sys.argv[1], PATH=sys.argv[2]); os.execvp(sys.argv[3], sys.argv[3:])"
    monkeypatch.setattr(hw_run, "bwrap_prefix", lambda *a, probe_home, **k:
                        [sys.executable, "-c", code, str(probe_home), f"{env}:/usr/bin:/bin"])
    return Rig(tmp_path, env)


def json_out(capsys):
    return json.loads(capsys.readouterr().out)


def age_probe(rig, model_id, days):
    data = rig.data()
    record = data["probes"]["opencode2"][model_id]
    at = datetime.fromisoformat(record["at"]).timestamp() - days * 86400
    record.update(at=datetime.fromtimestamp(at, timezone.utc).isoformat(), at_epoch=at)
    rig.state.write_text(json.dumps(data), encoding="utf-8")


def test_refresh_and_auto_probe_promote_confirmed_families_across_confined_clis(rig, capsys):
    """Автоматическая bounded read-only проба поднимает версии разрешённых семейств
    и у pi, и у opencode2 (через `--standalone --agent plan`), без флагов обхода и заданий."""
    rig.catalogs["opencode2"].append(OC4)
    rig.catalogs["pi"].append(CN4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--json"]) == 0
    data = rig.data()
    assert data["runtimes"]["opencode2"]["ids"] == [OC3, OC4]
    assert data["runtimes"]["pi"]["ids"] == [CN3, CN4]
    assert data["runtimes"]["cursor-agent"]["ids"] == [] and data["runtimes"]["agy"]["error"] is None
    assert rig.state.stat().st_mode & 0o777 == 0o600 and rig.state.parent.stat().st_mode & 0o777 == 0o700
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3  # до пробы — как в models.yaml
    assert hw_run.resolve_plan("glm-pi")["resolved_model_id"] == PI3
    rows = {(row["runtime"], row["id"]): row for row in json_out(capsys)["discovery"]["unconnected"]}
    assert rows[("opencode2", OC4)]["why"] == "awaiting_probe" and rows[("opencode2", OC4)]["family"] == "glm"
    assert rows[("pi", CN4)]["why"] == "awaiting_probe"

    assert hw_run.main(["models", "--probe"]) == 0
    text = capsys.readouterr().out
    assert {run[0] for run in rig.runs()} == {"pi", "opencode2"}
    pi = hw_run.resolve_plan("glm-pi")
    assert (pi["resolved_model_id"], pi["model_source"]) == (PI4, "discovered")
    oc = hw_run.resolve_plan("glm-oc")
    assert (oc["resolved_model_id"], oc["model_source"]) == (OC4, "discovered")
    assert rig.data()["probes"]["pi"][CN4]["status"] == "ok"
    assert rig.data()["probes"]["opencode2"][OC4]["status"] == "ok"
    assert hw_run.list_jobs() == []  # автоматическая проба — не задание










def test_auto_probe_argv_is_read_only_and_covers_all_six_clis(rig, capsys, tmp_path):
    """Автоматическая проба имеет bounded read-only argv для всех 6 CLIs, без флагов обхода."""
    # Список запрета только в тесте — в production-коде литералов обхода быть не должно.
    forbidden = ("--" + "approve", "--" + "auto", "--" + "dangerously",
                 "--" + "yolo", "--" + "force", "--" + "trust")
    work = tmp_path / "empty"
    work.mkdir()
    pi = models_discovered.probe_argv(
        {"cli": "pi", "provider": "p", "resolved_model_id": "m", "native_effort_token": "high"},
        models_discovered.PROBE_PROMPT, workspace=work)
    assert pi[0] == "pi" and "--no-tools" in pi
    assert ["--provider", "p"] == pi[pi.index("--provider"):][:2]
    assert ["--model", "m"] == pi[pi.index("--model"):][:2] and pi[-1] == models_discovered.PROBE_PROMPT

    oc = models_discovered.probe_argv(
        {"cli": "opencode2", "provider": "zai-coding-plan", "resolved_model_id": OC4, "native_effort_token": "high"},
        models_discovered.PROBE_PROMPT, workspace=work)
    assert oc[:6] == ["opencode2", "run", "--standalone", "--format", "json", "--agent"]
    assert "plan" in oc and f"{OC4}#high" in oc

    codex = models_discovered.probe_argv(
        {"cli": "codex", "provider": "openai", "resolved_model_id": "gpt-6.3-sol", "native_effort_token": "high"},
        models_discovered.PROBE_PROMPT, workspace=work)
    assert codex[:4] == ["codex", "exec", "-s", "read-only"] and "--skip-git-repo-check" in codex and str(work) in codex
    assert "--ephemeral" not in codex

    claude = models_discovered.probe_argv(
        {"cli": "claude", "provider": "anthropic", "resolved_model_id": "claude-opus-5-6", "native_effort_token": None},
        models_discovered.PROBE_PROMPT, workspace=work)
    assert claude[0] == "claude" and "--tools" in claude and claude[claude.index("--tools") + 1] == ""
    assert "--permission-mode" in claude and claude[claude.index("--permission-mode") + 1] == "plan"

    agy = models_discovered.probe_argv(
        {"cli": "agy", "provider": None, "resolved_model_id": A5H, "native_effort_token": A5H},
        models_discovered.PROBE_PROMPT, workspace=work)
    assert agy[:3] == ["agy", "--mode", "plan"] and ["--model", A5H] == agy[agy.index("--model"):][:2]

    cursor = models_discovered.probe_argv(
        {"cli": "cursor-agent", "provider": "cursor", "resolved_model_id": "grok-4.8-high", "native_effort_token": "grok-4.8-high"},
        models_discovered.PROBE_PROMPT, workspace=work)
    assert cursor[0] == "cursor-agent" and ["--mode", "ask"] == cursor[cursor.index("--mode"):][:2]
    assert ["--workspace", str(work)] == cursor[cursor.index("--workspace"):][:2]

    for argv in (pi, oc, codex, claude, agy, cursor):
        for flag in forbidden:
            assert flag not in " ".join(argv), (argv, flag)
    assert models_discovered.probe_argv(
        {"cli": "unknown-cli", "provider": None, "resolved_model_id": "m", "native_effort_token": None}, "ok"
    ) is None


def test_auto_probe_runs_in_empty_temp_dir_and_leaves_unknown_families_as_drift_only(rig, capsys, monkeypatch, tmp_path):
    """Автопроба изолируется пустым временным каталогом; неизвестное семейство только в обзоре."""
    seen_cwds = []
    real_popen = hw_run.subprocess.Popen

    def track_popen(argv, *args, **kwargs):
        cwd = kwargs.get("cwd")
        if argv[5:7] in (["pi", "--mode"], ["opencode2", "run"]):
            assert cwd is not None and Path(cwd).is_dir() and not any(Path(cwd).iterdir())
            seen_cwds.append(str(cwd))
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(hw_run.subprocess, "Popen", track_popen)
    rig.catalogs["opencode2"].append(OC4)
    rig.catalogs["agy"] = [A4L, A4M, A4H, A5H]
    rig.catalogs["cursor-agent"] = ["probe-orphan-4", "probe-orphan-5"]  # нет в roster -> только отчёт
    rig.catalogs["pi"].append("other/alien-99")  # новое семейство -> не пробуется
    rig.flush()
    assert hw_run.main(["models", "--probe"]) == 0  # без --refresh сам обновляет обзор
    capsys.readouterr()
    assert seen_cwds
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    assert "probe-orphan-5" not in (rig.data()["probes"].get("cursor-agent") or {})
    assert "other/alien-99" not in (rig.data()["probes"].get("pi") or {})


def test_failed_auto_probe_keeps_the_registry_version_and_is_not_repeated_within_a_day(rig, capsys):
    rig.catalogs["pi"].append(CN4)
    rig.broken = [PI4]
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    text = capsys.readouterr().out
    assert hw_run.resolve_plan("glm-pi")["resolved_model_id"] == PI3
    probe = rig.data()["probes"]["pi"][CN4]
    assert (probe["status"], probe["reason"]) == ("failed", "model")
    assert f"найдено, не подключено: pi {CN4} (проба не удалась: model)" in text
    assert hw_run.main(["models", "--probe"]) == 0
    assert "нечего" in capsys.readouterr().out
    assert len(rig.runs()) == 1  # не чаще раза в сутки на модель
    rig.broken = []
    rig.flush()
    data = rig.data()
    aged = data["probes"]["pi"][CN4]
    at = datetime.fromisoformat(aged["at"]).timestamp() - 86400
    aged.update(at=datetime.fromtimestamp(at, timezone.utc).isoformat(), at_epoch=at)
    rig.state.write_text(json.dumps(data), encoding="utf-8")
    assert hw_run.main(["models", "--probe"]) == 0
    assert hw_run.resolve_plan("glm-pi")["resolved_model_id"] == PI4 and len(rig.runs()) == 2


def test_hanging_auto_probe_is_stopped_and_recorded_as_timeout(rig, capsys, monkeypatch):
    rig.catalogs["pi"].append(CN4)
    rig.hang = [PI4]
    rig.flush()
    monkeypatch.setattr(models_discovered, "PROBE_TIMEOUT_S", 1)
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    assert hw_run.resolve_plan("glm-pi")["resolved_model_id"] == PI3
    assert rig.data()["probes"]["pi"][CN4]["reason"] == "timeout"


def test_termination_flag_interrupts_a_hanging_probe_and_kills_the_group(rig, monkeypatch):
    """Возврат ревью 2, круга 3, находка 3 (блокирующая): SIGTERM раннеру (флаг
    hw_run._CLI_TERMINATED, выставлен сразу после запуска зависшей пробы) — ожидание дочернего
    процесса замечает флаг срезом, группа запуска убивается, вердикт terminated; не 105 секунд
    таймаута. Настоящий дочерний процесс спит в своей сессии (start_new_session).
    Флаг выставляется из потока теста только после записи hang.pid: под нагрузкой старт
    интерпретатора ребёнка длиннее среза опроса, и флаг до записи убивал группу раньше
    pid-файла (FileNotFoundError в CI) — завершение теперь доказанно приходит в работающую
    пробу, как настоящий SIGTERM во время зависшего запроса."""
    rig.catalogs["opencode2"].append(OC4)
    rig.hang = [OC4]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    mr = models_discovered.model_registry
    state, _ = mr.discovered()
    block = hw_run.roster_entry("glm-oc")["hw_run"]
    [candidate] = mr.pending_probes(block, state, mr._read_data())
    plan = hw_run.probe_plan("glm-oc", candidate)
    box: dict = {}
    probe = threading.Thread(  # как _run_bounded в test_hw_check: запуск в потоке — тест не висит
        target=lambda: box.update(verdict=models_discovered._launch(hw_run, plan)), daemon=True)
    probe.start()
    hang = rig.calls.with_name("hang.pid")
    deadline = time.monotonic() + 30  # щедрый срок: под нагрузкой CI стартует два интерпретатора
    pid = None
    while time.monotonic() < deadline:
        try:
            pid = int(hang.read_text())  # готовность: зависшая проба запущена и спит
            break
        except (OSError, ValueError):  # файла ещё нет или он ещё пуст
            time.sleep(0.05)
    assert pid is not None, "зависшая проба не записала hang.pid — её запуск не доказан"
    monkeypatch.setattr(hw_run, "_CLI_TERMINATED", True)
    started = time.monotonic()
    probe.join(timeout=60)
    assert not probe.is_alive(), "запуск пробы не вернулся после флага завершения"
    verdict = box["verdict"]
    assert time.monotonic() - started < 10  # срез увидел флаг, таймаута не ждали
    assert (verdict["status"], verdict.get("reason")) == ("failed", "terminated")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            Path(f"/proc/{pid}/stat").read_text()
        except OSError:
            break  # группа зависшей пробы убита
        time.sleep(0.05)
    else:
        pytest.fail("группа зависшей пробы не убита после флага завершения")


def test_after_the_termination_flag_no_new_probe_starts(rig, capsys, monkeypatch):
    """Возврат ревью 2, круга 3, находка 3, вторая половина: после выставленного флага цикл
    проб не запускает новых (две версии ждут пробы — запусков нет), итога пробы у версии не
    появляется (прерванная проба — не провал версии), отчёт называет прерывание."""
    rig.catalogs["opencode2"].extend([OC4, OC5])
    rig.hang = [OC4]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    monkeypatch.setattr(hw_run, "_CLI_TERMINATED", True)
    lines = models_discovered.probe()
    assert rig.runs() == []  # новых проб нет — ни зависшей, ни следующей
    assert rig.data()["probes"] == {}  # прерванной пробе итог не пишется
    assert any("прервана" in line for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3  # умолчание не тронуто


def test_paid_family_is_shown_but_never_probed_or_connected(rig, capsys):
    rig.catalogs["pi"].append("openai-codex/gpt-6.2-luna")
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    text = capsys.readouterr().out
    assert rig.runs() == []  # ни одного запуска
    assert "найдено, не подключено: pi openai-codex/gpt-6.2-luna (платный маршрут" in text
    with pytest.raises(hw_run.HwRunError) as refused:
        hw_run.resolve_plan("luna-pi")
    assert "платная" in str(refused.value)


def test_unknown_suffix_and_other_provider_are_not_the_same_model(rig, capsys):
    assert hw_run.main(["models", "--refresh"]) == 0  # прошлый обзор: новое семейство видно в «новое»
    rig.catalogs["opencode2"] += [OC4 + "-highspeed", "openrouter/glm-5.4"]
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    text = capsys.readouterr().out
    assert rig.runs() == []
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert f"opencode2 {OC4}-highspeed (новое семейство" in text
    assert "opencode2 openrouter/glm-5.4 (новый провайдер" in text
    assert f"новое с прошлого обзора ({rig.data()['previous_checked_at'][:10]}): opencode2: " in text
    assert f"{OC4}-highspeed (новое семейство)" in text  # и в строке «новое»


def test_missing_or_old_review_means_models_yaml_only(rig, capsys):
    assert hw_run.main(["models"]) == 0
    text = capsys.readouterr().out
    assert "обзор моделей: нет файла — только models.yaml" in text
    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    data = rig.data()
    old = data["checked_at_epoch"] - 8 * 86400
    data.update(checked_at=datetime.fromtimestamp(old, timezone.utc).isoformat(), checked_at_epoch=old)
    rig.state.write_text(json.dumps(data), encoding="utf-8")
    assert hw_run.main(["models"]) == 0
    assert "обзор моделей: старше 7 суток — только models.yaml" in capsys.readouterr().out
    rig.state.write_text("{not json", encoding="utf-8")
    assert hw_run.main(["models"]) == 0
    assert "обзор моделей: неверный формат — только models.yaml" in capsys.readouterr().out


def test_one_failing_program_keeps_its_last_good_catalog_and_the_others_are_recorded(rig, capsys):
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe", "--agent", "glm-oc"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    rig.fail_list, rig.catalogs["opencode2"] = "pi", rig.catalogs["opencode2"] + [OC5]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    text = capsys.readouterr().out
    data = rig.data()
    assert data["runtimes"]["pi"]["error"] == "exit_1"
    assert data["runtimes"]["pi"]["ids"] == [CN3]  # последний удачный каталог остаётся
    assert data["runtimes"]["opencode2"]["ids"] == [OC3, OC4, OC5]
    assert data["runtimes"]["opencode2"]["added"] == [OC5]
    assert f"pi 1 id (от {data['runtimes']['pi']['checked_at'][:10]}, сбой: exit_1)" in text
    assert f"новое с прошлого обзора ({data['previous_checked_at'][:10]}): opencode2: {OC5}" in text
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    assert hw_run.resolve_plan("glm-pi")["resolved_model_id"] == PI3


def test_agent_flag_limits_the_manual_probe_to_that_agents_family_and_program(rig, capsys):
    rig.catalogs["opencode2"].append(OC4)
    rig.catalogs["pi"].append(CN4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe", "--agent", "glm-pi"]) == 0
    capsys.readouterr()
    assert [run[0] for run in rig.runs()] == ["pi"]
    assert "--no-tools" in rig.runs()[0] and "--tools" not in rig.runs()[0]
    assert hw_run.resolve_plan("glm-pi")["resolved_model_id"] == PI4
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3  # другой агент не тронут


def test_models_output_names_the_source_of_each_agents_model(rig, capsys):
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe", "--agent", "glm-oc"]) == 0
    capsys.readouterr()
    assert hw_run.main(["models"]) == 0
    lines = capsys.readouterr().out.splitlines()
    row = lambda prefix: next(line for line in lines if line.startswith(prefix))
    assert row(f"glm-oc | {OC4} |").endswith("| обнаружена+проба")
    assert row(f"glm-pi | {PI3} |").endswith("| реестр")
    assert not row(f"glm-oc | {OC3} |").endswith(("| реестр", "| обнаружена+проба"))  # только модель по умолчанию
    assert any(line.startswith("обзор моделей: ") and "opencode2 2 id" in line for line in lines)
    assert hw_run.main(["models", "--json"]) == 0
    out = json_out(capsys)
    rows = {(r["agent"], r["model"]): r for r in out["models"]}
    assert rows[("glm-oc", OC4)]["source"] == "discovered" and rows[("glm-pi", PI3)]["source"] == "registry"
    assert rows[("glm-oc", OC3)]["source"] is None
    discovery = out["discovery"]
    assert discovery["state"] == "ok" and discovery["checked_at"]
    assert discovery["runtimes"]["opencode2"]["count"] == 2 and discovery["runtimes"]["pi"]["error"] is None


def test_unwritable_review_is_a_refusal_with_the_type_only(rig, capsys, monkeypatch):
    monkeypatch.setenv("HW_RUN_MODELS_DISCOVERED", str(rig.config / "models_discovered.json"))  # родитель — файл
    assert hw_run.main(["models", "--refresh"]) == 2
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["status"] == "refused"
    assert verdict["reason"].startswith("обзор моделей не записан (")  # только тип, без пути
    assert str(rig.config) not in verdict["reason"]


def test_plain_models_never_starts_a_program(rig, capsys, monkeypatch):
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("started a process"))
    monkeypatch.setattr(hw_run.subprocess, "run", lambda *a, **k: pytest.fail("started a program"))
    assert hw_run.main(["models", "--all", "--json"]) == 0
    assert json_out(capsys)["discovery"]["state"] == "off"


def test_probe_and_registry_have_no_bypass_flag_literals():
    """В models_discovered и registry нет литералов флагов обхода."""
    root = Path(__file__).resolve().parents[3]
    for rel in ("tools/hw-run/models_discovered.py", "orchestration/model_registry.py"):
        text = (root / rel).read_text(encoding="utf-8")
        for flag in ("--" + "approve", "--" + "auto", "--" + "dangerously",
                     "--" + "yolo", "--" + "force", "--" + "trust"):
            assert flag not in text, f"{rel} contains {flag}"


def test_auto_probe_uses_probe_argv_not_the_ordinary_task_path(rig, monkeypatch):
    """Автоматическая проба собирает команду через probe_argv: ни обычного argv_for с обходом, ни задания."""
    calls = []
    real = models_discovered.probe_argv

    def wrap(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(models_discovered, "probe_argv", wrap)
    monkeypatch.setattr(hw_run, "argv_for", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("automatic probe must not use ordinary argv_for")))
    monkeypatch.setattr(hw_run, "run_task", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("automatic probe must not create a job via run_task")))
    rig.catalogs["pi"].append(CN4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    assert [(call[0]["cli"], call[1]) for call in calls] == [("pi", models_discovered.PROBE_PROMPT)]


def test_named_probe_stays_standalone_and_promotes_only_with_native_generation(rig, capsys):
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    assert hw_run.main(["models", "--probe", "--agent", "glm-oc"]) == 0
    text = capsys.readouterr().out
    oc = hw_run.resolve_plan("glm-oc")
    assert (oc["resolved_model_id"], oc["model_source"]) == (OC4, "discovered")
    assert (oc["requested_effort"], oc["native_effort_token"]) == ("high", "high")
    assert rig.data()["probes"]["opencode2"][OC4]["status"] == "ok"
    assert hw_run.resolve_plan("glm-oc", OC3)["resolved_model_id"] == OC3  # прежняя остаётся явно выбираемой
    assert hw_run.list_jobs() == []
    [argv] = rig.runs()
    assert argv[:3] == ["opencode2", "run", "--standalone"] and argv[-1] == models_discovered.PROBE_PROMPT
    assert f"проба: opencode2 {OC4} — ok" in text
    assert "найдено, не подключено" not in text


@pytest.mark.parametrize("options", [[], ["--agent", "glm-oc"]])
def test_session_default_alone_cannot_promote_opencode(rig, options):
    rig.default_only = True
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe", *options]) == 0
    record = rig.data()["probes"]["opencode2"][OC4]
    assert (record["status"], record["reason"]) == ("failed", "model_unverified")
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3


def test_old_probe_success_does_not_promote(rig):
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    rig.record_probe("opencode2", OC4)
    record_promote(rig, "glm", "opencode2", OC3, OC4, provider="zai-coding-plan")
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    payload = rig.data()
    payload["version"] = 1
    replaced = rig.state.with_suffix(".old")
    replaced.write_text(json.dumps(payload))
    replaced.replace(rig.state)
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3


def test_failed_manual_probe_keeps_the_registry_version_and_is_not_repeated_within_a_day(rig, capsys):
    rig.catalogs["opencode2"].append(OC4)
    rig.broken = [OC4]
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe", "--agent", "glm-oc"]) == 0
    text = capsys.readouterr().out
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert (rig.data()["probes"]["opencode2"][OC4]["status"], rig.data()["probes"]["opencode2"][OC4]["reason"]) == ("failed", "model")
    assert f"найдено, не подключено: opencode2 {OC4} (проба не удалась: model)" in text
    assert hw_run.main(["models", "--probe", "--agent", "glm-oc"]) == 0
    assert "нечего" in capsys.readouterr().out
    assert len(rig.runs()) == 1 and hw_run.list_jobs() == []  # не чаще раза в сутки на модель
    rig.broken = []
    rig.flush()
    age_probe(rig, OC4, days=1)
    assert hw_run.main(["models", "--probe", "--agent", "glm-oc"]) == 0
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4 and len(rig.runs()) == 2


def test_manual_probe_refusal_is_reported_and_leaves_no_probe_record(rig, capsys, monkeypatch):
    """Without confinement, a named probe neither launches nor writes a probe record."""
    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ())
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe", "--agent", "glm-oc"]) == 0
    text = capsys.readouterr().out
    assert f"проба: opencode2 {OC4} — не запущена: confinement_refused" in text
    assert rig.runs() == [] and rig.data()["probes"] == {} and hw_run.list_jobs() == []
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert "ждёт пробы: hw-run models --probe" in text


def test_manual_probe_respects_an_explicit_registry_record_of_the_new_version(rig, capsys, tmp_path):
    """Явная выключенная запись новой версии в models.yaml сильнее ручной пробы: реестр отказывает
    так же, как обычному запуску."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    data = yaml.safe_load(REGISTRY)
    data["models"][OC4] = {"runtimes": ["opencode2"], "status": "disabled", "disabled_reason": "выключена в тесте"}
    (tmp_path / "models.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert hw_run.main(["models", "--refresh", "--probe", "--agent", "glm-oc"]) == 0
    text = capsys.readouterr().out
    assert f"проба: opencode2 {OC4} — не запущена: модель {OC4} выключена: выключена в тесте" in text
    assert rig.data()["probes"] == {} and hw_run.list_jobs() == []
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3


def test_manual_probe_waits_for_a_known_quota_block(rig, capsys):
    """Действующий блок квоты запаса или модели (hw_limits) закрывает и ручную пробу: как обычному
    заданию, только без подбора замены — запуск не начинается, проба не записывается."""
    reset = datetime.now(timezone.utc) + timedelta(hours=3)
    assert hw_run.hw_limits.remember(OC4, reset, "job-blocked")  # ключ = ключ модели (quota_key)
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe", "--agent", "glm-oc"]) == 0
    text = capsys.readouterr().out
    assert f"проба: opencode2 {OC4} — не запущена: лимит {OC4} до " in text
    assert rig.runs() == [] and rig.data()["probes"] == {} and hw_run.list_jobs() == []


def test_level_without_its_own_probe_runs_the_registry_id_and_is_not_discovered(rig, capsys):
    """Успех пробы только high новой версии: low не отказывает (id из models.yaml), и запрос low —
    реестровый, не discovered (Codex, круг 4)."""
    rig.catalogs["agy"] = [A4L, A4M, A4H, A5H]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    rig.record_probe("agy", A5H)
    record_promote(rig, "argon", "agy", A4, A5)
    high = hw_run.resolve_plan("argon-agy", effort="high")
    assert (high["model_key"], high["resolved_model_id"], high["model_source"]) == ("probe-argon-5", A5H, "discovered")
    low = hw_run.resolve_plan("argon-agy", effort="low")
    assert (low["model_key"], low["resolved_model_id"], low["model_source"]) == ("probe-argon-5", A4L, "registry")
    assert hw_run.resolve_plan("argon-agy")["resolved_model_id"] == A5H  # уровень по умолчанию


def test_manual_probe_of_a_leveled_family_starts_with_the_default_level(rig, monkeypatch):
    """Первая проба — id уровня по умолчанию версии: её успех подключает версию,
    остальные уровни остаются на models.yaml до следующего запуска."""
    rig.catalogs["agy"] = [A4L, A4M, A4H, A5L, A5H]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    plans = []

    def spy(_runner, plan):
        plans.append(plan)
        return {"status": "ok"}

    monkeypatch.setattr(models_discovered, "_launch", spy)
    assert hw_run.main(["models", "--probe", "--agent", "argon-agy"]) == 0
    assert [(p["agent"], p["resolved_model_id"], p["requested_effort"]) for p in plans] == [
        ("argon-agy", A5H, "high")]
    assert hw_run.resolve_plan("argon-agy", effort="low")["resolved_model_id"] == A4L
    assert hw_run.main(["models", "--probe", "--agent", "argon-agy"]) == 0  # второй запуск — оставшийся уровень
    assert [p["resolved_model_id"] for p in plans] == [A5H, A5L]
    assert hw_run.resolve_plan("argon-agy", effort="low")["resolved_model_id"] == A5L
    assert hw_run.resolve_plan("argon-agy", effort="medium")["resolved_model_id"] == A4M


def test_failed_named_agy_probe_keeps_registry_version(rig, capsys):
    rig.catalogs["agy"] = [A4L, A4M, A4H, A5H]
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe", "--agent", "argon-agy"]) == 0
    text = capsys.readouterr().out
    assert hw_run.list_jobs() == []
    assert rig.data()["probes"]["agy"][A5H]["status"] == "failed"
    assert hw_run.resolve_plan("argon-agy")["resolved_model_id"] == A4H
    assert f"проба: agy {A5H} — не удалась (" in text and f"найдено, не подключено: agy {A5H} (проба не удалась: " in text


def test_agent_view_names_pending_and_drift_across_all_six_clis(rig, capsys, tmp_path):
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    # Fake codex (--version + models_cache.json) & claude (cache/model-catalog/*.json) catalogs
    codex_bin = Path(os.environ["PATH"].split(os.pathsep)[0]) / "codex"
    codex_bin.write_text("#!/usr/bin/env bash\necho 'codex-cli 0.172.0'\n", encoding="utf-8")
    codex_bin.chmod(0o755)
    codex_dir = Path(os.environ["HOME"]) / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "models_cache.json").write_text(json.dumps({
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "client_version": "0.172.0",
        "models": [{"slug": "gpt-6.3-sol", "visibility": "list"}],
    }), encoding="utf-8")
    claude_dir = Path(os.environ["HOME"]) / ".claude" / "cache" / "model-catalog"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "cc.json").write_text(json.dumps({
        "version": 2,
        "catalog": {"surface": "cc", "config": {"id": "cc", "models": [{"id": "claude-opus-5-6"}]}},
    }), encoding="utf-8")

    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    assert hw_run.main(["models", "--agent", "glm-oc", "--json"]) == 0
    [row] = json_out(capsys)["discovery"]["unconnected"]
    assert (row["runtime"], row["id"], row["family"], row["why"]) == ("opencode2", OC4, "glm", "awaiting_probe")

    assert hw_run.main(["models", "--json"]) == 0
    disc = json_out(capsys)["discovery"]
    assert disc["runtimes"]["claude"]["count"] == 1 and disc["runtimes"]["claude"]["error"] is None
    assert disc["runtimes"]["codex"]["count"] == 1 and disc["runtimes"]["codex"]["error"] is None
    assert set(disc["runtimes"]) == {"pi", "opencode2", "cursor-agent", "agy", "codex", "claude"}
    assert "probe-argon-4-high" in disc["drift"]["agy"]  # declared model missing from catalog reported as drift


def test_auto_probe_records_nothing_for_a_program_without_a_tool_less_argv(rig, capsys, monkeypatch):
    """Страховка: неизвестная CLI без probe_argv не запускается и ничего не записывает."""
    monkeypatch.setattr(hw_run.model_registry(), "CONFINED_PROBE_RUNTIMES", ("pi", "opencode2"))
    monkeypatch.setattr(models_discovered, "probe_argv", lambda *a, **k: None)
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(hw_run.subprocess, "Popen", lambda *a, **k: pytest.fail("started a program"))
    monkeypatch.setattr(hw_run.subprocess, "run", lambda *a, **k: pytest.fail("started a program"))
    assert hw_run.main(["models", "--probe"]) == 0
    text = capsys.readouterr().out
    assert f"проба: opencode2 {OC4} — для программы нет изолированной пробы" in text
    assert rig.data()["probes"] == {} and hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3


def test_probe_plan_refuses_a_candidate_of_another_family():
    with pytest.raises(hw_run.HwRunError) as refused:
        hw_run.probe_plan("glm-oc", {"family": "argon", "cli": "agy", "block": {}})
    assert "не из семейства и программы агента" in str(refused.value)


# --- записи подъёмов, проверка откатов и рискованное ревю (PR-4) -----------------------------------


def promotions_path(rig) -> Path:
    return rig.state.with_name("promotions.jsonl")


def promotions(rig) -> list[dict]:
    path = promotions_path(rig)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def record_promote(rig, family, runtime, frm, to, provider=None):
    """Запись promote в журнал, как её пишет обслуживание пробы/обзора (инвариант 1:
    запись раньше состояния — обзор с пробой, но без записи умолчанием не становится)."""
    mr = models_discovered.model_registry
    path = promotions_path(rig)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(mr.promotion_record(
            mr.PROMOTE, family, runtime, frm, to, "probe_ok", provider=provider)) + "\n")
    mr.reset_discovered()


def seed_runs(env_rig, model: str, task_type: str, ok: int, failed: int,
               agent: str = "glm-oc") -> None:
    """Записи kind: run для модели и типа задачи: оценка key_score по ним (без заданий)."""
    import time as _time

    import hw_scores

    for i in range(ok + failed):
        hw_scores.append_record({
            "ts": _time.time(), "kind": "run", "job_id": f"seed-{agent}-{model}-{task_type}-{i}",
            "agent": agent, "model": model, "effort": "high", "task_type": task_type,
            "work_kind": "feature", "status": "ok" if i < ok else "failed",
            "reason": None if i < ok else "exit_nonzero", "rc": 0 if i < ok else 1,
            "effort_match": True})


def seed_price(rig, model, task_type="code", *, accepts, returns_, agent="glm-oc",
                effort="high", chain_of=None, accept_chain=None):
    """Вердикты цены принятого результата (PR-3): по одному заданию на запись, принимается
    ровно accepts цепочек. chain_of — общая цепочка всех записей; accept_chain — общая цепочка
    только принятых (принятые одной цепочкой дороже: попыток на принятую больше, а качество
    то же — так расцепляются качество и цена)."""
    import time as _time

    import hw_scores

    for i in range(accepts + returns_):
        chain = chain_of if chain_of is not None else (accept_chain if i < accepts else None)
        hw_scores.append_record({
            "ts": _time.time(), "kind": "verdict", "job_id": f"seed-price-{agent}-{model}-{i}",
            "agent": agent, "model": model, "effort": effort, "task_type": task_type,
            "work_kind": "feature", "verdict": "accept" if i < accepts else "return",
            "owner": None, "chain": chain})


def test_probe_ok_writes_exactly_one_promotion_record_and_models_shows_it(rig, capsys):
    """PR-4: успешная проба новой версии поднимает умолчание без правки yaml — и пишет ровно
    одну запись promote (family, runtime, from, to, время, причина); повторный запуск дубля
    не пишет; `hw-run models` показывает текущие подъёмы."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    text = capsys.readouterr().out
    assert f"подъём: glm/opencode2 {OC3} → {OC4} (проба ok, проверка ночью)" in text
    [record] = promotions(rig)
    assert (record["kind"], record["family"], record["runtime"], record["from"], record["to"],
            record["reason"]) == ("promote", "glm", "opencode2", OC3, OC4, "probe_ok")
    assert isinstance(record["ts"], float) and record["provider"] == "zai-coding-plan"
    assert promotions_path(rig).stat().st_mode & 0o777 == 0o600
    assert promotions_path(rig).parent.stat().st_mode & 0o777 == 0o700
    # второй прогон: проб уже нет, дубля записи тоже
    assert hw_run.main(["models", "--probe"]) == 0
    capsys.readouterr()
    assert len(promotions(rig)) == 1
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    # обычный просмотр показывает подъём и его статус
    assert hw_run.main(["models"]) == 0
    out = capsys.readouterr().out
    assert f"подъёмы версий: glm/opencode2 {OC3} → {OC4} (ждёт проверки: probe_ok)" in out
    assert hw_run.main(["models", "--json"]) == 0
    [row] = json_out(capsys)["discovery"]["promotions"]
    assert (row["family"], row["runtime"], row["from"], row["to"], row["status"]) == (
        "glm", "opencode2", OC3, OC4, "pending")


def test_failed_probe_writes_no_promotion_record(rig, capsys):
    rig.catalogs["opencode2"].append(OC4)
    rig.broken = [OC4]
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert promotions(rig) == []


def test_promotion_journal_precedes_state_a_failed_write_keeps_the_old_route(rig, capsys, monkeypatch):
    """Возврат ревью 2, находка 2: запись подъёма пишется ДО записи проб (журнал раньше
    состояния). PermissionError в журнале — версия не поднята и состояние не записано
    (прежний маршрут), повторный запуск дописывает запись и поднимает: ночной проверке
    есть что оценивать."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    real_append = models_discovered._append_promotion
    denied = {"yes": True}

    def append_or_deny(record, path=None):
        if denied["yes"]:
            raise PermissionError("journal append denied")
        return real_append(record, path)

    monkeypatch.setattr(models_discovered, "_append_promotion", append_or_deny)
    assert hw_run.main(["models", "--probe"]) == 2  # отказ с именем типа, без значений
    assert "PermissionError" in capsys.readouterr().out
    denied["yes"] = False
    # прежний маршрут: ни подъёма, ни пробы в состоянии — обзор не записан вовсе
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert promotions(rig) == [] and rig.data()["probes"].get("opencode2", {}).get(OC4) is None
    # повторный запуск (сбой записи прошёл) дописывает запись и поднимает версию
    assert hw_run.main(["models", "--probe"]) == 0
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    [record] = promotions(rig)
    assert (record["kind"], record["from"], record["to"]) == ("promote", OC3, OC4)


def test_lift_without_a_record_never_serves_refresh_restores_it(rig, capsys):
    """Возврат ревью 4, круг 2, находка 1 (блокирующая), инвариант 1 «запись раньше
    состояния»: журнал потерян позже подъёма (обновление с базового коммита, записи
    стёрты) — первый обычный запуск едет на рецепте, пока записи нет; refresh дописывает
    запись журналом раньше состояния, версия поднимается, ночная проверка видит её и может
    откатить, а не молчит «ждущих проверки нет» вечно."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    promotions_path(rig).unlink()  # журнал завёлся позже подъёма (миграция с базового коммита)
    import model_registry
    model_registry.reset_discovered()
    # записи нет — v2 не планируется: умолчание остаётся рецептом (находка 1)
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert hw_run.main(["models", "--refresh"]) == 0
    text = capsys.readouterr().out
    assert f"подъём: glm/opencode2 {OC3} → {OC4} (проба ok, проверка ночью)" in text
    [record] = promotions(rig)
    assert (record["kind"], record["from"], record["to"], record["reason"]) == (
        "promote", OC3, OC4, "probe_ok")
    assert isinstance(record["ts"], float) and record["provider"] == "zai-coding-plan"
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    # повторный refresh дубля не пишет
    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    assert len(promotions(rig)) == 1
    # ночная проверка оценивает принятый подъём и при худшей оценке откатывает его
    seed_runs(rig, OC3, "code", ok=6, failed=0)   # прежняя: 1.0
    seed_runs(rig, OC4, "code", ok=0, failed=6)   # новая: хуже прежней
    lines = models_discovered.check_promotions()
    assert any("откат: оценка ниже прежней" in line and OC4 in line for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert [row["kind"] for row in promotions(rig)] == ["promote", "demote"]


def _multi_lift_world(rig, *newer) -> None:
    """Мир с несколькими подъёмами подряд: каталог знает новые версии, их пробы записаны
    в обзор напрямую (проба исполнителя останавливается на новейшей), журнал пуст."""
    rig.catalogs["opencode2"].extend(newer)
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    for mid in newer:
        rig.record_probe("opencode2", mid)


def test_several_lifts_in_a_row_fall_back_record_by_record(rig, capsys):
    """PR-4a, инвариант 1 (возврат ревью 3, остаток класса): у связки несколько подъёмов
    подряд — запись promote стоит у КАЖДОЙ версии, которая может стать действующей. Откат
    новейшей (v3, оценка хуже) возвращает v2, и у v2 запись уже есть: повторная проверка
    откатывает и её — умолчание возвращается к рецепту, журнал согласован. Ни одна версия
    не работает без записи."""
    _multi_lift_world(rig, OC4, OC5)
    assert hw_run.main(["models", "--refresh"]) == 0  # журнал моложе подъёмов: обе записи сразу
    text = capsys.readouterr().out
    assert f"подъём: glm/opencode2 {OC3} → {OC5} (проба ok, проверка ночью)" in text
    assert f"подъём: glm/opencode2 {OC3} → {OC4} (запас после отката, проверка ночью)" in text
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC5
    records = {(row["kind"], row["to"]): row for row in promotions(rig)}
    assert set(records) == {("promote", OC5), ("promote", OC4)}
    assert records[("promote", OC5)]["from"] == OC3 and records[("promote", OC5)]["reason"] == "probe_ok"
    assert records[("promote", OC4)]["from"] == OC3 and records[("promote", OC4)]["reason"] == "probe_ok"
    # v5 хуже прежней, у v4 ещё мало данных: откат только v5 — умолчание v4, запись у неё есть
    seed_runs(rig, OC3, "code", ok=6, failed=0)
    seed_runs(rig, OC5, "code", ok=0, failed=6)
    seed_runs(rig, OC4, "code", ok=2, failed=0)
    lines = models_discovered.check_promotions()
    assert any("откат" in line and OC5 in line for line in lines), lines
    assert any("решения нет: мало данных у новой версии" in line and OC4 in line for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    assert ("promote", OC4) in {(row["kind"], row["to"]) for row in promotions(rig)}
    # v4 тоже хуже (появились записи): откат и её — умолчание по рецепту models.yaml
    seed_runs(rig, OC4, "code", ok=0, failed=6)
    lines = models_discovered.check_promotions()
    assert any("откат" in line and OC4 in line for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert [row["kind"] for row in promotions(rig)] == ["promote", "promote", "demote", "demote"]
    assert models_discovered.check_promotions() == ["проверка подъёмов: ждущих проверки подъёмов нет"]


def test_v2_overview_migration_with_two_ok_probes_records_every_lift(rig, capsys):
    """Возврат ревью 3, находка 1 (блокирующая), сценарий ревью: миграция обзора v2 с двумя
    успешными пробами и пустым журналом. Обе новые версии плохи против рецепта (1.0 против
    0.0): проверка откатывает обе — сначала новейшую, затем ту, что стала действующей.
    Умолчание возвращается к models.yaml, а не остаётся на непрозрачной версии без записи."""
    _multi_lift_world(rig, OC4, OC5)
    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    seed_runs(rig, OC3, "code", ok=6, failed=0)   # рецепт: 1.0
    seed_runs(rig, OC4, "code", ok=0, failed=6)   # обе новые: 0.0
    seed_runs(rig, OC5, "code", ok=0, failed=6)
    lines = models_discovered.check_promotions()
    assert any("откат" in line and OC5 in line for line in lines), lines
    assert any("откат" in line and OC4 in line for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    kinds = [(row["kind"], row["to"]) for row in promotions(rig)]
    assert kinds.count(("demote", OC4)) == 1 and kinds.count(("demote", OC5)) == 1
    # повторная проверка молчать не может: обе версии с записью, обе решены
    assert models_discovered.check_promotions() == ["проверка подъёмов: ждущих проверки подъёмов нет"]


def test_empty_but_valid_journal_gets_the_serving_lift_adopted(rig, capsys):
    """PR-4a, инвариант 1, путь починки журнала: записи потеряны (журнал опустели руками) —
    версия без записи не поднимается (умолчание — рецепт), ночная проверка не молчит
    «ждущих нет», а дописывает запись «adopted» и дальше решает по ней как обычно."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    promotions_path(rig).write_text("", encoding="utf-8")  # записи потеряны, файл валиден
    import model_registry
    model_registry.reset_discovered()
    assert model_registry.promotions_broken() is False
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3  # без записи — рецепт
    lines = models_discovered.check_promotions()
    assert any(f"подъём: glm/opencode2 {OC3} → {OC4} (запись восстановлена, проверка ночью)"
               in line for line in lines), lines
    [adopted] = promotions(rig)
    assert (adopted["kind"], adopted["from"], adopted["to"], adopted["reason"]) == (
        "promote", OC3, OC4, "adopted")
    # запись появилась — версия поднимается, дальнейшая проверка решает по ней как обычно
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    seed_runs(rig, OC3, "code", ok=6, failed=0)
    seed_runs(rig, OC4, "code", ok=0, failed=6)
    lines = models_discovered.check_promotions()
    assert any("откат: оценка ниже прежней" in line and OC4 in line for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3


def test_demote_backfills_the_record_of_the_fallback_version(rig):
    """PR-4a, инвариант 1, «журнал раньше состояния» внутри журнала: если запись запасной
    версии потеряна (журнал правили руками), откат действующей ДОПИСЫВАЕТ её запись promote
    ДО записи demote — версия не становится действующей без записи, ночная проверка может
    откатить и её."""
    _multi_lift_world(rig, OC4, OC5)
    assert hw_run.main(["models", "--refresh"]) == 0
    # запись v4 потеряна (в журнале осталась только действующая v5)
    [kept] = [row for row in promotions(rig) if row["to"] == OC5]
    import model_registry
    promotions_path(rig).write_text(json.dumps(kept) + "\n", encoding="utf-8")
    model_registry.reset_discovered()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC5
    seed_runs(rig, OC3, "code", ok=6, failed=0)
    seed_runs(rig, OC5, "code", ok=0, failed=6)
    lines = models_discovered.check_promotions()
    assert any(f"{OC3} → {OC4} (запись восстановлена перед откатом" in line for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    records = promotions(rig)
    assert [row["kind"] for row in records] == ["promote", "promote", "demote"]
    assert records[1]["to"] == OC4 and records[1]["from"] == OC3  # запись ДО отката
    # запасная с восстановленной записью откатывается как обычная
    seed_runs(rig, OC4, "code", ok=0, failed=6)
    models_discovered.check_promotions()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3


def test_promote_base_is_the_really_replaced_version_not_the_recipe(rig, capsys):
    """Возврат ревью 2, круга 3, находка 2 (блокирующая), инвариант 2: каталог убирает
    действующую версию и возвращает более новую — запись promote получает «от» = версия,
    реально действовавшая перед этим подъёмом (последнее действующее умолчание), а не рецепт.
    Иначе ночная проверка сравнивает подъём с рецептом без данных («решения нет») и не
    откатывает его даже при шести сбоях у новой и шести успехах у заменённой."""
    # каталог v1: новейшая версия OC5, её проба ok; запись для неё потеряна (журнал пуст)
    rig.catalogs["opencode2"] = [OC3, OC5]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    rig.record_probe("opencode2", OC5)
    # каталог v2: OC5 исчезла, вернулась OC4; её проба ok и запись promote — OC4 действующая
    rig.catalogs["opencode2"] = [OC3, OC4]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    rig.record_probe("opencode2", OC4)
    record_promote(rig, "glm", "opencode2", OC3, OC4, provider="zai-coding-plan")
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4  # действующая до подъёма
    # каталог v3: OC4 исчезла, OC5 снова в каталоге (проба пережила исчезновение)
    rig.catalogs["opencode2"] = [OC3, OC5]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC5  # подъём снова действует
    [record] = [row for row in promotions(rig) if row["to"] == OC5]
    assert (record["kind"], record["from"]) == ("promote", OC4)  # база — заменённая версия, не рецепт
    # ночная проверка: 6 успехов у заменённой OC4, 6 сбоев у подъёма OC5 — откат
    seed_runs(rig, OC4, "code", ok=6, failed=0)
    seed_runs(rig, OC5, "code", ok=0, failed=6)
    lines = models_discovered.check_promotions()
    assert any("откат: оценка ниже прежней" in line and f"{OC4} → {OC5}" in line
               for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3  # OC4 нет в каталоге — рецепт
    assert [row["kind"] for row in promotions(rig)] == ["promote", "promote", "demote"]


def test_adopted_base_is_the_serving_default_not_always_the_recipe(rig, capsys):
    """Круга 3, находка 2, соседний путь (adopted): подъём без записи adopt'ится от умолчания,
    реально действовавшего перед ним, — верхняя записанная версия, а не рецепт вслепую,
    когда журнал знает более низкую действующую (записи терялись руками)."""
    rig.catalogs["opencode2"] = [OC3, OC4, OC5]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    rig.record_probe("opencode2", OC4)
    rig.record_probe("opencode2", OC5)
    # действующая OC4 с записью; запись OC5 потеряна (журнал правили руками)
    record_promote(rig, "glm", "opencode2", OC3, OC4, provider="zai-coding-plan")
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    lines = models_discovered.check_promotions()
    assert any(f"подъём: glm/opencode2 {OC4} → {OC5} (запись восстановлена" in line
               for line in lines), lines
    [adopted] = [row for row in promotions(rig) if row["to"] == OC5]
    assert (adopted["kind"], adopted["from"], adopted["reason"]) == ("promote", OC4, "adopted")
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC5


def test_compaction_shrinks_an_over_limit_journal_and_keeps_demotes_readable(rig):
    """Возврат ревью 2, находка 4: свёртка переполненного журнала читает его целиком, а не тем
    же рабочим лимитом, что читатель: файл ужимается до лимита, записи читаемы — подбор
    модели не теряет действующие откаты."""
    mr = models_discovered.model_registry
    path = promotions_path(rig)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [mr.promotion_record(mr.PROMOTE, "glm", "opencode2", OC3, f"zai-coding-plan/glm-6.{n % 12}",
                                 "probe_ok", provider="zai-coding-plan", now=1700000000.0 + n)
            for n in range(600)]
    demote = mr.promotion_record(mr.DEMOTE, "glm", "opencode2", OC3, "zai-coding-plan/glm-6.5",
                                  "score_code_0.30_vs_0.90", provider="zai-coding-plan",
                                  task_type="code", now=1700000700.0)
    rows.append(demote)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    mr.reset_discovered()
    assert path.stat().st_size > mr.PROMOTIONS_MAX_BYTES  # файл перерос рабочий лимит
    models_discovered._compact_promotions(path)
    assert path.stat().st_size <= mr.PROMOTIONS_MAX_BYTES  # свёртка его уменьшила
    kept = mr.read_promotions(path)
    assert kept and kept[-1] == demote  # действующий откат читается
    view = mr.promotions_view(path)
    assert mr.promotion_status(view[("glm", "opencode2", "zai-coding-plan")]["zai-coding-plan/glm-6.5"]) == "demoted"


def test_worse_score_past_min_samples_demotes_and_the_plan_returns(rig, capsys):
    """PR-4: после min_samples записей оценка новой версии ниже прежней больше margin —
    demote: следующий план берёт прежнюю версию, запись с причиной написана."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    seed_runs(rig, OC3, "code", ok=6, failed=0)   # прежняя: 1.0
    seed_runs(rig, OC4, "code", ok=2, failed=4)   # новая: ~0.33 < 1.0 - 0.05
    lines = models_discovered.check_promotions()
    [promote, demote] = promotions(rig)
    assert demote["kind"] == "demote" and demote["to"] == OC4 and demote["from"] == OC3
    assert demote["reason"].startswith("score_code_") and demote["task_type"] == "code"
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert any("откат: оценка ниже прежней" in line and OC4 in line for line in lines)
    assert hw_run.main(["models"]) == 0
    assert f"подъёмы версий: glm/opencode2 {OC3} → {OC4} (откачен: {demote['reason']})" in capsys.readouterr().out


def test_not_worse_score_confirms_the_promotion(rig):
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    seed_runs(rig, OC3, "code", ok=5, failed=1)   # 0.83
    seed_runs(rig, OC4, "code", ok=5, failed=1)   # не ниже прежней
    seed_price(rig, OC3, accepts=5, returns_=1)   # цена не хуже: 6 цепочек, 5 принятых
    seed_price(rig, OC4, accepts=5, returns_=1)
    lines = models_discovered.check_promotions()
    assert any("подтверждён" in line for line in lines), lines
    assert promotions(rig)[-1]["kind"] == "confirm"
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    # рискованное ревю не едет и на подтверждённую поднятую версию — только рецепт (PR-4a)
    assert hw_run.resolve_plan("glm-oc", confirmed_only=True)["resolved_model_id"] == OC3


def test_too_few_samples_is_no_decision_and_keeps_the_lift(rig):
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    seed_runs(rig, OC3, "code", ok=6, failed=0)
    seed_runs(rig, OC4, "code", ok=2, failed=0)  # меньше min_samples
    lines = models_discovered.check_promotions()
    assert any("решения нет: мало данных у новой версии" in line for line in lines), lines
    assert len(promotions(rig)) == 1  # только promote
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4


def test_worse_price_of_the_accepted_result_demotes_the_lift(rig):
    """PR-4a, инвариант 2 (владелец 04.12.2026): качество одинаково, но попыток на принятый
    результат у новой версии больше на больше rework_margin (обе цены известны) — demote.
    Причина называет цену; умолчание возвращается к прежней версии."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    # качество одинаково: 2 принятых из 7 у обеих (0.29); цена: у прежней 3.5 попытки на
    # принятую (7 цепочек, 2 принятых), у новой 7.0 (все принятые одной цепочкой)
    seed_price(rig, OC3, accepts=2, returns_=5)
    seed_price(rig, OC4, accepts=2, returns_=5, accept_chain="acc")
    lines = models_discovered.check_promotions()
    assert any("откат: цена принятого результата хуже прежней" in line and OC4 in line
               for line in lines), lines
    [promote, demote] = promotions(rig)
    assert demote["kind"] == "demote" and demote["to"] == OC4 and demote["from"] == OC3
    assert demote["reason"].startswith("price_code_") and demote["task_type"] == "code"
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3


def test_confirm_needs_a_price_decision_in_every_task_type_with_work(rig):
    """Находка 2 (блокирующая), инвариант 2, возврат ревью 4: у обеих версий по 6 принятых
    задач code и по 6 успешных прогонов large без вердиктов — цена известна только для code.
    confirm не пишется: по типу large решения нет (цена неизвестна), статус остаётся
    «ждёт проверки», строка «решения нет» называет тип large. Поздние вердикты по large
    ещё приводят к автооткату (подтверждение целиком не срезало проверку)."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    seed_price(rig, OC3, "code", accepts=6, returns_=0)   # 6 принятых задач code
    seed_price(rig, OC4, "code", accepts=6, returns_=0)
    seed_runs(rig, OC3, "large", ok=6, failed=0)          # прогоны large без вердиктов
    seed_runs(rig, OC4, "large", ok=6, failed=0)
    lines = models_discovered.check_promotions()
    assert any("решения нет" in line and "large" in line for line in lines), lines
    assert not any("подтверждён" in line for line in lines), lines
    assert [row["kind"] for row in promotions(rig)] == ["promote"]  # confirm не написан
    import model_registry
    view = model_registry.promotions_view()
    assert model_registry.promotion_status(
        view[("glm", "opencode2", "zai-coding-plan")][OC4]) == "pending"  # статус сохранён
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    # поздние вердикты по large: цена видна, новая дороже прежней — автооткат работает
    seed_price(rig, OC3, "large", accepts=2, returns_=5)
    seed_price(rig, OC4, "large", accepts=2, returns_=5, accept_chain="acc")
    lines = models_discovered.check_promotions()
    assert any("откат" in line and OC4 in line for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3


def test_confirm_needs_enough_data_in_every_task_type_with_work(rig):
    """Инвариант 2 (возврат ревью 4, находка 2, «данных мало»): тип с работой, но с данными
    меньше min_samples, не игнорируется — confirm не пишется, решения нет, строка называет
    тип; тип без работы у новой версии по-прежнему не решает."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    seed_price(rig, OC3, "code", accepts=6, returns_=0)
    seed_price(rig, OC4, "code", accepts=6, returns_=0)
    seed_runs(rig, OC3, "check", ok=6, failed=0)  # у новой в check работы меньше min_samples
    seed_runs(rig, OC4, "check", ok=2, failed=0)
    lines = models_discovered.check_promotions()
    assert any("решения нет" in line and "check" in line for line in lines), lines
    assert not any("подтверждён" in line for line in lines), lines
    assert [row["kind"] for row in promotions(rig)] == ["promote"]


def test_unknown_price_is_no_decision_and_keeps_the_lift(rig):
    """PR-4a, инвариант 2: цена принятого результата неизвестна (вердиктов нет) — решения
    нет, и это сказано прямо: «не дороже» не доказано, статус остаётся «ждёт проверки»,
    подъём не подтверждается и не откатывается."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    seed_runs(rig, OC3, "code", ok=6, failed=0)   # качество одинаково
    seed_runs(rig, OC4, "code", ok=6, failed=0)
    lines = models_discovered.check_promotions()
    assert any("решения нет: цена принятого результата: данных мало" in line and OC4 in line
               for line in lines), lines
    assert len(promotions(rig)) == 1  # только promote
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4


TWO_PROVIDER_ROSTER = """\
models:
  - id: glm-oc
    hw_run: {cli: opencode2, provider: zai-coding-plan, family: glm}
  - id: glm-oc2
    hw_run: {cli: opencode2, provider: zai-coding-alt, family: glm}
scoring:
  min_samples: 5
  half_life_days: 14.0
  promote_margin: 0.05
"""


def test_foreign_route_results_do_not_decide_the_promotion(rig, tmp_path, monkeypatch):
    """Блокер владельца на включение автоотката (возвраты 1-2): одинаковые ключи моделей в
    двух маршрутах (связки различаются провайдером). Чужие результаты другого исполнителя
    выборку не дают: без своих записей у связки версия остаётся pending (решения нет),
    чужая оценка не может ни подтвердить, ни откатить; своя выборка решает как обычно."""
    roster = tmp_path / "roster-two.yaml"
    roster.write_text(TWO_PROVIDER_ROSTER, encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    assert {(row["kind"], row["provider"]) for row in promotions(rig)} == {
        ("promote", "zai-coding-plan"), ("promote", "zai-coding-alt")}
    # у zai-coding-plan своих записей OC4 нет — только чужие (glm-oc2); у zai-coding-alt свои
    seed_runs(rig, OC3, "code", ok=6, failed=0, agent="glm-oc2")
    seed_runs(rig, OC4, "code", ok=0, failed=6, agent="glm-oc2")
    lines = models_discovered.check_promotions()
    assert any("решения нет: мало данных у новой версии" in line and "zai-coding-plan" in line
               for line in lines), lines
    assert any("откат" in line and "zai-coding-alt" in line for line in lines), lines
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4   # своя связка — pending
    assert hw_run.resolve_plan("glm-oc2")["resolved_model_id"] == OC3  # своя связка — откат
    demoted = [row for row in promotions(rig) if row["kind"] == "demote"]
    assert [row["provider"] for row in demoted] == ["zai-coding-alt"]


def test_demoted_version_is_not_lifted_again_by_later_refresh(rig, capsys):
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    seed_runs(rig, OC3, "code", ok=6, failed=0)
    seed_runs(rig, OC4, "code", ok=0, failed=6)
    models_discovered.check_promotions()
    # следующий refresh/probe не поднимает откаченную версию и не пишет новых записей
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    text = capsys.readouterr().out
    assert "подъём:" not in text
    assert len(promotions(rig)) == 2  # promote + demote, дубля нет
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    # снятие отката возвращает версию словом владельца
    assert hw_run.main(["models", "--clear-demote", "glm", "opencode2", OC4]) == 0
    text = capsys.readouterr().out
    assert f"откат снят: glm/opencode2 {OC3} → {OC4}" in text
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    assert promotions(rig)[-1]["kind"] == "clear"


def test_clear_demote_refuses_when_there_is_no_such_demotion(rig, capsys):
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    assert hw_run.main(["models", "--clear-demote", "glm", "opencode2", OC4]) == 2
    assert "откат не снят" in json_out(capsys)["reason"]


def test_old_v1_overview_is_named_and_rewritten_by_refresh(rig, capsys):
    """PR-4: живой файл обзора формата v1 — обзора нет с названной причиной (не молча),
    refresh переписывает его в v2; история v1-проб не переносится (они не были изолированными)."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    assert rig.data()["probes"]["opencode2"][OC4]["status"] == "ok"
    payload = rig.data()
    payload["version"] = 1
    rig.state.write_text(json.dumps(payload), encoding="utf-8")
    import model_registry
    model_registry.reset_discovered()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3  # v1 подъём не даёт
    assert hw_run.main(["models"]) == 0
    assert "обзор моделей: старый формат (v1) — только models.yaml" in capsys.readouterr().out
    assert hw_run.main(["models", "--refresh"]) == 0
    data = rig.data()
    assert data["version"] == 2 and data["probes"] == {}  # v1-пробы не наследуются
    text = capsys.readouterr().out
    assert ("обзор: прежний файл не годился (старый формат (v1)) — переписан начисто, "
            "его пробы не наследуются") in text
    assert "подъём:" not in text  # проб нет — умолчание yaml
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3


def test_risk_flagged_review_does_not_run_an_unchecked_lifted_version(rig):
    """PR-4: объявление ревю с признаками риска (launch path знает его до family_block) не
    запускает поднятую, но не прошедшую проверку откатом версию: без риска — новая, с риском
    до подтверждения — models.yaml, после confirm — снова новая."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    plan = hw_run._task_plan("glm-oc", None, None, "code", "review", False)
    assert plan["resolved_model_id"] == OC4  # ревю без объявления риска — как обычный запуск
    risky = ("some-author", ["prod"], None)
    plan = hw_run._task_plan("glm-oc", None, None, "code", "review", False, review=risky)
    assert plan["resolved_model_id"] == OC3
    plan = hw_run._task_plan("glm-oc", None, None, "code", "review", False,
                             review=("some-author", [], None))  # автор без признаков риска
    assert plan["resolved_model_id"] == OC4
    seed_runs(rig, OC3, "code", ok=5, failed=1)
    seed_runs(rig, OC4, "code", ok=5, failed=1)
    seed_price(rig, OC3, accepts=5, returns_=1)
    seed_price(rig, OC4, accepts=5, returns_=1)
    models_discovered.check_promotions()  # подтвердил
    plan = hw_run._task_plan("glm-oc", None, None, "code", "review", False, review=risky)
    # и после confirm рискованное ревью остаётся на рецепте (PR-4a); без риска — новая
    assert plan["resolved_model_id"] == OC3
    plan = hw_run._task_plan("glm-oc", None, None, "code", "review", False)
    assert plan["resolved_model_id"] == OC4


EXACT_ROSTER = """\
models:
  - id: sol-pi
    can: [worker, reviewer]
    cost: expensive
    hw_run: {cli: pi, provider: openai-codex, family: sol}
  - id: glm-pi
    can: [worker]
    hw_run: {cli: pi, provider: zai-coding-cn, family: glm}
hw_run_aliases:
  terra: sol-pi
"""
EXACT_REGISTRY = """\
models: {}
families:
  sol:
    vendor: gpt
    latest: gpt-6.2-sol
    recipes:
      pi:
        default_model: gpt-6.2-sol
        models:
          gpt-6.2-sol:
            efforts: {low: low, high: high, max: max}
            default_effort: high
  glm:
    vendor: glm
    latest: glm-5.3
    recipes:
      pi:
        default_model: glm-5.3
        models:
          glm-5.3:
            efforts: {low: low, high: high, max: max}
            default_effort: max
"""
SOL_LIFT = "gpt-6.9-sol"  # вымышленная версия: поднята обзором, записи и подтверждения нет


def _sol_lifted_world(tmp_path, monkeypatch):
    """Вымышленный мир exact-ревью: sol-pi (класс Codex, вендор gpt), автор семейства glm,
    обзор поднял новую версию sol: запись promote есть, подтверждения нет (ждёт проверки)."""
    review = tmp_path / "review"
    review.mkdir(parents=True)
    monkeypatch.setenv("HW_RUN_ROSTER", str(tmp_path / "roster.yaml"))
    (tmp_path / "roster.yaml").write_text(EXACT_ROSTER, encoding="utf-8")
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(tmp_path / "models.yaml"))
    (tmp_path / "models.yaml").write_text(EXACT_REGISTRY, encoding="utf-8")
    monkeypatch.setenv("HW_RUN_MODELS_DISCOVERED", str(review / "models_discovered.json"))
    monkeypatch.setenv("HW_RUN_JOBS", str(tmp_path / "jobs"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    now = datetime.now(timezone.utc)
    iso = now.isoformat()
    payload = {"version": 2, "checked_at": iso, "checked_at_epoch": now.timestamp(),
               "previous_checked_at": None,
               "runtimes": {"pi": {"ids": [f"openai-codex/{SOL_LIFT}"], "checked_at": iso,
                                   "checked_at_epoch": now.timestamp(), "error": None, "added": []}},
               "probes": {"pi": {f"openai-codex/{SOL_LIFT}": {
                   "status": "ok", "at": iso, "at_epoch": now.timestamp(), "reason": None}}}}
    (review / "models_discovered.json").write_text(json.dumps(payload), encoding="utf-8")
    import model_registry
    record = model_registry.promotion_record(
        model_registry.PROMOTE, "sol", "pi", "gpt-6.2-sol", SOL_LIFT, "probe_ok",
        provider="openai-codex")
    (review / "promotions.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    model_registry.reset_discovered()


def test_exact_risky_review_admission_does_not_run_an_unchecked_lifted_version(tmp_path, monkeypatch):
    """Возврат ревью 2, находка 1: рискованное ревю в форме exact-допуска
    (--review-author-families + --review-risk, так зовёт его hw-review) — те же границы,
    что у явного объявления: поднятая обзором, но не подтверждённая версия не запускается
    (умолчание models.yaml); без признаков риска exact-допуск её берет."""
    _sol_lifted_world(tmp_path, monkeypatch)
    assert hw_run.resolve_plan("sol-pi")["resolved_model_id"] == SOL_LIFT  # подъём есть
    assert hw_run.resolve_plan("sol-pi", confirmed_only=True)["resolved_model_id"] == "gpt-6.2-sol"
    plan = hw_run._run_task_once("sol-pi", "demo", plan_only=True, task_mode="review",
                                 review_author_families=["glm"], review_risk=["security"],
                                 owner="orca:demo")
    assert plan["journal"]["resolved_model_id"] == "gpt-6.2-sol"  # риск — умолчание models.yaml
    plan = hw_run._run_task_once("sol-pi", "demo", plan_only=True, task_mode="review",
                                 review_author_families=["glm"], owner="orca:demo")
    assert plan["journal"]["resolved_model_id"] == SOL_LIFT  # без риска подъём допустим


def test_every_risky_review_flag_form_and_path_plans_the_recipe_version(tmp_path, monkeypatch):
    """PR-4a, инвариант 3: ревю с признаками риска не едет на поднятую версию ни в одной
    форме объявления (--reviews-author с --review-risk, --reviews-author-model, --reviews JOB
    с риском из квитанции, exact-допуск --review-author-families) и ни на одном пути подбора
    (замена при блоке квоты — _adopt_plan с confirmed_only, живая смена модели — _switch_plan):
    план берёт умолчание models.yaml. Без риска версия поднимается."""
    _sol_lifted_world(tmp_path, monkeypatch)
    assert hw_run.resolve_plan("sol-pi")["resolved_model_id"] == SOL_LIFT  # подъём есть
    # явное объявление: автор + риск
    plan = hw_run._run_task_once("sol-pi", "demo", plan_only=True, task_mode="review",
                                 reviews_author="glm-pi", review_risk=["prod"], owner="orca:demo")
    assert plan["journal"]["resolved_model_id"] == "gpt-6.2-sol"
    # объявление с моделью автора
    plan = hw_run._run_task_once("sol-pi", "demo", plan_only=True, task_mode="review",
                                 reviews_author="glm-pi", reviews_author_model="glm-5.3",
                                 review_risk=["prod"], owner="orca:demo")
    assert plan["journal"]["resolved_model_id"] == "gpt-6.2-sol"
    # --reviews JOB: риск — из квитанции проверяемого задания-правки
    job = tmp_path / "jobs" / "fix-1"
    job.mkdir(parents=True)
    (job / "result.json").write_text(json.dumps({
        "mode": "implementation", "head_end": "a" * 64, "agent": "glm-pi",
        "model_key": "glm-5.3", "resolved_model_id": "glm-5.3"}), encoding="utf-8")
    (job / "request.json").write_text(json.dumps({
        "agent": "glm-pi", "model_key": "glm-5.3", "resolved_model_id": "glm-5.3",
        "review_risk": ["security"]}), encoding="utf-8")
    plan = hw_run._run_task_once("sol-pi", "demo", plan_only=True, task_mode="review",
                                 reviewed_job_id="fix-1", owner="orca:demo")
    assert plan["journal"]["resolved_model_id"] == "gpt-6.2-sol"
    # путь замены при блоке квоты и живая смена модели — тот же признак, тот же рецепт
    assert hw_run._adopt_plan("sol-pi", None, None, task_mode="review",
                              confirmed_only=True)["resolved_model_id"] == "gpt-6.2-sol"
    with pytest.raises(hw_run.HwRunError):
        hw_run._switch_plan("sol-pi", SOL_LIFT, task_mode="review",
                            review=("glm-pi", ["prod"], None))
    # без признаков риска ревью (и запуск без ревю) поднимает версию
    plan = hw_run._run_task_once("sol-pi", "demo", plan_only=True, task_mode="review",
                                 reviews_author="glm-pi", owner="orca:demo")
    assert plan["journal"]["resolved_model_id"] == SOL_LIFT


@pytest.mark.parametrize("flags", [
    {"reviews_author": "glm-pi", "review_risk": ["prod"]},
    {"reviews_author": "glm-pi", "reviews_author_model": "glm-5.3", "review_risk": ["prod"]},
    {"reviewed_job_id": "fix-1"},
], ids=["author+risk", "author+model+risk", "reviews-job"])
def test_risky_review_refuses_an_explicit_lifted_key_even_via_an_alias(tmp_path, monkeypatch, flags):
    """Возврат ревью 2, круга 3, находка 1 (блокирующая), инвариант 3: рискованное ревью с
    ЯВНЫМ ключом поднятой версии через алиас агента (легаси-имя terra разрешает ключ вне
    рецепта, а реестр уже знает его из обзора) не едет на подъём: итоговый ключ проверяется
    одной точкой ПОСЛЕ всех разрешений (hw_run._resolve_plan), не только входом умолчания.
    Формы объявления те же, что у умолчания: явный автор+риск, автор+модель+риск и --reviews
    JOB с риском из квитанции. Без риска явный ключ вне рецепта допустим как прежде (реестр
    его знает — это умолчание поднятой версии), и рецепт остаётся явным ключом с риском."""
    _sol_lifted_world(tmp_path, monkeypatch)
    if "reviewed_job_id" in flags:
        job = tmp_path / "jobs" / "fix-1"
        job.mkdir(parents=True, exist_ok=True)
        (job / "result.json").write_text(json.dumps({
            "mode": "implementation", "head_end": "a" * 64, "agent": "glm-pi",
            "model_key": "glm-5.3", "resolved_model_id": "glm-5.3"}), encoding="utf-8")
        (job / "request.json").write_text(json.dumps({
            "agent": "glm-pi", "model_key": "glm-5.3", "resolved_model_id": "glm-5.3",
            "review_risk": ["security"]}), encoding="utf-8")
    # подъём есть, и без риска явный ключ поднятой версии через алиас выбирается
    assert hw_run.resolve_plan("terra", SOL_LIFT)["resolved_model_id"] == SOL_LIFT
    with pytest.raises(hw_run.HwRunError) as refused:
        hw_run._run_task_once("terra", "demo", model=SOL_LIFT, plan_only=True,
                              task_mode="review", owner="orca:demo", **flags)
    assert "поднятую обзором" in str(refused.value)
    assert "доступные модели и уровни: gpt-6.2-sol" in str(refused.value)  # подсказка — только рецепт
    # рецепт остаётся явным ключом рискованного ревью, и путь смены/замены тот же отказ
    plan = hw_run._run_task_once("terra", "demo", model="gpt-6.2-sol", plan_only=True,
                                  task_mode="review", reviews_author="glm-pi",
                                  review_risk=["prod"], owner="orca:demo")
    assert plan["journal"]["resolved_model_id"] == "gpt-6.2-sol"
    with pytest.raises(hw_run.HwRunError):
        hw_run._switch_plan("sol-pi", SOL_LIFT, task_mode="review",
                            review=("glm-pi", ["prod"], None))
    with pytest.raises(hw_run.HwRunError):
        hw_run._adopt_plan("terra", SOL_LIFT, None, task_mode="review", confirmed_only=True)


def test_unreadable_promotions_file_is_named_not_silent(rig, capsys):
    """PR-4, возврат ревью 2: файл записей подъёмов, которому нельзя верить, не отключает ни
    отчёт, ни защиту молча — строка в `hw-run models` и в проверке откатов, а подъём закрыт:
    умолчание остаётся по models.yaml (fail closed), не «неограниченный подъём»."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    promotions_path(rig).write_text("not json\n", encoding="utf-8")
    import model_registry
    model_registry.reset_discovered()
    assert hw_run.main(["models"]) == 0
    assert "подъёмы версий: записи не читаются — откатов не видно, подъём закрыт (fail closed)" \
        in capsys.readouterr().out
    assert models_discovered.check_promotions() == ["проверка подъёмов: записи не читаются — проверить нельзя"]
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3  # журнал нечитаем — подъёма нет


def test_truncated_promotion_record_fails_closed_and_is_reported(rig, capsys):
    """Возврат ревью 2, находка 3: частично дописанная последняя строка журнала (обрезка
    записи demote) — журнал нечитаем: снятая версия не поднимается снова, а диагностика
    видит брак строкой, а не считает журнал читаемым."""
    rig.catalogs["opencode2"].append(OC4)
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    seed_runs(rig, OC3, "code", ok=6, failed=0)
    seed_runs(rig, OC4, "code", ok=0, failed=6)
    models_discovered.check_promotions()  # demote: OC4 больше не поднимается
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    raw = promotions_path(rig).read_bytes()
    promotions_path(rig).write_bytes(raw[:-5])  # запись demote дописана не вся
    import model_registry
    model_registry.reset_discovered()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3  # fail closed: без подъёма
    assert model_registry.promotions_broken() is True
    assert hw_run.main(["models"]) == 0
    assert "подъёмы версий: записи не читаются" in capsys.readouterr().out
    assert models_discovered.check_promotions() == ["проверка подъёмов: записи не читаются — проверить нельзя"]


def test_risky_review_refuses_lifted_key_from_another_family_of_same_program(tmp_path, monkeypatch):
    """PR-4a, круг 4 (блокер 1): lift_ids проверяет все семейства той же программы (cli),
    а не только семейство блока — рискованное ревью через алиас одного семейства (terra → sol-pi)
    отклоняет явный ключ версии, поднятой для другого семейства той же программы (glm на pi)."""
    import model_registry

    _sol_lifted_world(tmp_path, monkeypatch)
    glm_lift = "glm-5.9"
    disc_path = tmp_path / "review" / "models_discovered.json"
    payload = json.loads(disc_path.read_text(encoding="utf-8"))
    now = payload["checked_at"]
    now_ep = payload["checked_at_epoch"]
    payload["runtimes"]["pi"]["ids"].append(f"zai/{glm_lift}")
    payload["probes"]["pi"][f"zai/{glm_lift}"] = {
        "status": "ok", "at": now, "at_epoch": now_ep, "reason": None}
    disc_path.write_text(json.dumps(payload), encoding="utf-8")
    model_registry.reset_discovered()
    # sol/pi видит поднятую версию другого семейства glm той же программы pi
    assert glm_lift in model_registry.lift_ids({"family": "sol", "cli": "pi"})
    # Без риска алиас terra разрешает этот ключ из реестра; с риском — отказ
    assert hw_run.resolve_plan("terra", glm_lift)["resolved_model_id"] == glm_lift
    with pytest.raises(hw_run.HwRunError) as refused:
        hw_run._run_task_once("terra", "demo", model=glm_lift, plan_only=True,
                              task_mode="review", reviews_author="claude",
                              review_risk=["security"], owner="orca:demo")
    assert "поднятую обзором" in str(refused.value)


def test_returning_already_recorded_version_updates_baseline_from_replaced_version(rig, capsys):
    """PR-4a, круг 4 (блокер 2): когда уже записанная версия (OC4) возвращается из каталога
    после того, как умолчанием успела поработать другая версия (OC5), пишется новая запись
    promote с базой from=OC5 (кого OC4 реально заменила), а не старой базой OC3."""
    rig.catalogs["opencode2"] = [OC3, OC4]
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    # Каталог убирает OC4 и приносит OC5 -> OC5 становится действующей
    rig.catalogs["opencode2"] = [OC3, OC5]
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC5
    # Каталог убирает OC5 и возвращает уже записанную OC4 -> база должна стать OC5, не OC3
    rig.catalogs["opencode2"] = [OC3, OC4]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    last = promotions(rig)[-1]
    assert (last["kind"], last["from"], last["to"]) == ("promote", OC5, OC4)


def test_returning_cleared_version_does_not_overwrite_owner_clear(rig, capsys):
    """PR-4a, круг 5: решение владельца --clear-demote (status=cleared) не перезаписывается
    новым promote при возврате версии из каталога."""
    rig.catalogs["opencode2"] = [OC3, OC4]
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    seed_runs(rig, OC3, "code", ok=6, failed=0)
    seed_runs(rig, OC4, "code", ok=0, failed=6)
    models_discovered.check_promotions()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC3
    assert hw_run.main(["models", "--clear-demote", "glm", "opencode2", OC4]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    # Каталог временно убирает OC4 и делает умолчанием OC5 (другая версия, != clear.from),
    # затем убирает OC5 и возвращает OC4 — clear владельца не должен перезаписаться новым promote
    rig.catalogs["opencode2"] = [OC3, OC5]
    rig.flush()
    assert hw_run.main(["models", "--refresh", "--probe"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC5
    rig.catalogs["opencode2"] = [OC3, OC4]
    rig.flush()
    assert hw_run.main(["models", "--refresh"]) == 0
    capsys.readouterr()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4
    oc4_records = [r for r in promotions(rig) if r["to"] == OC4]
    assert oc4_records[-1]["kind"] == "clear"
    models_discovered.check_promotions()
    assert hw_run.resolve_plan("glm-oc")["resolved_model_id"] == OC4


def _fake_codex(tmp_path, monkeypatch, *, installed, cached, refresh_writes=True, refresh_exit=0):
    """Поддельный codex: --version печатает установленную версию; debug models (как настоящий)
    переписывает общий кэш своей client_version. Вызовы пишутся в calls.log."""
    bin_dir, home = tmp_path / "bin", tmp_path / "codex-home"
    bin_dir.mkdir()
    home.mkdir()
    cache, log = home / "models_cache.json", tmp_path / "calls.log"

    def write_cache(version, slugs):
        cache.write_text(json.dumps({"fetched_at": datetime.now(timezone.utc).isoformat(),
                                     "client_version": version,
                                     "models": [{"slug": s} for s in slugs]}), encoding="utf-8")

    write_cache(cached, ["gpt-old"])
    fresh = json.dumps({"fetched_at": "NOW", "client_version": installed,
                        "models": [{"slug": "gpt-new"}]})
    script = bin_dir / "codex"
    script.write_text(
        "#!/usr/bin/env python3\nimport sys, datetime\n"
        f"open({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"if sys.argv[1:] == ['--version']: print('codex-cli {installed}'); sys.exit(0)\n"
        "if sys.argv[1:] == ['debug', 'models']:\n"
        f"    if {refresh_writes!r}:\n"
        "        now = datetime.datetime.now(datetime.timezone.utc).isoformat()\n"
        f"        open({str(cache)!r}, 'w').write({fresh!r}.replace('NOW', now))\n"
        f"    sys.exit({refresh_exit})\n"
        "sys.exit(9)\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("CODEX_HOME", str(home))
    return write_cache, log


def test_codex_cache_from_other_version_is_refreshed_by_installed_one(tmp_path, monkeypatch):
    """Долгая сессия старой версии переписала общий кэш — обзор не теряет каталог codex:
    установленная версия обновляет кэш, и он читается снова."""
    _, log = _fake_codex(tmp_path, monkeypatch, installed="0.177.1", cached="0.172.0")
    assert models_discovered._collect_codex() == (frozenset({"gpt-new"}), None)
    assert log.read_text().splitlines() == ["--version", "debug models"]


def test_codex_cache_of_installed_version_is_not_refreshed(tmp_path, monkeypatch):
    _, log = _fake_codex(tmp_path, monkeypatch, installed="0.177.1", cached="0.177.1")
    assert models_discovered._collect_codex() == (frozenset({"gpt-old"}), None)
    assert log.read_text().splitlines() == ["--version"]


def test_codex_cache_expired_is_refreshed_and_refresh_failure_is_kept(tmp_path, monkeypatch):
    import check_roster_live
    import models_stale
    write_cache, log = _fake_codex(tmp_path, monkeypatch, installed="0.177.1", cached="0.177.1")
    cache = tmp_path / "codex-home" / "models_cache.json"
    old = json.loads(cache.read_text())
    old["fetched_at"] = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    cache.write_text(json.dumps(old), encoding="utf-8")
    ids, _ = check_roster_live.read_codex_cache_refreshed(models_stale.read_codex_cache, cache, "0.177.1")
    assert ids == {"gpt-new"} and log.read_text().splitlines() == ["debug models"]

    monkeypatch.setattr(check_roster_live, "run_catalog", lambda argv: ("", "exit_3"))
    cache.write_text(json.dumps(old), encoding="utf-8")
    ids, meta = check_roster_live.read_codex_cache_refreshed(models_stale.read_codex_cache, cache, "0.177.1")
    assert ids is None and meta["reason"] == "cache_date_expired" and meta["refresh"] == "exit_3"


def test_codex_cache_not_refreshed_when_program_version_is_unread(tmp_path, monkeypatch):
    """Версия программы не прочитана: повтор кэш не примет, лишний запуск codex не нужен."""
    import check_roster_live
    import models_stale
    _fake_codex(tmp_path, monkeypatch, installed="0.177.1", cached="0.177.1")
    cache = tmp_path / "codex-home" / "models_cache.json"
    old = json.loads(cache.read_text())
    old["fetched_at"] = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    cache.write_text(json.dumps(old), encoding="utf-8")
    monkeypatch.setattr(check_roster_live, "run_catalog", lambda argv: pytest.fail("refresh started"))
    ids, meta = check_roster_live.read_codex_cache_refreshed(models_stale.read_codex_cache, cache, None)
    assert ids is None and meta["reason"] == "cache_date_expired" and "refresh" not in meta


@pytest.mark.parametrize("writes,code", [(False, 0), (True, 3)])
def test_codex_refresh_that_fails_keeps_the_refusal(tmp_path, monkeypatch, writes, code):
    """Обновление не записало кэш своей версией или упало — каталог по-прежнему не прочитан."""
    _, log = _fake_codex(tmp_path, monkeypatch, installed="0.177.1", cached="0.172.0",
                         refresh_writes=writes, refresh_exit=code)
    assert models_discovered._collect_codex() == (None, "cache_client_mismatch")
    assert log.read_text().splitlines() == ["--version", "debug models"]
