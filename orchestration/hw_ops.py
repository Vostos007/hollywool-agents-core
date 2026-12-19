#!/usr/bin/env python3
"""Узкий командный вход для безопасных рабочих операций hollywool-agents."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

FORBIDDEN = {
    "INSERT", "UPDATE", "DELETE", "REPLACE", "ALTER", "DROP", "CREATE",
    "TRUNCATE", "GRANT", "CALL", "LOAD",
}
READ_START = {"SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN"}


def sql_code(sql: str) -> str:
    """SQL с пробелами вместо строк и комментариев, сохраняя переносы строк."""
    chars = list(sql)

    def mask(start: int, end: int) -> None:
        for pos in range(start, end):
            if chars[pos] not in "\r\n":
                chars[pos] = " "

    i = 0
    while i < len(sql):
        if sql.startswith("--", i) and (i + 2 == len(sql) or sql[i + 2].isspace()):
            end = sql.find("\n", i)
            end = len(sql) if end < 0 else end
            mask(i, end)
            i = end
        elif sql[i] == "#":
            end = sql.find("\n", i)
            end = len(sql) if end < 0 else end
            mask(i, end)
            i = end
        elif sql.startswith("/*", i):
            if sql.startswith("/*!", i):
                raise ValueError("исполняемые SQL-комментарии запрещены")
            end = sql.find("*/", i + 2)
            if end < 0:
                raise ValueError("незакрытый SQL-комментарий")
            mask(i, end + 2)
            i = end + 2
        elif sql[i] in "'\"`":
            quote = sql[i]
            start = i
            i += 1
            while i < len(sql):
                if quote != "`" and sql[i] == "\\":
                    i += 2
                elif sql[i] == quote:
                    if i + 1 < len(sql) and sql[i + 1] == quote:
                        i += 2
                    else:
                        i += 1
                        break
                else:
                    i += 1
            else:
                raise ValueError("незакрытая SQL-строка или имя")
            mask(start, i)
        else:
            i += 1
    return "".join(chars)


def sql_tokens(sql: str) -> list[str]:
    """Токены вне строк и комментариев."""
    return re.findall(r"[A-Za-z_][A-Za-z0-9_$]*|;", sql_code(sql).upper())


def client_command_reason(sql: str, code: str) -> str | None:
    if re.search(r"(?m)^[ \t]*\\\S+", sql):
        return "команды MariaDB запрещены"
    if re.search(r"(?:^|[\s;])\\\S+", code):
        return "команды MariaDB запрещены"
    if re.search(r"(?im)(?:^|[\n;])[ \t]*(?:system|source)\b", code):
        return "команды MariaDB запрещены (system/source)"
    return None


def validate_sql(sql: str) -> str | None:
    try:
        code = sql_code(sql)
    except ValueError as exc:
        return str(exc)
    command_reason = client_command_reason(sql, code)
    if command_reason:
        return command_reason
    tokens = sql_tokens(code)
    if not tokens:
        return "пустой запрос"
    for token in tokens:
        if token in FORBIDDEN:
            return f"только читает ({token})"
    if "SET" in tokens:
        pos = tokens.index("SET")
        return "только читает (SET GLOBAL)" if tokens[pos:pos + 2] == ["SET", "GLOBAL"] else "только читает (SET)"
    if "OUTFILE" in tokens or "DUMPFILE" in tokens:
        return "только читает (OUTFILE)"
    if tokens[0] not in READ_START:
        return f"только читает ({tokens[0]})"
    semicolons = [i for i, token in enumerate(tokens) if token == ";"]
    if semicolons and semicolons != [len(tokens) - 1]:
        return "разрешён только один запрос"
    return None


def run(args: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, input=input_text, text=True, check=False)


def prod_sql(path: str, host: str) -> int:
    if host != "hweu":
        print("отказ: prod-sql разрешён только для hweu", file=sys.stderr)
        return 2
    try:
        sql = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"prod-sql: {exc}", file=sys.stderr)
        return 2
    reason = validate_sql(sql)
    if reason:
        print(f"отказ: prod-sql {reason}", file=sys.stderr)
        return 2
    query = sql.strip().rstrip(";")
    wrapped = f"SET SESSION TRANSACTION READ ONLY;\nSTART TRANSACTION READ ONLY;\n{query}\n;\nROLLBACK;\n"
    remote = (
        "sudo docker exec -i hollywool-shop-database-1 sh -c "
        "'MYSQL_PWD=\"${MARIADB_ROOT_PASSWORD:-$MYSQL_ROOT_PASSWORD}\" exec mariadb "
        "--sandbox -u root \"${MARIADB_DATABASE:-$MYSQL_DATABASE}\" -t'"
    )
    return run(["ssh", "-T", host, remote], input_text=wrapped).returncode


def prod_log(unit: str, since: str, user: str, host: str) -> int:
    if host != "hweu" or not re.fullmatch(r"[A-Za-z0-9_.@:-]+", unit) or not re.fullmatch(r"[0-9]+[smhdw]", since) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", user):
        print("отказ: неверный host, unit, since или user", file=sys.stderr)
        return 2
    return run(["ssh", "-T", "-l", user, host, "sudo", "-n", "journalctl", "--no-pager", "--output=short-iso", "--unit", unit, "--since", since, "--lines", "500"]).returncode


# prod-check: один ssh — один удалённый сценарий с разделителями секций @@name;
# разбор на этой стороне. Единственная запись на проде — отметка last-pass
# (тест test_remote_script_writes_only_last_pass держит это красным/зелёным).
PROD_CHECK_SCRIPT = """#!/bin/bash
set -u
LOG_DIR=/srv/hollywool-shop/var/log
DUMP_DIR=/srv/backups/hollywool-shop
MARK_DIR=/var/lib/hollywool-sentinel
MARK="$MARK_DIR/last-pass"
FAILED=0

