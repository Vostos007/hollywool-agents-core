"""Tests for root-scripts/stand-caddy-{on,off}.sh with fake docker/curl (no root, no host changes)."""
import os, pathlib, re, subprocess, tempfile, unittest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "root-scripts"
ORIG = "mcp.159-195-250-245.sslip.io, mcp.hollywool.ru {\n    reverse_proxy email-mcp:8080\n}\n"

FAKE_DOCKER = r"""#!/usr/bin/env bash
log="$FAKE_DIR/docker.log"; echo "$*" >> "$log"
case "$1" in
  inspect)
    if [ "$2" = "-f" ]; then
      case "$3" in *Mounts*) printf '%s %s\n' "$FAKE_SRC" /etc/caddy/Caddyfile ;; *Gateway*) echo "172.18.0.1 172.19.0.1 " ;; esac
    fi; exit 0 ;;
  exec)
    shift; stdin=0; [ "$1" = "-i" ] && { stdin=1; shift; }
    shift
    case "$1" in
      wget) for a in "$@"; do case "$a" in *"${FAKE_GOOD_GW:-172.19.0.1}"*) exit 0 ;; esac; done; exit 1 ;;
      caddy) case "$2" in
        validate) [ "$stdin" = 1 ] && cat > "$FAKE_DIR/validated"; exit "${FAKE_VALIDATE_RC:-0}" ;;
        reload) n=$(cat "$FAKE_DIR/reloads" 2>/dev/null || echo 0); echo $((n+1)) > "$FAKE_DIR/reloads"
                [ -n "${FAKE_MCP_AFTER:-}" ] && [ "$n" = 0 ] && echo "$FAKE_MCP_AFTER" > "$FAKE_DIR/mcp_code"
                [ -n "${FAKE_MAIN_AFTER:-}" ] && [ "$n" = 0 ] && echo "$FAKE_MAIN_AFTER" > "$FAKE_DIR/main_code"
                [ "$n" = 0 ] && exit "${FAKE_RELOAD_RC:-0}"
                # reload отката возвращает прежнее обслуживание (если не велено упасть)
                [ "${FAKE_RELOAD2_RC:-0}" = 0 ] && rm -f "$FAKE_DIR/main_code" "$FAKE_DIR/mcp_code"; exit "${FAKE_RELOAD2_RC:-0}" ;;
      esac ;;
    esac ;;
esac
exit 0
"""
FAKE_CURL = r"""#!/usr/bin/env bash
for a in "$@"; do case "$a" in http://127.0.0.1/) printf '%s' "${FAKE_HTTP_CODE:-308}"; exit 0 ;; https://hollywool.ru/) printf '%s' "$(cat "$FAKE_DIR/main_code" 2>/dev/null || echo 200)"; exit 0 ;; *mcp.*) printf '%s' "$(cat "$FAKE_DIR/mcp_code" 2>/dev/null || echo 404)"; exit 0 ;; esac; done
printf '200'
"""

