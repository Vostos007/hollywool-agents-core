"""site_checkout_probe: the read-only checkout probe behind `hh-ops site-checkout`.

Runs listener-side as a subprocess of the interpreter configured in
routes.toml ([site_checkout].python); the listener passes ONLY the resolved
base URL, the product path and the city as argv — a URL can never come from
the model. One JSON document on stdout, one fixed shape:

  {"ok": bool,
   "deliveries": [{"name", "price", "error", "note", "unchecked"}],
       # note: None | "нужен выбор пункта"; unchecked: the probe itself did
       # not finish this row (out of time or an exception) — never read as
       # «сайт не показал»
   "page_error",
   "blocked_submit": int,      # order submits aborted at the route layer
   "passed_module_ajax": int,  # /bitrix/tools/*/ajax.php calculations let through
   "cleanup": bool, "elapsed_s": float}

Guarantees:
- never places an order, with two independent guards: (1) the route layer
  aborts every request classified as an order submit — a saveOrder action
  (soa-action= or action=, URL or body, including multipart bodies read
  from the raw buffer) on ANY endpoint except the module calculations
  (/bitrix/tools/*/ajax.php, which serialize the whole order form, hidden
  saveOrderAjax field included, into their own price requests), and
  confirmorder=Y on the order page or the sale.order.ajax component;
  (2) inside the browser the place-order controls of both template
  generations (#bx-soa-place-order, button[type=submit], [data-save-button],
  #bx-soa-orderSave a) are disabled and click-muted, and the component's
  saveOrder, clickOrderSaveAction and sendRequest('saveOrderAjax') are
  replaced with no-ops, so no stray click or call can start an order
  (refresh and recalculate keep flowing through sendRequest);
- analytics and metrics (mc.yandex, metrika, google-analytics,
  googletagmanager, sentry, vk, top-fwz and similar) are aborted too;
- fresh browser context, no stored state; the guest cart is cleared at the
  end (best effort, reported in cleanup);
- a product that never made it into the cart is an immediate honest
  page_error, not a 25 s wait for an order form that cannot open;
- every auto-waiting call of the flow waits at most the time budget left
  at that moment (_within);
- strings are whitespace-collapsed and clipped here; the listener masks
  them through the existing PII masking before the model sees them.

Selectors and the wait pattern follow the storefront checkout probe
(input[name="DELIVERY_ID"], .bx-soa-pp-company, the refreshOrderAjax
response of BX.Sale.OrderAjaxComponent).
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit

# The repo root (owner of the tools package): the PII mask lives there.
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

# argv shapes: defense in depth, the listener already validated them.
BASE_URL_RE = re.compile(r"https://[A-Za-z0-9.-]{1,100}/?", re.ASCII)
PRODUCT_PATH_RE = re.compile(r"/[A-Za-z0-9_\-/.]{1,200}", re.ASCII)

# Order submit = ENDPOINT AND ACTION together (measured on the stand, 18.12):
# the real submit is the unbracketed soa-action=saveOrderAjax (or the old
# confirmorder=Y on the order page) sent to the sale.order.ajax component —
# the order page itself (/order/) or the component's ajax.php. The
# twinpx.yadelivery module endpoint serializes the whole order form,
# hidden unbracketed soa-action=saveOrderAjax included, into its own price/
# widget calculation: the same body there is NOT a submit, and aborting it
# is what produced the false «price null» for both Яндекс services.
ORDER_COMPONENT_PATH = "/bitrix/components/bitrix/sale.order.ajax/ajax.php"
SUBMIT_ACTION_NEEDLE = "soa-action=saveorderajax"
# The submit action in the BODY: the modern component's unbracketed
# soa-action (measured on the stand, 18.12) or the plain action name. It
# is blocked on EVERY endpoint except the module calculations (below);
# multipart bodies never appear as post_data (not valid UTF-8), so the
# guard reads the raw buffer for them.
SUBMIT_BODY_NEEDLES = (SUBMIT_ACTION_NEEDLE, "action=saveorderajax")
# Defensive second guard: a saveOrder action riding a URL is blocked on ANY
# endpoint — module calculations carry their action in the body, never the
# URL, so this can only ever catch an order attempt (fail closed).
SUBMIT_URL_NEEDLES = ("saveorderajax", "action=saveorder", "saveorder=y")
ANALYTICS_NEEDLES = (
    "mc.yandex", "metrika", "an.yandex", "yandex.ru/clck", "adfox",
    "google-analytics", "googletagmanager", "analytics.google.com", "doubleclick",
    "sentry", "vk.com", "vk.ru", "userapi", "top-fwz", "jivo",
    "diginetica", "facebook.net", "connect.facebook", "tiktok",
)

# A multipart part: name="X" ... value — flattened to X=value so the
# submit needles see a file post's fields exactly like a urlencoded one.
_MULTIPART_PART_RE = re.compile(
    r'content-disposition: form-data; name="([^"\r\n]{1,100})"\r\n\r\n([^\r]{0,2000})',
    re.IGNORECASE)

NAME_MAX = 60
PRICE_MAX = 40
ERROR_MAX = 200
MAX_DELIVERIES = 20
ROW_TEXT_MAX = 400
# The listener kills the subprocess at routes.toml [site_checkout].timeout_s
# (120 s); an in-process finally cannot run after a kill. The checkout flow
# must therefore end within this budget, leaving ~30 s for the guaranteed
# cart cleanup. shortcut: tied to the configured 120 s, revisit if the
# listener timeout changes.
FLOW_BUDGET_S = 85.0
# The cart cleanup gets its own bounded window after the flow budget
# (85 + 30 = 115 s, inside the listener's 120 s kill).
CLEANUP_BUDGET_S = 30.0
# The honest «nothing calculated yet» row: the module rendered its
# «Выбрать пункт» action and now waits for a pickup point (Яндекс Доставка).
PICKUP_NOTE = "нужен выбор пункта"
BANNER_SELECTORS = (".bx-soa-alert", ".alert-danger", ".bx-soa-notify")

# Trailing words that describe the error, not the service: cut from the name
# when they are all that is left before the error text (e.g. «Яндекс
# Доставка: сервис недоступен» → name «Яндекс Доставка»). Guarded: a name
# never strips down to empty.
_NAME_TAILS = frozenset({"сервис", "служба", "ошибка", "расчёт", "стоимость"})

PRICE_RE = re.compile(r"\d[\d\s\u00a0.,]*\s*(?:₽|руб|р\.)", re.IGNORECASE)
# «бесплатно при заказе от 5 000 ₽» — условие, не цена: сумма порога не
# должна вернуться как стоимость доставки.
THRESHOLD_MARKERS = ("бесплатно", "при заказе")
ERROR_WORDS = ("не удалось", "ошиб", "недоступ", "не работает",
               "нет доступн", "не рассчит", "невозможн")


def _url_path(url: str) -> str:
    """The path part of a URL (input may already be lowercased)."""
    try:
        return urlsplit(url).path or "/"
    except ValueError:
        return url or "/"


def _is_order_component_path(path: str) -> bool:
    """The order page itself or the sale.order.ajax component's ajax.php —
    the only endpoints where soa-action=saveOrderAjax is an order submit."""
    return path == "/order" or path.startswith("/order/") or path == ORDER_COMPONENT_PATH


def is_module_ajax(url: str) -> bool:
    """A /bitrix/tools/*/ajax.php module endpoint (delivery widget and
    similar price calculations): passed through and counted, so the review
    can see module calculations went through."""
    path = _url_path((url or "").lower())
    return path.startswith("/bitrix/tools/") and path.endswith("ajax.php")


def classify_request(url: str, post_body: str | None = None) -> str | None:
    """'submit' | 'analytics' | None (let it through).

    A submit is (1) a saveOrder action riding the URL — blocked on ANY
    endpoint; (2) a saveOrderAjax action (soa-action= or action=) in the
    body on every endpoint EXCEPT the module calculations
    (/bitrix/tools/*/ajax.php serialize the whole order form, hidden field
    included, into their own price/widget requests — before, any other
    address with that body was let through); (3) confirmorder=Y on the
    order page itself or the sale.order.ajax component."""
    hay_url = (url or "").lower()
    # The server decodes %xx and «+» before it reads a parameter: so does the guard.
    hay_body = (post_body or "").lower()
    hay_body += "\n" + unquote_plus(hay_body).lower()
    hay_params = hay_url + "\n" + unquote_plus(hay_url).lower()
    for needle in SUBMIT_URL_NEEDLES:
        if needle in hay_params:
            return "submit"
    if not is_module_ajax(hay_url):
        for needle in SUBMIT_BODY_NEEDLES:
            if needle in hay_body:
                return "submit"
    if _is_order_component_path(_url_path(hay_url)) and (
            "confirmorder" in hay_params or "confirmorder=y" in hay_body):
        return "submit"
    for needle in ANALYTICS_NEEDLES:
        if needle in hay_url:
            return "analytics"
    return None


def _post_body(request) -> str | None:
    """The request body as text: post_data when it is valid UTF-8, else the
    raw buffer decoded leniently — a multipart submit with a file part is
    not valid UTF-8, but its fields must still meet the submit needles,
    so multipart part headers are flattened into key=value form."""
    try:
        data = request.post_data
    except UnicodeDecodeError:  # Playwright decodes the body strictly
        data = None
    if data is None:
        buf = getattr(request, "post_data_buffer", None)
        if buf:
            data = buf.decode("utf-8", "ignore")
    if data and "content-disposition: form-data" in data.lower():
        data = _MULTIPART_PART_RE.sub(r"\1=\2", data)
    return data


def guard_route(route, counters: dict) -> None:
    """The route layer run() installs on every request: order submits and
    analytics are aborted (and counted), module calculations pass through
    (and are counted). A POST to the checkout endpoint whose body cannot
    be read at all is a submit too — fail closed, the probe never
    provokes an order."""
    request = route.request
    body = _post_body(request)
    verdict = classify_request(request.url, body)
    if (verdict is None and body is None
            and str(getattr(request, "method", "") or "").upper() == "POST"
            and _is_order_component_path(_url_path((request.url or "").lower()))):
        verdict = "submit"
    if verdict is not None:
        counters[verdict] += 1
        route.abort()
        return
    if is_module_ajax(request.url):
        counters["module_ajax"] += 1
    route.continue_()


def _strip_error_tails(text: str) -> str:
    """Drop trailing stop-words («... : сервис») that belong to the error."""
    stripped = text.strip(" .·—–-:;=,")
    for _ in range(3):
        head, sep, token = stripped.rpartition(" ")
        if not sep or token.strip(" .·—–-:;=,").lower() not in _NAME_TAILS or not head.strip(" .·—–-:;=,"):
            break
        stripped = head.strip(" .·—–-:;=,")
    return stripped


def parse_delivery_row(text: str) -> dict:
    """Split one delivery label text into {name, price, error}."""
    text = " ".join(str(text or "").split())
    if not text:
        return {"name": "", "price": None, "error": None}
    lower = text.lower()
    error_idx = -1
    for word in ERROR_WORDS:
        found = lower.find(word)
        if found >= 0 and (error_idx < 0 or found < error_idx):
            error_idx = found
    head = text if error_idx < 0 else text[:error_idx]
    price_match = PRICE_RE.search(head)
    price = " ".join(price_match.group(0).split()) if price_match else None
    if price_match:
        before = head[:price_match.start()].lower()
        if any(marker in before for marker in THRESHOLD_MARKERS):
            price = None  # keep the whole phrase in the name
        elif price_match.start() > 0:
            head = head[:price_match.start()]
    name = _strip_error_tails(head)
    return {"name": name[:NAME_MAX],
            "price": price[:PRICE_MAX] if price else None,
            "error": text[error_idx:].strip()[:ERROR_MAX] if error_idx >= 0 else None}


def _remaining_ms(deadline: float, cap_ms: int) -> int:
    """The wait timeout clamped by the deadline; 1 ms when it is spent, since
    Playwright reads zero as «wait forever»."""
    return int(max(min(cap_ms, (deadline - time.monotonic()) * 1000), 1))


def _within(page, deadline: float | None, action, *args, **kwargs):
    """One auto-waiting Playwright call that waits at most what is left NOW:
    a timeout set once per phase would be reused by every later call."""
    if deadline is not None:
        page.set_default_timeout(_remaining_ms(deadline, 20000))
    return action(*args, **kwargs)


def _settle(page, ms: int, deadline: float | None) -> None:
    """A fixed settle wait, skipped or shrunk when the deadline is spent —
    waits must never push the guaranteed cleanup past the listener's kill."""
    if deadline is None:
        page.wait_for_timeout(ms)
        return
    rest = (deadline - time.monotonic()) * 1000
    if rest > 0:
        page.wait_for_timeout(int(min(ms, rest)))


