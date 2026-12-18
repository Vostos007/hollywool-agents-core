"""context_pack: внешнее поведение CLI refresh/refresh-all/hook на подставном gbrain.

Тесты зовут код так, как зовёт пользователь: subprocess к context_pack.py.
Сети нет: gbrain подменяется скриптом (--gbrain-cmd) — читает stdin
{"tool", "arguments"}, каждый вызов пишет в журнал и отвечает по учебной базе
страниц из tmp. Подставной list_pages where НЕ применяет (отдаёт и гипотезы,
как слабый сервер) — двойной фильтр verified проверяется на клиенте. Хук
проверяется на учебном git-репозитории и его рабочем дереве, без сети.
"""
import json
import os
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools" / "memory"))
from memmigrate import DEV_PREFIX  # noqa: E402

CONTEXT_PACK = ROOT / "tools" / "memory" / "context_pack.py"
TIMEOUT = 120  # сек: дочерние python не должны висеть; 301 страница — минута

FAKE_GBRAIN = r'''
import json, sys, time

argv = sys.argv[1:]
def opt(name):
    return argv[argv.index(name) + 1] if name in argv else None

with open(opt("--db"), encoding="utf-8") as fh:
    db = json.load(fh)
log_path = opt("--log")
mode = opt("--mode")
sleep_s = opt("--sleep")
failprefix = opt("--failprefix")

request = json.loads(sys.stdin.read())
tool = request["tool"]
arguments = request.get("arguments") or {}
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"tool": tool, "arguments": arguments},
                        ensure_ascii=False) + "\n")

if mode == "fail":
    print("boom: подставной gbrain сломан", file=sys.stderr)
    sys.exit(3)
if mode == "garbage":
    print("<это не json>")
    sys.exit(0)
if sleep_s:
    time.sleep(float(sleep_s))
if failprefix and tool == "list_pages" \
        and failprefix in str(arguments.get("slug_prefix", "")):
    print("boom для " + failprefix, file=sys.stderr)
    sys.exit(4)

pages = {p["slug"]: p for p in db["pages"]}
if tool == "list_pages":
    prefix = str(arguments.get("slug_prefix", ""))
    rows = [p for p in db["pages"] if p["slug"].startswith(prefix)]
    # where НЕ применяется: сервер отдаёт и гипотезы — клиент фильтрует сам
    rows.sort(key=lambda p: (p.get("updated_at_iso") or p["updated_at"],
                             p["slug"]))
    cursor = arguments.get("updated_after")
    if cursor:
        aslug = str(arguments.get("updated_after_slug", ""))
        rows = [p for p in rows
                if ((p.get("updated_at_iso") or p["updated_at"]), p["slug"])
                > (cursor, aslug)]
    limit = min(int(arguments.get("limit", 100)), 100)
    rows = rows[:limit]
    print(json.dumps({"items": [
        {"slug": p["slug"], "title": p.get("title", ""), "type": "memory",
         "source_id": "test", "updated_at": p["updated_at"],
         "updated_at_iso": p.get("updated_at_iso") or p["updated_at"]}
        for p in rows], "_isError": False}, ensure_ascii=False))
elif tool == "get_page":
    got = pages.get(str(arguments.get("slug", "")))
    if got is None:
        print(json.dumps({"_isError": True, "error": "not_found"}))
    else:
        out = {"slug": got["slug"], "title": got.get("title", ""),
               "compiled_truth": got["compiled_truth"]}
        if got.get("frontmatter") is not None:
            out["frontmatter"] = got["frontmatter"]
        print(json.dumps(out, ensure_ascii=False))
else:
    print(json.dumps({"_isError": True, "error": "unknown_tool"}))
'''


# --------------------------------------------------------------- помощники

@pytest.fixture
def env(tmp_path):
    """Изолированные XDG_STATE_HOME и HOME: ни сети, ни настоящих данных."""
    state = tmp_path / "state"
    home = tmp_path / "home"
    projects = home / ".claude" / "projects"
    projects.mkdir(parents=True)
    return SimpleNamespace(tmp=tmp_path, state=state, home=home,
                           projects=projects)


