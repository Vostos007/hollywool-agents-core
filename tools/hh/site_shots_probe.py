"""site_shots_probe: the screenshot probe behind site_shots.capture().

Runs as a subprocess of the interpreter the listener configured (that
venv has no playwright); argv carries ONLY the resolved base URL, the
run's temp folder, the timeout, an optional (public, real) host pair
that becomes --host-resolver-rules, and the JSON list of site-relative
paths. One JSON document on stdout, one fixed shape:

  {"ok": bool, "elapsed_s": float,
   "pages": [{"path": str, "views": {"desktop": {...}, "tablet": {...},
                                     "phone": {...}}}]}

with one view entry {"file", "cls", "shifts", "overflow", "images": [{"name",
"kb"}], "errors", "status"} — file is a plain name inside the temp
folder, cls is the largest layout-shift session window without
hadRecentInput (web-vitals: pauses under 1 s, window at most 5 s),
shifts lists up to five of the largest shifts with value, time from
the navigation start and the element's tag, id and two classes, overflow
says the page horizontally overflows, images lists the page's <img>
elements with their transfer sizes, errors counts uncaught page errors
(their texts never leave this probe) and status is the HTTP status of
the navigation (0 when it never answered).

Guarantees:
- a page is opened once before its screens: right after a cache reset the
  site builds the page's shared styles on the first visit, and visits that
  come together may get a page without them;
- the screens of one page are captured in parallel (async playwright);
  every screen gets a fresh empty context — no cookies, no clicks;
- the route layer lets through only GET/HEAD to the page's own host
  (hostname and effective port) plus data:/blob:; third-party sites,
  POST, sendBeacon and websockets are aborted before any connection,
  and no other host or port resolves, so a redirect cannot leave the site either;
- pages are scrolled to their end in steps (so lazy images load),
  returned to the top and shot full-page as JPEG quality 70, the shot
  height capped at 8000 css px.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

# argv shapes: defense in depth, the listener already validated them.
BASE_URL_RE = re.compile(r"https?://[A-Za-z0-9.\-]{1,100}(?::\d{1,5})?/?", re.ASCII)
HOST_RE = re.compile(r"[A-Za-z0-9.\-]{1,100}(?::\d{1,5})?", re.ASCII)

PATH_MAX = 300
MAX_PAGES = 3
TIMEOUT_MIN_S = 30
TIMEOUT_MAX_S = 600
IMAGES_MAX = 60
ERRORS_MAX = 1000
SHOT_MAX_BYTES = 4 * 1024 * 1024
SHOT_HEIGHT_MAX = 8000  # css px: the full-page shot is clipped to this height
JPEG_QUALITY = 70
NAV_TIMEOUT_MS = 25000
WARM_UP_TIMEOUT_MS = 10000

VIEWS = ("desktop", "tablet", "phone")
VIEW_SETTINGS = {
    "desktop": {"viewport": {"width": 1440, "height": 900}, "device_scale_factor": 1},
    "tablet": {"viewport": {"width": 768, "height": 1024}, "device_scale_factor": 2},
    "phone": {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 3,
              "is_mobile": True, "has_touch": True},
}

LOAD_WAIT_MS = 5000  # an image that never answers must not hold the whole shot
SHIFT_RAW_MAX = 20_000  # raw shift records kept in the page: one per frame for five minutes, never without end

_CLS_INIT = """(() => {
    performance.setResourceTimingBufferSize(5000);  // the default 250 loses late images
    window.__hw_shifts = [];
    try {
        new PerformanceObserver(list => {
            for (const entry of list.getEntries()) {
                if (entry.hadRecentInput) continue;  // the page's own visitors click; the probe never does
                if (window.__hw_shifts.length >= SHIFT_RAW_MAX) return;
                let tag = "", nodeId = "", cls = [];
                for (const source of entry.sources || []) {  // the first moved element names the shift
                    const node = source && source.node;
                    if (node && node.tagName) {
                        tag = String(node.tagName).toLowerCase().slice(0, 40);
                        if (node.id) nodeId = String(node.id).slice(0, 40);
                        for (let i = 0; node.classList && i < node.classList.length && cls.length < 2; i++)
                            cls.push(String(node.classList[i]).slice(0, 40));
                        break;
                    }
                }
                window.__hw_shifts.push({v: entry.value, t: entry.startTime, tag: tag, id: nodeId, cls: cls});
            }
        }).observe({ type: "layout-shift", buffered: true });
    } catch (err) { /* no observer: no shifts */ }
})();""".replace("SHIFT_RAW_MAX", str(SHIFT_RAW_MAX))

_SCROLL_JS = """async (settleMs) => {
    const step = Math.max(300, window.innerHeight);
    let rounds = 0;
    for (;;) {
        window.scrollBy({top: step, behavior: "instant"});
        await new Promise(done => setTimeout(done, 150));
        const doc = document.documentElement;
        const body = document.body || doc;
        const bottom = Math.max(doc.scrollHeight, body.scrollHeight);
        if (window.scrollY + window.innerHeight >= bottom - 2) break;
        if (++rounds >= 60) break;
    }
    // Started images finish (or fail) before anything is measured, within a limit.
    // A lazy image in a hidden tab or off the side of a carousel never starts: not waited for.
    const pending = img => {
        if (img.complete) return false;
        if (img.loading !== "lazy") return true;
        const box = img.getBoundingClientRect();
        return img.getClientRects().length > 0 && box.right > 0 && box.left < window.innerWidth;
    };
    // A script may add a photo a moment after everything looked ready, so ready means quiet for a while.
    let limit = Date.now() + settleMs;
    const settle = async quietMs => {
        let since = Date.now();
        while (Date.now() < limit && Date.now() - since < quietMs) {
            await new Promise(done => setTimeout(done, 100));
            if (document.readyState !== "complete" || [...document.images].some(pending)) since = Date.now();
        }
    };
    await settle(700);
    window.scrollTo({top: 0, behavior: "instant"});
    limit = Math.max(limit, Date.now() + 500);  // The way back up is watched even after a slow page.
    await settle(400);
    return true;
}"""

_HEIGHT_JS = """() => Math.max(
    document.documentElement.scrollHeight,
    document.body ? document.body.scrollHeight : 0)"""

_WIDTH_JS = """() => Math.max(
    document.documentElement.scrollWidth,
    document.body ? document.body.scrollWidth : 0)"""

_OVERFLOW_JS = """() => {
    const doc = document.documentElement;
    return (doc.scrollWidth || 0) > (doc.clientWidth || 0) + 1;
}"""

_IMAGES_JS = """() => {
    const sizes = new Map();
    for (const entry of performance.getEntriesByType("resource")) {
        const size = entry.transferSize || entry.encodedBodySize || 0;  // a later HEAD must not win
        sizes.set(entry.name, Math.max(size, sizes.get(entry.name) || 0));
    }
    const out = [];
    for (const img of document.images) {
        const url = img.currentSrc || img.src || "";
        if (!url || url.startsWith("data:") || url.startsWith("blob:")) continue;
        const name = url.split("#")[0].split("?")[0].split("/").pop() || "img";
        out.push({ name: name.slice(0, 60),
                   kb: Math.round((sizes.get(url) || 0) / 1024) });
        if (out.length >= 60) break;
    }
    return out;
}"""


class _ProbeError(Exception):
    """A fixed failure kind that rides the JSON line, not stderr."""


def _path_ok(path: object) -> bool:
    """Site-relative only (the listener already enforced the same rules)."""
    if isinstance(path, str) and len(path) <= PATH_MAX:  # a lookbook section: `/lookbooks/?section_id=102`
        path = re.sub(r"/\?section_id=[1-9][0-9]{0,8}\Z", "/", path)
    return (isinstance(path, str) and 1 <= len(path) <= PATH_MAX
            and path.startswith("/") and "//" not in path
            and "\\" not in path and ".." not in path
            and "#" not in path and "?" not in path and "\x7f" not in path
            and not any(ord(ch) < 0x20 or ch.isspace() for ch in path))


def _origin_key(url: str) -> tuple[str, int] | None:
    """(hostname, effective port) — the "same host" the guard compares."""
    try:
        parsed = urlsplit(url)
        if not parsed.hostname:
            return None
        port = parsed.port
    except ValueError:  # a malformed port in the URL
        return None
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.hostname.lower(), port


def classify_request(url: str, method: str, base_key: tuple[str, int]) -> bool:
    """True = let it through: GET/HEAD to the page's own host (hostname
    and effective port) plus data:/blob:. Everything else — third-party
    sites, POST, sendBeacon, websockets — is aborted."""
    try:
        scheme = urlsplit(url).scheme
    except ValueError:
        return False
    if scheme in ("data", "blob"):
        return True
    if scheme in ("ws", "wss"):
        return False
    if method not in ("GET", "HEAD"):
        return False
    key = _origin_key(url)
    return key is not None and key == base_key


def _make_guard(base_key: tuple[str, int]):
    async def guard(route) -> None:
        request = route.request
        try:
            if classify_request(request.url, request.method, base_key):
                await route.continue_()
            else:
                await route.abort()
        except Exception:  # noqa: BLE001, S110 - the route lost a race and is already handled
            pass
    return guard


async def _eval(page, script: str, default, arg=None):
    """One evaluate, best effort: a page that is already gone degrades
    to the field's default instead of failing the whole shot."""
    try:
        return await page.evaluate(script, arg)
    except Exception:  # noqa: BLE001 - best effort, the defaults cover it
        return default