def run(base_url: str, product_path: str, city: str) -> dict:
    """The full probe flow; playwright is imported here, not at module load."""
    from playwright.sync_api import sync_playwright

    counters = {"submit": 0, "analytics": 0, "module_ajax": 0}
    started = time.monotonic()
    flow_end = started + FLOW_BUDGET_S
    ok = False
    deliveries: list[dict] = []
    page_error: str | None = None
    cleanup_ok = False

    def guard(route):
        guard_route(route, counters)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            # The stand's own add-to-cart flow (shade + quantity + add) is the
            # mobile template's; the same viewport the l112 prior art used.
            context = browser.new_context(
                viewport={"width": 412, "height": 915},
                user_agent="Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.6 "
                           "HW-site-checkout-probe")
            context.route("**/*", guard)
            page = context.new_page()
            # The site's own «Очистить корзину» asks confirm(): accept it —
            # the only dialog the flow can raise, and clearing is the goal.
            page.on("dialog", lambda d: d.accept())
            page.set_default_timeout(20000)

            page.goto(base_url + product_path, wait_until="domcontentloaded",
                      timeout=_remaining_ms(flow_end, 25000))
            added = add_to_cart(page, flow_end)
            try:
                if added:
                    if time.monotonic() < flow_end:
                        page.goto(base_url + "/order/", wait_until="domcontentloaded",
                                  timeout=_remaining_ms(flow_end, 30000))
                        ok, deliveries, page_error = read_checkout(page, city, flow_end)
                else:
                    # honest and immediate (opus #6): without the cart the
                    # order page has nothing to show, and waiting for its
                    # form would only burn ~25 s of the budget
                    page_error = "товар не добавился в корзину"
                if not ok and time.monotonic() >= flow_end:
                    # out of time is not the site's answer
                    page_error = ("проверка не уложилась в срок"
                                  + (f", последнее состояние: {page_error}" if page_error else ""))
            finally:
                # the cart may already hold the probe's product: clear it on
                # every exit path, a failed checkout navigation included
                cleanup_ok = clear_cart(page, base_url,
                                        deadline=started + FLOW_BUDGET_S + CLEANUP_BUDGET_S)
        finally:
            browser.close()

    return {"ok": ok, "deliveries": deliveries[:MAX_DELIVERIES], "page_error": page_error,
            "blocked_submit": counters["submit"], "passed_module_ajax": counters["module_ajax"],
            "cleanup": cleanup_ok,
            "elapsed_s": round(min(time.monotonic() - started, 3600), 2)}