echo '@@failed'
systemctl --failed --no-legend --plain 2>&1
rc=$?; [ "$rc" -eq 0 ] || { FAILED=1; echo "@@fail failed $rc"; }
systemctl --user --failed --no-legend --plain 2>&1
rc=$?; [ "$rc" -eq 0 ] || { FAILED=1; echo "@@fail failed-user $rc"; }

echo '@@disk'
df -P -k
rc=$?; [ "$rc" -eq 0 ] || { FAILED=1; echo "@@fail disk $rc"; }

echo '@@inode'
df -P -i
rc=$?; [ "$rc" -eq 0 ] || { FAILED=1; echo "@@fail inode $rc"; }

echo '@@dump'
dump=$(sudo -n sh -c 'ls -t "$1"/db-*.sql.gz 2>/dev/null | head -n 1' sh "$DUMP_DIR")
rc=$?
if [ "$rc" -ne 0 ]; then
    FAILED=1; echo "@@fail dump $rc"
elif [ -n "$dump" ]; then
    sudo -n stat -c '%s %Y %n' "$dump"
    rc=$?; [ "$rc" -eq 0 ] || { FAILED=1; echo "@@fail dump $rc"; }
else
    echo NONE
fi

echo '@@tls'
end=$(echo | timeout 15 openssl s_client -connect hollywool.eu:443 -servername hollywool.eu 2>/dev/null | openssl x509 -noout -enddate 2>&1)
rc=$?
if [ "$rc" -eq 0 ]; then echo "$end"; else FAILED=1; echo "@@fail tls $rc"; fi

echo '@@logs'
files=$(find "$LOG_DIR" -maxdepth 1 -name 'prod-*.log' -newermt '__SINCE__')
rc=$?
if [ "$rc" -ne 0 ]; then
    FAILED=1; echo "@@fail logs $rc"
elif [ -n "$files" ]; then
    grep -hE '\\.(ERROR|CRITICAL):' $files
    rc=$?
    [ "$rc" -le 1 ] || { FAILED=1; echo "@@fail logs $rc"; }
fi

echo '@@mark'
if [ "$FAILED" -ne 0 ]; then
    echo SKIPPED
elif [ ! -d "$MARK_DIR" ]; then
    echo MISSING_DIR
elif date -u +%Y-%m-%dT%H:%M:%SZ > "$MARK"; then
    echo OK
else
    echo WRITE_FAILED
