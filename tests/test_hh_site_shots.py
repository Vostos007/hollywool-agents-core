"""site-shots: page screenshots and measurements for the H_H bot.

The runner contract is exercised against an injected fake Popen and the
probe script on its pure helpers only — these tests never open a
browser. The live runs against a local http.server are in
test_hh_site_review.py.
"""
import json
import time
from pathlib import Path

import pytest

from tools.hh import site_shots, site_shots_probe

GOOD_BASE = "https://site.example.invalid/"
# the one allowed mention of the stand's pair (the task's host_map example)
EXAMPLE_HOST_MAP = ("hollywool-test.ru:80", "127.0.0.1:28093")

JPEG_MAGIC = b"\xff\xd8"
SHOT = JPEG_MAGIC + b"x" * 997  # a plausible small JPEG stand-in

# a real 1x1 PNG for the live server


def must_not_run():
    def run(argv, **kwargs):
        raise AssertionError("capture launched the probe before validating its arguments")
    return run


def finished(stdout: bytes = b"", returncode: int = 0) -> dict:
    """What workrun.CommandRunner.run() answers for a finished probe."""
    return {"exit": returncode, "stdout": stdout, "stderr": b"", "timeout": False}


def build_payload(paths: list[str], folder: Path, image_bytes: bytes = SHOT) -> dict:
    pages = []
    for index, path in enumerate(paths):
        views = {}
        for view in ("desktop", "tablet", "phone"):
            name = f"p{index}-{view}.jpg"
            (Path(folder) / name).write_bytes(image_bytes)
            views[view] = {"file": name, "cls": 0.12, "overflow": False,
                           "images": [{"name": "a.jpg", "kb": 5}],
                           "errors": 1, "status": 200}
        pages.append({"path": path, "views": views})
    return {"ok": True, "elapsed_s": 9.5, "pages": pages}


def good_run(image_bytes: bytes = SHOT):
    """A Popen factory that plays the probe: writes the shot files into
    the run's temp folder and answers with one valid JSON line."""
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        folder = Path(argv[4])
        payload = build_payload(json.loads(argv[8]), folder, image_bytes)
        return finished(json.dumps(payload).encode("utf-8"))

    run.calls = calls
    return run


# --- 1. the arguments are validated before anything launches ------------------

@pytest.mark.parametrize("path", [
    "//x", "/a//b", "/a\\b", "/../x", "/a/../b", "x", "", None, 5,
    "/a b", "/a\nb", "/a\tb", "/a\x00b", "/a\x7fb", "/a#b", "/a?b", "/a?section_id=1", "/a/?section_id=1&x=2", "/a/?section_id=",
    "/" + "a" * 300,
])
def test_given_bad_page_path_when_captured_then_value_error(path):
    with pytest.raises(ValueError):
        site_shots.capture(GOOD_BASE, [path], runner=must_not_run())


@pytest.mark.parametrize("paths", [
    [], ["/a/"] * 4, "/a/", "x", 7, None, {"/a/"},
])
def test_given_bad_paths_container_when_captured_then_value_error(paths):
    with pytest.raises(ValueError):
        site_shots.capture(GOOD_BASE, paths, runner=must_not_run())


@pytest.mark.parametrize("base_url", [
    None, 5, "", "notaurl", "ftp://x/", "https://", "http://ho st/",
    "https://" + "a" * 101 + ".ru/",
])
def test_given_bad_base_url_when_captured_then_value_error(base_url):
    with pytest.raises(ValueError):
        site_shots.capture(base_url, ["/a/"], runner=must_not_run())


@pytest.mark.parametrize("host_map", [
    "ab", ("a",), ("a", "b", "c"), 5, ("bad host", "x"), ("a", "bad:host"),
    ("a", ""), (5, "x"),
])
def test_given_bad_host_map_when_captured_then_value_error(host_map):
    with pytest.raises(ValueError):
        site_shots.capture(GOOD_BASE, ["/a/"], host_map=host_map, runner=must_not_run())


@pytest.mark.parametrize("python", [None, 5, "", "/bin/py thon3"])
def test_given_bad_python_when_captured_then_value_error(python):
    with pytest.raises(ValueError):
        site_shots.capture(GOOD_BASE, ["/a/"], python=python, runner=must_not_run())


@pytest.mark.parametrize("timeout", [0, 10, "90", True, 601, None])
def test_given_bad_timeout_when_captured_then_value_error(timeout):
    with pytest.raises(ValueError):
        site_shots.capture(GOOD_BASE, ["/a/"], timeout=timeout, runner=must_not_run())


# --- 2. the good probe: argv, flat records, folders ---------------------------

