"""Тесты hw-secrets: каждый сабкоманд против фейкового HTTP-сервера и
фейкового infisical на PATH. Три засаженных значения (tok_/pw_/cs_ PLANTED)
не имеют права появиться в любом stdout/stderr, включая пути ошибок."""
import base64
import json
import os
import stat
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
REPO = TOOLS.parent
RUNNER = TOOLS / "hw_secrets.py"
sys.path.insert(0, str(TOOLS))

import hw_secrets  # noqa: E402

PLANTED_TOKEN = "tok_PLANTED_TOKEN_9f3a"
PLANTED_PASSWORD = "pw_PLANTED_PASSWORD_7b2c"
PLANTED_CLIENT_SECRET = "cs_PLANTED_CLIENT_SECRET_11d0"
PLANTED = (PLANTED_TOKEN, PLANTED_PASSWORD, PLANTED_CLIENT_SECRET)

FAKE_INFISICAL = """#!/bin/sh
case " $* " in
  *" --env ${FAKE_INFISICAL_EMPTY_ENV:-__none__} "*) echo "[]"; exit 0;;
  *" --env ${FAKE_INFISICAL_DENY_ENV:-__none__} "*) echo "denied" >&2; exit 1;;
esac
{
  echo "ARGV $*"
  cat "$FAKE_INFISICAL_EXPORT"
} >> "$FAKE_INFISICAL_CALLS" 2>&1
cat "$FAKE_INFISICAL_EXPORT"
"""


