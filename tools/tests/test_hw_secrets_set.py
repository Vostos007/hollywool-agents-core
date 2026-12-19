"""Offline synthetic tests for hw-secrets set/delete: fake API, no network or real identity."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlparse, parse_qs

SPEC = importlib.util.spec_from_file_location("set_hw", Path(__file__).resolve().parents[1] / "hw_secrets.py")
hw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hw)

VALUE = "SYNTHETIC_SET_VALUE_MUST_NOT_PRINT"
OLD = "SYNTHETIC_OLD_VALUE_MUST_NOT_PRINT"
TOKEN = "SYNTHETIC_SET_TOKEN"
MAP = {"domain": "https://synthetic.invalid", "projects": {"demo": {"id": "fake-id", "environments": ["dev", "prod"]}}}


class FakeApi:
    def __init__(self):
        self.secrets = {}          # (path, key) -> value
        self.folders = {"/"}
        self.calls = []
        self.corrupt_readback = False

    def __call__(self, domain, token, method, path, payload=None, timeout=20):
        self.calls.append((method, path, payload))
        url = urlparse(path)
        query = parse_qs(url.query)
        if url.path.startswith("/api/v3/secrets/raw/"):
            key = url.path.rsplit("/", 1)[1]
            if method == "GET":
                folder = query["secretPath"][0]
                if (folder, key) not in self.secrets:
                    return 404, None
                value = self.secrets[(folder, key)]
                return 200, {"secret": {"secretValue": "DIFFERENT" if self.corrupt_readback else value}}
            folder = payload["secretPath"]
            if method == "POST":
                self.secrets[(folder, key)] = payload["secretValue"]
                return 200, {}
            if method == "PATCH":
                self.secrets[(folder, key)] = payload["secretValue"]
                return 200, {}
            if method == "DELETE":
                if (folder, key) not in self.secrets:
                    return 404, None
                del self.secrets[(folder, key)]
                return 200, {}
        if url.path == "/api/v1/folders":
            if method == "GET":
                parent = query["path"][0]
                names = [f.rsplit("/", 1)[1] for f in self.folders if f != "/" and (f.rsplit("/", 1)[0] or "/") == parent]
                return 200, {"folders": [{"name": n} for n in names]}
            if method == "POST":
                full = payload["path"].rstrip("/") + "/" + payload["name"]
                if full in self.folders:
                    return 400, None
                self.folders.add(full)
                return 200, {"folder": {}}
        return 500, None

    def writes(self):
        return [c for c in self.calls if c[0] in ("POST", "PATCH", "DELETE")]


class SetTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stdout, self.stderr = io.StringIO(), io.StringIO()
        self.stack.enter_context(contextlib.redirect_stdout(self.stdout))
        self.stack.enter_context(contextlib.redirect_stderr(self.stderr))
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(mock.patch.dict(os.environ, {"HOME": str(self.tmp)}, clear=True))
        self.stack.enter_context(mock.patch.object(hw.pathlib.Path, "home", return_value=self.tmp))
        self.stack.enter_context(mock.patch.object(hw, "load_map", return_value=MAP))
        self.stack.enter_context(mock.patch.object(hw, "load_identity", return_value={}))
        self.stack.enter_context(mock.patch.object(hw, "login", return_value=TOKEN))
        self.api = FakeApi()
        self.stack.enter_context(mock.patch.object(hw, "api", self.api))

    def tearDown(self):
        output = self.stdout.getvalue() + self.stderr.getvalue()
        for planted in (VALUE, OLD, TOKEN):
            self.assertNotIn(planted, output)

    def base(self, *rest, env="dev", path="/app"):
        return ["--project", "demo", "--env", env, "--path", path, *rest]

    def fails(self, argv, code, func=None):
        with self.assertRaises(SystemExit) as caught:
            (func or hw.cmd_set)(argv)
        self.assertEqual(caught.exception.code, code)

    def secret_file(self, mode, content=VALUE + "\nsecond line\n"):
        path = self.tmp / "value.txt"
        path.write_text(content)
        path.chmod(mode)
        return str(path)

    def test_generate_creates_and_reads_back_without_printing(self):
        hw.cmd_set(self.base("MY_KEY", "--generate"))
        stored = self.api.secrets[("/app", "MY_KEY")]
        self.assertGreaterEqual(len(stored), 48)
        self.assertEqual(self.stdout.getvalue(), "set MY_KEY in /app/dev: created, readback ok\n")
        self.assertNotIn(stored, self.stdout.getvalue() + self.stderr.getvalue())
        self.assertEqual(self.api.calls[-1][0], "GET")  # readback is the last call

    def test_generate_bytes_changes_length(self):
        hw.cmd_set(self.base("MY_KEY", "--generate", "--bytes", "8"))
        self.assertLess(len(self.api.secrets[("/app", "MY_KEY")]), 20)

    def test_value_is_not_in_argv_or_log(self):
        hw.cmd_set(self.base("MY_KEY", "--from-file", self.secret_file(0o600)))
        log = (self.tmp / ".local/state/hw-secrets/set.log").read_text()
        self.assertIn("MY_KEY", log)
        self.assertNotIn(VALUE, log)

    def test_from_file_rejects_loose_mode(self):
        self.fails(self.base("MY_KEY", "--from-file", self.secret_file(0o644)), 64)
        self.assertEqual(self.api.calls, [])

    def test_from_file_ok_takes_first_line_only(self):
        hw.cmd_set(self.base("MY_KEY", "--from-file", self.secret_file(0o600)))
        self.assertEqual(self.api.secrets[("/app", "MY_KEY")], VALUE)
        self.assertEqual(self.stdout.getvalue(), "set MY_KEY in /app/dev: created, readback ok\n")

    def test_from_stdin(self):
        with mock.patch.object(hw.sys, "stdin", self.stdin(VALUE.encode() + b"\n")):
            hw.cmd_set(self.base("MY_KEY", "--from-stdin"))
        self.assertEqual(self.api.secrets[("/app", "MY_KEY")], VALUE)

    def stdin(self, data):
        return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="strict")

    def test_from_stdin_invalid_utf8_leaves_no_bytes_in_chain(self):
        with mock.patch.object(hw.sys, "stdin", self.stdin(b"SECRETBYTES\xff\xfe\n")):
            with self.assertRaises(SystemExit) as caught:
                hw.cmd_set(self.base("MY_KEY", "--from-stdin"))
        exc = caught.exception
        self.assertEqual(exc.code, 64)
        self.assertIsNone(exc.__context__)
        self.assertIsNone(exc.__cause__)
        self.assertNotIn("SECRETBYTES", repr(exc))
        self.assertEqual(self.api.calls, [])

    def test_from_file_first_line_over_1mib_is_refused(self):
        path = self.tmp / "big.txt"
        path.write_bytes(b"A" * ((1 << 20) + 20) + b"\nsecond\n")
        path.chmod(0o600)
        self.fails(self.base("MY_KEY", "--from-file", str(path)), 64)
        self.assertEqual(self.api.writes(), [])

    def test_from_stdin_over_1mib_without_newline_is_refused(self):
        with mock.patch.object(hw.sys, "stdin", self.stdin(b"A" * ((1 << 20) + 5))):
            self.fails(self.base("MY_KEY", "--from-stdin"), 64)
        self.assertEqual(self.api.writes(), [])

    def test_short_reads_are_completed(self):
        real = os.read
        def chunky(fd, n):
            return real(fd, min(n, 7))
        with mock.patch.object(hw.os, "read", chunky):
            hw.cmd_set(self.base("MY_KEY", "--from-file", self.secret_file(0o600)))
        self.assertEqual(self.api.secrets[("/app", "MY_KEY")], VALUE)
        self.assertEqual(self.stdout.getvalue(), "set MY_KEY in /app/dev: created, readback ok\n")

    def test_invalid_utf8_file_leaves_no_value_in_exception_chain(self):
        path = self.tmp / "bad.txt"
        path.write_bytes(b"SECRETBYTES\xff\xfe\n")
        path.chmod(0o600)
        with self.assertRaises(SystemExit) as caught:
            hw.cmd_set(self.base("MY_KEY", "--from-file", str(path)))
        exc = caught.exception
        self.assertEqual(exc.code, 64)
        self.assertIsNone(exc.__context__)
        self.assertIsNone(exc.__cause__)
        self.assertNotIn("SECRETBYTES", repr(exc))
        self.assertEqual(self.api.calls, [])

    def test_from_stdin_refuses_terminal(self):
        class Boom(io.StringIO):
            def readline(self, *a):
                raise AssertionError("stdin must not be read from a terminal")
        with mock.patch.object(hw.sys, "stdin", Boom("x\n")), mock.patch.object(hw.os, "isatty", return_value=True):
            self.fails(self.base("MY_KEY", "--from-stdin"), 64)
        self.assertEqual(self.api.calls, [])

    def test_from_file_fifo_is_refused_without_hanging(self):
        import signal
        fifo = self.tmp / "fifo"
        os.mkfifo(fifo, 0o600)
        def alarm(*_):
            raise AssertionError("hung on FIFO")
        old = signal.signal(signal.SIGALRM, alarm)
        signal.alarm(5)
        try:
            self.fails(self.base("MY_KEY", "--from-file", str(fifo)), 64)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)
        self.assertEqual(self.api.calls, [])

    def test_from_file_symlink_is_refused(self):
        target = self.secret_file(0o600)
        link = self.tmp / "link"
        link.symlink_to(target)
        self.fails(self.base("MY_KEY", "--from-file", str(link)), 64)
        self.assertEqual(self.api.calls, [])

    def test_exactly_one_source(self):
        self.fails(self.base("MY_KEY"), 64)
        self.fails(self.base("MY_KEY", "--generate", "--from-stdin"), 64)

    def test_existing_key_without_replace_is_refused_and_nothing_written(self):
        self.api.secrets[("/app", "MY_KEY")] = OLD
        self.fails(self.base("MY_KEY", "--generate"), 73)
        self.assertEqual(self.api.writes(), [])
        self.assertEqual(self.api.secrets[("/app", "MY_KEY")], OLD)

    def test_replace_uses_patch(self):
        self.api.secrets[("/app", "MY_KEY")] = OLD
        hw.cmd_set(self.base("MY_KEY", "--generate", "--replace"))
        methods = [c[0] for c in self.api.writes()]
        self.assertEqual(methods, ["PATCH"])
        self.assertNotEqual(self.api.secrets[("/app", "MY_KEY")], OLD)
        self.assertIn("replaced, readback ok", self.stdout.getvalue())

    def test_prod_needs_gate(self):
        self.fails(self.base("MY_KEY", "--generate", env="prod"), 77)
        self.assertEqual(self.api.calls, [])
        with mock.patch.dict(os.environ, {"HW_SECRETS_ALLOW_PROD": "1"}):
            hw.cmd_set(self.base("MY_KEY", "--generate", env="prod"))
        self.assertIn(("/app", "MY_KEY"), self.api.secrets)

    def test_bad_key_names(self):
        for bad in ("lower", "1ABC", "A", "A-B", "A" * 129, "A B"):
            self.fails(self.base(bad, "--generate"), 64)
        self.assertEqual(self.api.calls, [])

    def test_bad_path(self):
        self.fails(self.base("MY_KEY", "--generate", path="app"), 64)
        self.fails(self.base("MY_KEY", "--generate", path="/a/../b"), 64)

    def test_readback_mismatch_is_code_1(self):
        self.api.corrupt_readback = True
        self.fails(self.base("MY_KEY", "--generate", "--replace"), 1)
        self.assertNotIn("readback ok", self.stdout.getvalue())

    def test_create_folder_creates_missing_and_tolerates_existing(self):
        self.api.folders.add("/a")
        hw.cmd_set(self.base("MY_KEY", "--generate", "--create-folder", path="/a/b/c"))
        self.assertEqual(self.api.folders, {"/", "/a", "/a/b", "/a/b/c"})
        created = [c[2]["name"] for c in self.api.calls if c[0] == "POST" and c[1] == "/api/v1/folders"]
        self.assertEqual(created, ["b", "c"])
        self.assertIn(("/a/b/c", "MY_KEY"), self.api.secrets)

    def test_without_create_folder_no_folder_calls(self):
        hw.cmd_set(self.base("MY_KEY", "--generate"))
        self.assertFalse([c for c in self.api.calls if c[1].startswith("/api/v1/folders")])

    def test_delete_removes_and_verifies_absence(self):
        self.api.secrets[("/app", "MY_KEY")] = OLD
        hw.cmd_delete(self.base("MY_KEY"))
        self.assertNotIn(("/app", "MY_KEY"), self.api.secrets)
        self.assertEqual(self.stdout.getvalue(), "delete MY_KEY in /app/dev: deleted, absence ok\n")
        self.assertEqual(self.api.calls[-1][0], "GET")

    def test_delete_prod_gate_and_missing_key(self):
        self.fails(self.base("MY_KEY", env="prod"), 77, hw.cmd_delete)
        self.fails(self.base("NOPE_KEY"), 74, hw.cmd_delete)

    def test_main_dispatch(self):
        hw.main(["set", *self.base("MY_KEY", "--generate")])
        hw.main(["delete", *self.base("MY_KEY")])
        self.assertEqual(self.api.secrets, {})


class ApiTransportTests(unittest.TestCase):
    """Оборванный ответ (IncompleteRead) — сбой API с кодом None, без исключения с телом ответа."""

    def test_incomplete_read_is_an_api_failure_not_a_crash(self):
        import http.client

        class Broken:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                raise http.client.IncompleteRead(VALUE.encode(), 100)

        with mock.patch.object(hw.urllib.request, "urlopen", return_value=Broken()):
            self.assertEqual(hw.api("https://synthetic.invalid", TOKEN, "GET", "/x"), (None, None))


if __name__ == "__main__":
    unittest.main()