BAR_ADD = 'button.hw-choice__go[data-act="add"]'


def add_to_cart(page, flow_end: float | None = None) -> bool:
    """The site's own add-to-cart flow, then the site's own confirmation.

    Every call waits at most the budget left at that moment (opus #2).
    Three template generations live on the stands: the classic buy block
    (#hw-lab-buy button.to-cart), the bottom bar (button.hw-choice__go) and
    the shade picker (visible swatch first, then the «Добавить в корзину»
    button it enables).
    """
    def at_most(ms):
        return ms if flow_end is None else _remaining_ms(flow_end, ms)

    # The page's script may draw the button after the document is loaded; the shade picker has neither.
    with contextlib.suppress(Exception):
        page.wait_for_selector(f"#hw-lab-buy button.to-cart:visible, {BAR_ADD}:visible", timeout=at_most(4000))
    button = page.locator("#hw-lab-buy button.to-cart:visible").first
    if button.count():
        try:
            _within(page, flow_end, button.scroll_into_view_if_needed)
            _within(page, flow_end, button.click)
            page.wait_for_selector("#hw-lab-buy a.in-cart", state="visible",
                                   timeout=(12000 if flow_end is None
                                            else _remaining_ms(flow_end, 12000)))
            return True
        except Exception:
            return False
    # Bottom bar: a shade is chosen already, the button turns from add to basket. The state check
    # and the click are one step in the page, and only the clicked button's own state counts.
    bar = page.locator(f"{BAR_ADD}:visible").first
    if bar.count():
        try:
            go = bar.element_handle(timeout=at_most(2000))
            page.wait_for_function("e => e.dataset.act === 'add' && !e.disabled && (e.click(), true)",
                                   arg=go, timeout=at_most(8000))
            page.wait_for_function("e => e.dataset.act === 'basket'", arg=go, timeout=at_most(12000))
            return True
        except Exception:
            return False
    # Shade-picker template: pick an in-stock shade, then its add button.
    swatch = page.locator('[data-hw-swatch]:visible[data-stock="1"]').first
    if swatch.count() == 0:
        swatch = page.locator("[data-hw-swatch]:visible").first
    if swatch.count() == 0:
        return False
    try:
        _within(page, flow_end, swatch.scroll_into_view_if_needed)
        _within(page, flow_end, swatch.click)
    except Exception:
        return False
    _settle(page, 1500, flow_end)
    add = page.locator(".hw-d332-add:visible").first
    if add.count() == 0:
        return False
    try:
        if _within(page, flow_end, add.get_attribute, "aria-disabled") == "true":
            qty = page.locator(".hw-d288-step__num:visible").first
            if qty.count():
                try:
                    _within(page, flow_end, qty.fill, "1")
                    _settle(page, 800, flow_end)
                except Exception:
                    pass
        _within(page, flow_end, add.scroll_into_view_if_needed)
        _within(page, flow_end, add.click)
    except Exception:
        return False
    # Added: the toast says «Корзина обновлена», or a visible «В КОРЗИНЕ»/
    # «ОФОРМИТЬ» link swaps in. Best effort: a miss does not stop the probe,
    # but a spent budget does (opus #2).
    for _ in range(20):
        if flow_end is not None and time.monotonic() >= flow_end:
            return False
        _settle(page, 500, flow_end)
        try:
            if page.locator("a.in-cart:visible").count():
                return True
            toast = page.locator(".hw-lab-cart-toast").first
            if toast.count() and "обновлена" in (_within(page, flow_end, toast.text_content) or "").lower():
                return True
            if "корзине" in (_within(page, flow_end, add.text_content) or "").lower():
                return True
        except Exception:
            return False
    return False