def run(*args, stdin=None, state=None, home=None, extra_env=None,
        timeout=TIMEOUT):
    env = dict(os.environ)
    env.pop("CONTEXT_PACK_TIMEOUT_S", None)
    if state is not None:
        env["XDG_STATE_HOME"] = str(state)
    if home is not None:
        env["HOME"] = str(home)
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(CONTEXT_PACK), *args],
        capture_output=True, text=True, timeout=timeout, env=env, input=stdin,
        check=False,
    )


def make_fake(tmp_path, pages, name="fake_gbrain.py"):
    """Подставной gbrain; возвращает (команда для --gbrain-cmd, журнал вызовов)."""
    db = tmp_path / f"{name}.db.json"
    db.write_text(json.dumps({"pages": pages}, ensure_ascii=False),
                  encoding="utf-8")
    log = tmp_path / f"{name}.log"
    script = tmp_path / name
    script.write_text(FAKE_GBRAIN, encoding="utf-8")

    def cmd(mode=None, sleep=None, failprefix=None):
        parts = [sys.executable, str(script), "--db", str(db), "--log", str(log)]
        if mode:
            parts += ["--mode", mode]
        if sleep:
            parts += ["--sleep", str(sleep)]
        if failprefix:
            parts += ["--failprefix", failprefix]
        return " ".join(shlex.quote(str(p)) for p in parts)

    return cmd, log


def make_page(slug, status="verified", checked=None, title=None,
              description=None, body="", updated="2026-11-01T00:00:00.000000Z",
              with_frontmatter=True, with_header=True):
    """Страница учебной базы: шапка ---…--- в compiled_truth + frontmatter."""
    fields = {"slug": slug, "title": title or slug, "type": "memory",
              "project": "proj"}
    if status:
        fields["status"] = status
    if checked:
        fields["checked"] = checked
    if description:
        fields["description"] = description
    frontmatter = dict(fields) if with_frontmatter else None
    if with_header:
        header_lines = [f"{key}: {value}" for key, value in fields.items()]
        truth = ("---\n" + "\n".join(header_lines) + "\n---\n\n" + body)
    else:
        truth = body
    return {
        "slug": slug,
        "title": title or slug,
        "updated_at": updated[:19] + "Z",
        "updated_at_iso": updated,
        "frontmatter": frontmatter,
        "compiled_truth": truth,
    }


def today():
    """Локальная дата — та же, что считает context_pack.today()."""
    return datetime.now(timezone.utc).astimezone().date()


def pack_path(state, project):
    return state / "hw-run" / "context-pack" / f"{project}.md"


def sidecar_path(state, project):
    return state / "hw-run" / "context-pack" / f"{project}.json"


def read_log(log):
    return [json.loads(line) for line in
            log.read_text(encoding="utf-8").splitlines() if line.strip()]


def plain_page(index):
    return make_page(
        f"memory/proj/plain-{index:03d}", status="verified",
        checked="2026-11-15", title=f"Заметка поставщика {index:03d}",
        description=f"Перепись поставщиков, часть {index:03d}",
        body=f"Обычное наблюдение {index:03d} без особых слов.",
        updated=f"2026-11-15T00:{index // 60:02d}:{index % 60:02d}.000000Z")


# --------------------------------------------------------------- refresh

def test_verified_only_and_where_sent(env, tmp_path):
    pages = [
        make_page("memory/proj/checked-fact", status="verified",
                  checked="2026-11-20", title="Факт",
                  description="Поставщик подтвердил срок.",
                  body="Обычная заметка про поставщика."),
        make_page("memory/proj/guess-fact", status="hypothesis",
                  checked="2026-11-25", title="Гипотеза",
                  description="Догадка про сроки поставщика.",
                  body="Догадка, которую where сервера не отфильтровал."),
    ]
    cmd, log = make_fake(tmp_path, pages)
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", cmd(),
               "--json", state=env.state, home=env.home)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    text = pack_path(env.state, "proj").read_text(encoding="utf-8")
    assert "memory/proj/checked-fact" in text
    assert "guess-fact" not in text
    assert "Гипотеза" not in text
    assert report["candidates"] == 1 and report["lines"] == 1
    assert "(проверенное, 1 из 1," in text
    list_calls = [c for c in read_log(log) if c["tool"] == "list_pages"]
    assert list_calls, "list_pages не вызывался"
    assert all(c["arguments"]["where"] == {"status": "verified"}
               for c in list_calls)
    assert list_calls[0]["arguments"]["slug_prefix"] == "memory/proj/"