def _num(value: object) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _text(value: object, cap: int) -> str:
    return value[:cap] if isinstance(value, str) else ""


def _shift_rows(shifts: object) -> list[dict]:
    """The page's raw shift list cut to shape: numbers, strings and at most
    two classes (the page's own scripts can bend the observer's store)."""
    rows = []
    for shift in shifts if isinstance(shifts, list) else []:
        if len(rows) >= SHIFT_RAW_MAX:  # a broken page cannot grow this without end
            break
        if isinstance(shift, dict):
            classes = shift.get("cls")
            kept = [c[:40] for c in classes if isinstance(c, str)][:2] if isinstance(classes, list) else []
            rows.append({"v": max(0.0, _num(shift.get("v"))),
                         "t": max(0.0, _num(shift.get("t"))),  # the first shift may start below zero
                         "tag": _text(shift.get("tag"), 40),
                         "id": _text(shift.get("id"), 40),
                         "cls": kept})
    rows.sort(key=lambda row: row["t"])  # the window math walks them in time order
    return rows


def _cls_session_value(rows: list[dict]) -> float:
    """CLS as in web-vitals: the largest session window — shifts with pauses
    under 1 s inside a window at most 5 s long, never the sum of all time."""
    best = session = 0.0
    first = last = None
    for row in rows:
        when, value = row["t"], row["v"]
        if session and when - last < 1000 and when - first <= 5000:
            session += value
        else:
            session, first = value, when
        last = when
        best = max(best, session)
    return best


