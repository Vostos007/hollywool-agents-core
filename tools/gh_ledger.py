#!/usr/bin/env python3
"""Общий журнал обращений к GitHub: gh-ledger exec -- <gh…> и gh-ledger top.

Обёртка прозрачна для настоящего gh (stdin/stdout/stderr, TTY, код выхода,
сигналы) и дописывает по одной строке JSONL на вызов. Ошибка журнала никогда
не ломает сам вызов. Хранение и блокировка — как у hw_ci (flock, O_APPEND).
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time

from gh_ledger_redact import (HTTP_VERBS, OWNER_NAME_RE, redact_cmd,
                              redact_repo_flag)

LIMIT_PERIOD = 60.0
LIMIT_TIMEOUT = 30
LEDGER_LINES = 20
UNIT_RE = re.compile(r"([A-Za-z0-9_.@-]+\.(?:service|scope|timer))")
USER_UNIT_RE = re.compile(r"^user@\d+\.service$")
# Какая очередь у подкоманды gh: «graphql» не тратит REST core, «free» не зовёт
# API вовсе. Ключ из двух слов точнее одного: «repo view» — GraphQL, а
# «repo list»/«repo create» — REST. «api» и всё, чего в таблице нет,
# осторожно считается «core» (лучше переоценить учтённое).
GH_SUB_KINDS = {
    "pr": "graphql",        # view/list/create/checks/edit/merge/... — GraphQL
    "pr diff": "core",      # diff идёт через REST
    "issue": "graphql",
    "search": "free",       # REST search: своя очередь 30/мин, core не тратит
    "label create": "core",  # REST
    "label": "graphql",
    "project": "graphql",
    "repo view": "graphql",
    "repo list": "graphql",
    "auth status": "core",  # REST-запрос проверки токена
    "auth": "free",         # credential helper и локальные подкоманды — не API
    "help": "free",
    "completion": "free",
    "alias": "free",
}
SINCE_RE = re.compile(r"^(\d+)([smhd])$")
SINCE_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
# comm дальнего предка-агента: сессия (claude/codex/pi) важнее интерпретатора,
# node/python3 — только если сессии в цепочке нет; обходим до 16 предков
AGENT_SESSION_COMMS = frozenset({"claude", "codex", "pi"})
AGENT_FALLBACK_COMMS = frozenset({"node", "python3"})
AGENT_WALK_LIMIT = 16
# flock под журналом: LOCK_NB в цикле не дольше ~2 с, потом запись пропускается
LOCK_WAIT_SECONDS = 2.0
LOCK_RETRY_SLEEP = 0.05


# --- Каталог и запись журнала ---------------------------------------------------


def ledger_dir() -> str:
    env = os.environ.get("HW_GH_LEDGER_DIR")
    if env:
        return env
    return os.path.join(os.path.expanduser("~"), ".local", "state", "hw-gh-ledger")


def day_file(ts: float) -> str:
    name = time.strftime("%Y-%m-%d", time.gmtime(ts))
    return os.path.join(ledger_dir(), name + ".jsonl")


def lock_with_timeout(fd: int) -> bool:
    """LOCK_EX|LOCK_NB в цикле до ~2 с; True — замок взят, False — пропустить."""
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(LOCK_RETRY_SLEEP)
        except OSError:
            return False


def open_journal(path: str, flags: int) -> int | None:
    """Открыть файл журнала, не ожидая никогда: FIFO, симлинк или каталог
    под именем дневного файла — None (запись молча пропускается); O_NONBLOCK
    страхует от подмены файла между lstat и open (ENXIO от FIFO без читателя
    и прочие OSError гасятся здесь)."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
    except FileNotFoundError:
        pass  # файла ещё нет — будет создан
    except OSError:
        return None
    try:
        return os.open(path, flags | os.O_NONBLOCK, 0o600)
    except OSError:
        return None