def test_page_without_status_or_header_skipped(env, tmp_path):
    pages = [
        make_page("memory/proj/with-status", status="verified",
                  checked="2026-11-20", body="правило есть"),
        make_page("memory/proj/no-status", status=None,
                  body="тело без статуса в шапке"),
        make_page("memory/proj/no-header", status=None, with_header=False,
                  body="совсем без шапки, статус взять неоткуда"),
    ]
    cmd, _log = make_fake(tmp_path, pages)
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", cmd(),
               "--json", state=env.state, home=env.home)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    text = pack_path(env.state, "proj").read_text(encoding="utf-8")
    assert "memory/proj/with-status" in text
    assert "no-status" not in text and "no-header" not in text
    assert report["candidates"] == 1
    assert "(проверенное, 1 из 1," in text


def test_body_header_without_frontmatter_still_works(env, tmp_path):
    pages = [make_page("memory/proj/body-only", status="verified",
                       checked="2026-11-10", body="правило из шапки тела",
                       with_frontmatter=False)]
    cmd, _log = make_fake(tmp_path, pages)
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", cmd(),
               state=env.state, home=env.home)
    assert proc.returncode == 0, proc.stderr
    text = pack_path(env.state, "proj").read_text(encoding="utf-8")
    assert "memory/proj/body-only" in text
    assert "(проверенное, 1 из 1," in text


def test_core_rule_first_and_budget_at_300_pages(env, tmp_path):
    core = "Ключи только в Infisical, в конфигах их нет"
    pages = [make_page("memory/proj/infisical-keys", status="verified",
                       checked="2026-01-01", title=core, description=core,
                       body=core, updated="2026-01-01T00:00:00.000000Z")]
    pages += [plain_page(i) for i in range(1, 301)]
    cmd, log = make_fake(tmp_path, pages)
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", cmd(),
               "--json", state=env.state, home=env.home)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["candidates"] == 301
    pack = pack_path(env.state, "proj")
    raw = pack.read_bytes()
    assert len(raw) <= 3500, f"пакет {len(raw)} байт — бюджет 1000 токенов"
    text = raw.decode("utf-8")
    lines = text.splitlines()
    assert lines[1].startswith("- " + core), "правило ядра не первым в пакете"
    assert core in text
    assert report["lines"] == len(lines) - 1
    assert report["bytes"] == len(raw)
    calls = read_log(log)
    assert len([c for c in calls if c["tool"] == "list_pages"]) == 4  # 301 по 100
    assert len([c for c in calls if c["tool"] == "get_page"]) == 301


def test_core_word_inside_other_word_or_body_is_not_core(env, tmp_path):
    """«включить» не ядро для «ключ», слово ядра только в теле — тоже: иначе ядром
    стало бы почти всё, и правило про ключи вытеснили бы свежие уроки."""
    core = "Ключи только в Infisical, в конфигах их нет"
    pages = [make_page("memory/proj/infisical-keys", status="verified",
                       checked="2026-01-01", title=core, description=core,
                       body=core, updated="2026-01-01T00:00:00.000000Z")]
    for i in range(1, 301):
        pages.append(make_page(
            f"memory/proj/noise-{i:03d}", status="verified",
            checked=f"2026-11-{(i % 28) + 1:02d}",
            title=f"Урок {i}: включить проверку", description=f"включить шаг {i}",
            body="доступ к прод и секрет упомянуты только в теле",
            updated=f"2026-11-{(i % 28) + 1:02d}T00:00:00.000000Z"))
    cmd, _log = make_fake(tmp_path, pages)
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", cmd(),
               state=env.state, home=env.home)
    assert proc.returncode == 0, proc.stderr
    lines = pack_path(env.state, "proj").read_text(encoding="utf-8").splitlines()
    assert lines[1].startswith("- " + core), "правило про ключи вытеснено шумом"