def set_city(page, city: str, flow_end: float | None = None) -> bool:
    """The order form location field, the way a customer does: type, wait
    for the suggestions, pick the one that matches the requested city —
    never a blind first suggestion, a stale list would apply the wrong
    city and the prices would lie — and verify the widget actually shows
    that value. Never Enter: it would submit the order form (the route
    guard aborts it, but the probe must not provoke it)."""
    for _ in range(2):
        if flow_end is not None and time.monotonic() >= flow_end:
            return False
        field = page.locator("input.bx-ui-sls-fake:visible").first
        if field.count() == 0:
            return False
        try:
            _within(page, flow_end, field.scroll_into_view_if_needed)
            _within(page, flow_end, field.click)
            _within(page, flow_end, field.fill, "")
            _within(page, flow_end, field.type, city, delay=60)
            variant = page.locator(".bx-ui-sls-variant:visible", has_text=city).first
            try:
                variant.wait_for(state="visible", timeout=(10000 if flow_end is None
                                                           else _remaining_ms(flow_end, 10000)))
            except Exception:
                continue  # suggestions did not refresh: clear and retype
            _within(page, flow_end, variant.click)
            _settle(page, 1500, flow_end)
            applied = page.evaluate(
                "() => [...document.querySelectorAll('input.dropdown-field')]"
                ".some(i => (i.name === 'ORDER_PROP_6' || i.name === 'LOCATION') && i.value)")
            # the visible field must carry the requested city: only then do
            # the delivery prices below belong to it
            shown = (_within(page, flow_end, field.input_value) or "").strip().casefold()
            if applied and city.strip().casefold() in shown:
                return True
        except Exception:
            pass
    return False


def _mark_rows(page) -> bool:
    """Mark the delivery rows on the page now; False when there are none. The component
    replaces them wholesale on its render, so a vanished mark means a new calculation."""
    return bool(page.evaluate("""() => {
        const rows = document.querySelectorAll('.bx-soa-pp-company-inner');
        rows.forEach(el => { el.dataset.hwProbeMark = '1'; });
        return rows.length > 0;
    }"""))


