"""Тесты сторожа платных раннеров CI (наряд ci-paid-audit, правила 1–4).

Сеть не используется: ``gh`` подменяется скриптом-заглушкой (env
``CI_AUDIT_GH``), который раздаёт YAML-фикстуры из каталога ``CI_AUDIT_FIXTURE``
в структуре ``<owner>_<repo>/<path>``: каталог — список файлов workflow,
файл — содержимое workflow.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ci_paid_runner_audit.py"

ROUTER_OK = """\
name: CI runner route
on:
  workflow_call:
    inputs:
      self_labels:
        default: '["self-hosted", "hollywool-hw"]'
        type: string
      cloud_labels:
        default: '["ubuntu-latest"]'
        type: string
jobs:
  route:
    runs-on: router
    steps:
      - run: echo decide
"""

# правило 2 нарушено: route стоит на ubuntu-latest, не на `router`
ROUTER_BAD = ROUTER_OK.replace("runs-on: router", "runs-on: ubuntu-latest")

WF_PAID = """\
name: build
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo hi
"""

# правило 3: выражение — вывод маршрутизатора, не нарушение
WF_EXPRESSION = """\
name: build
on: push
jobs:
  build:
    runs-on: ${{ fromJSON(needs.route.outputs.runs_on) }}
    steps:
      - run: echo hi
"""

# список меток своих раннеров — не нарушение
WF_SELF_LABELS = """\
name: build
on: push
jobs:
  build:
    runs-on: [self-hosted, hollywool-hw]
    steps:
      - run: echo hi