def test_local_index_stem_not_duplicated(env, tmp_path):
    memdir = env.projects / "-proj" / "memory"
    memdir.mkdir(parents=True)
    (memdir / "MEMORY.md").write_text(
        "# Индекс\n- [Дубль](p-dup.md) — 20.11\n- [Чужое](p-other-note.md) — 20.11\n",
        encoding="utf-8")
    pages = [
        make_page("memory/proj/p-dup", status="verified",
                  checked="2026-11-20", title="Дубль", body="уже в индексе"),
        make_page("memory/proj/p-fresh", status="verified",
                  checked="2026-11-21", title="Свежий", body="только в gbrain"),
    ]
    cmd, _log = make_fake(tmp_path, pages)
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", cmd(),
               "--json", state=env.state, home=env.home)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    text = pack_path(env.state, "proj").read_text(encoding="utf-8")
    assert "memory/proj/p-dup" not in text
    assert "memory/proj/p-fresh" in text
    assert report["candidates"] == 2 and report["lines"] == 1
    assert "(проверенное, 1 из 2," in text


def test_gbrain_failure_keeps_old_pack_byte_for_byte(env, tmp_path):
    pages = [make_page("memory/proj/one", status="verified",
                       checked="2026-11-20", title="Первое",
                       body="Первое правило.")]
    cmd, _log = make_fake(tmp_path, pages)
    good = run("refresh", "--project", "proj", "--gbrain-cmd", cmd(),
               state=env.state, home=env.home)
    assert good.returncode == 0, good.stderr
    pack, sidecar = pack_path(env.state, "proj"), sidecar_path(env.state, "proj")
    before_pack, before_json = pack.read_bytes(), sidecar.read_bytes()

    for mode, env_extra, expected in (
        ("fail", {}, "код 3"),
        ("garbage", {}, "битый JSON"),
        (None, {"CONTEXT_PACK_TIMEOUT_S": "1"}, "таймаут"),
    ):
        argv = ("refresh", "--project", "proj", "--gbrain-cmd",
                cmd(mode=mode, sleep=5 if mode is None else None))
        proc = run(*argv, state=env.state, home=env.home, extra_env=env_extra)
        assert proc.returncode == 1, (mode, proc.stdout)
        assert "Отказ" in proc.stderr and expected in proc.stderr, (mode, proc.stderr)
        assert pack.read_bytes() == before_pack, mode
        assert sidecar.read_bytes() == before_json, mode
        assert "\nTraceback" not in proc.stderr, mode
        assert "boom" not in proc.stderr, "свободный текст ошибки gbrain попал в вывод"


def test_error_text_is_never_printed(env, tmp_path):
    """Ревью #646: ни поле ошибки ответа gbrain, ни stderr команды наружу не идут —
    даже если похожи на короткий идентификатор (учётные данные тоже бывают такими)."""
    synthetic = "synthetic-credential-0000"
    script = tmp_path / "leaky_gbrain.py"
    script.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.read())\n"
        f"print({synthetic!r}, file=sys.stderr)\n"
        "if req['tool'] == 'list_pages':\n"
        f"    print(json.dumps({{'_isError': True, 'error': {synthetic!r}, 'code': {synthetic!r}}}))\n"
        "    sys.exit(0)\n"
        "sys.exit(5)\n", encoding="utf-8")
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", f"python3 {script}",
               state=env.state, home=env.home)
    assert proc.returncode == 1
    assert synthetic not in proc.stderr and synthetic not in proc.stdout, proc.stderr
    assert "list_pages" in proc.stderr
    # вторая ветка: команда падает с кодом ≠0 и пишет секрет в stderr
    crash = tmp_path / "crash_gbrain.py"
    crash.write_text(
        "import sys\n"
        "sys.stdin.read()\n"
        f"print({synthetic!r}, file=sys.stderr)\n"
        "sys.exit(5)\n", encoding="utf-8")
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", f"python3 {crash}",
               state=env.state, home=env.home)
    assert proc.returncode == 1
    assert "код 5" in proc.stderr, proc.stderr
    assert synthetic not in proc.stderr and synthetic not in proc.stdout, proc.stderr