def _rows_replaced(page) -> bool:
    """Drawn anew: no old row is left AND new ones are there (between the two the block is empty)."""
    return bool(page.evaluate("""() => !document.querySelector('[data-hw-probe-mark]')
        && !!document.querySelector('.bx-soa-pp-company-inner')"""))


def _block_text(page) -> str:
    """The delivery block's visible text — the watched quantity for the
    recalculation stability check."""
    try:
        return page.evaluate("""() => {
            const el = document.querySelector('.bx-soa-pp-devices')
                || document.querySelector('#bx-soa-order-form');
            return el ? el.innerText.replace(/\\s+/g, ' ').trim().slice(0, 4000) : '';
        }""")
    except Exception:
        return ""


def read_checkout(page, city: str, flow_end: float | None = None) -> tuple[bool, list[dict], str | None]:
    """Set the city, wait for the component's recalculation, then read every
delivery service: name always (the label's title attr), price and error
after selecting it — the way a customer discovers them (the unselected
rows carry neither). All waits are clamped by flow_end so the guaranteed
cleanup fits before the listener kills the subprocess."""
    flow_end = time.monotonic() + FLOW_BUDGET_S if flow_end is None else flow_end
    try:
        page.wait_for_selector("#bx-soa-order-form, .bx-soa-section",
                               timeout=_remaining_ms(flow_end, 25000))
    except Exception:
        return False, [], "форма заказа не открылась"
    # The city click starts the component's refreshOrderAjax; until its
    # response arrives the delivery block still shows the PREVIOUS city's
    # prices — reading earlier would report another city's prices as this
    # one's. The listener is registered before any click and BUFFERS every
    # refresh response; parallel refreshes of the previous city are ignored:
    # only a 2xx whose request carries the applied location code counts.
    # No such response at all is an honest failure, not a stale read.
    # The ROWS are marked before any click: the component replaces them
    # wholesale on the recalculation render, so a vanished mark means the
    # new prices are really in the DOM. (The form node itself is never
    # replaced — marking it would never clear.)
    refreshed = []

    def _on_response(response):
        try:
            if (("ajax.php" in response.url or "/order" in response.url)
                    and "soa-action=refreshorderajax"
                    in (response.request.post_data or "").lower()):
                refreshed.append((response.status, response.request.post_data or ""))
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        marked = False
        try:
            marked = _mark_rows(page)
        except Exception:
            marked = False
        if not set_city(page, city, flow_end):
            # Fail closed: without the confirmed city the prices would belong to
            # whatever the widget kept (often the default) — a misleading success.
            return False, [], f"не удалось выбрать город {city}: цены могли остаться от другого города"
        # The applied location code pins WHICH recalculation counts: a
        # parallel refresh of the previous city carries a different code.
        try:
            loc_code = page.evaluate(
                "() => { const i = [...document.querySelectorAll('input.dropdown-field')]"
                ".find(i => (i.name === 'ORDER_PROP_6' || i.name === 'LOCATION') && i.value);"
                " return i ? String(i.value) : ''; }")
        except Exception:
            loc_code = ""
        if not loc_code:
            return False, [], f"не удалось подтвердить выбор города {city}"

        def _city_recalced():
            return any(200 <= status < 300 and loc_code in body for status, body in refreshed)

        refresh_deadline = min(flow_end, time.monotonic() + 20)
        while not _city_recalced() and time.monotonic() < refresh_deadline:
            _settle(page, 500, refresh_deadline)
        if not _city_recalced():
            return False, [], f"сайт не пересчитал доставку после выбора города {city}"
    finally:
        page.remove_listener("response", _on_response)
    # A 2xx response is headers, not the recalculated DOM. Primary signal:
    # the component replaced the marked block node (the real render).
    # Without a mark (exotic DOM), fall back to watching the block text for
    # the whole bounded window and leaving only after a change that itself
    # went stable — early text stability proves nothing.
    render_deadline = min(flow_end, time.monotonic() + 15)
    stale = False
    if marked:
        while time.monotonic() < render_deadline:
            try:
                if _rows_replaced(page):
                    break
            except Exception:
                break
            _settle(page, 500, render_deadline)
        try:
            # the rows were never replaced: the DOM still holds the previous
            # city's prices — reading them would report them as this city's
            stale = not _rows_replaced(page)
        except Exception:
            stale = True
    else:
        # No rows before the city was chosen: any row now belongs to its calculation.
        prev_block = _block_text(page)
        changed = _rows_replaced(page)
        stable = 0
        while time.monotonic() < render_deadline:
            _settle(page, 1000, render_deadline)
            current = _block_text(page)
            if current != prev_block:
                changed = True
                stable = 0
            else:
                stable += 1
            prev_block = current
            if changed and stable >= 3:
                break
        stale = not changed
    if stale:
        return False, [], (f"сайт не обновил доставку после выбора города {city}: "
                           "цены могли остаться от другого города")
    _settle(page, 1000, render_deadline)
    if not _wait_delivery(page, _remaining_ms(flow_end, 25000), flow_end):
        # The stand's refresh sometimes stalls mid-reload: force the order
        # component to send its refresh (the l112 prior-art move) and wait
        # once more before giving up.
        page.evaluate("""() => {
            const c = window.BX && window.BX.Sale && window.BX.Sale.OrderAjaxComponent;
            if (c && typeof c.sendRequest === 'function') c.sendRequest();
        }""")
        if not _wait_delivery(page, _remaining_ms(flow_end, 20000), flow_end):
            return False, [], page_banner(page) or "способы доставки не появились"
    _settle(page, 2500, flow_end)  # let the refresh settle
    services = page.evaluate("""() =>
        [...document.querySelectorAll('input[name="DELIVERY_ID"]')].map(i => {
            const inner = i.closest('.bx-soa-pp-company-inner') || i.parentElement;
            const span = inner && inner.querySelector('span[data-hw-co], .bx-soa-pp-company-label span');
            return {value: i.value,
                    title: (span && span.getAttribute('title')) || '',
                    label: (span && span.textContent) || ''};
        })""")
    deadline = min(flow_end, time.monotonic() + 75)  # keep the whole probe inside its timeout
    _neutralize_submit(page)
    deliveries, last_banner = _read_rows(page, services, deadline, page_banner(page))
    _settle(page, 1500, deadline)
    return bool(deliveries), deliveries, page_banner(page)


