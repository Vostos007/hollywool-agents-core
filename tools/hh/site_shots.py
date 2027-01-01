"""site_shots: listener-side runner for page screenshots of the test site
(the H_H bot's page shots and measurements op).

capture() runs site_shots_probe.py as a separate process of the given
interpreter (the listener venv has no playwright) and returns the
validated result: one flat record per page and screen — the JPEG bytes
(straight from playwright, no PNG conversion), CLS, the five largest
layout shifts (value, time from navigation start, the element's tag,
id and classes — optional, an older probe sends none), horizontal
overflow, the page's images with their sizes, the page-error count and
the HTTP status. The site address and the host map come from the calling code;
the model only ever names site-relative paths (one leading "/", clean,
at most 300 characters, at most 3 pages per call).

The subprocess contract lives in site_shots_probe.py: it receives ONLY
the base URL, a run-owned temp folder, the timeout, an optional host
pair for --host-resolver-rules and the JSON paths, writes the shots
into that folder and prints one JSON line on stdout. This module
validates that document (exact key set on every level, the paths echoed
back, plain file names inside the folder, no symlinks, the 4 MB
per-shot and 40 MB whole-response caps) and removes the folder on every
exit path. Page error texts never leave the probe: only their count.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from tools.hh import workrun

DEFAULT_PROBE_SCRIPT = Path(__file__).resolve().parent / "site_shots_probe.py"

BASE_URL_RE = re.compile(r"https?://[A-Za-z0-9.\-]{1,100}(?::\d{1,5})?/?", re.ASCII)
HOST_RE = re.compile(r"[A-Za-z0-9.\-]{1,100}(?::\d{1,5})?", re.ASCII)
FILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)

PATH_MAX = 300
MAX_PAGES = 3
IMAGES_MAX = 60
VIEWS = ("desktop", "tablet", "phone")
SHOT_MAX_BYTES = 4 * 1024 * 1024
RESPONSE_MAX_BYTES = 40 * 1024 * 1024
STDOUT_MAX_BYTES = 1024 * 1024
TIMEOUT_MIN_S = 30
TIMEOUT_MAX_S = 600
# The listener's environment holds bot tokens; the browser gets nothing but these.
ENV_NAMES = ("PATH", "HOME", "LANG", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH", "PYTHONPATH", "HH_SITE_SHOTS_DISABLED")

PAYLOAD_KEYS = frozenset({"ok", "elapsed_s", "pages"})
PAGE_KEYS = frozenset({"path", "views"})
VIEW_KEYS = frozenset({"file", "cls", "shifts", "overflow", "images", "errors", "status"})
VIEW_REQUIRED_KEYS = VIEW_KEYS - {"shifts"}  # an older probe sends no shifts at all
SHIFT_KEYS = frozenset({"value", "time", "element"})
SHIFTS_MAX = 5
SHIFT_ELEMENT_RE = re.compile(r"[A-Za-z0-9_#.-]{0,120}")
IMAGE_KEYS = frozenset({"name", "kb"})
# probe failures the listener passes through by name; anything else is probe-failed
KNOWN_PROBE_ERRORS = frozenset({"too-large"})

# The subprocess errors, one fixed kind each (the client translates them).
CAPTURE_ERRORS = ("probe-unavailable", "probe-failed", "probe-timeout", "too-large")


class _TooLargeError(Exception):
    """A shot or the whole response broke its size cap."""


def _path_ok(path: object) -> bool:
    """Site-relative only: one leading "/", no "//", backslashes, "..",
    query (but a section number), fragment, whitespace or control characters; at most 300 chars."""
    if isinstance(path, str) and len(path) <= PATH_MAX:  # a lookbook section: `/lookbooks/?section_id=102`
        path = re.sub(r"/\?section_id=[1-9][0-9]{0,8}\Z", "/", path)
    return (isinstance(path, str) and 1 <= len(path) <= PATH_MAX
            and path.startswith("/") and "//" not in path
            and "\\" not in path and ".." not in path
            and "#" not in path and "?" not in path and "\x7f" not in path
            and not any(ord(ch) < 0x20 or ch.isspace() for ch in path))


def _check_base_url(base_url: object) -> str:
    if not isinstance(base_url, str) or BASE_URL_RE.fullmatch(base_url) is None:
        raise ValueError("base_url must be an http(s) URL")
    return base_url.rstrip("/")


def _check_paths(paths: object) -> list[str]:
    if not isinstance(paths, (list, tuple)):
        # the whole argument contract raises ValueError (the task's rule)
        raise ValueError("paths must be a list of site-relative paths")  # noqa: TRY004
    path_list = list(paths)
    if not 1 <= len(path_list) <= MAX_PAGES:
        raise ValueError(f"paths must hold 1..{MAX_PAGES} pages")
    for path in path_list:
        if not _path_ok(path):
            raise ValueError("page path must be site-relative: one leading '/', no '//', "
                             "'..', backslash, query, fragment, whitespace or control "
                             f"characters, at most {PATH_MAX} characters")
    return path_list


def _check_host_map(host_map: object) -> tuple[str, str] | None:
    if host_map is None:
        return None
    if isinstance(host_map, str) or not isinstance(host_map, (list, tuple)) \
            or len(host_map) != 2 or not all(isinstance(h, str) for h in host_map):
        raise ValueError("host_map must be a (public, real) host pair or None")
    for host in host_map:
        if not host or HOST_RE.fullmatch(host) is None:
            raise ValueError("host_map entries must be host[:port] strings")
    return host_map[0], host_map[1]


def _compose_view(entry: object, folder: Path, root: Path) -> dict | None:
    """One validated view entry with the image bytes read from folder, or
    None on any shape violation; _TooLargeError on a broken size cap."""
    if not isinstance(entry, dict) or not VIEW_REQUIRED_KEYS <= set(entry) <= VIEW_KEYS:
        return None
    file_name = entry["file"]
    if not isinstance(file_name, str) or FILE_NAME_RE.fullmatch(file_name) is None:
        return None
    file_path = folder / file_name
    if file_path.is_symlink():  # a plain file inside the folder, never a link
        return None
    if not file_path.resolve().is_relative_to(root) or not file_path.is_file():
        return None
    cls = entry["cls"]
    if (not isinstance(cls, (int, float)) or isinstance(cls, bool)
            or not 0 <= float(cls) <= 100):
        return None
    overflow = entry["overflow"]
    if not isinstance(overflow, bool):
        return None
    images = entry["images"]
    if not isinstance(images, list) or len(images) > IMAGES_MAX:
        return None
    rows = []
    for image in images:
        if not isinstance(image, dict) or set(image) != IMAGE_KEYS:
            return None
        name, kb = image["name"], image["kb"]
        if not isinstance(name, str) or not 1 <= len(name) <= 60:
            return None
        if not isinstance(kb, int) or isinstance(kb, bool) or not 0 <= kb <= 1_000_000:
            return None
        rows.append({"name": name, "kb": kb})
    errors = entry["errors"]
    if not isinstance(errors, int) or isinstance(errors, bool) or not 0 <= errors <= 1000:
        return None
    status = entry["status"]
    if (not isinstance(status, int) or isinstance(status, bool)
            or not (status == 0 or 100 <= status <= 599)):
        return None
    shift_rows = []
    if "shifts" in entry:  # optional: an older probe answer has no field
        shifts = entry["shifts"]
        if not isinstance(shifts, list) or len(shifts) > SHIFTS_MAX:
            return None
        for shift in shifts:
            if not isinstance(shift, dict) or set(shift) != SHIFT_KEYS:
                return None
            value, when, element = shift["value"], shift["time"], shift["element"]
            if (not isinstance(value, (int, float)) or isinstance(value, bool)
                    or not 0 <= float(value) <= 100):
                return None
            if (not isinstance(when, (int, float)) or isinstance(when, bool)
                    or not 0 <= float(when) <= 600_000):  # no page is measured longer than the probe's own timeout
                return None
            if not isinstance(element, str) or SHIFT_ELEMENT_RE.fullmatch(element) is None:
                return None
            shift_rows.append({"value": round(float(value), 3),
                               "time": int(when),
                               "element": element})
    if file_path.stat().st_size > SHOT_MAX_BYTES:
        raise _TooLargeError()
    return {"image": file_path.read_bytes(),
            "cls": round(float(cls), 3),
            "shifts": shift_rows,
            "overflow": overflow,
            "images": rows,
            "errors": errors,
            "status": status}


def compose(paths: list[str], payload: object, folder: Path) -> tuple[list[dict], float] | None:
    """The fixed-shape result from the probe's JSON document, or None.

    The exact key set is enforced on every level; every page must echo its
    requested path back (foreign paths are refused); every file must be a
    plain file inside folder. Image bytes are read here, under the 4 MB
    per-shot and 40 MB whole-response caps (_TooLargeError)."""
    if not isinstance(payload, dict) or set(payload) != PAYLOAD_KEYS:
        return None
    if payload["ok"] is not True:
        return None
    elapsed = payload["elapsed_s"]
    if (not isinstance(elapsed, (int, float)) or isinstance(elapsed, bool)
            or not 0 <= float(elapsed) <= 3600):
        return None
    pages = payload["pages"]
    if not isinstance(pages, list) or len(pages) != len(paths):
        return None
    root = folder.resolve()
    records: list[dict] = []
    total = 0
    for page, want_path in zip(pages, paths):
        if not isinstance(page, dict) or set(page) != PAGE_KEYS:
            return None
        if page["path"] != want_path:
            return None
        views = page["views"]
        if not isinstance(views, dict) or set(views) != set(VIEWS):
            return None
        for view in VIEWS:
            view_row = _compose_view(views[view], folder, root)
            if view_row is None:
                return None
            total += len(view_row["image"])
            if total > RESPONSE_MAX_BYTES:
                raise _TooLargeError()
            records.append({"path": want_path, "view": view, **view_row})
    return records, round(float(elapsed), 2)


def capture(base_url, paths, *, host_map=None, runner=None,
            python="/usr/bin/python3", timeout=90) -> dict:
    """Run the probe once and return its validated result.

    {"ok": True, "shots": [records], "elapsed_s": float} on success, where
    every record is {path, view, image: bytes, cls, shifts, overflow,
    images: [{name, kb}], errors, status}; {"ok": False, "error": kind}
    with kind from CAPTURE_ERRORS otherwise. Raises ValueError for a bad
    base_url, bad page paths (site-relative only), a bad host pair, a bad
    interpreter path or a timeout outside 30..600 s. The temp folder is
    created and removed here; on timeout the whole probe process group
    is killed.
    """
    base = _check_base_url(base_url)
    path_list = _check_paths(paths)
    host_pair = _check_host_map(host_map)
    if (not isinstance(python, str) or not python
            or any(ch.isspace() for ch in python)):
        raise ValueError("python must be an interpreter path without whitespace")
    if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
            or not TIMEOUT_MIN_S <= timeout <= TIMEOUT_MAX_S):
        raise ValueError(f"timeout must be {TIMEOUT_MIN_S}..{TIMEOUT_MAX_S} seconds")
    folder = Path(tempfile.mkdtemp(prefix="hh-site-shots-"))
    try:
        argv = [python, "-B", str(DEFAULT_PROBE_SCRIPT), base, str(folder),
                str(int(timeout)),
                host_pair[0] if host_pair else "-",
                host_pair[1] if host_pair else "-",
                json.dumps(path_list)]
        run = runner or workrun.CommandRunner().run
        # The runner stops reading at the limit and kills the whole process group on every failure.
        outcome = run(argv, timeout=float(timeout), output_limit=STDOUT_MAX_BYTES,
                      # The browser keeps its profile in TMPDIR, so a killed one leaves nothing outside the folder.
                      env={name: os.environ[name] for name in ENV_NAMES if name in os.environ} | {"TMPDIR": str(folder)})
        if outcome.get("timeout"):
            return {"ok": False, "error": "probe-timeout"}
        if outcome.get("exit") in (3, 127):
            return {"ok": False, "error": "probe-unavailable"}
        stdout = outcome.get("stdout", b"")
        if len(stdout) > STDOUT_MAX_BYTES:
            return {"ok": False, "error": "probe-failed"}
        try:
            payload = json.loads(stdout.decode("utf-8"))
        except (ValueError, RecursionError):
            return {"ok": False, "error": "probe-failed"}
        if outcome.get("exit") != 0:
            reason = payload.get("error") if isinstance(payload, dict) else None
            return {"ok": False, "error": reason if isinstance(reason, str) and reason in KNOWN_PROBE_ERRORS
                    else "probe-failed"}
        try:
            composed = compose(path_list, payload, folder)
        except OverflowError:  # a number too long for a measurement
            return {"ok": False, "error": "probe-failed"}
        except _TooLargeError:
            return {"ok": False, "error": "too-large"}
        if composed is None:
            return {"ok": False, "error": "probe-failed"}
        records, elapsed = composed
        return {"ok": True, "shots": records, "elapsed_s": elapsed}
    finally:
        shutil.rmtree(folder, ignore_errors=True)