def _make_fake_mcp(tmp_path):
    agents_home = tmp_path / "agents"
    scripts = agents_home / "Dev" / "gbrain-context" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / "gbrain_mcp.py").write_text(
        "import json, os\n"
        "mode = os.environ.get('FAKE_MCP_MODE')\n"
        "secret = os.environ.get('FAKE_MCP_SECRET', '')\n"
        "if mode == 'import_err':\n"
        "    raise ImportError(secret)\n"
        "class TokenError(Exception):\n"
        "    pass\n"
        "def env_url():\n"
        "    return 'http://127.0.0.1:0/mcp'\n"
        "def resolve_token():\n"
        "    if mode == 'token_err':\n"
        "        raise TokenError(secret)\n"
        "    return 'tok', None\n"
        "def call(*args, **kwargs):\n"
        "    if mode == 'json_err':\n"
        "        json.loads(secret)\n"
        "    if mode == 'value_err':\n"
        "        raise ValueError(secret)\n"
        "    if mode == 'key_err':\n"
        "        raise KeyError(secret)\n"
        "    if mode == 'type_err':\n"
        "        raise TypeError(secret)\n"
        "    if mode == 'non_dict':\n"
        "        return ['not-a-dict']\n"
        "    return {'items': []}\n",
        encoding="utf-8",
    )
    return agents_home


def test_error_branches_hide_exception_text(env, tmp_path):
    """Долг #639: отказ запуска, импорта и TokenError без сырого текста exc."""
    cmd_marker = "synthetic-cmd-0001"
    proc = run("refresh", "--project", "proj",
               "--gbrain-cmd", str(tmp_path / f"missing-{cmd_marker}"),
               state=env.state, home=env.home)
    assert proc.returncode == 1
    assert "Traceback" not in proc.stderr and "Traceback" not in proc.stdout
    assert "FileNotFoundError" in proc.stderr, proc.stderr
    assert cmd_marker not in proc.stderr and cmd_marker not in proc.stdout

    agents_home = _make_fake_mcp(tmp_path)
    for mode, expected_cls in (("import_err", "ImportError"),
                               ("token_err", "TokenError")):
        secret = f"synthetic-{mode}-secret"
        proc = run("refresh", "--project", "proj",
                   state=env.state, home=env.home,
                   extra_env={
                       "AGENTS_HOME": str(agents_home),
                       "FAKE_MCP_MODE": mode,
                       "FAKE_MCP_SECRET": secret,
                   })
        assert proc.returncode == 1, (mode, proc.stdout, proc.stderr)
        assert "Отказ" in proc.stderr, (mode, proc.stderr)
        assert "Traceback" not in proc.stderr and "Traceback" not in proc.stdout
        assert expected_cls in proc.stderr, (mode, proc.stderr)
        assert secret not in proc.stderr and secret not in proc.stdout, (mode, proc.stderr)


def test_mcp_parse_errors_converted_to_gbrain_error(env, tmp_path):
    """Долг #639: ошибки разбора ответа MCP дают код 1 и короткую причину без Traceback."""
    agents_home = _make_fake_mcp(tmp_path)
    for mode, expected_cls in (
        ("json_err", "JSONDecodeError"),
        ("value_err", "ValueError"),
        ("key_err", "KeyError"),
        ("type_err", "TypeError"),
        ("non_dict", "не объект JSON"),
    ):
        secret = f"synthetic-{mode}-secret"
        proc = run("refresh", "--project", "proj",
                   state=env.state, home=env.home,
                   extra_env={
                       "AGENTS_HOME": str(agents_home),
                       "FAKE_MCP_MODE": mode,
                       "FAKE_MCP_SECRET": secret,
                   })
        assert proc.returncode == 1, (mode, proc.stdout, proc.stderr)
        assert "Отказ" in proc.stderr, (mode, proc.stderr)
        assert "Traceback" not in proc.stderr and "Traceback" not in proc.stdout, (mode, proc.stderr)
        assert expected_cls in proc.stderr, (mode, proc.stderr)
        assert secret not in proc.stderr and secret not in proc.stdout, (mode, proc.stderr)


