"""site_checkout_probe: the read-only checkout probe behind `hh-ops site-checkout`.

Runs listener-side as a subprocess of the interpreter configured in
routes.toml ([site_checkout].python); the listener passes ONLY the resolved
base URL, the product path and the city as argv — a URL can never come from
the model. One JSON document on stdout, one fixed shape:

  {"ok": bool,
   "deliveries": [{"name", "price", "error", "note"}],  # note: None | "нужен выбор пункта"
   "page_error",
   "blocked_submit": int,      # order submits aborted at the route layer
   "passed_module_ajax": int,  # /bitrix/tools/*/ajax.php calculations let through
   "cleanup": bool, "elapsed_s": float}

Guarantees:
- never places an order, with two independent guards: (1) the route layer
  aborts every request classified as an order submit — the unbracketed
  soa-action=saveOrderAjax (or confirmorder=Y on the order page) sent to
  /order/ or the sale.order.ajax ajax.php, or a saveOrder action riding
  any URL; module endpoints (/bitrix/tools/*/ajax.php) pass through even
  when their serialized body carries the hidden saveOrderAjax field;
  (2) inside the browser the place-order button is disabled and the
  component's saveOrder is replaced with a no-op, so no stray click or
  call can start an order;
- analytics and metrics (mc.yandex, metrika, google-analytics,
  googletagmanager, sentry, vk, top-fwz and similar) are aborted too;
- fresh browser context, no stored state; the guest cart is cleared at the
  end (best effort, reported in cleanup);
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
from urllib.parse import urlsplit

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
# The row's own price field. Where it is present, the price is what stands right after it: any
# other sum or «бесплатно» in the row is a description («Минимальная сумма заказа 5 000 ₽»).
PRICE_FIELD_RE = re.compile(r"стоимость:\s*", re.IGNORECASE)
# No space after it on the page: textContent glues the next block to the word.
# A price only when the field ends there or a new block starts (a capital letter or a digit);
# any other tail is a condition: «бесплатно (при заказе от…)».
FREE_RE = re.compile(r"(?i:бесплатно)(?=\s*(?:$|[А-ЯЁA-Z0-9]))")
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

    Endpoint AND action together: the submit is soa-action=saveOrderAjax
    (or confirmorder=Y on the order page) on /order/ or the component's
    ajax.php. Module endpoints pass through even when their serialized
    form body carries the hidden saveOrderAjax field. A saveOrder action
    in the URL itself is a submit on any endpoint (fail closed)."""
    hay_url = (url or "").lower()
    hay_body = (post_body or "").lower()
    for needle in SUBMIT_URL_NEEDLES:
        if needle in hay_url:
            return "submit"
    if _is_order_component_path(_url_path(hay_url)) and (
            SUBMIT_ACTION_NEEDLE in hay_url or SUBMIT_ACTION_NEEDLE in hay_body
            or "confirmorder" in hay_url or "confirmorder=y" in hay_body):
        return "submit"
    for needle in ANALYTICS_NEEDLES:
        if needle in hay_url:
            return "analytics"
    return None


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
    field = PRICE_FIELD_RE.search(text)
    priced = field and (PRICE_RE.match(text, field.end()) or FREE_RE.match(text, field.end()))
    # A price in the field: what stands before it is the description, «оплата наличными недоступна» is no error.
    errors_from = field.end() if priced else 0
    error_idx = -1
    for word in ERROR_WORDS:
        found = lower.find(word, errors_from)
        if found >= 0 and (error_idx < 0 or found < error_idx):
            error_idx = found
    head = text if error_idx < 0 else text[:error_idx]
    price_match = PRICE_RE.match(head, field.end()) if field else PRICE_RE.search(head)
    price = " ".join(price_match.group(0).split()) if price_match else None
    if field:
        if price is None and error_idx < 0 and FREE_RE.match(head, field.end()):  # an error row has no price
            price = "бесплатно"
        if price is not None:
            head = head[:field.start()]
    elif price_match:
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
    """The wait timeout clamped by the deadline, at least 1 s so a stale
    wait still fires instead of hanging on a zero timeout."""
    return int(max(min(cap_ms, (deadline - time.monotonic()) * 1000), 1000))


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
        verdict = classify_request(route.request.url, route.request.post_data)
        if verdict is not None:
            counters[verdict] += 1
            route.abort()
        else:
            if is_module_ajax(route.request.url):
                counters["module_ajax"] += 1
            route.continue_()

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
            add_to_cart(page)
            try:
                if time.monotonic() < flow_end:
                    page.goto(base_url + "/order/", wait_until="domcontentloaded",
                              timeout=_remaining_ms(flow_end, 30000))
                    ok, deliveries, page_error = read_checkout(page, city, flow_end)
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