def _read_rows(page, services: list, deadline: float, last_banner: str | None):
    """Collect every delivery row. A row whose read did not finish — out of
    time or an exception — is marked unchecked=True: an honest «не успел
    проверить», never a silent «цену сайт не показал» (opus #5)."""
    deliveries: list[dict] = []
    for entry in services[:MAX_DELIVERIES]:
        unchecked = False
        try:
            price, error, note, last_banner, unchecked = select_and_read(
                page, entry["value"], deadline, last_banner)
        except Exception:
            price, error, note, unchecked = None, None, None, True
        name = " ".join((entry.get("title") or entry.get("label") or "").split())
        row = parse_delivery_row(name)
        deliveries.append({"name": (row["name"] or name)[:NAME_MAX],
                           "price": price, "error": error, "note": note,
                           "unchecked": unchecked})
    return [d for d in deliveries if d["name"]], last_banner


def _wait_delivery(page, timeout_ms: int, deadline: float | None = None) -> bool:
    """The delivery services are in the DOM after the city refresh, but the
    section can stay folded (hidden inputs) — wait for attachment, then
    expand the section the way a customer would (title click)."""
    try:
        page.wait_for_selector('input[name="DELIVERY_ID"]', timeout=timeout_ms, state="attached")
    except Exception:
        return False
    if not page.locator('input[name="DELIVERY_ID"]:visible').count():
        _expand_delivery(page, deadline)
    return True


def _expand_delivery(page, deadline: float | None = None) -> None:
    if page.locator('input[name="DELIVERY_ID"]:visible').count():
        return
    try:
        page.evaluate("""() => {
            const i = document.querySelector('input[name="DELIVERY_ID"]');
            const section = i ? i.closest('.bx-soa-section') : null;
            const title = section && (section.querySelector('.bx-soa-section-title-container')
                                      || section.querySelector('.bx-soa-section-title'));
            if (title) title.click();
        }""")
        _settle(page, 1200, deadline)
    except Exception:
        pass


def page_banner(page) -> str | None:
    """The page-level checkout error banner, if one is shown."""
    return page.evaluate("""() => {
        for (const sel of ['.bx-soa-alert', '.alert-danger', '.bx-soa-notify']) {
            const el = document.querySelector(sel);
            const t = el && el.innerText ? el.innerText.replace(/\\s+/g, ' ').trim() : '';
            if (t) return t.slice(0, 400);
        }
        return null;
    }""")


def _row_text(page, value: str) -> str:
    """The delivery row's visible text, whitespace-collapsed; '' when the
    row vanished from the re-rendered list."""
    return page.evaluate("""(value) => {
        const i = [...document.querySelectorAll('input[name="DELIVERY_ID"]')]
            .find(x => x.value === value);
        const inner = i && i.closest('.bx-soa-pp-company-inner');
        return inner ? inner.textContent.replace(/\\s+/g, ' ').trim().slice(0, 700) : '';
    }""", value)


def _row_is_checked(page, value: str) -> bool:
    """The service is already selected: only then does the row text carry
    its real price — an unselected row may show a threshold condition
    («бесплатно при заказе от …») instead."""
    try:
        return page.evaluate("""(value) => {
            const i = [...document.querySelectorAll('input[name="DELIVERY_ID"]')]
                .find(x => x.value === value);
            return !!i && i.checked;
        }""", value)
    except Exception:
        return False