def test_given_good_probe_when_captured_then_flat_records():
    run = good_run()
    result = site_shots.capture(GOOD_BASE, ["/a/", "/b/"],
                                host_map=EXAMPLE_HOST_MAP, runner=run, timeout=60)
    assert result["ok"] is True and result["elapsed_s"] == 9.5
    shots = result["shots"]
    assert [s["path"] for s in shots] == ["/a/"] * 3 + ["/b/"] * 3
    assert [s["view"] for s in shots] == ["desktop", "tablet", "phone"] * 2
    for shot in shots:
        assert shot["image"].startswith(JPEG_MAGIC)
        assert shot["cls"] == 0.12 and shot["overflow"] is False
        assert shot["images"] == [{"name": "a.jpg", "kb": 5}]
        assert shot["errors"] == 1 and shot["status"] == 200
    argv = run.calls[0]
    assert argv[0] == "/usr/bin/python3" and argv[1] == "-B"
    assert argv[2].endswith("site_shots_probe.py")
    assert argv[3] == "https://site.example.invalid"
    assert argv[5] == "60"
    assert argv[6] == "hollywool-test.ru:80" and argv[7] == "127.0.0.1:28093"
    assert json.loads(argv[8]) == ["/a/", "/b/"]


def test_given_no_host_map_when_captured_then_placeholders():
    run = good_run()
    result = site_shots.capture(GOOD_BASE, ["/"], runner=run)
    assert result["ok"] is True and len(result["shots"]) == 3
    argv = run.calls[0]
    assert argv[6] == "-" and argv[7] == "-"


def test_given_good_probe_when_captured_then_folder_removed():
    folders = []

    def run(argv, **kwargs):
        folders.append(Path(argv[4]))
        payload = build_payload(json.loads(argv[8]), folders[0])
        return finished(json.dumps(payload).encode("utf-8"))

    result = site_shots.capture(GOOD_BASE, ["/a/"], runner=run)
    assert result["ok"] is True
    assert folders[0].exists() is False  # the listener owns the folder's life


# --- 3. wrong child responses are refused --------------------------------------

def _mutated(mutator):
    def make_proc(payload, folder):
        mutator(payload, folder)
        return finished(json.dumps(payload).encode("utf-8"))
    return make_proc


def _symlink_proc(payload, folder):
    # a symlink inside the run folder still points somewhere else in spirit
    (folder / "link.jpg").symlink_to(folder / "p0-desktop.jpg")
    payload["pages"][0]["views"]["desktop"]["file"] = "link.jpg"
    return finished(json.dumps(payload).encode("utf-8"))


BAD_PROCS = [
    lambda p, f: finished(b""),
    lambda p, f: finished(b"not-json"),
    lambda p, f: finished(b'{"ok": true}\n{"second": "line"}'),
    lambda p, f: finished(json.dumps([1, 2]).encode()),
    lambda p, f: finished(b"x" * (site_shots.STDOUT_MAX_BYTES + 1)),  # huge
    lambda p, f: finished(json.dumps(p).encode() * 300),              # huge, valid json
    _mutated(lambda p, f: p.update(extra=1)),
    _mutated(lambda p, f: p.pop("elapsed_s")),
    _mutated(lambda p, f: p.update(ok=False)),
    _mutated(lambda p, f: p.update(elapsed_s="9")),
    _mutated(lambda p, f: p.update(elapsed_s=True)),
    _mutated(lambda p, f: p["pages"].pop()),
    _mutated(lambda p, f: p["pages"][0].update(extra=1)),
    _mutated(lambda p, f: p["pages"][0].update(path="/evil/")),       # foreign path
    _mutated(lambda p, f: p["pages"][0]["views"].pop("tablet")),
    _mutated(lambda p, f: p["pages"][0]["views"].update(watch={})),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(extra=1)),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].pop("cls")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(file="../evil.jpg")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(file="/etc/passwd")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(file="sub/x.jpg")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(file="ghost.jpg")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(file="")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(cls="0.1")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(cls=True)),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(cls=-1)),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(overflow=1)),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(overflow="no")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(images={})),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(
        images=[{"name": "a.jpg", "kb": 5, "extra": 1}])),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(images=[{"kb": 5}])),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(
        images=[{"name": "", "kb": 5}])),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(
        images=[{"name": "a.jpg", "kb": True}])),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(
        images=[{"name": "a.jpg", "kb": -1}])),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(errors=True)),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(errors="1")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(errors=1001)),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(status="200")),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(status=True)),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(status=99)),
    _mutated(lambda p, f: p["pages"][0]["views"]["desktop"].update(status=700)),
    _symlink_proc,
]