"""


def write_repo(root: Path, repo: str, workflows: dict[str, str]) -> None:
    base = root / repo.replace("/", "_") / ".github" / "workflows"
    base.mkdir(parents=True)
    for name, text in workflows.items():
        (base / name).write_text(text, encoding="utf-8")


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    """Заглушка gh: раздаёт YAML-фикстуры, код 1/вывод ошибки — по флагу."""
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    stub = tmp_path / "bin" / "gh"
    stub.parent.mkdir()
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import base64, json, os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "fail = os.environ.get('CI_AUDIT_FAIL_REPO', '')\n"
        "if fail and fail in args[-1]:\n"
        "    print('API failure stub', file=sys.stderr); sys.exit(1)\n"
        "parts = args[-1].split('/')  # api repos/<owner>/<repo>/contents/<path>\n"
        "path = pathlib.Path(os.environ['CI_AUDIT_FIXTURE']) / (parts[1] + '_' + parts[2]) / '/'.join(parts[4:])\n"
        "if path.is_dir():\n"
        "    print(json.dumps([{'name': p.name, 'type': 'file', 'path': p.name}\n"
        "                      for p in sorted(path.iterdir())]))\n"
        "else:\n"
        "    print(json.dumps({'content': base64.b64encode(path.read_bytes()).decode()}))\n",
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("CI_AUDIT_GH", str(stub))
    monkeypatch.setenv("CI_AUDIT_FIXTURE", str(fixture))
    return fixture


def run_audit(repos_file: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repos-file", str(repos_file)],
        capture_output=True, text=True,
    )


def repos_file(tmp_path: Path, *repos: str) -> Path:
    p = tmp_path / "repos.txt"
    p.write_text("\n".join(repos) + "\n", encoding="utf-8")
    return p


def test_rule1_paid_runner_outside_router(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"ci-router.yml": ROUTER_OK, "build.yml": WF_PAID})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 1
    assert "o/r:build.yml:build: платный раннер вне маршрутизатора" in out.stdout


def test_rule2_router_job_not_on_router_label(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"ci-router.yml": ROUTER_BAD})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 1
    assert ("o/r:ci-router.yml:route: выбор на платном или общем раннере"
            in out.stdout)


def test_rule3_expression_runs_on_is_not_violation(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"build.yml": WF_EXPRESSION})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 0, out.stdout
    assert out.stdout.strip() == ""


def test_rule4_router_default_ubuntu_latest_is_not_violation(fake_gh, tmp_path):
    # default cloud_labels с ubuntu-latest внутри ci-router.yml — облачные
    # метки, которые выбирает маршрутизатор; нарушение только job route.
    write_repo(fake_gh, "o/r", {"ci-router.yml": ROUTER_OK})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 0, out.stdout
    assert "ubuntu-latest" not in out.stdout


def test_self_hosted_label_list_is_not_violation(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"build.yml": WF_SELF_LABELS})
    assert run_audit(repos_file(tmp_path, "o/r")).returncode == 0


def test_api_failure_marks_repo_unverified_others_still_checked(fake_gh, tmp_path):
    write_repo(fake_gh, "o/good", {"build.yml": WF_SELF_LABELS})
    write_repo(fake_gh, "o/bad", {"build.yml": WF_PAID})
    repos = repos_file(tmp_path, "o/bad", "o/good")
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "--repos-file", str(repos)],
        capture_output=True, text=True,
        env={**os.environ, "CI_AUDIT_FAIL_REPO": "o/bad"},
    )
    # bad не проверен, good прочитан без нарушений -> rc 2, строка «не проверен»
    assert out.returncode == 2
    assert "не проверен o/bad" in out.stdout


def test_rc_each_outcome(fake_gh, tmp_path):
    write_repo(fake_gh, "o/clean", {"build.yml": WF_SELF_LABELS})
    write_repo(fake_gh, "o/dirty", {"build.yml": WF_PAID})
    # 0: прочитано, нарушений нет
    assert run_audit(repos_file(tmp_path, "o/clean")).returncode == 0
    # 1: нарушение
    assert run_audit(repos_file(tmp_path, "o/dirty")).returncode == 1
    # 2: репозиторий не читается
    assert run_audit(repos_file(tmp_path, "o/missing")).returncode == 2


def test_broken_yaml_becomes_unverified_not_crash(fake_gh, tmp_path):
    write_repo(fake_gh, "o/broken", {"bad.yml": "jobs: [oops"})
    write_repo(fake_gh, "o/next", {"build.yml": WF_SELF_LABELS})
    out = run_audit(repos_file(tmp_path, "o/broken", "o/next"))
    assert out.returncode == 2
    assert "не проверен o/broken: .github/workflows/bad.yml" in out.stdout


def test_unread_repo_wins_rc_over_violation(fake_gh, tmp_path):
    # нарушение + непрочитанный репозиторий -> rc 2 (нужен доскан)
    write_repo(fake_gh, "o/dirty", {"build.yml": WF_PAID})
    out = run_audit(repos_file(tmp_path, "o/dirty", "o/missing"))
    assert out.returncode == 2
    assert "платный раннер вне маршрутизатора" in out.stdout
    assert "не проверен o/missing" in out.stdout

ROUTER_EXPR_CLOUD = ROUTER_OK.replace("runs-on: router",
                                      "runs-on: ${{ 'ubuntu-latest' }}")
ROUTER_EXPR_FALLBACK = ROUTER_OK.replace(
    "runs-on: router", "runs-on: ${{ vars.CI_ROUTE_RUNNER || 'router' }}")


def test_rule2_expression_without_router_is_violation(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"ci-router.yml": ROUTER_EXPR_CLOUD})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 1
    assert "o/r:ci-router.yml:route: выбор на платном или общем раннере" in out.stdout


def test_rule2_expression_with_router_is_fine(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"ci-router.yml": ROUTER_EXPR_FALLBACK})
    assert run_audit(repos_file(tmp_path, "o/r")).returncode == 0


# Решение владельца 23.11 (ci/router-overflow): у Vostos007/hollywool-agents нет
# своего бесплатного раннера `router`; выбор раннера стоит секунды облака, поэтому
# route этого единственного репозитория может идти на GitHub-hosted.
ROUTER_AGENTS_EXPR = ROUTER_OK.replace(
    "runs-on: router", "runs-on: ${{ vars.CI_ROUTE_RUNNER || 'ubuntu-latest' }}")


def test_rule2_agents_ubuntu_fallback_is_the_owner_2311_decision(fake_gh, tmp_path):
    write_repo(fake_gh, "Vostos007/hollywool-agents", {"ci-router.yml": ROUTER_AGENTS_EXPR})
    assert run_audit(repos_file(tmp_path, "Vostos007/hollywool-agents")).returncode == 0


def test_rule2_agents_exception_stays_per_repo(fake_gh, tmp_path):
    write_repo(fake_gh, "o/other", {"ci-router.yml": ROUTER_AGENTS_EXPR})
    out = run_audit(repos_file(tmp_path, "o/other"))
    assert out.returncode == 1
    assert "выбор на платном или общем раннере" in out.stdout


def test_rule2_plain_router_label_still_fine_for_agents(fake_gh, tmp_path):
    write_repo(fake_gh, "Vostos007/hollywool-agents", {"ci-router.yml": ROUTER_OK})
    assert run_audit(repos_file(tmp_path, "Vostos007/hollywool-agents")).returncode == 0


def import_audit():
    import importlib.util
    spec = importlib.util.spec_from_file_location("audit", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_diag(tmp_path, text):
    d = tmp_path / "_diag"
    d.mkdir()
    (d / "Runner_20260927.log").write_text(text, encoding="utf-8")
    return d


LISTEN = "Listening for Jobs on Hub\n"
STUB_ACTIVE = "#!/bin/sh\necho active\nexit 0\n"
STUB_INACTIVE = "#!/bin/sh\necho inactive\nexit 3\n"


def stub_systemctl(tmp_path, monkeypatch, script):
    p = tmp_path / "bin"
    p.mkdir(exist_ok=True)
    f = p / "systemctl"
    f.write_text(script)
    f.chmod(0o755)
    monkeypatch.setenv("CI_AUDIT_SYSTEMCTL", str(f))


def test_rule5_active_runner_with_fresh_listening(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(
        tmp_path, "[error] blip\n" + LISTEN)))  # ошибка, потом восстановился
    v, u = mod.check_host_runner()
    assert v == [] and u == []


@pytest.fixture
def rotated_runner(tmp_path, monkeypatch):
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    diag = write_diag(tmp_path, "")
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(diag))
    return diag / "Runner_20260927.log"


@pytest.mark.parametrize("compressed", [False, True])
def test_rule5_recovers_copytruncate_prefix(rotated_runner, compressed):
    log = rotated_runner
    prefix = ("café\n" + LISTEN).encode()
    if compressed:
        log.with_suffix(".log.2.gz").write_bytes(gzip.compress(prefix))
        prefix = bytes(len(prefix)) + b"job started\n"
    log.with_suffix(".log.1").write_bytes(prefix)
    log.write_bytes(bytes(len(prefix)) + b"job finished\n")
    assert import_audit().check_host_runner() == ([], [])


@pytest.mark.parametrize("case", ["gap", "wrong_name", "short", "long", "symlink", "corrupt_gzip"])
def test_rule5_rejects_unproven_copytruncate_history(rotated_runner, case):
    log = rotated_runner
    prev = log.with_suffix(".log.1")
    prefix = LISTEN.encode()
    if case == "gap":
        log.with_suffix(".log.2.gz").write_bytes(gzip.compress(prefix))
    elif case == "wrong_name":
        log.with_name("Runner_other.log.1").write_bytes(prefix)
    elif case == "symlink":
        other = log.with_name("other")
        other.write_bytes(prefix)
        prev.symlink_to(other)
    elif case == "corrupt_gzip":
        log.with_suffix(".log.2.gz").write_bytes(gzip.compress(prefix)[:-5])
        prefix = bytes(len(prefix)) + b"job started\n"
        prev.write_bytes(prefix)
    else:
        prev.write_bytes(prefix)
        prefix = prefix + b"x" if case == "short" else prefix[:-1]
    log.write_bytes(bytes(len(prefix)) + b"job finished\n")
    violations, unverified = import_audit().check_host_runner()
    assert violations or unverified


@pytest.mark.parametrize("in_archive", [False, True])
def test_rule5_first_error_after_copytruncate_is_not_lost(rotated_runner, in_archive):
    log = rotated_runner
    prefix = LISTEN.encode()
    error = b"[error] connection closed\n"
    if in_archive:
        log.with_suffix(".log.2.gz").write_bytes(gzip.compress(prefix))
        prefix = bytes(len(prefix)) + error
    log.with_suffix(".log.1").write_bytes(prefix)
    log.write_bytes(bytes(len(prefix)) + (b"job finished\n" if in_archive else error))
    violations, _ = import_audit().check_host_runner()
    assert violations and "соединение потеряно" in violations[0]


def test_rule5_stopped_runner_is_violation(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_INACTIVE)
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, LISTEN)))
    v, _ = mod.check_host_runner()
    assert v == ["host:systemd:github-runner-router: раннер router не запущен (is-active: inactive)"]


def test_rule5_connection_lost_after_listening(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(
        tmp_path, LISTEN + "[error] connection closed\n")))
    v, _ = mod.check_host_runner()
    assert v and "соединение потеряно" in v[0]


def test_rule5_recovers_after_error(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(
        tmp_path, LISTEN + "[error] connection closed\n" + LISTEN)))
    v, _ = mod.check_host_runner()
    assert v == []


def test_host_check_flag_wires_into_main(tmp_path, monkeypatch, fake_gh):
    stub_systemctl(tmp_path, monkeypatch, STUB_INACTIVE)
    # журнал раннера — свой, не каталог машины: иначе тест зависит от $HOME раннера CI
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, LISTEN)))
    write_repo(fake_gh, "o/clean", {"build.yml": WF_SELF_LABELS})
    out = subprocess.run(
        [sys.executable, str(SCRIPT), "--host-check", "--repos-file",
         str(repos_file(tmp_path, "o/clean"))],
        capture_output=True, text=True,
    )
    assert out.returncode == 1
    assert "раннер router не запущен" in out.stdout

WF_PAID_MANUAL = WF_PAID.replace("jobs:", "jobs:\n  # manual", 1).replace(
    "    runs-on: ubuntu-latest",
    "    if: github.event_name == 'workflow_dispatch'\n    runs-on: ubuntu-latest")


def test_manual_dispatch_paid_job_is_not_violation(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"build.yml": WF_PAID_MANUAL})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 0, out.stdout
    assert "o/r:build.yml:build: ручной платный запуск" in out.stdout


COMPOSITE_IF = WF_PAID.replace(
    "    runs-on: ubuntu-latest",
    "    if: github.event_name == 'workflow_dispatch' || github.event_name == 'push'\n"
    "    runs-on: ubuntu-latest")
NEGATED_IF = WF_PAID.replace(
    "    runs-on: ubuntu-latest",
    "    if: github.event_name != 'workflow_dispatch'\n    runs-on: ubuntu-latest")
EXPR_UBUNTU_WITH_ROUTER = ROUTER_OK.replace(
    "runs-on: router", "runs-on: ${{ 'ubuntu-latest' || 'router' }}")
EXPR_WRONG_VAR = ROUTER_OK.replace(
    "runs-on: router", "runs-on: ${{ vars.OTHER || 'router' }}")


def test_manual_dispatch_with_or_push_is_violation(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"build.yml": COMPOSITE_IF})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 1
    assert "платный раннер вне маршрутизатора" in out.stdout


def test_manual_dispatch_negated_is_violation(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"build.yml": NEGATED_IF})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 1
    assert "платный раннер вне маршрутизатора" in out.stdout


def test_route_expression_ubuntu_or_router_is_violation(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"ci-router.yml": EXPR_UBUNTU_WITH_ROUTER})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 1
    assert "выбор на платном или общем раннере" in out.stdout


def test_route_expression_wrong_var_is_violation(fake_gh, tmp_path):
    write_repo(fake_gh, "o/r", {"ci-router.yml": EXPR_WRONG_VAR})
    out = run_audit(repos_file(tmp_path, "o/r"))
    assert out.returncode == 1
    assert "выбор на платном или общем раннере" in out.stdout


def test_rule5_missing_diag_dir_is_unverified(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    monkeypatch.delenv("CI_AUDIT_RUNNER_DIAG", raising=False)
    monkeypatch.setattr(mod, "DEFAULT_RUNNER_DIAG", str(tmp_path / "nope" / "_diag"))
    v, u = mod.check_host_runner()
    assert v == []
    assert u and "не проверен host:_diag" in u[0]


def test_host_check_missing_diag_gives_rc2(tmp_path, monkeypatch, fake_gh):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    monkeypatch.delenv("CI_AUDIT_RUNNER_DIAG", raising=False)
    monkeypatch.setattr(mod, "DEFAULT_RUNNER_DIAG", str(tmp_path / "nope" / "_diag"))
    write_repo(fake_gh, "o/clean", {"build.yml": WF_SELF_LABELS})
    rc = mod.main(["--host-check", "--repos-file",
                   str(repos_file(tmp_path, "o/clean"))])
    assert rc == 2

def test_rule5_picks_freshest_listener_log_by_mtime(tmp_path, monkeypatch):
    import time
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    d = tmp_path / "_diag"
    d.mkdir()
    (d / "Runner_2_config.log").write_text("[error] config attempt\n", encoding="utf-8")
    (d / "Runner_1_listener.log").write_text(LISTEN, encoding="utf-8")
    old = time.time() - 600
    import os as _os
    _os.utime(d / "Runner_2_config.log", (old, old))
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(d))
    v, u = mod.check_host_runner()
    assert v == [] and u == []


def test_rule5_ignores_csharp_socketerror_param_and_cancelled_longpoll(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    log_text = (
        "[2026-12-29 11:43:17Z INFO Terminal] WRITE LINE: 2026-12-29 11:43:17Z: Listening for Jobs\n"
        "[2026-12-29 15:34:20Z ERR  BrokerServer] Catch exception during request\n"
        "[2026-12-29 15:34:20Z ERR  BrokerServer] System.Threading.Tasks.TaskCanceledException: The operation was canceled.\n"
        "   at System.Net.Sockets.Socket.AwaitableSocketAsyncEventArgs.ThrowException(SocketError error, CancellationToken ct)\n"
        "[2026-12-29 15:34:20Z ERR  BrokerServer] #####################################################\n"
        "[2026-12-29 15:34:20Z ERR  BrokerServer] System.IO.IOException: Unable to read data from the transport connection: Operation canceled.\n"
        "[2026-12-29 15:34:20Z ERR  BrokerServer] System.Net.Sockets.SocketException (125): Operation canceled\n"
        "[2026-12-29 15:34:20Z INFO BrokerMessageListener] Get messages has been cancelled using local token source. Continue to get messages with new status.\n"
    )
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, log_text)))
    v, u = mod.check_host_runner()
    assert v == [] and u == []


def test_rule5_cancel_block_without_local_cancel_marker_is_violation(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    log_text = (
        "[2026-12-29 11:43:17Z INFO Terminal] WRITE LINE: 2026-12-29 11:43:17Z: Listening for Jobs\n"
        "[2026-12-29 15:34:20Z ERR  BrokerServer] System.Threading.Tasks.TaskCanceledException: The operation was canceled.\n"
    )
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, log_text)))
    v, u = mod.check_host_runner()
    assert v and "соединение потеряно" in v[0]


def test_rule5_real_unrecovered_err_is_violation(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    log_text = (
        "[2026-12-29 11:43:17Z INFO Terminal] WRITE LINE: 2026-12-29 11:43:17Z: Listening for Jobs\n"
        "[2026-12-29 15:34:20Z ERR  BrokerServer] System.Net.Http.HttpRequestException: Connection refused\n"
    )
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, log_text)))
    v, u = mod.check_host_runner()
    assert v and "соединение потеряно" in v[0]


@pytest.mark.parametrize(
    "after_err",
    [
        "[2026-12-29 15:34:21Z INFO Terminal] WRITE LINE: 2026-12-29 15:34:21Z: Job route / route completed with result: Failed\n",
        "[2026-12-29 15:34:21Z INFO Terminal] WRITE LINE: 2026-12-29 15:34:21Z: Job route / route completed with result: Succeeded\n",
        "[2026-12-29 15:34:21Z INFO BrokerMessageListener] Get messages has been cancelled using local token source. Continue to get messages with new status.\n",
    ],
)
def test_rule5_real_err_not_cleared_by_job_finish_or_local_cancel(tmp_path, monkeypatch, after_err):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    log_text = (
        "[2026-12-29 11:43:17Z INFO Terminal] WRITE LINE: 2026-12-29 11:43:17Z: Listening for Jobs\n"
        "[2026-12-29 15:34:20Z ERR  BrokerServer] System.Net.Http.HttpRequestException: Connection refused\n"
        + after_err
    )
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, log_text)))
    v, u = mod.check_host_runner()
    assert v and "соединение потеряно" in v[0]


def test_rule5_runner_connect_error_line_is_violation(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    log_text = (
        "[2026-12-29 11:43:17Z INFO Terminal] WRITE LINE: 2026-12-29 11:43:17Z: Listening for Jobs\n"
        "[2026-12-29 15:34:20Z INFO Terminal] WRITE LINE: Runner connect error: Failed to connect\n"
    )
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, log_text)))
    v, u = mod.check_host_runner()
    assert v and "соединение потеряно" in v[0]


@pytest.mark.parametrize(
    "fake_listen",
    [
        "[2026-12-29 15:35:00Z INFO Terminal] WRITE LINE: 2026-12-29 15:35:00Z: Job Listening for Jobs completed with result: Succeeded\n",
        "[2026-12-29 15:35:00Z INFO Terminal] WRITE LINE: 2026-12-29 15:35:00Z: Running job: Listening for Jobs\n",
        "Job Listening for Jobs completed with result: Succeeded\n",
    ],
)
def test_rule5_job_named_listening_for_jobs_does_not_clear_error(tmp_path, monkeypatch, fake_listen):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    log_text = (
        "[2026-12-29 11:43:17Z INFO Terminal] WRITE LINE: 2026-12-29 11:43:17Z: Listening for Jobs\n"
        "[2026-12-29 15:34:20Z INFO Terminal] WRITE LINE: Runner connect error: Failed to connect\n"
        + fake_listen
    )
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, log_text)))
    v, u = mod.check_host_runner()
    assert v and "соединение потеряно" in v[0]


def test_rule5_only_job_named_listening_for_jobs_is_violation(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    log_text = (
        "[2026-12-29 15:35:00Z INFO Terminal] WRITE LINE: 2026-12-29 15:35:00Z: Job Listening for Jobs completed with result: Succeeded\n"
    )
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, log_text)))
    v, u = mod.check_host_runner()
    assert v and "нет «Listening for Jobs»" in v[0]


def test_rule5_job_containing_local_cancel_text_does_not_clear_cancel_error(tmp_path, monkeypatch):
    mod = import_audit()
    stub_systemctl(tmp_path, monkeypatch, STUB_ACTIVE)
    log_text = (
        "[2026-12-29 11:43:17Z INFO Terminal] WRITE LINE: 2026-12-29 11:43:17Z: Listening for Jobs\n"
        "[2026-12-29 15:34:20Z ERR  BrokerServer] System.Threading.Tasks.TaskCanceledException: The operation was canceled.\n"
        "[2026-12-29 15:34:21Z INFO Terminal] WRITE LINE: 2026-12-29 15:34:21Z: Job "
        + mod.LOCAL_CANCEL_OK + " completed with result: Succeeded\n"
    )
    monkeypatch.setenv("CI_AUDIT_RUNNER_DIAG", str(write_diag(tmp_path, log_text)))
    v, u = mod.check_host_runner()
    assert v and "соединение потеряно" in v[0]


def test_shopware_write_token_allowlist_handles_dict_inside_on_list(fake_gh, tmp_path):
    bad_on = SHOPWARE_WRITE_WF.replace(
        "on:\n  workflow_run:\n    workflows: [Unit tests]\n    types: [completed]",
        "on:\n  - workflow_dispatch\n  - push: [main]",
    )
    write_repo(fake_gh, "Vostos007/shopware", {"nightly-recovery.yml": bad_on})
    write_repo(fake_gh, "o/next", {"build.yml": WF_SELF_LABELS})
    out = run_audit(repos_file(tmp_path, "Vostos007/shopware", "o/next"))
    assert out.returncode == 1
    assert "nightly-recovery.yml:resume: платный раннер вне маршрутизатора" in out.stdout


SHOPWARE_WRITE_WF = """\
name: resume
on:
  workflow_run:
    workflows: [Unit tests]
    types: [completed]