def add_to_cart(page) -> bool:
    """The site's own add-to-cart flow, then the site's own confirmation.

    Three template generations live on the stands: the classic buy block
    (#hw-lab-buy button.to-cart), the bottom bar (button.hw-choice__go) and
    the shade picker (visible swatch first, then the «Добавить в корзину»
    button it enables).
    """
    # The page's script may draw the button after the document is loaded; the shade picker has neither.
    with contextlib.suppress(Exception):
        page.wait_for_selector(f"#hw-lab-buy button.to-cart:visible, {BAR_ADD}:visible", timeout=4000)
    button = page.locator("#hw-lab-buy button.to-cart:visible").first
    if button.count():
        try:
            button.scroll_into_view_if_needed()
            button.click()
            page.wait_for_selector("#hw-lab-buy a.in-cart", state="visible", timeout=12000)
            return True
        except Exception:
            return False
    # Bottom bar: a shade is chosen already, the button turns from add to basket. The state check
    # and the click are one step in the page, and only the clicked button's own state counts.
    bar = page.locator(f"{BAR_ADD}:visible").first
    if bar.count():
        try:
            go = bar.element_handle(timeout=2000)
            page.wait_for_function("e => e.dataset.act === 'add' && !e.disabled && (e.click(), true)",
                                   arg=go, timeout=8000)
            page.wait_for_function("e => e.dataset.act === 'basket'", arg=go, timeout=12000)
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
        swatch.scroll_into_view_if_needed()
        swatch.click()
    except Exception:
        return False
    page.wait_for_timeout(1500)
    add = page.locator(".hw-d332-add:visible").first
    if add.count() == 0:
        return False
    if add.get_attribute("aria-disabled") == "true":
        qty = page.locator(".hw-d288-step__num:visible").first
        if qty.count():
            try:
                qty.fill("1")
                page.wait_for_timeout(800)
            except Exception:
                pass
    try:
        add.scroll_into_view_if_needed()
        add.click()
    except Exception:
        return False
    # Added: the toast says «Корзина обновлена», or a visible «В КОРЗИНЕ»/
    # «ОФОРМИТЬ» link swaps in. Best effort: a miss does not stop the probe.
    for _ in range(20):
        page.wait_for_timeout(500)
        try:
            if page.locator("a.in-cart:visible").count():
                return True
            toast = page.locator(".hw-lab-cart-toast").first
            if toast.count() and "обновлена" in (toast.text_content() or "").lower():
                return True
            if "корзине" in (add.text_content() or "").lower():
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
            field.scroll_into_view_if_needed()
            field.click()
            field.fill("")
            field.type(city, delay=60)
            variant = page.locator(".bx-ui-sls-variant:visible", has_text=city).first
            try:
                variant.wait_for(state="visible", timeout=(10000 if flow_end is None
                                                           else _remaining_ms(flow_end, 10000)))
            except Exception:
                continue  # suggestions did not refresh: clear and retype
            variant.click()
            _settle(page, 1500, flow_end)
            applied = page.evaluate(
                "() => [...document.querySelectorAll('input.dropdown-field')]"
                ".some(i => (i.name === 'ORDER_PROP_6' || i.name === 'LOCATION') && i.value)")
            # the visible field must carry the requested city: only then do
            # the delivery prices below belong to it
            shown = (field.input_value() or "").strip().casefold()
            if applied and city.strip().casefold() in shown:
                return True
        except Exception:
            pass
    return False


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
            marked = bool(page.evaluate("""() => {
                const rows = document.querySelectorAll('.bx-soa-pp-company-inner');
                rows.forEach(el => { el.dataset.hwProbeMark = '1'; });
                return rows.length > 0;
            }"""))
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
            page.wait_for_timeout(500)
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
                if not page.evaluate("() => !!document.querySelector('[data-hw-probe-mark]')"):
                    break
            except Exception:
                break
            _settle(page, 500, render_deadline)
        try:
            # the rows were never replaced: the DOM still holds the previous
            # city's prices — reading them would report them as this city's
            stale = bool(page.evaluate("() => !!document.querySelector('[data-hw-probe-mark]')"))
        except Exception:
            stale = True
    else:
        prev_block = _block_text(page)
        changed = False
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
    if not _wait_delivery(page, _remaining_ms(flow_end, 25000)):
        # The stand's refresh sometimes stalls mid-reload: force the order
        # component to send its refresh (the l112 prior-art move) and wait
        # once more before giving up.
        page.evaluate("""() => {
            const c = window.BX && window.BX.Sale && window.BX.Sale.OrderAjaxComponent;
            if (c && typeof c.sendRequest === 'function') c.sendRequest();
        }""")
        if not _wait_delivery(page, _remaining_ms(flow_end, 20000)):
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
    deliveries = []
    last_banner = page_banner(page)
    for entry in services[:MAX_DELIVERIES]:
        price, error, note, last_banner = select_and_read(page, entry["value"], deadline, last_banner)
        name = " ".join((entry.get("title") or entry.get("label") or "").split())
        row = parse_delivery_row(name)
        deliveries.append({"name": (row["name"] or name)[:NAME_MAX],
                           "price": price, "error": error, "note": note})
    deliveries = [d for d in deliveries if d["name"]]
    _settle(page, 1500, deadline)
    return bool(deliveries), deliveries, page_banner(page)


