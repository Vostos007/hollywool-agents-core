"""Проверки границ безопасности hw-ops через подменённые ssh и gh."""

import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ENTRY = ROOT / "bin" / "hw-ops"


@pytest.fixture
def fakebin(tmp_path, monkeypatch):
    path = tmp_path / "bin"
    path.mkdir()
    monkeypatch.setenv("PATH", str(path) + os.pathsep + os.environ["PATH"])
    return path


def executable(path: Path, text: str):
    path.write_text("#!/usr/bin/env python3\n" + text)
    path.chmod(0o755)


def test_prod_sql_rejects_update_before_ssh(tmp_path, fakebin):
    calls = tmp_path / "ssh-calls"
    executable(fakebin / "ssh", f"from pathlib import Path\nPath({str(calls)!r}).write_text('called')\n")
    query = tmp_path / "write.sql"
    query.write_text("UPDATE product SET active=0")

    result = subprocess.run([str(ENTRY), "prod-sql", str(query)], capture_output=True, text=True)

    assert result.returncode == 2
    assert "UPDATE" in result.stderr
    assert not calls.exists()


def test_prod_sql_rejects_mariadb_client_command_before_ssh(tmp_path, fakebin):
    calls = tmp_path / "ssh-calls"
    executable(fakebin / "ssh", f"from pathlib import Path\nPath({str(calls)!r}).write_text('called')\n")
    query = tmp_path / "client-command.sql"
    query.write_text("SELECT 1\n\\! touch /tmp/x")

    result = subprocess.run([str(ENTRY), "prod-sql", str(query)], capture_output=True, text=True)

    assert result.returncode == 2
    assert "команды MariaDB запрещены" in result.stderr
    assert not calls.exists()


@pytest.mark.parametrize("query_text", [
    "SELECT 1\nsystem touch /tmp/x",
    "SELECT 1; source /tmp/x",
])
def test_prod_sql_rejects_system_and_source_operators_before_ssh(tmp_path, fakebin, query_text):
    calls = tmp_path / "ssh-calls"
    executable(fakebin / "ssh", f"from pathlib import Path\nPath({str(calls)!r}).write_text('called')\n")
    query = tmp_path / "client-alias.sql"
    query.write_text(query_text)

    result = subprocess.run([str(ENTRY), "prod-sql", str(query)], capture_output=True, text=True)

    assert result.returncode == 2
    assert "команды MariaDB запрещены" in result.stderr
    assert not calls.exists()


def test_prod_sql_ignores_client_command_words_in_sql_strings_and_comments(tmp_path, fakebin):
    calls = tmp_path / "ssh.json"
    executable(fakebin / "ssh", (
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(calls)!r}).write_text(json.dumps({{'argv': sys.argv[1:], 'sql': sys.stdin.read()}}))\n"
    ))
    query = tmp_path / "literal.sql"
    query.write_text("SELECT 'source fake.sql', 'system echo no' -- \\\\! comment\n")

    result = subprocess.run([str(ENTRY), "prod-sql", str(query)], capture_output=True, text=True)

    assert result.returncode == 0
    assert "SELECT 'source fake.sql'" in json.loads(calls.read_text())["sql"]


def test_prod_sql_wraps_select_read_only_and_keeps_password_out_of_ssh_argv(tmp_path, fakebin):
    calls = tmp_path / "ssh.json"
    executable(fakebin / "ssh", (
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(calls)!r}).write_text(json.dumps({{'argv': sys.argv[1:], 'sql': sys.stdin.read()}}))\n"
    ))
    query = tmp_path / "read.sql"
    query.write_text("SELECT order_number FROM `order` LIMIT 1;")
    monkeypatch_env = dict(os.environ, MARIADB_ROOT_PASSWORD="pw_TEST_NOT_IN_ARGV")

    result = subprocess.run([str(ENTRY), "prod-sql", str(query)], capture_output=True, text=True, env=monkeypatch_env)
    record = json.loads(calls.read_text())

    assert result.returncode == 0
    assert "SET SESSION TRANSACTION READ ONLY;" in record["sql"]
    assert "START TRANSACTION READ ONLY;" in record["sql"]
    assert "ROLLBACK;" in record["sql"]
    assert "SELECT order_number" in record["sql"]
    assert "--sandbox" in " ".join(record["argv"])
    assert "pw_TEST_NOT_IN_ARGV" not in " ".join(record["argv"])
    assert "pw_TEST_NOT_IN_ARGV" not in result.stdout + result.stderr


def test_pr_resolve_without_ids_does_not_call_gh(tmp_path, fakebin):
    calls = tmp_path / "gh-calls"
    executable(fakebin / "gh", f"from pathlib import Path\nPath({str(calls)!r}).write_text('called')\n")

    result = subprocess.run([str(ENTRY), "pr-resolve", "1203"], capture_output=True, text=True)

    assert result.returncode != 0
    assert not calls.exists()


def test_pr_resolve_refuses_foreign_thread(tmp_path, fakebin):
    calls = tmp_path / "gh-calls"
    executable(fakebin / "gh", (
        "import json, pathlib, sys\n"
        f"with pathlib.Path({str(calls)!r}).open('a') as f: f.write(' '.join(sys.argv[1:])+'\\n')\n"
        "if sys.argv[1:3] == ['repo', 'view']:\n"
        "    print(json.dumps({'nameWithOwner': 'Vostos007/hollywool-agents'}))\n"
        "else:\n"
        "    print(json.dumps({'data': {'repository': {'pullRequest': {'reviewThreads': {'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': [{'id': 'PRRT_owned', 'isResolved': False, 'isOutdated': False, 'path': 'a', 'line': 1, 'comments': {'nodes': []}}]}}}, 'resolveReviewThread': {'thread': {'id': 'PRRT_foreign', 'isResolved': True}}}}))\n"
    ))

    result = subprocess.run([str(ENTRY), "pr-resolve", "1203", "PRRT_foreign"], capture_output=True, text=True)

    assert result.returncode != 0
    assert "не принадлежит" in result.stderr
    assert len(calls.read_text().splitlines()) == 2
    assert "resolveReviewThread" not in calls.read_text()