class T(unittest.TestCase):
    def setUp(self):
        self.d = pathlib.Path(tempfile.mkdtemp())
        self.cf = self.d / "Caddyfile"; self.cf.write_text(ORIG)
        for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL)):
            p = self.d / name; p.write_text(body); p.chmod(0o755)
    def script(self, name):
        src = (ROOT / f"{name}.sh").read_text()
        block = (f'HW_CADDYFILE="{self.cf}"\nHW_BACKUP_DIR="{self.d}/bak"\nHW_CONTAINER="caddy"\n'
                 f'HW_DOCKER="{self.d}/docker"\nHW_CURL="{self.d}/curl"\nHW_PORT="18093"\n')
        src = re.sub(r"(# BEGIN HW PATHS[^\n]*\n).*?(# END HW PATHS)", lambda m: m.group(1) + block + m.group(2), src, flags=re.S)
        p = self.d / f"{name}.sh"; p.write_text(src); p.chmod(0o755); return p
    def run_s(self, name, *args, **env):
        e = dict(os.environ, FAKE_DIR=str(self.d), FAKE_SRC=str(self.cf), **env)
        return subprocess.run(["bash", str(self.script(name)), *args], capture_output=True, text=True, env=e)
    def test_dry_changes_nothing(self):
        r = self.run_s("stand-caddy-on"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.cf.read_text(), ORIG); self.assertIn("172.19.0.1:18093", (self.d / "validated").read_text())
        self.assertFalse((self.d / "bak").exists())
    def test_apply_in_place_and_idempotent(self):
        ino = self.cf.stat().st_ino
        r = self.run_s("stand-caddy-on", "--apply"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.cf.stat().st_ino, ino); t = self.cf.read_text()
        self.assertTrue(t.startswith(ORIG)); self.assertIn("reverse_proxy 172.19.0.1:18093", t); self.assertIn("OK", r.stdout)
        r2 = self.run_s("stand-caddy-on", "--apply"); self.assertEqual(r2.returncode, 0); self.assertEqual(self.cf.read_text(), t)
    def test_reload_failure_restores(self):
        r = self.run_s("stand-caddy-on", "--apply", FAKE_RELOAD_RC="1")
        self.assertNotEqual(r.returncode, 0); self.assertEqual(self.cf.read_text(), ORIG)
    def test_mcp_down_restores(self):
        r = self.run_s("stand-caddy-on", "--apply", FAKE_MCP_AFTER="502")
        self.assertNotEqual(r.returncode, 0); self.assertEqual(self.cf.read_text(), ORIG)
    def test_dry_writes_nothing_into_container(self):
        self.run_s("stand-caddy-on")
        log = (self.d / "docker.log").read_text()
        self.assertNotIn("cat >", log); self.assertNotIn("reload", log)
    def test_picks_working_gateway(self):
        r = self.run_s("stand-caddy-on", "--apply"); self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("reverse_proxy 172.19.0.1:18093", self.cf.read_text())
    def test_no_working_gateway_fails(self):
        r = self.run_s("stand-caddy-on", "--apply", FAKE_GOOD_GW="10.9.9.9")
        self.assertNotEqual(r.returncode, 0); self.assertEqual(self.cf.read_text(), ORIG)
    def test_site_not_served_restores(self):
        r = self.run_s("stand-caddy-on", "--apply", FAKE_HTTP_CODE="200")
        self.assertNotEqual(r.returncode, 0); self.assertEqual(self.cf.read_text(), ORIG)
    def test_off_mcp_regression_restores(self):
        self.assertEqual(self.run_s("stand-caddy-on", "--apply").returncode, 0)
        (self.d / "reloads").unlink(); withblock = self.cf.read_text()
        r = self.run_s("stand-caddy-off", "--apply", FAKE_MCP_AFTER="502")
        self.assertNotEqual(r.returncode, 0); self.assertEqual(self.cf.read_text(), withblock)
    def test_reapply_with_new_gateway_rewrites_upstream(self):
        self.assertEqual(self.run_s("stand-caddy-on", "--apply").returncode, 0)
        (self.d / "reloads").unlink()
        r = self.run_s("stand-caddy-on", "--apply", FAKE_GOOD_GW="172.18.0.1"); self.assertEqual(r.returncode, 0, r.stdout)
        t = self.cf.read_text(); self.assertIn("reverse_proxy 172.18.0.1:18093", t); self.assertNotIn("172.19.0.1", t)
        self.assertEqual(t.count("BEGIN stand"), 1); self.assertTrue(t.startswith(ORIG))
    def test_rollback_reload_failure_is_critical(self):
        r = self.run_s("stand-caddy-on", "--apply", FAKE_MCP_AFTER="502", FAKE_RELOAD2_RC="1")
        self.assertNotEqual(r.returncode, 0); self.assertIn("КРИТИЧНО", r.stdout); self.assertEqual(self.cf.read_text(), ORIG)
    def test_bad_marker_order_fails_without_write(self):
        bad = ORIG + "# END stand hollywool-test.ru\n# BEGIN stand hollywool-test.ru\n" + ORIG
        for name in ("stand-caddy-on", "stand-caddy-off"):
            self.cf.write_text(bad)
            r = self.run_s(name, "--apply"); self.assertNotEqual(r.returncode, 0, name); self.assertEqual(self.cf.read_text(), bad)
    def test_duplicate_markers_fail(self):
        self.assertEqual(self.run_s("stand-caddy-on", "--apply").returncode, 0)
        dup = self.cf.read_text() + "# BEGIN stand hollywool-test.ru\n"; self.cf.write_text(dup)
        r = self.run_s("stand-caddy-off", "--apply"); self.assertNotEqual(r.returncode, 0); self.assertEqual(self.cf.read_text(), dup)
    def test_validate_failure_no_write(self):
        r = self.run_s("stand-caddy-on", "--apply", FAKE_VALIDATE_RC="1")
        self.assertNotEqual(r.returncode, 0); self.assertEqual(self.cf.read_text(), ORIG)
    def test_off_restores_bytes(self):
        self.assertEqual(self.run_s("stand-caddy-on", "--apply").returncode, 0)
        (self.d / "reloads").unlink()
        ino = self.cf.stat().st_ino
        dry = self.run_s("stand-caddy-off"); self.assertEqual(dry.returncode, 0); self.assertIn("BEGIN stand", self.cf.read_text())
        r = self.run_s("stand-caddy-off", "--apply"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.cf.read_text(), ORIG); self.assertEqual(self.cf.stat().st_ino, ino)
        r2 = self.run_s("stand-caddy-off", "--apply"); self.assertEqual(r2.returncode, 0); self.assertEqual(self.cf.read_text(), ORIG)
    def test_no_forbidden_patterns(self):
        for n in ("stand-caddy-on", "stand-caddy-off"):
            s = (ROOT / f"{n}.sh").read_text()
            for bad in ("sudoers", "visudo", "passwd", "useradd", "usermod", "authorized_keys", "/etc/hw-root-apply", "chmod +s", "u+s"):
                self.assertNotIn(bad, s)

    def reloads(self):
        return int((self.d / "reloads").read_text())
    def test_main_site_regression_restores(self):
        r = self.run_s("stand-caddy-on", "--apply", FAKE_MAIN_AFTER="502")
        self.assertNotEqual(r.returncode, 0); self.assertEqual(self.cf.read_text(), ORIG)
        self.assertEqual(self.reloads(), 2); self.assertIn("откат выполнен", r.stdout); self.assertNotIn("КРИТИЧНО", r.stdout)
    def test_off_main_site_regression_restores(self):
        self.assertEqual(self.run_s("stand-caddy-on", "--apply").returncode, 0)
        (self.d / "reloads").unlink(); withblock = self.cf.read_text()
        r = self.run_s("stand-caddy-off", "--apply", FAKE_MAIN_AFTER="502")
        self.assertNotEqual(r.returncode, 0); self.assertEqual(self.cf.read_text(), withblock)
        self.assertEqual(self.reloads(), 2); self.assertIn("откат выполнен", r.stdout); self.assertNotIn("КРИТИЧНО", r.stdout)
    def test_no_baseline_main_site_changes_nothing(self):
        self.assertEqual(self.run_s("stand-caddy-on", "--apply").returncode, 0)
        withblock = self.cf.read_text()
        for code in ("000", "502"):
            (self.d / "main_code").write_text(code)
            for name, start in (("stand-caddy-on", ORIG), ("stand-caddy-off", withblock)):
                self.cf.write_text(start); (self.d / "reloads").unlink(missing_ok=True)
                r = self.run_s(name, "--apply"); self.assertNotEqual(r.returncode, 0, name + code)
                self.assertEqual(self.cf.read_text(), start); self.assertFalse((self.d / "reloads").exists())
    def test_no_baseline_mcp_changes_nothing(self):
        (self.d / "mcp_code").write_text("000")
        r = self.run_s("stand-caddy-on", "--apply"); self.assertNotEqual(r.returncode, 0)
        self.assertIn("точки отсчёта", r.stdout); self.assertEqual(self.cf.read_text(), ORIG); self.assertFalse((self.d / "reloads").exists())
    def test_failover_block_untouched(self):
        fo = ("\n# BEGIN ru-failover hollywool.ru\nhollywool.ru, www.hollywool.ru {\n    reverse_proxy 172.19.0.1:18090\n}\n"
              "# END ru-failover hollywool.ru\n")
        base = ORIG + fo; self.cf.write_text(base)
        r = self.run_s("stand-caddy-on", "--apply"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        t = self.cf.read_text(); self.assertTrue(t.startswith(base)); self.assertIn("hollywool-test.ru, www.hollywool-test.ru {", t)
        self.assertIn("reverse_proxy 172.19.0.1:18093", t)
        (self.d / "reloads").unlink()
        r = self.run_s("stand-caddy-off", "--apply"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.cf.read_text(), base)
    def test_probe_uses_test_host(self):
        self.run_s("stand-caddy-on")
        log = (self.d / "docker.log").read_text(); self.assertIn("Host: hollywool-test.ru", log); self.assertIn(":18093/robots.txt", log)

if __name__ == "__main__":
    unittest.main()