@pytest.mark.parametrize("make_proc", BAD_PROCS)
def test_given_bad_probe_answer_when_captured_then_probe_failed(make_proc):
    def run(argv, **kwargs):
        payload = build_payload(json.loads(argv[8]), Path(argv[4]))
        return make_proc(payload, Path(argv[4]))

    result = site_shots.capture(GOOD_BASE, ["/a/"], runner=run)
    assert result == {"ok": False, "error": "probe-failed"}


def test_given_rc3_when_captured_then_probe_unavailable():
    result = site_shots.capture(GOOD_BASE, ["/a/"],
                                runner=lambda *a, **k: finished(b"", returncode=3))
    assert result == {"ok": False, "error": "probe-unavailable"}


def test_given_nonzero_rc_when_captured_then_probe_failed():
    result = site_shots.capture(GOOD_BASE, ["/a/"],
                                runner=lambda *a, **k: finished(b"garbage", returncode=1))
    assert result == {"ok": False, "error": "probe-failed"}


def test_given_missing_interpreter_when_captured_then_probe_unavailable():
    result = site_shots.capture(GOOD_BASE, ["/a/"], python="/nonexistent/python3")
    assert result == {"ok": False, "error": "probe-unavailable"}


# --- 4. the size caps -----------------------------------------------------------

def test_given_oversize_shot_when_composed_then_too_large():
    run = good_run(image_bytes=JPEG_MAGIC + b"x" * site_shots.SHOT_MAX_BYTES)
    result = site_shots.capture(GOOD_BASE, ["/a/"], runner=run)
    assert result == {"ok": False, "error": "too-large"}


def test_given_probe_reports_too_large_when_captured_then_too_large():
    payload = json.dumps({"ok": False, "error": ["too-large"]}).encode("utf-8")
    assert site_shots.capture(GOOD_BASE, ["/a/"], runner=lambda *_, **__: {"exit": 1, "stdout": payload}) == {
        "ok": False, "error": "probe-failed"}
    seen = {}
    site_shots.capture(GOOD_BASE, ["/a/"], runner=lambda argv, **kw: seen.update(kw, folder=argv[4]) or {"exit": 3})
    assert seen["env"]["TMPDIR"] == seen["folder"]  # what a killed browser leaves goes away with the folder
    payload = json.dumps({"ok": False, "error": "too-large"}).encode("utf-8")
    result = site_shots.capture(GOOD_BASE, ["/a/"],
                                runner=lambda *a, **k: finished(payload, returncode=1))
    assert result == {"ok": False, "error": "too-large"}


# --- 5. the timeout kills and cleans up -----------------------------------------

def _probe(monkeypatch, tmp_path, code):
    script = tmp_path / "probe.py"
    script.write_text(code, encoding="utf-8")
    monkeypatch.setattr(site_shots, "DEFAULT_PROBE_SCRIPT", script)
    monkeypatch.setattr(site_shots, "TIMEOUT_MIN_S", 1)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(site_shots.tempfile, "tempdir", None)


def test_given_hung_probe_when_captured_then_whole_group_killed_and_folder_removed(monkeypatch, tmp_path):
    pid_file = tmp_path / "pid"
    _probe(monkeypatch, tmp_path, "import subprocess, time\n"
           f"child = subprocess.Popen(['sleep', '60'])\nopen({str(pid_file)!r}, 'w').write(str(child.pid))\n"
           "time.sleep(60)\n")
    result = site_shots.capture(GOOD_BASE, ["/a/"], timeout=2)
    assert result == {"ok": False, "error": "probe-timeout"}
    state = Path(f"/proc/{pid_file.read_text()}/stat")
    for _ in range(50):
        if not state.exists() or state.read_text().split()[2] == "Z":
            break
        time.sleep(0.1)
    else:
        pytest.fail("the probe's child outlived the timeout")
    assert list(tmp_path.glob("hh-site-shots-*")) == []


def test_given_endless_output_when_captured_then_stopped_at_the_limit(monkeypatch, tmp_path):
    _probe(monkeypatch, tmp_path, "import sys\nwhile True: sys.stdout.write('x' * 65536)\n")
    started = time.monotonic()
    assert site_shots.capture(GOOD_BASE, ["/a/"], timeout=30) == {"ok": False, "error": "probe-failed"}
    assert time.monotonic() - started < 15


def test_given_listener_secrets_when_captured_then_probe_does_not_see_them(monkeypatch, tmp_path):
    seen = tmp_path / "env"
    monkeypatch.setenv("SLACK_BOT_TOKEN", "synthetic")
    _probe(monkeypatch, tmp_path, f"import os\nopen({str(seen)!r}, 'w').write(' '.join(os.environ))\n")
    site_shots.capture(GOOD_BASE, ["/a/"], timeout=10)
    assert "PATH" in seen.read_text().split()
    assert "SLACK_BOT_TOKEN" not in seen.read_text()