def _b64u(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def make_jwt(identity_id):
    return _b64u({"alg": "HS256", "typ": "JWT"}) + "." + _b64u({"identityId": identity_id}) + ".sig"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, payload):
        if not hasattr(self.server, "request_log"):
            self.server.request_log = []
        self.server.request_log.append("%s %s -> %s" % (self.command, self.path, code))
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read(self):
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        return json.loads(self.rfile.read(length) or b"{}")

    def do_POST(self):
        payload = self._read()
        srv = self.server
        path = self.path
        if path == "/api/v1/auth/universal-auth/login":
            behavior = srv.behaviors.get("login_status")
            if behavior is not None:
                self._send(behavior, srv.behaviors.get("login_body", {}))
                return
            srv.logins.append((payload.get("clientId"), payload.get("clientSecret")))
            self._send(200, {"accessToken": make_jwt("ident_test_123")})
            return
        if path == "/api/v1/identities":
            self._send(200, {"identity": {"id": "ident_new_1", "name": payload.get("name")}})
            return
        if path.endswith("/revoke") and "/client-secrets/" in path:
            srv.revoked.append(path)
            self._send(200, {})
            return
        if path.startswith("/api/v1/auth/universal-auth/identities/") and \
                "/" not in path[len("/api/v1/auth/universal-auth/identities/"):]:
            self._send(200, {})
            return
        if path.endswith("/client-secrets"):
            # live Infisical shape (18.09.2026): no clientId here, id nested under clientSecretData
            srv.created_secrets.append(payload.get("description"))
            self._send(200, {"clientSecret": PLANTED_CLIENT_SECRET,
                             "clientSecretData": {"id": "secret_new_%d" % (len(srv.created_secrets))}})
            return
        if "/memberships/identities/" in path:
            # живой Infisical (19.09.2026): повторный POST на существующее членство — 400 без тела
            if path.rsplit("/", 1)[-1] in srv.memberships:
                self._send(400, {})
                return
            srv.grants.append(path)
            self._send(200, {})
            return
        self._send(404, {})

    def do_PATCH(self):
        srv = self.server
        payload = self._read()
        if "/memberships/identities/" in self.path:
            srv.patched.append((self.path, [r.get("role") for r in payload.get("roles") or []]))
            self._send(200, {})
            return
        self._send(404, {})

    def do_GET(self):
        srv = self.server
        if self.path.endswith("/memberships/identities"):
            rows = [{"identityId": ident, "identity": {"id": ident, "name": ident},
                     "roles": [{"role": role}]} for ident, role in srv.memberships.items()]
            self._send(200, {"identityMemberships": rows})
            return
        if self.path.startswith("/api/v1/identities?orgId="):
            behavior = srv.behaviors.get("identities_status")
            if behavior is not None:
                self._send(behavior, {})
                return
            # live shape (18.09.2026): membership rows, the identity id is identityId, name under identity
            self._send(200, {"identities": [{"id": "membership_1", "identityId": "ident_host_1",
                                             "identity": {"id": "ident_host_1", "name": srv.identity_name}}],
                             "totalCount": 1})
            return
        if self.path.startswith("/api/v1/auth/universal-auth/identities/") and self.path.endswith("/client-secrets"):
            self._send(200, {"clientSecretData": [{"id": "secret_old_1"}, {"id": "secret_old_2"},
                                                  {"id": srv.new_secret_id}]})
            return
        if self.path.startswith("/api/v1/auth/universal-auth/identities/"):
            # universal-auth config: the only place the clientId is returned
            self._send(200, {"identityUniversalAuth": {"id": "ua_1", "clientId": srv.ua_client_id}})
            return
        self._send(404, {})

    def do_DELETE(self):
        self.server.deleted.append(self.path)
        self._send(200, {})


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.behaviors = {}
    srv.identity_name = "host-test"
    srv.created_secrets = []
    srv.revoked = []
    srv.grants = []
    srv.memberships = {}
    srv.patched = []
    srv.deleted = []
    srv.new_secret_id = "secret_new_1"
    srv.ua_client_id = "cid_new_1"
    srv.logins = []
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def rig(tmp_path, monkeypatch, server):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(parents=True)
    ident = tmp_path / "identity"
    ident.write_text("INFISICAL_CLIENT_ID=cid_test\nINFISICAL_CLIENT_SECRET=%s\n" % PLANTED_CLIENT_SECRET)
    map_path = tmp_path / "projects.yaml"
    map_path.write_text(
        "version: 1\n"
        + ("domain: http://127.0.0.1:%d\n" % server.server_address[1])
        + "organization_id: org_test_1234\n"
        "projects:\n"
        "  proj-alpha:\n"
        "    id: pid-alpha-1\n"
        "    environments: [dev, prod]\n"
        "    folders: [\"/\", \"/sub\"]\n"
        "  proj-beta:\n"
        "    id: null\n"
        "    environments: [dev]\n"
        "    folders: [\"/\"]\n"
        "hosts:\n"
        "  test-host:\n"
        "    identity: host-test\n"
        "    grants:\n"
        "      - {project: proj-alpha, role: agent-read-dev}\n"
    )
    export_file = tmp_path / "export.json"
    export_file.write_text(json.dumps([
        {"key": "TOK_KEY", "value": PLANTED_TOKEN},
        {"key": "PW_KEY", "value": PLANTED_PASSWORD},
    ]))
    calls_file = tmp_path / "infisical-calls.log"
    fake = fakebin / "infisical"
    fake.write_text(FAKE_INFISICAL)
    fake.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "%s:%s" % (fakebin, os.environ["PATH"]))
    monkeypatch.setenv("HW_SECRETS_PROJECTS", str(map_path))
    monkeypatch.setenv("HW_SECRETS_IDENTITY", str(ident))
    monkeypatch.setenv("FAKE_INFISICAL_EXPORT", str(export_file))
    monkeypatch.setenv("FAKE_INFISICAL_CALLS", str(calls_file))
    monkeypatch.delenv("HW_SECRETS_ALLOW_PROD", raising=False)
    monkeypatch.delenv("INFISICAL_HW_ALLOW_PROD", raising=False)

    captured = []

    def call(args, env_extra=None):
        env = dict(os.environ)
        env.update(env_extra or {})
        result = subprocess.run([sys.executable, str(RUNNER)] + [str(a) for a in args],
                                capture_output=True, text=True, env=env, timeout=60)
        captured.append((list(map(str, args)), result.returncode, result.stdout, result.stderr))
        return result

    def shim(script, args, env_extra=None):
        env = dict(os.environ)
        env.update(env_extra or {})
        env["HW_SECRETS_BIN"] = str(REPO / "bin" / "hw-secrets")
        result = subprocess.run([script] + [str(a) for a in args],
                                capture_output=True, text=True, env=env, timeout=60)
        captured.append(([script] + list(map(str, args)), result.returncode, result.stdout, result.stderr))
        return result

    box = type("Rig", (), {})()
    box.home = home
    box.tmp = tmp_path
    box.map_path = map_path
    box.identity = ident
    box.export_file = export_file
    box.calls_file = calls_file
    box.server = server
    box.captured = captured
    box.call = call
    box.shim = shim
    return box