fi
echo '@@end'
"""

PROD_CHECK_SECTIONS = {"failed", "disk", "inode", "dump", "tls", "logs", "mark", "end"}
SKIP_FS = {"tmpfs", "devtmpfs"}
PSP_CHANNELS = ("paypal", "stripe")
UNIT_RE = re.compile(r"\.(service|timer|socket|mount|target|path|scope)$")
ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(Z|[+-]\d{2}:\d{2})")
LOG_RE = re.compile(r"^\[(?P<ts>[^\]]+)\]\s+(?P<channel>[A-Za-z0-9_.-]+)\.(?P<level>ERROR|CRITICAL):\s*(?P<body>.*)$")
CHECKOUT_RE = re.compile(r"(?i)checkout|warenkorb|\bcart\b|lineitem|\border\b|payment|paypal|stripe")
MASK_RE = re.compile(r"(?i)([a-z0-9_-]*(?:secret|token|password|api[_-]?key|authorization))[\"']?\s*[:=]\s*[\"']?([^\"',}\n]+)")
BEARER_RE = re.compile(r"(?i)\bBearer\s+\S+")
MAX_LOG_EVENTS = 50


def capture(args: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, input=input_text, text=True, check=False, capture_output=True)


def parse_sections(text: str) -> dict[str, list[str]]:
    """Секции @@name → строки; строки до первой секции (шапка) отбрасываются.

    `@@fail <сборщик> <код>` — сбой удалённой команды: не данные, а отметка
    в псевдосекции fail (сбор прошёл не полностью, отчёт не выдаётся).
    """
    sections: dict[str, list[str]] = {}
    name: str | None = None
    for line in text.splitlines():
        if line.startswith("@@fail "):
            sections.setdefault("fail", []).append(line[len("@@fail "):].strip())
            continue
        if line.startswith("@@") and line[2:] in PROD_CHECK_SECTIONS:
            name = line[2:]
            sections[name] = []
        elif name is not None:
            sections[name].append(line)
    return sections


def parse_failed_units(lines: list[str]) -> list[str]:
    """Юниты из systemctl --failed: первое поле строки (как prod_failed_units.py)."""
    units = []
    for line in lines:
        parts = line.replace("●", " ").split()
        if parts and "." in parts[0] and UNIT_RE.search(parts[0]):
            units.append(parts[0])
    return sorted(set(units))


def df_free_pct(lines: list[str]) -> dict[str, float]:
    """Раздел → свободно, % (df -P печатает занятое; tmpfs/devtmpfs не считаем)."""
    free: dict[str, float] = {}
    for line in lines:
        parts = line.split(None, 5)
        if len(parts) != 6 or parts[0] in SKIP_FS or not parts[4].endswith("%"):
            continue
        used = parts[4].rstrip("%")
        if not used.isdigit():
            continue
        free[parts[5]] = round(100.0 - int(used), 1)
    return free


def parse_dump(lines: list[str], now: datetime) -> tuple[int | None, float | None]:
    """Свежий дамп: (size_bytes, age_h) из `stat -c '%s %Y %n'`."""
    for line in lines:
        parts = line.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        return int(parts[0]), round((now.timestamp() - int(parts[1])) / 3600, 1)
    return None, None


def tls_days_left(lines: list[str], now: datetime) -> int | None:
    for line in lines:
        match = re.search(r"notAfter=(.+)$", line.strip())
        if not match:
            continue
        try:
            end = datetime.strptime(match.group(1).strip(), "%b %d %H:%M:%S %Y %Z")
        except ValueError:
            continue
        return int((end.replace(tzinfo=timezone.utc) - now).total_seconds() // 86400)
    return None


def log_events(lines: list[str], since: datetime) -> list[dict]:
    """Ошибки PSP и checkout CRITICAL с --since; новые MAX_LOG_EVENTS, хронологически.

    Секреты в line не попадают: JSON-контекст отрезается, ключи secret/token/
    password/api_key/authorization маскируются.
    """
    events = []
    for line in lines:
        match = LOG_RE.match(line)
        if not match:
            continue
        try:
            moment = datetime.fromisoformat(match["ts"])
        except ValueError:
            continue
        if moment < since:
            continue
        channel = match["channel"].lower()
        body = match["body"]
        psp = next((name for name in PSP_CHANNELS if channel.startswith(name)), None)
        if psp is None:
            if match["level"] != "CRITICAL" or channel.startswith("console") or not CHECKOUT_RE.search(body):
                continue
            kind = "checkout_critical"
        else:
            if match["level"] != "ERROR":
                continue
            kind = "psp_error"
        method = None
        for key in ("paymentMethodName", "paymentMethod", "payment_method"):
            found = re.search(r'"%s"\s*:\s*"([^"]{1,60})"' % key, body)
            if found:
                method = found.group(1)
                break
        text = MASK_RE.sub(r"\1=***", body.split(" {", 1)[0])
        text = BEARER_RE.sub("Bearer ***", text)
        events.append((moment, {
            "kind": kind,
            "ts": match["ts"],
            "psp": psp,
            "method": method,
            "line": " ".join(text.split())[:300],
        }))
    events.sort(key=lambda item: item[0])
    return [event for _, event in events[-MAX_LOG_EVENTS:]]


def build_report(sections: dict[str, list[str]], since: datetime, now: datetime) -> dict:
    """Контракт сторожа: ok — сбор прошёл полностью, проблемы читаются по полям."""
    free = df_free_pct(sections.get("disk", []))
    inode = df_free_pct(sections.get("inode", []))
    size_bytes, age_h = parse_dump(sections.get("dump", []), now)
    days = tls_days_left(sections.get("tls", []), now)
    disk = [
        {"mount": mount, "free_pct": pct, "inode_free_pct": inode.get(mount)}
        for mount, pct in free.items()
    ]
    ok = (
        "failed" in sections
        and not sections.get("fail")
        and bool(disk)
        and "inode" in sections
        and "logs" in sections
        and size_bytes is not None
        and days is not None
        and " ".join(sections.get("mark", [])).strip() == "OK"
    )
    return {
        "ok": ok,
        "failed_units": parse_failed_units(sections.get("failed", [])),
        "disk": disk,
        "db_dump": {"age_h": age_h, "size_bytes": size_bytes},
        "tls_days_left": days,
        "log_events": log_events(sections.get("logs", []), since),
    }


def default_since() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


def prod_check(host: str, since: str | None = None) -> int:
    if host != "hweu":
        print("отказ: prod-check разрешён только для hweu", file=sys.stderr)
        return 2
    since = since or default_since()
    if not ISO_RE.fullmatch(since):
        print("отказ: --since ожидает ISO 8601 вида 2026-10-20T00:00:00Z", file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc)
    try:
        since_moment = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except ValueError:
        print(f"отказ: --since: невозможная дата {since} — нужен ISO 8601", file=sys.stderr)
        return 2
    result = capture(["ssh", "-T", host, "bash", "-s"], input_text=PROD_CHECK_SCRIPT.replace("__SINCE__", since))
    if result.returncode:
        reason = [line for line in (result.stderr or "").splitlines() if line.strip()]
        print(f"prod-check: ssh {host}: {reason[-1] if reason else f'код {result.returncode}'}", file=sys.stderr)
        return 1
    sections = parse_sections(result.stdout)
    failed_collectors = sections.get("fail", [])
    if failed_collectors:
        print(f"prod-check: сборщик не отработал ({', '.join(failed_collectors)}) — отчёт неполный, отметка не записана", file=sys.stderr)
        return 1
    mark = " ".join(sections.get("mark", [])).strip()
    if mark == "MISSING_DIR":
        print("prod-check: нет каталога /var/lib/hollywool-sentinel — его создаёт владелец заранее, глагол root-каталоги не создаёт", file=sys.stderr)
        return 3
    if mark != "OK":
        print(f"prod-check: не записалась отметка /var/lib/hollywool-sentinel/last-pass ({mark or 'нет ответа'})", file=sys.stderr)
        return 3
    if "end" not in sections:
        print("prod-check: ответ ssh оборван — секций меньше, чем собрано", file=sys.stderr)
        return 1
    print(json.dumps(build_report(sections, since_moment, now), ensure_ascii=False))
    return 0


def gh_json(*args: str) -> dict:
    result = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "gh failed")
    import json
    return json.loads(result.stdout)


def repo_parts(repo: str | None) -> tuple[str, str]:
    if repo is None:
        repo = gh_json("repo", "view", "--json", "nameWithOwner")["nameWithOwner"]
    parts = repo.split("/")
    if len(parts) != 2 or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts):
        raise RuntimeError("repo must be owner/name")
    return parts[0], parts[1]


def threads_query(pr: int, repo: str | None) -> list[dict]:
    import json
    owner, name = repo_parts(repo)
    query = "query($owner:String!,$repo:String!,$number:Int!,$cursor:String){repository(owner:$owner,name:$repo){pullRequest(number:$number){reviewThreads(first:100,after:$cursor){pageInfo{hasNextPage endCursor} nodes{id isResolved isOutdated path line comments(first:100){nodes{body}}}}}}}"
    nodes: list[dict] = []
    cursor = None
    while True:
        command = ["api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"repo={name}", "-F", f"number={pr}"]
        if cursor:
            command.extend(["-f", f"cursor={cursor}"])
        data = gh_json(*command)
        page = data["data"]["repository"]["pullRequest"]["reviewThreads"]
        nodes.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return nodes
        cursor = page["pageInfo"]["endCursor"]


def pr_threads(pr: int, repo: str | None) -> int:
    try:
        for thread in threads_query(pr, repo):
            if thread["isResolved"]:
                continue
            body = (thread.get("comments", {}).get("nodes") or [{}])[0].get("body", "")
            body = re.sub(r"[\r\n\t]+", " ", body)
            print(f"{thread['id']}\t{thread.get('path') or ''}\t{thread.get('line') or ''}\t{body[:200]}\t{thread['isOutdated']}")
    except (RuntimeError, KeyError, ValueError) as exc:
        print(f"pr-threads: {exc}", file=sys.stderr)
        return 1
    return 0


def pr_resolve(pr: int, ids: list[str]) -> int:
    if not ids:
        print("отказ: укажите хотя бы один thread-id", file=sys.stderr)
        return 2
    try:
        owned = {thread["id"] for thread in threads_query(pr, None)}
        for thread_id in ids:
            if thread_id not in owned:
                print(f"отказ: {thread_id} не принадлежит PR {pr}", file=sys.stderr)
                return 2
        mutation = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{id isResolved}}}"
        for thread_id in ids:
            result = gh_json("api", "graphql", "-f", f"query={mutation}", "-f", f"id={thread_id}")
            state = result["data"]["resolveReviewThread"]["thread"]["isResolved"]
            print(f"{thread_id} → {str(state).lower()}")
            if not state:
                return 1
    except (RuntimeError, KeyError, ValueError) as exc:
        print(f"pr-resolve: {exc}", file=sys.stderr)
        return 1
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="hw-ops", description="Узкие команды для рабочих операций")
    commands = root.add_subparsers(dest="command", required=True)
    sql = commands.add_parser("prod-sql", help="read-only запрос к базе магазина")
    sql.add_argument("file")
    sql.add_argument("--host", default="hweu")
    logs = commands.add_parser("prod-log", help="прочитать журнал службы")
    logs.add_argument("unit")
    logs.add_argument("--since", default="1h")
    logs.add_argument("--user", default="hermes-admin")
    logs.add_argument("--host", default="hweu")
    check = commands.add_parser("prod-check", help="read-only состояние прода: юниты, диск, дамп БД, TLS, ошибки оплаты")
    check.add_argument("--host", default="hweu")
    check.add_argument("--since", default=None)
    threads = commands.add_parser("pr-threads", help="показать незакрытые треды PR")
    threads.add_argument("pr", type=int)
    threads.add_argument("--repo")
    resolve = commands.add_parser("pr-resolve", help="закрыть названные треды PR")
    resolve.add_argument("pr", type=int)
    resolve.add_argument("thread_ids", nargs="*")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "prod-sql":
        return prod_sql(args.file, args.host)
    if args.command == "prod-log":
        return prod_log(args.unit, args.since, args.user, args.host)
    if args.command == "prod-check":
        return prod_check(args.host, args.since)
    if args.command == "pr-threads":
        return pr_threads(args.pr, args.repo)
    return pr_resolve(args.pr, args.thread_ids)


if __name__ == "__main__":
    raise SystemExit(main())