def _shift_element(row: dict) -> str:
    """tag#id.class.class of the moved element. The page writes these names, so only
    letters, digits, "_" and "-" stay: no text of the page can travel in them."""
    names = [row["tag"], *(["#" + row["id"]] if row["id"] else []), *("." + name for name in row["cls"][:2])]
    return "".join(re.sub(r"[^A-Za-z0-9_#.-]", "", name) for name in names)[:120]


def _top_shifts(rows: list[dict]) -> list[dict]:
    """The five largest shifts: value, time from the navigation start and
    the element's short description."""
    top = sorted(rows, key=lambda row: -row["v"])[:5]
    return [{"value": round(min(100.0, row["v"]), 3),
             "time": int(round(row["t"])),
             "element": _shift_element(row)}
            for row in top]


def _image_rows(images: object) -> list[dict]:
    """The page's own scripts can bend the measurement, so its answer is cut to shape here."""
    rows = []
    for image in images[:IMAGES_MAX] if isinstance(images, list) else []:
        if isinstance(image, dict) and isinstance(image.get("name"), str) and image["name"]:
            rows.append({"name": image["name"][:60], "kb": min(1_000_000, max(0, int(_num(image.get("kb")))))})
    return rows


async def _shoot_jpeg(page, view: str, height: float, width: float) -> bytes:
    """Full-page JPEG quality 70; a page taller than SHOT_HEIGHT_MAX is
    clipped to its top SHOT_HEIGHT_MAX css px (full_page + clip)."""
    if height > SHOT_HEIGHT_MAX:
        return await page.screenshot(
            type="jpeg", quality=JPEG_QUALITY, full_page=True,
            clip={"x": 0, "y": 0, "width": max(width, VIEW_SETTINGS[view]["viewport"]["width"]),
                  "height": SHOT_HEIGHT_MAX})
    return await page.screenshot(type="jpeg", quality=JPEG_QUALITY, full_page=True)