@pytest.fixture(autouse=True)
def leak_guard(rig):
    yield
    joined = "\n".join((out or "") + "\n" + (err or "") for _, _, out, err in rig.captured)
    for marker in PLANTED:
        assert marker not in joined, "утечка засаженного значения в выводе команды"


# ---------- yaml ----------

def test_yaml_paths_agree():
    text = ("version: 1\n"
            "domain: https://secrets.example\n"
            "projects:\n"
            "  p-full:\n"
            "    id: 11111111-1111-1111-1111-111111111111\n"
            "    environments: [dev, prod]\n"
            "    folders: [\"/\", \"/a b\", \"/c\"]\n"
            "  p-flow: {id: null, environments: [dev], folders: [\"/\"]}\n"
            "hosts:\n"
            "  h1:\n"
            "    identity: host-h1\n"
            "    grants:\n"
            "      - {project: p-full, role: agent-read-dev}\n")
    tiny = hw_secrets.tiny_yaml(text)
    assert tiny["projects"]["p-full"]["id"] == "11111111-1111-1111-1111-111111111111"
    assert tiny["projects"]["p-flow"]["id"] is None
    assert tiny["projects"]["p-full"]["folders"] == ["/", "/a b", "/c"]
    assert tiny["hosts"]["h1"]["grants"] == [{"project": "p-full", "role": "agent-read-dev"}]
    if hw_secrets._pyyaml is not None:
        assert tiny == hw_secrets._pyyaml.safe_load(text)


# ---------- run ----------

def test_run_injects_and_drops_token(rig):
    result = rig.call(["run", "--project", "proj-alpha", "--env", "dev", "--",
                       "sh", "-c", '[ -n "$TOK_KEY" ] && [ -z "$INFISICAL_TOKEN" ] && echo injected'])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "injected"


def test_run_recursive_default_and_no_recursive(rig):
    rig.call(["run", "--project", "proj-alpha", "--env", "dev", "--", "true"])
    rig.call(["run", "--project", "proj-alpha", "--env", "dev", "--no-recursive", "--", "true"])
    calls = rig.calls_file.read_text()
    assert calls.count("--recursive") == 1
    assert "ARGV secrets" in calls
    assert "ARGV export" in calls
    assert "--projectId" in calls and "pid-alpha-1" in calls


def test_run_prod_gate(rig):
    result = rig.call(["run", "--project", "proj-alpha", "--env", "prod", "--", "true"])
    assert result.returncode == 77
    assert "HW_SECRETS_ALLOW_PROD" in result.stderr
    ok = rig.call(["run", "--project", "proj-alpha", "--env", "prod", "--", "true"],
                  {"HW_SECRETS_ALLOW_PROD": "1"})
    assert ok.returncode == 0, ok.stderr


def test_run_requires_separator(rig):
    result = rig.call(["run", "--project", "proj-alpha", "--env", "dev", "true"])
    assert result.returncode == 64


def test_run_unknown_flag(rig):
    result = rig.call(["run", "--bogus", "--project", "proj-alpha", "--env", "dev", "--", "true"])
    assert result.returncode == 64


# ---------- names ----------

def test_names_lists_keys_only(rig):
    result = rig.call(["names", "--project", "proj-alpha", "--env", "dev"])
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines == ["/\tPW_KEY", "/\tTOK_KEY"]
    assert "=" not in result.stdout


def test_names_unknown_alias_lists_known(rig):
    result = rig.call(["names", "--project", "nope", "--env", "dev"])
    assert result.returncode == 64
    assert "proj-alpha" in result.stderr and "proj-beta" in result.stderr


def test_names_env_not_in_map(rig):
    result = rig.call(["names", "--project", "proj-alpha", "--env", "staging"])
    assert result.returncode == 64