def select_and_read(page, value: str, deadline: float, last_banner: str | None = None):
    """Select one service, wait for its refreshOrderAjax reload, read the
    row's price and error text. The page banner is attributed to this
    service only when it is NEW here; otherwise the row's own visible
    error is read. (price, error, note, banner_after, unchecked); the last
    flag marks a row the probe itself did not finish (out of time, or the
    recalculation never came), so it is never read as «сайт не показал».

    The row is read BEFORE the click too: an already-selected service
    fires no refresh on a repeated label click, and the price it already
    shows is still real."""
    if time.monotonic() > deadline:
        return None, None, None, last_banner, True
    _expand_delivery(page, deadline)
    # A price read before the click is trusted only for an already-selected
    # service; any other row must go through its own refresh.
    calculated = _row_is_checked(page, value)
    if calculated:
        parsed = parse_delivery_row(_row_text(page, value))
        if parsed["price"] is not None:
            return parsed["price"], parsed["error"], None, page_banner(page), False
    try:
        marked = _mark_rows(page)
        with page.expect_response(
                lambda r: ("ajax.php" in r.url or "/order" in r.url)
                and 200 <= r.status < 300
                and "soa-action=refreshorderajax" in (r.request.post_data or "").lower(),
                timeout=_remaining_ms(deadline, 8000)):
            page.evaluate("""(value) => {
                const i = [...document.querySelectorAll('input[name="DELIVERY_ID"]')]
                    .find(x => x.value === value);
                const inner = i.closest('.bx-soa-pp-company-inner');
                inner.querySelector('.bx-soa-pp-company-label').click();
            }""", value)
        # The response is headers: the row is answered only once it is drawn anew.
        drawn_by = min(deadline, time.monotonic() + 10)
        while marked and not _rows_replaced(page) and time.monotonic() < drawn_by:
            _settle(page, 250, drawn_by)
        calculated = calculated or (marked and _rows_replaced(page))
        _settle(page, 2000, deadline)
        _neutralize_submit(page)  # the refresh re-renders the place-order button
    except Exception:
        # No refresh came (the service was already selected, or it is slow):
        # the row may still have been re-rendered — read it as it is.
        pass
    _expand_delivery(page, deadline)  # the refresh can re-fold the section
    # The redrawn list may have dropped this service or its selection: then nothing here is its answer.
    calculated = calculated and _row_is_checked(page, value)
    parsed = parse_delivery_row(_row_text(page, value))
    if parsed["price"] is not None:
        if not calculated:  # it may be the price from before the click
            return None, None, None, page_banner(page), True
        return parsed["price"], parsed["error"], None, page_banner(page), False
    if parsed["error"]:
        # The row itself says the calculation failed: report THAT, not
        # «цену сайт не показал».
        return None, parsed["error"], None, page_banner(page), False
    if _row_has_pickup_chooser(page, value):
        # The module calculated and now waits for a pickup point (Яндекс
        # Доставка widget): report the need, not a fake defect — the probe
        # must not click into the map it cannot complete.
        return None, None, PICKUP_NOTE, page_banner(page), False
    # No price after the refresh: the customer's next step is the row's
    # inline action («Выбрать интервал доставки», …) and the defect
    # surfaces there. Only services without a price get this extra step,
    # so the run stays inside its time budget.
    if time.monotonic() >= deadline:
        return None, None, None, last_banner, True
    error = _probe_service_action(page, value, last_banner, deadline)
    unfinished = error is None and (not calculated or time.monotonic() >= deadline)
    return None, error, None, page_banner(page), unfinished


def _row_has_pickup_chooser(page, value: str) -> bool:
    """The row shows a visible «Выбрать пункт» action: the delivery needs
    a pickup point before the site shows a price."""
    try:
        return page.evaluate("""(value) => {
            const i = [...document.querySelectorAll('input[name="DELIVERY_ID"]')]
                .find(x => x.value === value);
            const inner = i && i.closest('.bx-soa-pp-company-inner');
            if (!inner) return false;
            return [...inner.querySelectorAll('a, button, span, div')]
                .some(e => e.children.length <= 2 && e.offsetParent !== null
                     && /выбрать\\s+пункт/i.test((e.textContent || '').slice(0, 60)));
        }""", value)
    except Exception:
        return False


NEUTRALIZE_SUBMIT_JS = """() => {
    const mute = b => {
        b.disabled = true;
        b.setAttribute('aria-disabled', 'true');
        b.style.pointerEvents = 'none';
        b.addEventListener('click', e => { e.preventDefault(); e.stopImmediatePropagation(); }, true);
    };
    document.querySelectorAll(
        '#bx-soa-place-order, .bx-soa-place-order, button[type="submit"], '
        + '[data-save-button], #bx-soa-orderSave a'
    ).forEach(mute);
    const c = window.BX && window.BX.Sale && window.BX.Sale.OrderAjaxComponent;
    if (c) {
        try { c.saveOrder = function() {}; } catch (e) {}
        try { c.clickOrderSaveAction = function() {}; } catch (e) {}
        try {
            const orig = c.sendRequest;
            c.sendRequest = function(action) {
                if (String(action || '').toLowerCase() === 'saveorderajax') {
                    return Promise.resolve();
                }
                return typeof orig === 'function' ? orig.apply(c, arguments) : undefined;
            };
        } catch (e) {}
    }
}"""


def _neutralize_submit(page) -> None:
    """The second, independent no-order guard (the route layer is the
    first): the place-order controls of both template generations are
    disabled and click-muted, and the component's saveOrder,
    clickOrderSaveAction and sendRequest('saveOrderAjax') are replaced with
    no-ops, so no stray click or script path can start an order. Delivery
    calculation (refresh/recalculate) never uses any of them and keeps
    flowing through sendRequest."""
    try:
        page.evaluate(NEUTRALIZE_SUBMIT_JS)
    except Exception:
        pass