def _wait_delivery(page, timeout_ms: int) -> bool:
    """The delivery services are in the DOM after the city refresh, but the
    section can stay folded (hidden inputs) — wait for attachment, then
    expand the section the way a customer would (title click)."""
    try:
        page.wait_for_selector('input[name="DELIVERY_ID"]', timeout=timeout_ms, state="attached")
    except Exception:
        return False
    if not page.locator('input[name="DELIVERY_ID"]:visible').count():
        _expand_delivery(page)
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
    error is read. (price, error, note, banner_after); None when out of
    time.

    The row is read BEFORE the click too: an already-selected service
    fires no refresh on a repeated label click, and the price it already
    shows is still real."""
    if time.monotonic() > deadline:
        return None, None, None, last_banner
    _expand_delivery(page, deadline)
    # A price read before the click is trusted only for an already-selected
    # service; any other row must go through its own refresh.
    if _row_is_checked(page, value):
        parsed = parse_delivery_row(_row_text(page, value))
        if parsed["price"] is not None:
            return parsed["price"], parsed["error"], None, page_banner(page)
    try:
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
        _settle(page, 2000, deadline)
        _neutralize_submit(page)  # the refresh re-renders the place-order button
    except Exception:
        # No refresh came (the service was already selected, or it is slow):
        # the row may still have been re-rendered — read it as it is.
        pass
    _expand_delivery(page, deadline)  # the refresh can re-fold the section
    parsed = parse_delivery_row(_row_text(page, value))
    if parsed["price"] is not None:
        return parsed["price"], parsed["error"], None, page_banner(page)
    if parsed["error"]:
        # The row itself says the calculation failed: report THAT, not
        # «цену сайт не показал».
        return None, parsed["error"], None, page_banner(page)
    if _row_has_pickup_chooser(page, value):
        # The module calculated and now waits for a pickup point (Яндекс
        # Доставка widget): report the need, not a fake defect — the probe
        # must not click into the map it cannot complete.
        return None, None, PICKUP_NOTE, page_banner(page)
    # No price after the refresh: the customer's next step is the row's
    # inline action («Выбрать интервал доставки», …) and the defect
    # surfaces there. Only services without a price get this extra step,
    # so the run stays inside its time budget.
    error = _probe_service_action(page, value, last_banner, deadline)
    return None, error, None, page_banner(page)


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


def _neutralize_submit(page) -> None:
    """The second, independent no-order guard (the route layer is the
    first): the place-order control is disabled and the component's
    saveOrder is replaced with a no-op, so no stray click or script path
    can start an order. Delivery calculation never uses either."""
    try:
        page.evaluate("""() => {
            document.querySelectorAll(
                '#bx-soa-place-order, .bx-soa-place-order, button[type="submit"]'
            ).forEach(b => { b.disabled = true; b.setAttribute('aria-disabled', 'true'); });
            const c = window.BX && window.BX.Sale && window.BX.Sale.OrderAjaxComponent;
            if (c) { try { c.saveOrder = function() {}; } catch (e) {} }
        }""")
    except Exception:
        pass


def _probe_service_action(page, value: str, banner_before: str | None,
                           deadline: float | None = None) -> str | None:
    """Click the row's inline action and read the error that appears: a
    NEW page banner, else the row's own visible error text."""
    try:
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
    except Exception:
        return None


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