def test_names_id_null_refused(rig):
    result = rig.call(["names", "--project", "proj-beta", "--env", "dev"])
    assert result.returncode == 78
    assert "proj-beta" in result.stderr and "id null" in result.stderr


# ---------- check / whoami ----------

def test_check_table(rig):
    result = rig.call(["check"])
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert "proj-alpha dev=OK" in lines
    assert "proj-alpha prod=OK" in lines
    assert "proj-beta dev=id-null" in lines


def test_check_distinguishes_empty_folder_from_denied(rig):
    # 200 и [] — «пусто»; отказ CLI (403 → exit 1, пустой stdout) — «нет»
    result = rig.call(["check"], env_extra={"FAKE_INFISICAL_EMPTY_ENV": "prod"})
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert "proj-alpha dev=OK" in lines
    assert "proj-alpha prod=пусто" in lines
    result = rig.call(["check"], env_extra={"FAKE_INFISICAL_DENY_ENV": "prod"})
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert "proj-alpha dev=OK" in lines
    assert "proj-alpha prod=нет" in lines


def test_whoami_prints_identity_and_check(rig):
    result = rig.call(["whoami"])
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "ident_test_123"
    assert any("proj-alpha dev=OK" in line for line in lines)
    token = make_jwt("ident_test_123")
    assert token not in result.stdout + result.stderr


# ---------- export-envfile ----------

def test_export_envfile_writes_0600_and_hashes(rig):
    out = rig.tmp / "out.env"
    result = rig.call(["export-envfile", "--project", "proj-alpha", "--env", "dev", "--out", str(out)])
    assert result.returncode == 0, result.stderr
    import hashlib
    body = out.read_bytes()
    assert b"PW_KEY=%s\n" % PLANTED_PASSWORD.encode() in body
    assert b"TOK_KEY=%s\n" % PLANTED_TOKEN.encode() in body
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert result.stdout.strip() == "keys=2 sha256=%s" % hashlib.sha256(body).hexdigest()


def test_export_envfile_replaces_inode_and_leaves_no_tmp(rig):
    # review 18.09 (HWEU): O_TRUNC kept the inode a service user owned; a new inode belongs to the writer
    out = rig.tmp / "out.env"
    out.write_text("stale\n")
    out.chmod(0o600)
    before = out.stat().st_ino
    result = rig.call(["export-envfile", "--project", "proj-alpha", "--env", "dev", "--out", str(out)])
    assert result.returncode == 0, result.stderr
    assert out.stat().st_ino != before
    assert b"stale" not in out.read_bytes()
    assert not (rig.tmp / "out.env.tmp").exists()
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_export_envfile_refuses_existing_non_0600(rig):
    out = rig.tmp / "out.env"
    out.write_text("x")
    out.chmod(0o644)
    result = rig.call(["export-envfile", "--project", "proj-alpha", "--env", "dev", "--out", str(out)])
    assert result.returncode == 64
    assert "0600" in result.stderr


# ---------- ошибки: без утечек ----------

def test_export_invalid_malformed_json(rig):
    rig.export_file.write_text('{"key": "K", "value": "%s" trailing' % PLANTED_TOKEN)
    result = rig.call(["names", "--project", "proj-alpha", "--env", "dev"])
    assert result.returncode == 75
    assert result.stderr.strip() == "export invalid"


def test_export_invalid_empty_list(rig):
    rig.export_file.write_text("[]")
    result = rig.call(["names", "--project", "proj-alpha", "--env", "dev"])
    assert result.returncode == 75
    assert result.stderr.strip() == "export invalid"