# --- 6. the probe script's pure helpers (no browser) ----------------------------

BASE_KEY = ("site.example.invalid", 80)


def test_given_same_host_reads_when_classified_then_allowed():
    https_key = ("site.example.invalid", 443)  # an https base resolves to 443
    assert site_shots_probe.classify_request(
        "https://site.example.invalid/x.js", "GET", https_key) is True
    assert site_shots_probe.classify_request(
        "http://site.example.invalid:80/y", "GET", BASE_KEY) is True
    assert site_shots_probe.classify_request(
        "http://site.example.invalid/z", "HEAD", BASE_KEY) is True
    assert site_shots_probe.classify_request(
        "https://site.example.invalid/", "GET", BASE_KEY) is False  # https is another port


def test_given_foreign_or_writes_when_classified_then_aborted():
    # a third-party site, another port, POST/OPTIONS, websockets
    assert site_shots_probe.classify_request(
        "https://mc.yandex.ru/metrika/tag.js", "GET", BASE_KEY) is False
    assert site_shots_probe.classify_request(
        "http://site.example.invalid:28093/x", "GET", BASE_KEY) is False
    assert site_shots_probe.classify_request(
        "http://site.example.invalid/order/", "POST", BASE_KEY) is False
    assert site_shots_probe.classify_request(
        "http://site.example.invalid/", "OPTIONS", BASE_KEY) is False
    assert site_shots_probe.classify_request(
        "ws://site.example.invalid/socket", "GET", BASE_KEY) is False
    assert site_shots_probe.classify_request(
        "wss://site.example.invalid/socket", "GET", BASE_KEY) is False


def test_given_data_and_blob_when_classified_then_allowed():
    assert site_shots_probe.classify_request(
        "data:image/png;base64,AAAA", "GET", BASE_KEY) is True
    assert site_shots_probe.classify_request(
        "blob:https://site.example.invalid/uuid", "GET", BASE_KEY) is True


def test_given_guard_set_when_probe_main_runs_then_loud_refusal(monkeypatch):
    monkeypatch.setenv("HH_SITE_SHOTS_DISABLED", "tests")
    assert site_shots_probe.main([]) == 3  # refuses BEFORE any browser import


@pytest.mark.parametrize("argv", [
    [],
    ["https://site.example.invalid/", "/tmp", "90", "-", "-"],
    ["https://site.example.invalid/", "/tmp", "90", "-", "-", '["/a/"]', "extra"],
    ["ftp://x/", "/tmp", "90", "-", "-", '["/a/"]'],
    ["https://site.example.invalid/", "/no-such-dir-hw", "90", "-", "-", '["/a/"]'],
    ["https://site.example.invalid/", "/tmp", "0", "-", "-", '["/a/"]'],
    ["https://site.example.invalid/", "/tmp", "900", "-", "-", '["/a/"]'],
    ["https://site.example.invalid/", "/tmp", "90x", "-", "-", '["/a/"]'],
    ["https://site.example.invalid/", "/tmp", "90", "a.ru", "-", '["/a/"]'],
    ["https://site.example.invalid/", "/tmp", "90", "-", "127.0.0.1:28093", '["/a/"]'],
    ["https://site.example.invalid/", "/tmp", "90", "a ru", "127.0.0.1:28093", '["/a/"]'],
    ["https://site.example.invalid/", "/tmp", "90", "-", "-", "not json"],
    ["https://site.example.invalid/", "/tmp", "90", "-", "-", '{}'],
    ["https://site.example.invalid/", "/tmp", "90", "-", "-", '[]'],
    ["https://site.example.invalid/", "/tmp", "90", "-", "-", '["/a/","/b/","/c/","/d/"]'],
    ["https://site.example.invalid/", "/tmp", "90", "-", "-", '["//bad//"]'],
    ["https://site.example.invalid/", "/tmp", "90", "-", "-", '["a/"]'],
    ["https://site.example.invalid/", "/tmp", "90", "-", "-", '["/../etc/"]'],
])
def test_given_bad_argv_when_probe_main_runs_then_refused(argv):
    assert site_shots_probe.main(argv) == 3


@pytest.mark.parametrize("module", [site_shots, site_shots_probe])
def test_a_section_number_is_the_only_allowed_query(module):
    assert module._path_ok("/lookbooks/?section_id=102")
    for path in ("/lookbooks/?section_id=0", "/lookbooks/?section_id=1\n", "/a//?section_id=1", "/?x=1", "/a/?section_id=1#b"):
        assert not module._path_ok(path)