def test_continuation_250_pages_then_2001_refused(env, tmp_path):
    pages = [make_page(f"memory/proj/p-{i:03d}", status="verified",
                       checked="2026-11-01", title=f"Правило {i:03d}",
                       body=f"Наблюдение {i:03d}.",
                       updated=f"2026-11-01T00:{i // 60:02d}:{i % 60:02d}.000000Z")
             for i in range(250)]
    cmd, log = make_fake(tmp_path, pages)
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", cmd(),
               "--json", state=env.state, home=env.home)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["candidates"] == 250  # все 250 рассмотрены, не усечены
    calls = [c for c in read_log(log) if c["tool"] == "list_pages"]
    assert len(calls) == 3  # порции 100 + 100 + 50
    cursors = [(c["arguments"].get("updated_after"),
                c["arguments"].get("updated_after_slug"))
               for c in calls[1:]]
    assert all(cursor and slug for cursor, slug in cursors)

    before = pack_path(env.state, "proj").read_bytes()
    big = [make_page(f"memory/proj/p-{i:04d}", status="verified",
                     title=f"Правило {i:04d}",
                     updated=f"2026-11-01T00:{i // 60:02d}:{i % 60:02d}.000000Z")
           for i in range(2001)]
    cmd_big, _log_big = make_fake(tmp_path, big, name="fake_big.py")
    proc = run("refresh", "--project", "proj", "--gbrain-cmd", cmd_big(),
               state=env.state, home=env.home)
    assert proc.returncode == 1
    assert "2000" in proc.stderr and "Отказ" in proc.stderr
    assert pack_path(env.state, "proj").read_bytes() == before


# --------------------------------------------------------------- refresh-all

def make_project_folder(root, name, project_marker):
    memdir = root / name / "memory"
    memdir.mkdir(parents=True)
    (memdir / "feedback_one.md").write_text(
        "name: правило-один\n"
        f"description: Первое правило {project_marker}\n"
        "metadata:\n  type: feedback\n---\n\nТело первого правила.\n",
        encoding="utf-8")
    return memdir


def test_refresh_all_one_failure_does_not_block_others(env, tmp_path):
    make_project_folder(env.projects, "-proj-a", "первого проекта")
    make_project_folder(env.projects, "-proj-b", "второго проекта")
    (env.projects / "-proj-e" / "memory").mkdir(parents=True)  # пустая
    make_project_folder(env.projects, "claude-tmp-x", "временного")
    (env.projects / "-no-memory").mkdir()

    pages = [make_page("memory/proj-b/only", status="verified",
                       checked="2026-11-20", title="Правило",
                       body="Единственное правило.")]
    cmd, _log = make_fake(tmp_path, pages)
    proc = run("refresh-all", "--root", str(env.projects),
               "--gbrain-cmd", cmd(failprefix="proj-a"),
               state=env.state, home=env.home)
    assert proc.returncode == 1
    assert "Отказ: proj-a" in proc.stderr
    assert "Итого: проектов 1, отказов 1" in proc.stdout
    good = pack_path(env.state, "proj-b").read_text(encoding="utf-8")
    assert "memory/proj-b/only" in good
    assert not pack_path(env.state, "proj-a").exists()
    assert "Пропущено папок: 3" in proc.stdout  # пустая, claude-tmp, без memory


def test_refresh_all_preserves_child_exit_code_in_message(env, tmp_path):
    """Подтверждение #639: refresh-all даёт код 1 и сохраняет код дочерней команды."""
    make_project_folder(env.projects, "-proj-a", "проекта")
    cmd, _log = make_fake(tmp_path, [])
    proc = run("refresh-all", "--root", str(env.projects),
               "--gbrain-cmd", cmd(failprefix="proj-a"),
               state=env.state, home=env.home)
    assert proc.returncode == 1
    assert "Отказ: proj-a" in proc.stderr, proc.stderr
    assert "код 4" in proc.stderr, proc.stderr
    assert "boom" not in proc.stderr