def test_recursive_export_dedupes_duplicate_keys(rig):
    rig.export_file.write_text(json.dumps([
        {"key": "TOK_KEY", "value": PLANTED_TOKEN},
        {"key": "PW_KEY", "value": PLANTED_PASSWORD},
        {"key": "TOK_KEY", "value": "other-folder-copy"},
    ]))
    result = rig.call(["names", "--project", "proj-alpha", "--env", "dev"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines() == ["/\tPW_KEY", "/\tTOK_KEY"]


def test_non_recursive_export_rejects_duplicate_keys(rig):
    rig.export_file.write_text(json.dumps([
        {"key": "TOK_KEY", "value": PLANTED_TOKEN},
        {"key": "TOK_KEY", "value": PLANTED_PASSWORD},
    ]))
    result = rig.call(["run", "--project", "proj-alpha", "--env", "dev", "--no-recursive",
                       "--path", "/sub", "--", "true"])
    assert result.returncode == 75
    assert result.stderr.strip() == "export invalid"


def test_login_500_body_echoing_secret_never_printed(rig):
    rig.server.behaviors["login_status"] = 500
    rig.server.behaviors["login_body"] = {"message": "bad credentials %s" % PLANTED_CLIENT_SECRET}
    result = rig.call(["names", "--project", "proj-alpha", "--env", "dev"])
    assert result.returncode == 76
    assert result.stderr.strip() == "hw-secrets: login failed (HTTP 500)"


def test_identity_missing(rig):
    result = rig.call(["names", "--project", "proj-alpha", "--env", "dev"],
                      {"HW_SECRETS_IDENTITY": str(rig.tmp / "absent-identity")})
    assert result.returncode == 69


def test_identity_bad_shape(rig):
    bad = rig.tmp / "bad-identity"
    bad.write_text("SOMETHING_ELSE=1\n")
    result = rig.call(["names", "--project", "proj-alpha", "--env", "dev"],
                      {"HW_SECRETS_IDENTITY": str(bad)})
    assert result.returncode == 69


def test_legacy_identity_fallback_one_warning(rig):
    legacy = rig.home / ".infisical-identity"
    legacy.write_text("INFISICAL_CLIENT_ID=cid_test\nINFISICAL_CLIENT_SECRET=%s\n" % PLANTED_CLIENT_SECRET)
    result = rig.call(["names", "--project", "proj-alpha", "--env", "dev"],
                      {"HW_SECRETS_IDENTITY": ""})
    assert result.returncode == 0, result.stderr
    warnings = [line for line in result.stderr.splitlines() if "legacy" in line]
    assert len(warnings) == 1
    assert warnings[0] == hw_secrets.IDENTITY_WARN


def test_map_missing_names_all_four(rig):
    result = rig.call(["check"], {"HW_SECRETS_PROJECTS": str(rig.tmp / "absent.yaml")})
    assert result.returncode == 78
    assert str(rig.tmp / "absent.yaml") in result.stderr
    assert ".config/hw-secrets/projects.yaml" in result.stderr
    assert "Dev/TruthSource/config/infisical-projects.yaml" in result.stderr
    assert "TruthSource/config/infisical-projects.yaml" in result.stderr


# ---------- admin ----------

def test_admin_bootstrap_writes_0600_no_echo(rig):
    result = _stdin_call(rig, ["admin", "bootstrap"],
                         "INFISICAL_CLIENT_ID=cid_admin\nINFISICAL_CLIENT_SECRET=%s\n" % PLANTED_CLIENT_SECRET)
    assert result.returncode == 0, result.stderr
    path = rig.home / ".config/hw-secrets/admin-identity"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "cid_admin" in path.read_text()
    assert result.stdout.strip() == str(path)


def _stdin_call(rig, args, text):
    env = dict(os.environ)
    result = subprocess.run([sys.executable, str(RUNNER)] + args, input=text,
                            capture_output=True, text=True, env=env, timeout=60)
    rig.captured.append((list(map(str, args)), result.returncode, result.stdout, result.stderr))
    return result


def _admin_env(rig):
    rig.home.joinpath(".config/hw-secrets").mkdir(parents=True, exist_ok=True)
    admin_ident = rig.home / ".config/hw-secrets/admin-identity"
    admin_ident.write_text("INFISICAL_CLIENT_ID=cid_admin\nINFISICAL_CLIENT_SECRET=%s\n" % PLANTED_CLIENT_SECRET)
    admin_ident.chmod(0o600)
    return admin_ident


def test_admin_identity_create(rig):
    _admin_env(rig)
    out = rig.tmp / "new-identity.env"
    result = rig.call(["admin", "identity-create", "host-new", "--out", str(out)])
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "ident_new_1"
    assert lines[1] == str(out)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert "INFISICAL_CLIENT_SECRET=%s" % PLANTED_CLIENT_SECRET in out.read_text()
    assert PLANTED_CLIENT_SECRET not in result.stdout + result.stderr


def test_admin_grant(rig):
    _admin_env(rig)
    result = rig.call(["admin", "grant", "ident_host_1", "--project", "proj-alpha", "--role", "agent-read-dev"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "granted proj-alpha agent-read-dev"
    assert any("/projects/pid-alpha-1/memberships/identities/ident_host_1" in p for p in rig.server.grants)


def test_admin_grant_sync(rig):
    _admin_env(rig)
    result = rig.call(["admin", "grant-sync", "test-host"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "granted proj-alpha agent-read-dev"
    assert len(rig.server.grants) == 1


def test_admin_grant_is_idempotent_and_updates_role(rig):
    # уже выдано с той же ролью — «already», без POST (живой 400 на повторный POST, 19.09)
    _admin_env(rig)
    rig.server.memberships["ident_host_1"] = "agent-read-dev"
    result = rig.call(["admin", "grant-sync", "test-host"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "already proj-alpha agent-read-dev"
    assert rig.server.grants == [] and rig.server.patched == []
    # другая роль — PATCH, не POST
    rig.server.memberships["ident_host_1"] = "viewer"
    result = rig.call(["admin", "grant", "ident_host_1", "--project", "proj-alpha", "--role", "agent-read-dev"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "updated proj-alpha agent-read-dev (was viewer)"
    assert rig.server.grants == []
    assert rig.server.patched == [("/api/v1/projects/pid-alpha-1/memberships/identities/ident_host_1", ["agent-read-dev"])]


def test_admin_grant_sync_stops_on_lookup_failure(rig):
    _admin_env(rig)
    rig.server.behaviors["identities_status"] = 503
    result = rig.call(["admin", "grant-sync", "test-host"])
    assert result.returncode == 76
    assert "HTTP 503" in result.stderr
    assert rig.server.grants == []


def test_admin_grant_sync_unknown_host(rig):
    _admin_env(rig)
    result = rig.call(["admin", "grant-sync", "no-such-host"])
    assert result.returncode == 64
    assert "test-host" in result.stderr


def test_admin_rotate(rig):
    _admin_env(rig)
    out = rig.tmp / "rotated.env"
    result = rig.call(["admin", "rotate", "ident_host_1", "--out", str(out)])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "created=1 revoked=2"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert "INFISICAL_CLIENT_SECRET=%s" % PLANTED_CLIENT_SECRET in out.read_text()
    assert len(rig.server.revoked) == 2
    assert len(rig.server.logins) == 1


def test_admin_rotate_self_relogins_before_revoking(rig):
    # live 18.09.2026: rotating secrets-admin revoked the secret behind its own token -> 401, orphan left
    _admin_env(rig)
    rig.server.ua_client_id = "cid_admin"
    out = rig.home / ".config/hw-secrets/admin-identity"
    result = rig.call(["admin", "rotate", "ident_host_1", "--out", str(out)])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "created=1 revoked=2"
    assert rig.server.logins == [("cid_admin", PLANTED_CLIENT_SECRET), ("cid_admin", PLANTED_CLIENT_SECRET)]
    assert rig.server.revoked and all("secret_new_1" not in p for p in rig.server.revoked)


def test_admin_delete(rig):
    _admin_env(rig)
    result = rig.call(["admin", "delete", "ident_host_1"])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "deleted"
    assert rig.server.deleted == ["/api/v1/identities/ident_host_1"]


def test_admin_log_lines(rig):
    _admin_env(rig)
    rig.call(["admin", "grant", "ident_host_1", "--project", "proj-alpha", "--role", "agent-read-dev"])
    log = rig.home / ".local/state/hw-secrets/admin.log"
    lines = log.read_text().strip().splitlines()
    assert len(lines) >= 1
    fields = lines[-1].split("\t")
    assert len(fields) == 5
    assert fields[2] == "grant"
    assert fields[4] == "200"
    assert PLANTED_CLIENT_SECRET not in log.read_text()


# ---------- шимы ----------

def test_shim_infisical_hw_run(rig):
    result = rig.shim("bash", [str(REPO / "tools/shims/infisical-hw-run"),
                               "proj-alpha:dev:agents-rw",
                               "--projectId", "pid-alpha-1", "--env", "dev", "--recursive",
                               "--", "sh", "-c", '[ -n "$TOK_KEY" ] && echo injected'])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "injected"
    shim_lines = [line for line in result.stderr.splitlines() if "shim" in line]
    assert shim_lines == ["infisical-hw-run is a shim; call hw-secrets run"]
    calls = rig.calls_file.read_text()
    assert "--projectId" in calls and "pid-alpha-1" in calls


def test_shim_infisical_hw_run_maps_prod_gate(rig):
    shim = str(REPO / "tools/shims/infisical-hw-run")
    old_form = ["proj-alpha:prod:agents-rw", "--projectId", "pid-alpha-1", "--env", "prod", "--", "true"]
    denied = rig.shim("bash", [shim] + old_form)
    assert denied.returncode == 77
    allowed = rig.shim("bash", [shim] + old_form, {"INFISICAL_HW_ALLOW_PROD": "1"})
    assert allowed.returncode == 0, allowed.stderr


def test_shim_infisical_hw_run_no_recursive_default(rig):
    shim = str(REPO / "tools/shims/infisical-hw-run")
    result = rig.shim("bash", [shim, "proj-alpha:dev:agents-rw",
                               "--projectId", "pid-alpha-1", "--env", "dev",
                               "--", "true"])
    assert result.returncode == 0, result.stderr
    calls = rig.calls_file.read_text()
    assert "ARGV export" in calls
    assert "--recursive" not in calls


def test_shim_infisical_hw_run_preserves_exit_codes(rig):
    shim = str(REPO / "tools/shims/infisical-hw-run")
    assert rig.shim("bash", [shim]).returncode == 64
    assert rig.shim("bash", [shim, "garbage", "--", "true"]).returncode == 64
    no_sep = rig.shim("bash", [shim, "proj-alpha:dev:agents-rw", "--projectId", "x", "--env", "dev", "true"])
    assert no_sep.returncode == 64


def test_shim_hw_infisical(rig):
    shim = str(REPO / "tools/shims/hw-infisical")
    projects = rig.shim("sh", [shim, "projects"])
    assert projects.returncode == 0, projects.stderr
    assert "proj-alpha dev=OK" in projects.stdout
    check = rig.shim("sh", [shim, "check"])
    assert check.returncode == 0
    assert "proj-beta dev=id-null" in check.stdout
    names = rig.shim("sh", [shim, "secrets", "--project", "proj-alpha", "--env", "dev"])
    assert names.returncode == 0
    assert names.stdout.strip().splitlines() == ["/\tPW_KEY", "/\tTOK_KEY"]
    run = rig.shim("sh", [shim, "run", "--project", "proj-alpha", "--env", "dev", "--",
                          "sh", "-c", '[ -n "$TOK_KEY" ] && echo injected'])
    assert run.returncode == 0
    assert run.stdout.strip() == "injected"


def test_shim_hw_infisical_preserves_exit_codes(rig):
    shim = str(REPO / "tools/shims/hw-infisical")
    assert rig.shim("sh", [shim]).returncode == 64
    assert rig.shim("sh", [shim, "bogus"]).returncode == 64
    assert rig.shim("sh", [shim, "secrets", "--project", "nope", "--env", "dev"]).returncode == 64


def test_login_uses_long_timeout(monkeypatch):
    """19.09: вход в Infisical медленный (до 14 с и дольше); login ждёт LOGIN_TIMEOUT_S, не 20 с."""
    import hw_secrets as h
    seen = {}

    def fake_api(domain, token, method, path, payload=None, timeout=20):
        seen["timeout"] = timeout
        return 200, {"accessToken": "t"}

    monkeypatch.setattr(h, "api", fake_api)
    assert h.login("https://x", {"INFISICAL_CLIENT_ID": "a", "INFISICAL_CLIENT_SECRET": "b"}) == "t"
    assert seen["timeout"] == h.LOGIN_TIMEOUT_S >= 60