jobs:
  resume:
    runs-on: ubuntu-latest
    permissions:
      actions: write
    steps:
      - run: echo resume
"""

SHOPWARE_NIGHT_WF = """\
name: night
on:
  schedule:
    - cron: '5 2 * * *'
  workflow_dispatch:
permissions:
  actions: write
jobs:
  rerun:
    runs-on: ubuntu-latest
    steps:
      - run: echo rerun
"""

SHOPWARE_PR_WRITE_WF = """\
name: bad
on:
  pull_request:
    branches: [main]
jobs:
  resume:
    runs-on: ubuntu-latest
    permissions:
      actions: write
    steps:
      - run: echo bad
"""


def test_shopware_write_token_cloud_boundary_allowed_as_info(fake_gh, tmp_path):
    write_repo(fake_gh, "Vostos007/shopware", {
        "nightly-recovery.yml": SHOPWARE_WRITE_WF,
        "unit-tests-strict-resume.yml": SHOPWARE_WRITE_WF,
        "unit-tests-night.yml": SHOPWARE_NIGHT_WF,
    })
    out = run_audit(repos_file(tmp_path, "Vostos007/shopware"))
    assert out.returncode == 0, out.stdout
    assert "cloud-write-boundary" in out.stdout
    assert "платный раннер вне маршрутизатора" not in out.stdout


def test_shopware_write_token_allowlist_blocks_pull_request_push_and_other_repos(fake_gh, tmp_path):
    push_wf = SHOPWARE_NIGHT_WF.replace("  workflow_dispatch:\n", "  workflow_dispatch:\n  push:\n    branches: [main]\n")
    write_repo(fake_gh, "Vostos007/shopware", {
        "nightly-recovery.yml": SHOPWARE_PR_WRITE_WF,
        "unit-tests-night.yml": push_wf,
    })
    out = run_audit(repos_file(tmp_path, "Vostos007/shopware"))
    assert out.returncode == 1
    assert "nightly-recovery.yml:resume: платный раннер вне маршрутизатора" in out.stdout
    assert "unit-tests-night.yml:rerun: платный раннер вне маршрутизатора" in out.stdout

    write_repo(fake_gh, "o/other", {"nightly-recovery.yml": SHOPWARE_WRITE_WF})
    out_other = run_audit(repos_file(tmp_path, "o/other"))
    assert out_other.returncode == 1
    assert "платный раннер вне маршрутизатора" in out_other.stdout


def test_shopware_write_token_allowlist_requires_actions_write_and_honors_job_override(fake_gh, tmp_path):
    no_write = SHOPWARE_WRITE_WF.replace("actions: write", "contents: read")
    job_read_all = SHOPWARE_NIGHT_WF.replace(
        "    runs-on: ubuntu-latest\n",
        "    permissions: read-all\n    runs-on: ubuntu-latest\n",
    )
    write_repo(fake_gh, "Vostos007/shopware", {
        "nightly-recovery.yml": no_write,
        "unit-tests-night.yml": job_read_all,
    })
    out = run_audit(repos_file(tmp_path, "Vostos007/shopware"))
    assert out.returncode == 1
    assert "nightly-recovery.yml:resume: платный раннер вне маршрутизатора" in out.stdout
    assert "unit-tests-night.yml:rerun: платный раннер вне маршрутизатора" in out.stdout


@pytest.mark.parametrize(("filename", "job"), [
    ("unit-tests-night.yml", "rerun"),
    ("unit-tests-strict-resume.yml", "resume"),
])
def test_parked_recovery_requires_exact_workflow_and_identity(monkeypatch, filename, job):
    audit = import_audit()
    repo = "Vostos007/shopware"
    key = (repo, filename, job)
    assert key in audit.PARKED_HWWORK_SHA256
    workflow = f"""on: workflow_dispatch
permissions:
  actions: read
jobs:
  {job}:
    if: false && github.ref == 'refs/heads/main'
    runs-on: ubuntu-latest
    steps:
      - run: echo parked
"""
    digest = hashlib.sha256(workflow.encode()).hexdigest()
    monkeypatch.setattr(audit, "PARKED_HWWORK_SHA256", {key: digest})
    violations, info = audit.check_workflow(repo, filename, workflow)
    assert not violations and len(info) == 1 and "parked-on-HWwork" in info[0]

    for owner, name, text in [
        ("other/shopware", filename, workflow),
        (repo, "other.yml", workflow),
        (repo, filename, workflow + "# changed bytes"),
        (repo, filename, workflow.replace("main'", "main' || true")),
    ]:
        violations, info = audit.check_workflow(owner, name, text)
        assert len(violations) == 1 and not info

    monkeypatch.setattr(audit, "PARKED_HWWORK_SHA256", {(repo, filename, "other"): digest})
    violations, info = audit.check_workflow(repo, filename, workflow)
    assert len(violations) == 1 and not info