# --------------------------------------------------------------- hook

def git(*args, cwd):
    env = dict(os.environ)
    env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                   text=True, check=True, env=env)


def folder_name_of(path):
    """То же правило, что в хуке, независимо переписанное в тесте."""
    return "".join("-" if ch in "/." else ch for ch in Path(path).as_posix())


def project_name_of(path):
    name = folder_name_of(path).removeprefix(DEV_PREFIX)
    return name.lstrip("-")


def hook_output(proc):
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)
    envelope = json.loads(proc.stdout)
    assert envelope["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    return envelope["hookSpecificOutput"]["additionalContext"]


def write_pack(state, project, text, built_on):
    pack = pack_path(state, project)
    pack.parent.mkdir(parents=True, exist_ok=True)
    pack.write_text(text, encoding="utf-8")
    sidecar_path(state, project).write_text(json.dumps({
        "project": project, "date": built_on.isoformat(),
        "generated_at": f"{built_on.isoformat()}T12:00:00+00:00",
        "candidates": text.count("(gbrain: "), "lines": 1,
        "slugs": ["memory/x/one"],
    }, ensure_ascii=False), encoding="utf-8")
    return pack


def test_hook_worktree_maps_to_main_project(env, tmp_path):
    mainrepo = tmp_path / "mainrepo"
    mainrepo.mkdir()
    git("init", "-q", "-b", "main", cwd=mainrepo)
    (mainrepo / "f.txt").write_text("x\n", encoding="utf-8")
    git("add", "f.txt", cwd=mainrepo)
    git("commit", "-q", "-m", "init", cwd=mainrepo)
    worktree = tmp_path / "wt"
    git("worktree", "add", "-q", "-b", "wtbranch", str(worktree), cwd=mainrepo)

    project = project_name_of(mainrepo)
    pack_text = (f"Память проекта {project} из gbrain "
                 f"(проверенное, 1 из 1, собрано {today().isoformat()}):\n"
                 "- Правило про secrets (gbrain: memory/x/one)\n")
    write_pack(env.state, project, pack_text, today())

    proc = run("hook", stdin=json.dumps({"cwd": str(worktree)}),
               state=env.state, home=env.home)
    assert hook_output(proc) == pack_text


def test_hook_no_pack_fallback_text(env, tmp_path):
    somewhere = tmp_path / "somewhere"
    somewhere.mkdir()
    project = project_name_of(somewhere)
    proc = run("hook", stdin=json.dumps({"cwd": str(somewhere)}),
               state=env.state, home=env.home)
    assert hook_output(proc) == (
        f"Пакета памяти gbrain для {project} нет; "
        "локальный индекс MEMORY.md загружен как обычно.")


def test_hook_broken_stdin_exit_zero(env, tmp_path):
    proc = run("hook", stdin="{это не json", state=env.state, home=env.home)
    context = hook_output(proc)
    assert "сбой" in context.lower()
    assert "Traceback" not in context


def test_hook_stale_pack_marked(env, tmp_path):
    project = project_name_of(env.tmp)  # cwd без git → проект самого пути
    header = ("Память проекта {project} из gbrain "
              "(проверенное, 1 из 1, собрано {day}):")
    old_day = today() - timedelta(days=10)
    write_pack(env.state, project,
               header.format(project=project, day=old_day.isoformat())
               + "\n- Старое правило (gbrain: memory/x/one)\n", old_day)
    proc = run("hook", stdin=json.dumps({"cwd": str(env.tmp)}),
               state=env.state, home=env.home)
    context = hook_output(proc)
    assert "устарел" in context
    assert old_day.isoformat() in context

    edge_day = today() - timedelta(days=3)  # ровно 3 суток — ещё свежий
    write_pack(env.state, project,
               header.format(project=project, day=edge_day.isoformat())
               + "\n- Правило (gbrain: memory/x/one)\n", edge_day)
    proc = run("hook", stdin=json.dumps({"cwd": str(env.tmp)}),
               state=env.state, home=env.home)
    assert "устарел" not in hook_output(proc)
