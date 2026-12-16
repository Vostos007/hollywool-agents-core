#!/usr/bin/env python3
"""Проверка загрузки инструкций в OpenCode v1 и v2 на локальной модели (Linux, bwrap)."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import uuid


CLIENTS = ("opencode", "opencode2")


class ProbeError(Exception):
    pass


def message_text(message):
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content if isinstance(part, dict))


def run_case(executable, positive, adapter, timeout):
    prompt = "Return the word ready. " + uuid.uuid4().hex
    received = []
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        config = root / ".config/opencode"
        config.mkdir(parents=True)
        if positive:
            (config / "AGENTS.md").symlink_to("/source/AGENTS.md")
        work = root / "work"
        work.mkdir()

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                size = int(self.headers.get("Content-Length", 0))
                if self.path != "/v1/chat/completions" or not 0 < size <= 8_000_000:
                    self.send_error(400)
                    return
                messages = json.loads(self.rfile.read(size)).get("messages", [])
                user = [message_text(m) for m in messages if m.get("role") == "user"]
                if len(user) == 1 and user[0].strip().strip("\"").strip() == prompt:
                    count = sum(message_text(m).count(adapter) for m in messages
                                if m.get("role") in ("developer", "system"))
                    received.append(count)
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"Loader probe complete"}}')

        with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
            url = f"http://127.0.0.1:{server.server_port}/v1"
            provider = {"name": "local", "npm": "@ai-sdk/openai-compatible",
                        "options": {"baseURL": url, "apiKey": "loopback-fixture"},
                        "models": {"test": {"name": "test", "limit": {"context": 16000, "output": 128}}}}
            (config / "opencode.json").write_text(json.dumps({
                "provider": {"local": provider}, "model": "local/test", "small_model": "local/test"}))
            env = {"HOME": str(root), "PATH": "/bin:/usr/bin", "LANG": "C.UTF-8",
                   "TMPDIR": tmp, "OPENCODE_DISABLE_MODELS_FETCH": "true",
                   "OPENCODE_DISABLE_AUTOUPDATE": "true"}
            args = [executable, "run"]
            if executable.endswith("opencode2"):
                args.append("--standalone")
            args += ["--format", "json", "--model", "local/test", prompt]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                proc = subprocess.Popen(args, env=env, cwd=work, start_new_session=True,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    code = proc.wait(timeout)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                    raise
            finally:
                server.shutdown()
        result = {"linked": positive, "primary_request_counts": received,
                  "passed": bool(received) and all(n == int(positive) for n in received)}
        if not received:
            result["error"] = f"Нет первичного запроса к локальной модели (код клиента {code})"
        return result


def probe(timeout):
    try:
        adapter = Path("/source/AGENTS.md").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        adapter = ""
    if not adapter:
        print(json.dumps({"error": "Адаптер пуст или не читается как UTF-8"}))
        return 1
    report = {}
    for name in CLIENTS:
        executable = "/clients/" + name
        try:
            version = subprocess.check_output([executable, "--version"], text=True, timeout=timeout,
                                              stderr=subprocess.DEVNULL).strip()
        except subprocess.TimeoutExpired:
            report[name] = {"error": f"Тайм-аут --version ({timeout} с)"}
            continue
        except (OSError, subprocess.CalledProcessError, UnicodeError):
            report[name] = {"error": "Не удалось получить --version в изоляции; проверьте исполняемый файл"}
            continue
        cases = []
        for linked in (True, False):
            try:
                cases.append(run_case(executable, linked, adapter, timeout))
                continue
            except subprocess.TimeoutExpired:
                error = f"Тайм-аут запуска клиента ({timeout} с)"
            except OSError:
                error = "Не удалось запустить клиент или локальную модель в изоляции"
            cases.append({"linked": linked, "passed": False, "error": error})
        report[name] = {"version": version, "cases": cases}
    print(json.dumps(report, indent=2))
    return int(any("error" in item or any(not c["passed"] for c in item["cases"]) for item in report.values()))


def run_isolated(args):
    command = ["bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent",
               "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp",
               "--ro-bind", "/usr", "/usr", "--dev", "/dev", "--proc", "/proc"]
    for path in ("/bin", "/lib", "/lib64"):
        if os.path.exists(path):
            command.extend(["--ro-bind", path, path])
    for name in CLIENTS:
        executable = shutil.which(getattr(args, name))
        if not executable:
            raise ProbeError(f"Исполняемый файл {name} не найден")
        path = Path(executable).resolve(strict=True)
        with path.open("rb") as handle:
            head = handle.readline(256)
        if head.startswith(b"#!") and re.search(rb"[\s/]node(?:js)?(?:\s|$)", head):
            raise ProbeError(f"{name}: npm-обёртка требует node и node_modules, недоступные в изоляции; "
                             f"передайте путь к нативному бинарнику через --{name}")
        command.extend(["--ro-bind", str(path), "/clients/" + name])
    command.extend(["--ro-bind", str(args.adapter.resolve(strict=True)), "/source/AGENTS.md",
                    "--ro-bind", str(Path(__file__).resolve()), "/probe.py"])
    timeout = 6 * args.timeout + 30
    with tempfile.TemporaryDirectory(dir=args.output) as tmp:
        command.extend(["--bind", tmp, "/tmp", "--chdir", "/tmp", "/usr/bin/python3",
                        "/probe.py", "_isolated", str(args.timeout)])
        try:
            result = subprocess.run(command, capture_output=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ProbeError(f"Тайм-аут изолированной проверки ({timeout} с)") from None
    if result.stderr:
        sys.stderr.buffer.write(result.stderr)
    try:
        report = json.loads(result.stdout)
    except (ValueError, RecursionError):
        report = None
    if not isinstance(report, dict) or not report:
        raise ProbeError(f"Изоляция не вернула отчёт JSON (код выхода {result.returncode})")
    return result.returncode or int("error" in report), report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="новый каталог для result.json")
    for name in CLIENTS:
        parser.add_argument(f"--{name}", default=name)
    parser.add_argument("--timeout", type=int, default=45, help="секунды на один запуск клиента")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout должен быть положительным")
    try:
        args.output.mkdir(mode=0o700)
    except OSError as error:
        parser.error(f"Не удалось создать новый каталог отчёта: {error}")
    try:
        code, report = run_isolated(args)
    except (ProbeError, OSError, RuntimeError) as error:
        code, report = 1, {"error": str(error)}
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    (args.output / "result.json").write_text(text, encoding="utf-8")
    print(text, end="")
    return code


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:2] == ["_isolated"]:
        sys.exit(probe(int(sys.argv[2])))
    sys.exit(main())