def safe_append(line: dict) -> None:
    """Одна строка JSONL под flock, O_APPEND; любая ошибка молча проглатывается."""
    try:
        os.makedirs(ledger_dir(), exist_ok=True)
        fd = open_journal(day_file(line.get("ts", time.time())),
                          os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        if fd is None:
            return
        try:
            if not lock_with_timeout(fd):
                return  # замок занят дольше 2 с — запись пропускается
            payload = json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n"
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass  # журнал не может ломать gh


def detect_repo(argv: list) -> str | None:
    flag = redact_repo_flag(argv)
    if flag:
        return flag
    env = os.environ.get("GH_REPO", "")
    if OWNER_NAME_RE.match(env):
        return env.rsplit("/", 1)[-1]
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return os.path.basename(out.stdout.strip().rstrip("/")) or None
    except Exception:
        pass
    return None


# --- Кто зовёт: наряд → systemd-юнит + цепочка родителей --------------------


def systemd_unit(cgroup_text: str) -> str | None:
    found = UNIT_RE.findall(cgroup_text)
    specific = [u for u in found if not USER_UNIT_RE.match(u)]
    return specific[-1] if specific else None


def read_status(proc_root: str, pid: int) -> tuple[str | None, int | None]:
    """Только Name и PPid из /proc/<pid>/status.

    argv, /proc/<pid>/cmdline и environ не читаются никогда: comm достаточно,
    чтобы различить сессии, и не тянет аргументы с секретами.
    """
    comm = ppid = None
    try:
        with open(os.path.join(proc_root, str(pid), "status"),
                  encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.startswith("Name:"):
                    comm = line.split(":", 1)[1].strip()
                elif line.startswith("PPid:"):
                    ppid = int(line.split(":", 1)[1].strip() or 0)
                if comm is not None and ppid is not None:
                    break
    except (OSError, ValueError):
        return None, None
    return comm, ppid


def caller_identity(proc_root: str = "/proc", start_pid: int | None = None) -> dict:
    """Поля вызывающего для строки журнала; caller — ключ группировки top.

    Юнит у всех сессий хоста один (orca-worker.service), поэтому без наряда
    caller различается парой agent_pid + cwd, а не одним юнитом.
    """
    job = os.environ.get("HW_RUN_JOB_ID", "").strip()[:128] or None
    unit = None
    try:
        with open(os.path.join(proc_root, "self", "cgroup"),
                  encoding="utf-8", errors="replace") as f:
            unit = systemd_unit(f.read())
    except OSError:
        pass
    names: list[str] = []
    session_pid = None
    fallback_pid = None
    pid = os.getppid() if start_pid is None else start_pid
    for _ in range(AGENT_WALK_LIMIT):
        if pid <= 1:
            break
        comm, ppid = read_status(proc_root, pid)
        if not comm:
            break
        if len(names) < 4:
            names.append(comm[:32])
        if session_pid is None and comm in AGENT_SESSION_COMMS:
            session_pid = pid  # дальняя сессия важнее ближнего интерпретатора
        elif fallback_pid is None and comm in AGENT_FALLBACK_COMMS:
            fallback_pid = pid
        if not ppid:
            break
        pid = ppid
    agent_pid = session_pid if session_pid is not None else fallback_pid
    try:
        cwd = os.path.basename(os.getcwd())[:64] or None
    except OSError:
        cwd = None
    if job:
        caller = job
    else:
        agent = str(agent_pid) if agent_pid is not None else "-"
        caller = f"{unit or '-'} {agent} {cwd or '-'}"
    return {"job": job, "unit": unit, "chain": ">".join(names) or None,
            "agent_pid": agent_pid, "cwd": cwd, "caller": caller[:128]}


# --- Поиск настоящего gh --------------------------------------------------------


def gh_is_ours(path: str) -> bool:
    """Наши шим и обёртка несут метку gh-ledger в начале файла."""
    try:
        with open(path, "rb") as f:
            head = f.read(256)
    except OSError:
        return False
    return b"gh-ledger" in head or b"gh_ledger" in head


def find_real_gh() -> str | None:
    env = os.environ.get("HW_GH_REAL", "").strip()
    if (env and os.path.isfile(env) and os.access(env, os.X_OK)
            and not gh_is_ours(env)):
        # наш собственный шим/обёртка здесь — рекурсия; игнорируем и ищем дальше
        return env
    for dir_path in os.environ.get("PATH", "").split(os.pathsep):
        if not dir_path:
            continue
        cand = os.path.join(dir_path, "gh")
        if not (os.path.isfile(cand) and os.access(cand, os.X_OK)):
            continue
        if gh_is_ours(cand):
            # gh из PATH — наш шим; настоящий gh при установке переименован
            # в gh-real и лежит рядом с шимом
            side = os.path.join(dir_path, "gh-real")
            if (os.path.isfile(side) and os.access(side, os.X_OK)
                    and not gh_is_ours(side)):
                return side
            continue
        return cand
    return None


# --- exec: прозрачный запуск плюс одна строка журнала --------------------------


def cmd_exec(args: list) -> int:
    try:
        depth = int(os.environ.get("HW_GH_LEDGER_DEPTH", "0") or "0")
    except ValueError:
        depth = 0
    if depth >= 1:
        # страховка от рекурсии: наш слой уже в цепочке — gh без журнала
        nested = find_real_gh()
        if not nested:
            print("gh-ledger: повторный вход (HW_GH_LEDGER_DEPTH>=1), "
                  "настоящий gh не найден (HW_GH_REAL, PATH)", file=sys.stderr)
            return 127
        try:
            os.execv(nested, [nested, *args])
        except OSError:
            return 127
    real = find_real_gh()
    if not real:
        print("gh-ledger: настоящий gh не найден (HW_GH_REAL, PATH)", file=sys.stderr)
        return 127
    argv = [real, *args]
    start = time.monotonic()
    try:
        # замок глубины: случайная вложенная обёртка сразу exec-ит gh, цепочка конечна
        child_env = dict(os.environ)
        child_env["HW_GH_LEDGER_DEPTH"] = "1"
        proc = subprocess.Popen(argv, env=child_env)
    except OSError as exc:
        print(f"gh-ledger: запуск gh не удался: {exc.__class__.__name__}", file=sys.stderr)
        return 127

    def forward(signum, _frame):
        try:
            proc.send_signal(signum)
        except Exception:
            pass

    installed = {}
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        try:
            installed[sig] = signal.signal(sig, forward)
        except (ValueError, OSError):
            pass
    rc = 0
    try:
        rc = proc.wait()
    finally:
        for sig, old in installed.items():
            try:
                signal.signal(sig, old)
            except (ValueError, OSError):
                pass
    duration_ms = int((time.monotonic() - start) * 1000)
    try:
        ident = caller_identity()
        line = {"ts": time.time(), "kind": "call", "caller": ident["caller"],
                "job": ident["job"], "unit": ident["unit"], "chain": ident["chain"],
                "agent_pid": ident["agent_pid"], "cwd": ident["cwd"],
                "repo": detect_repo(args), "cmd": redact_cmd(args), "rc": rc,
                "duration_ms": duration_ms}
        safe_append(line)
    except Exception:
        pass  # сбой журнала (flock, open, OSError, JSON) не ломает вызов gh
    try:
        maybe_limit_snapshot(real)
    except Exception:
        pass  # снимок лимита тем более не ломает вызов
    if rc < 0:
        sig = -rc
        try:
            signal.signal(sig, signal.SIG_DFL)
            os.kill(os.getpid(), sig)  # умереть так же, как настоящий gh
        except Exception:
            pass
        return 128 + sig
    return rc


# --- Снимок лимита: не чаще раза в 60 с, фон, без таймеров ----------------------


def limit_stamp_path() -> str:
    return os.path.join(ledger_dir(), ".limit-stamp")


def maybe_limit_snapshot(real_gh: str) -> None:
    try:
        os.makedirs(ledger_dir(), exist_ok=True)
        fd = open_journal(limit_stamp_path(), os.O_RDWR | os.O_CREAT)
        if fd is None:
            return
    except Exception:
        return
    try:
        if not lock_with_timeout(fd):
            return
        try:
            stamp = os.pread(fd, 64, 0)
            last = float(stamp) if stamp else 0.0
        except (OSError, ValueError):
            last = 0.0
        now = time.time()
        if now - last < LIMIT_PERIOD:
            return
        try:
            os.pwrite(fd, f"{now:.6f}".encode(), 0)
            os.ftruncate(fd, len(f"{now:.6f}"))
        except OSError:
            return
    finally:
        os.close(fd)
    spawn_snapshot(real_gh)


def _snapshot_child(real_gh: str) -> None:
    try:
        devnull = os.open(os.devnull, os.O_RDWR)
        for target in (0, 1, 2):
            os.dup2(devnull, target)
        out = subprocess.run([real_gh, "api", "rate_limit"], capture_output=True,
                             text=True, timeout=LIMIT_TIMEOUT)
        if out.returncode == 0:
            data = json.loads(out.stdout)
            core = data["resources"]["core"]
            graphql = data["resources"]["graphql"]
            safe_append({"ts": time.time(), "kind": "limit",
                         "core_remaining": int(core["remaining"]),
                         "core_reset": int(core["reset"]),
                         "graphql_remaining": int(graphql["remaining"]),
                         **({"graphql_reset": int(graphql["reset"])}
                            if graphql.get("reset") is not None else {})})
    except Exception:
        pass
    os._exit(0)


def spawn_snapshot(real_gh: str) -> None:
    try:
        pid = os.fork()
        if pid == 0:
            try:
                os.setsid()
            except OSError:
                pass
            if os.fork() == 0:
                _snapshot_child(real_gh)  # не возвращается
            os._exit(0)
        if pid > 0:
            os.waitpid(pid, 0)  # промежуточный родитель уходит сразу
    except Exception:
        pass


# --- top: кто тратит, что мимо gh, кто опрашивает по кругу ---------------------


def parse_since(raw: str) -> int:
    m = SINCE_RE.match(raw.strip())
    if not m:
        raise ValueError(f"--since ожидает вид 90s/30m/2h/1d, получено {raw!r}")
    return int(m.group(1)) * SINCE_UNITS[m.group(2)]


def read_events(since: float) -> list:
    import calendar  # только для top: exec не платит за импорт

    events = []
    root = ledger_dir()
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return events
    for name in names:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}\.jsonl", name):
            continue
        try:
            day_end = calendar.timegm(time.strptime(name[:10], "%Y-%m-%d")) + 86400
        except ValueError:
            continue
        if day_end < since:
            continue
        try:
            with open(os.path.join(root, name), encoding="utf-8", errors="replace") as f:
                for raw in f:
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    ts = rec.get("ts")
                    if isinstance(ts, (int, float)) and ts >= since:
                        events.append(rec)
        except OSError:
            continue
    return events


def _windows(limits: list, reset_key: str, value_key: str) -> list:
    """Снимки по окнам сброса: [(первый, последний, [снимки])] только для окон
    с двумя и более снимками; снимки без reset_key или value_key пропускаются."""
    groups: dict = {}
    for rec in limits:
        if rec.get(reset_key) is None or not isinstance(rec.get(value_key), (int, float)):
            continue
        groups.setdefault(rec[reset_key], []).append(rec)
    out = []
    for recs in groups.values():
        recs.sort(key=lambda r: r["ts"])
        if len(recs) >= 2:
            out.append((recs[0]["ts"], recs[-1]["ts"], recs))
    return out


def _window_drop(recs: list, value_key: str) -> int:
    return sum(max(0, int(a[value_key]) - int(b[value_key]))
               for a, b in zip(recs, recs[1:]))


def core_window_stats(limits: list, calls: list) -> tuple[int, int] | None:
    """(потрачено, вызовов gh core) по окнам core_reset; вызовы — только с меткой
    между первым и последним снимком своего окна. None — годных окон нет."""
    wins = _windows(limits, "core_reset", "core_remaining")
    if not wins:
        return None
    spent = sum(_window_drop(recs, "core_remaining") for _, _, recs in wins)
    via = sum(1 for call in calls
              if classify_call(call.get("cmd")) == "core"
              and any(t0 <= float(call.get("ts", -1)) <= t1 for t0, t1, _ in wins))
    return spent, via


def graphql_spent_estimate(limits: list) -> int | None:
    """Расход GraphQL по окнам graphql_reset; None, если годных окон нет
    (в т.ч. старые снимки без graphql_reset не считаются)."""
    wins = _windows(limits, "graphql_reset", "graphql_remaining")
    if not wins:
        return None
    return sum(_window_drop(recs, "graphql_remaining") for _, _, recs in wins)


def classify_call(cmd) -> str:
    """Очередь вызова по cmd журнала: "core" | "graphql" | "free".

    core тратит REST-лимит; GraphQL-команды и бесплатное — нет. Пустой cmd —
    "free" (неизвестно, но расходом это не считается); неизвестная подкоманда
    и «api» с нераспознанным путём — осторожно "core".
    """
    if not cmd:
        return "free"
    words = str(cmd).split()
    if words[0] == "api":
        # «api МЕТОД ПУТЬ»: rate_limit бесплатен, graphql — своя очередь
        path = next((w for w in words[1:]
                     if w not in HTTP_VERBS and w != "<?>"), None)
        clean = (path or "").lstrip("/")
        if clean == "rate_limit":
            return "free"
        if clean == "graphql":
            return "graphql"
        if clean == "search" or clean.startswith("search/"):
            return "free"  # REST search: своя очередь, core не тратит
        return "core"
    two = " ".join(words[:2])
    if two in GH_SUB_KINDS:
        return GH_SUB_KINDS[two]
    if words[0] in GH_SUB_KINDS:
        return GH_SUB_KINDS[words[0]]
    return "core"


def cmd_top(since_raw: str) -> int:
    window_s = parse_since(since_raw)
    since = time.time() - window_s
    window_min = max(window_s, 1) / 60.0
    events = read_events(since)
    calls = [e for e in events if e.get("kind", "call") == "call"]
    limits = sorted((e for e in events if e.get("kind") == "limit"),
                    key=lambda e: e["ts"])
    lines: list[str] = []
    if not events:
        print("журнал пуст за окно")
        return 0
    by_caller: dict[str, list] = {}
    for call in calls:
        by_caller.setdefault(str(call.get("caller") or "?")[:64], []).append(call)
    graphql_calls = sum(1 for call in calls if classify_call(call.get("cmd")) == "graphql")
    for caller, group in sorted(by_caller.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:8]:
        counts: dict[str, int] = {}
        for call in group:
            counts[str(call.get("cmd") or "?")] = counts.get(str(call.get("cmd") or "?"), 0) + 1
        top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        rate = round(len(group) / window_min)
        core_n = sum(1 for call in group if classify_call(call.get("cmd")) == "core")
        lines.append(f"{caller} {len(group)} ({rate}/мин, core {core_n}) | " +
                     " ".join(f"{cmd}×{n}" for cmd, n in top))
    stats = core_window_stats(limits, calls)
    if stats is not None:
        spent, core_calls = stats
        missing = max(0, spent - core_calls)
        share = f" ({100 * missing // spent}%)" if spent > 0 else ""
        candidates = ("; возможные источники: MCP github-gh, runner "
                      "(не подтверждены)" if missing else "")
        lines.append(f"ЛИМИТ core: потрачено ~{spent}, через gh ~{core_calls}, "
                     f"мимо gh ~{missing}{share}{candidates}")
    elif len(limits) >= 2:
        lines.append("ЛИМИТ core: нет данных (нет окна с двумя снимками)")
    else:
        lines.append(f"ЛИМИТ: снимков {len(limits)} (<2), учтено gh {len(calls)}")
    # GraphQL считается по своему окну (graphql_reset) и от окна core не зависит.
    gspent = graphql_spent_estimate(limits)
    if gspent is None:
        lines.append(f"graphql: вызовов gh {graphql_calls}")
    else:
        lines.append(f"graphql: потрачено ~{gspent}, вызовов gh {graphql_calls}")
    poll_groups: dict[tuple, list] = {}
    for call in calls:
        key = (str(call.get("caller") or "?"), str(call.get("cmd") or "?"),
               str(call.get("repo") or "-"))
        poll_groups.setdefault(key, []).append(float(call["ts"]))
    for (caller, cmd, repo), stamps in sorted(poll_groups.items()):
        stamps.sort()
        if len(stamps) <= 10:
            continue
        gaps = sorted(b - a for a, b in zip(stamps, stamps[1:]))
        median = gaps[len(gaps) // 2]
        if median >= 120:
            continue
        lines.append(f"ОПРОС: {caller} {cmd} [{repo}] {len(stamps)} раз, "
                     f"шаг ~{int(median)} с")
        if len(lines) >= LEDGER_LINES:
            break
    print("\n".join(lines[:LEDGER_LINES]) if lines else "журнал пуст за окно")
    return 0


def usage() -> int:
    print("usage: gh-ledger exec -- <аргументы gh> | gh-ledger top [--since 1h]",
          file=sys.stderr)
    return 64


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        return usage()
    if argv[0] == "exec":
        rest = argv[1:]
        if rest and rest[0] == "--":
            rest = rest[1:]
        return cmd_exec(rest)
    if argv[0] == "top":
        since = "1h"
        rest = argv[1:]
        if len(rest) == 2 and rest[0] == "--since":
            since = rest[1]
        elif rest:
            return usage()
        try:
            return cmd_top(since)
        except ValueError as exc:
            print(f"gh-ledger: {exc}", file=sys.stderr)
            return 64
    return usage()


if __name__ == "__main__":
    sys.exit(main())