def _probe_service_action(page, value: str, banner_before: str | None,
                           deadline: float | None = None) -> str | None:
    """Click the row's inline action and read the error that appears: a
    NEW page banner, else the row's own visible error text.
    A failure propagates: the caller marks the row unchecked."""
    _expand_delivery(page, deadline)
    clicked = page.evaluate("""(value) => {
        const i = [...document.querySelectorAll('input[name="DELIVERY_ID"]')].find(x => x.value === value);
        if (!i) return false;
        const inner = i.closest('.bx-soa-pp-company-inner');
        if (!inner) return false;
        const els = [...inner.querySelectorAll('a, button, span, div')].filter(e =>
            /выбрать/i.test((e.textContent || '').slice(0, 40))
            && e.offsetParent !== null && e.children.length <= 2);
        const el = els.find(e => e.children.length === 0) || els[els.length - 1];
        if (!el) return false;
        el.click();
        return true;
    }""", value)
    if not clicked:
        return None
    _settle(page, 6000, deadline)
    banner = page_banner(page)
    if banner and banner != banner_before:
        return banner
    return page.evaluate("""(value) => {
        const i = [...document.querySelectorAll('input[name="DELIVERY_ID"]')].find(x => x.value === value);
        const inner = i ? i.closest('.bx-soa-pp-company-inner') : null;
        if (!inner) return null;
        const vis = e => !!e && !!e.offsetWidth;
        const el = [...inner.querySelectorAll('[class*="error"], [class*="alert"], [class*="tooltip"]')]
            .find(e => vis(e) && (e.innerText || '').trim());
        return el ? el.innerText.replace(/\\s+/g, ' ').trim().slice(0, 300) : null;
    }""", value)


def _basket_empty(page) -> bool:
    return page.evaluate("""() => {
        const rows = document.querySelectorAll('input.basket-item-amount-filed, [data-entity="basket-item"]').length;
        const empty = /корзина пуста|в корзине пока ничего нет|нет товаров/i.test(document.body.innerText || '');
        return rows === 0 && empty;
    }""")


def clear_cart(page, base_url: str, deadline: float | None = None) -> bool:
    """Empty the guest cart (best effort): the site's own «Очистить корзину»,
    then the basket component's own deletion. All waits respect the deadline
    so the cleanup ends before the listener kills the subprocess."""
    try:
        page.goto(base_url + "/basket/", wait_until="domcontentloaded",
                  timeout=(20000 if deadline is None else _remaining_ms(deadline, 20000)))
        _settle(page, 2000, deadline)
        if _basket_empty(page):
            return True
        # each click gets its own remaining time: a stale timeout would
        # outlive the deadline and the fallback would die with it
        clear = page.locator("button:has-text('Очистить корзину'), a:has-text('Очистить корзину'), "
                             "span:has-text('Очистить корзину')").first
        if clear.count():
            try:
                clear.click(timeout=_remaining_ms(deadline, 20000))  # the site asks inline: «Точно очистить корзину?»
                _settle(page, 1200, deadline)
                confirm = page.locator("button:visible:text-is('Очистить')").first
                if confirm.count():
                    confirm.click(timeout=_remaining_ms(deadline, 20000))
                _settle(page, 3000, deadline)
            except Exception:
                pass
            if _basket_empty(page):
                return True
        deleted = page.evaluate("""() => {
            const c = window.BX && window.BX.Sale && window.BX.Sale.BasketComponent;
            if (!c || !c.actionPool || typeof c.sendRequest !== 'function') return false;
            const ids = [...new Set([...document.querySelectorAll('input.basket-item-amount-filed')].map(x => {
                const row = x.closest('[data-id]') || x.closest('[data-entity="basket-item"]') || x.closest('tr, li');
                const m = String((row && (row.getAttribute('data-id') || row.getAttribute('data-basket-id'))) || '').match(/\\d{1,12}/);
                return m ? m[0] : null;
            }).filter(Boolean))];
            if (!ids.length) return false;
            for (const id of ids) c.actionPool.deleteItem(id);
            if (!c.actionPool.isPoolEmpty()) c.sendRequest('recalculateAjax', { basket: c.actionPool.getPoolData() });
            return true;
        }""")
        _settle(page, 3000, deadline)
        return _basket_empty(page)
    except Exception:
        return False


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if os.environ.get("HH_SITE_CHECKOUT_DISABLED"):
        # tests/conftest.py sets this: any real browser launch in tests must
        # fail loudly instead of silently working.
        print("site_checkout_probe: disabled by HH_SITE_CHECKOUT_DISABLED (tests)", file=sys.stderr)
        return 3
    if len(argv) != 3:
        print("usage: site_checkout_probe BASE_URL PRODUCT_PATH CITY", file=sys.stderr)
        return 3
    base_url, product_path, city = argv
    if (BASE_URL_RE.fullmatch(base_url) is None
            or PRODUCT_PATH_RE.fullmatch(product_path) is None or ".." in product_path
            or not city or "\n" in city or len(city) > 60):
        print("bad argv shape", file=sys.stderr)
        return 3
    try:
        result = run(base_url, product_path, city)
    except Exception as exc:  # noqa: BLE001 - one fixed failure, no traceback on stdout
        print(f"probe error: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