async def _wait_loaded(page, settle_ms: int) -> int:
    """Nobody scrolls in the first moments: scripts that fold the page while it loads would be
    counted as jumps before the reader's eyes (#1264). The wait is taken out of the time for slow
    images, not added to it: what is left is returned, at least a quarter for the lazy ones."""
    started = time.monotonic()
    with contextlib.suppress(Exception):
        await page.wait_for_load_state("load", timeout=min(LOAD_WAIT_MS, max(1, settle_ms - 500)))
    with contextlib.suppress(Exception):
        await page.wait_for_timeout(500)
    return max(settle_ms // 4, settle_ms - round((time.monotonic() - started) * 1000))


async def _shoot_view(browser, guard, base_url: str, path: str,
                      view: str, out_dir: Path, stem: str, settle_ms: int) -> dict:
    """One screen: fresh empty context, the guard, navigate, scroll to the
    end and back, measure, shoot. A failed navigation degrades honestly
    (status 0); a failed screenshot fails the whole run."""
    context = await browser.new_context(**VIEW_SETTINGS[view], service_workers="block")
    try:
        await context.route("**/*", guard)
        await context.route_web_socket("**/*", lambda socket: socket.close())
        page = await context.new_page()
        counters = {"errors": 0}

        def _on_page_error(_message: str) -> None:
            counters["errors"] = min(counters["errors"] + 1, ERRORS_MAX)

        page.on("pageerror", _on_page_error)
        opened = {"status": 0, "pages": 0}  # of the last page opened: a script may send the visitor on

        def _on_response(response) -> None:
            request = response.request
            if request.is_navigation_request() and request.frame == page.main_frame:
                opened.update(status=response.status, pages=opened["pages"] + 1)
                counters["errors"] = 0

        page.on("response", _on_response)
        await page.add_init_script(_CLS_INIT)
        with contextlib.suppress(Exception):  # An unreachable host or a slow script: the shot goes on.
            await page.goto(base_url + path, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        for _ in range(3):  # A script opened another page meanwhile: everything is taken again, from that one.
            pages = opened["pages"]
            left_ms = await _wait_loaded(page, settle_ms)
            scrolled = await _eval(page, _SCROLL_JS, default=False, arg=left_ms)
            shifts = _shift_rows(await _eval(page, "() => window.__hw_shifts", default=[]))
            cls = _cls_session_value(shifts)
            overflow = bool(await _eval(page, _OVERFLOW_JS, default=False))
            height = _num(await _eval(page, _HEIGHT_JS, default=0))
            images = await _eval(page, _IMAGES_JS, default=[])
            width = _num(await _eval(page, _WIDTH_JS, default=0))  # a phone lays out an old page wider than itself
            shot = await _shoot_jpeg(page, view, height, width)
            same = opened["pages"] == pages
            if same and scrolled:
                break
            if same:  # the full-page shot may shift the page: the next read starts clean
                await _eval(page, "() => { window.__hw_shifts = [] }", default=None)
            with contextlib.suppress(Exception):
                await page.wait_for_load_state("domcontentloaded", timeout=NAV_TIMEOUT_MS)
        # Status 0 also for a page that never stayed: the shot and the numbers may not belong together.
        status = opened["status"] if same and _origin_key(page.url) == _origin_key(base_url) else 0
        if len(shot) > SHOT_MAX_BYTES:
            raise _ProbeError("too-large")
        (out_dir / f"{stem}.jpg").write_bytes(shot)
        return {"file": f"{stem}.jpg",
                "cls": round(min(100.0, max(0.0, cls)), 3),
                "shifts": _top_shifts(shifts),
                "overflow": overflow,
                "images": _image_rows(images),
                "errors": counters["errors"],
                "status": status}
    finally:
        await context.close()


async def _warm_up(browser, guard, url: str) -> None:
    """One visit whose result nobody reads: it lets the site build what the screens will share."""
    with contextlib.suppress(Exception):  # Whatever is wrong here is described by the shots themselves.
        context = await browser.new_context(service_workers="block")
        try:
            await context.route("**/*", guard)
            await context.route_web_socket("**/*", lambda socket: socket.close())
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=WARM_UP_TIMEOUT_MS)
        finally:
            await context.close()


async def run(base_url: str, out_dir: Path, host_map: tuple[str, str] | None,
              paths: list[str], timeout: int) -> dict:
    """The full probe flow; playwright is imported here, not at module load."""
    from playwright.async_api import async_playwright

    base_key = _origin_key(base_url)
    if base_key is None:
        raise _ProbeError("bad-base")
    # The route layer never sees redirects and websockets, so no other host or port even resolves.
    own = f"{base_key[0]}:{base_key[1]}"
    target = own
    if host_map is not None:
        if host_map[0].split(":")[0].lower() != base_key[0] or ":" not in host_map[1]:
            raise _ProbeError("bad-host-map")
        target = host_map[1]
    rules = f"MAP {own} {target}"
    # All pages together spend at most a quarter of the deadline waiting for slow images.
    settle_ms = timeout * 250 // len(paths)
    launch_args = [f"--host-resolver-rules={rules}, MAP * ~NOTFOUND"]
    guard = _make_guard(base_key)
    started = time.monotonic()
    pages_out: list[dict] = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, args=launch_args, chromium_sandbox=True)
        try:
            for index, path in enumerate(paths):
                await _warm_up(browser, guard, base_url + path)
                views = await asyncio.gather(*(
                    _shoot_view(browser, guard, base_url, path, view,
                                out_dir, f"p{index}-{view}", settle_ms)
                    for view in VIEWS))
                pages_out.append({"path": path, "views": dict(zip(VIEWS, views))})
        finally:
            await browser.close()
    return {"ok": True,
            "elapsed_s": round(time.monotonic() - started, 2),
            "pages": pages_out}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if os.environ.get("HH_SITE_SHOTS_DISABLED"):
        # tests set this: a real browser launch must fail loudly, not silently
        print("site_shots_probe: disabled by HH_SITE_SHOTS_DISABLED (tests)", file=sys.stderr)
        return 3
    if len(argv) != 6:
        print("usage: site_shots_probe BASE_URL OUT_DIR TIMEOUT_S HOST_FROM HOST_TO PATHS_JSON",
              file=sys.stderr)
        return 3
    base_url, out_dir_s, timeout_s, host_from, host_to, paths_json = argv
    if BASE_URL_RE.fullmatch(base_url) is None:
        print("bad base_url shape", file=sys.stderr)
        return 3
    out_dir = Path(out_dir_s)
    if not out_dir.is_dir():
        print("out dir is missing", file=sys.stderr)
        return 3
    try:
        timeout = int(timeout_s)
    except ValueError:
        print("bad timeout", file=sys.stderr)
        return 3
    if not TIMEOUT_MIN_S <= timeout <= TIMEOUT_MAX_S:
        print("timeout out of range", file=sys.stderr)
        return 3
    if (host_from == "-") != (host_to == "-"):
        print("host map must be a pair", file=sys.stderr)
        return 3
    host_map: tuple[str, str] | None = None
    if host_from != "-":
        if HOST_RE.fullmatch(host_from) is None or HOST_RE.fullmatch(host_to) is None:
            print("bad host map shape", file=sys.stderr)
            return 3
        host_map = (host_from, host_to)
    try:
        paths = json.loads(paths_json)
    except ValueError:
        print("bad paths json", file=sys.stderr)
        return 3
    if (not isinstance(paths, list) or not 1 <= len(paths) <= MAX_PAGES
            or not all(_path_ok(p) for p in paths)):
        print("bad paths", file=sys.stderr)
        return 3
    try:
        result = asyncio.run(run(base_url, out_dir, host_map, paths, timeout))
    except ImportError:
        print("playwright is not installed in this interpreter", file=sys.stderr)
        return 3
    except _ProbeError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    except Exception as exc:  # noqa: BLE001 - one fixed failure, no traceback on stdout
        print(f"probe error: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
