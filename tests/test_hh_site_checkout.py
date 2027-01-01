"""site-checkout: the read-only checkout probe op (task hh-probe).

The model can only name a site alias and a city from the routes.toml
allowlist; the probe itself runs listener-side (never ssh, never a URL
from the model), never places an order and is capped per day. These tests
never open a browser: the handler runs against an injected fake runner and
the probe script is exercised on its pure helpers only (the card
templates run in a real browser in tests/test_hh_site_review.py).
"""
import contextlib
import importlib.util
import json
import re
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from tools.hh import deny_hook, ops_registry, opsrun, sayd, site_checkout, site_checkout_probe
from tools.hh import store as store_mod
from tools.hh.turns import PROMPT_DIR

DAY = "2026-12-18"

PAGE_TEXT_MARKER = "ПРОВЕРКА-СТРАНИЦЫ-МАРКЕР"

GOOD_PAYLOAD = {
    "ok": True,
    "deliveries": [
        {"name": "СДЭК", "price": "1 234 ₽", "error": "Не удалось рассчитать стоимость",
         "note": None, "unchecked": False},
        {"name": "Почта России", "price": "450 ₽", "error": None, "note": None,
         "unchecked": False},
        {"name": "Яндекс Доставка", "price": None, "error": None,
         "note": "нужен выбор пункта", "unchecked": False},
    ],
    "page_error": None,
    "blocked_submit": 0,
    "passed_module_ajax": 4,
    "cleanup": True,
    "elapsed_s": 41.2,
}

TEST_CFG = {
    "sites": {"stand": "https://stand.example.invalid"},
    "product_path": "/catalog/pryazha/pryazha_cascade_anchor_bay/",
    "cities": ["Москва", "Санкт-Петербург", "Новосибирск"],
    "default_city": "Москва",
    "python": "/usr/bin/python3",
    "timeout_s": 120,
    "daily_cap": 20,
}


class FakeAudit:
    def __init__(self):
        self.records = []

    def record(self, kind, **fields):
        self.records.append({"kind": kind, **fields})


def make_store(tmp_path, authority="task", turn_id="T1"):
    st = store_mod.Store(tmp_path / "state.db")
    st.open_turn(turn_id, "general", [["C1", "1234567890.123456", "U1"]],
                 now=DAY, authority=authority)
    return st


@pytest.fixture
def probe_env(monkeypatch):
    """The handler reads a test config and an injected fake runner."""
    calls = []

    def fake_run_probe(cfg, site, city):
        calls.append({"cfg": cfg, "site": site, "city": city})
        result = site_checkout.compose(site, city, GOOD_PAYLOAD)
        return {"ok": True, "result": result}

    monkeypatch.setattr(site_checkout, "load_config", lambda path=None: dict(TEST_CFG))
    monkeypatch.setattr(site_checkout, "run_probe", fake_run_probe)
    return calls


# --- 1. the registry shapes (real routes.toml) -------------------------------

def test_given_valid_words_when_validated_then_fixed_spec():
    spec = ops_registry.validate(["site-checkout", "--site", "stand"])
    assert spec is not None
    assert spec["op"] == "site-checkout"
    assert spec["line"] == "site-checkout --site stand --city Москва"
    assert spec["site"] == "stand" and spec["city"] == "Москва"
    assert spec["audit"] == ["--site", "stand", "--city", "Москва"]
    assert spec["task_only"] is False and spec["cls"] == "read"  # task AND report turns
    spec = ops_registry.validate(["site-checkout", "--site", "stand", "--city", "Новосибирск"])
    assert spec is not None and spec["city"] == "Новосибирск"


def test_given_site_checkout_when_looked_up_then_local_not_ssh():
    assert "site-checkout" not in ops_registry.SSH_READ_OPS
    assert "site-checkout" in ops_registry.OP_NAMES
    assert "site-checkout" not in ops_registry.TASK_ONLY_OPS


@pytest.mark.parametrize("words", [
    ["site-checkout", "--site", "https://evil.example/x"],   # a URL is never a site word
    ["site-checkout", "--site", "prod"],                     # prod is not listed in routes.toml
    ["site-checkout", "--site", "stand", "--city", "Сыктывкар"],
    ["site-checkout", "--site", "stand", "--city"],          # dangling flag
    ["site-checkout", "--site", "stand", "extra"],
    ["site-checkout", "--site", "stand", "--city", "Москва", "--city", "Москва"],
    ["site-checkout", "--site", "stand; rm -rf /"],
    ["site-checkout", "--site", "stand", "--city", "$(id)"],
    ["site-checkout", "--city", "Москва"],
    ["site-checkout"],
    ["site-checkout", "--site"],
])
def test_given_foreign_shapes_when_validated_then_refused(words):
    assert ops_registry.validate(words) is None, words


# --- 2. the hook accepts exactly the same shapes (no duplicated regexes) -----

def test_given_site_checkout_when_hook_decides_then_allowed_for_task_and_report():
    for authority in ("task", "report"):
        assert deny_hook.decide("Bash", {"command": "hh-ops site-checkout --site stand"}, authority) is None
        assert deny_hook.decide(
            "Bash", {"command": "hh-ops site-checkout --site stand --city Санкт-Петербург"}, authority) is None


@pytest.mark.parametrize("command", [
    "hh-ops site-checkout --site prod",
    "hh-ops site-checkout --site https://shop.example.invalid",
    "hh-ops site-checkout --site stand --city Нижний Новгород",
    "hh-ops site-checkout --site stand --extra",
    "hh-ops site-checkout",
    "hh-ops 'site-checkout --site stand'",
])
def test_given_bad_site_checkout_when_hook_decides_then_denied(command):
    for authority in ("task", "report"):
        assert deny_hook.decide("Bash", {"command": command}, authority) == "deny", (authority, command)


def test_given_site_checkout_line_when_read_client_runs_then_refused_client_side(tmp_path):
    # The read route never ships a non-SSH_READ_OPS line, even locally.
    key = tmp_path / "hh_ops_key"
    key.write_text("FAKE KEY MATERIAL\n", encoding="utf-8")
    key.chmod(0o600)
    known = tmp_path / "known_hosts"
    known.write_text("ops.example ssh-ed25519 FAKE\n", encoding="utf-8")
    config = tmp_path / "ops.toml"
    config.write_text(
        f'[hosts.read]\nhost = "ops.example"\nuser = "hh-support"\n'
        f'key = "{key}"\nknown_hosts = "{known}"\n', encoding="utf-8")
    runner = opsrun.Runner(config_path=config)
    result = runner.ssh("site-checkout --site stand")
    assert result["exit"] == 2 and result.get("refused") == "client"


# --- 3. the config loader (fail closed) --------------------------------------

def test_given_shipped_routes_when_loaded_then_stand_only():
    cfg = site_checkout.load_config()
    assert cfg is not None
    assert set(cfg["sites"]) == {"stand"}
    assert cfg["sites"]["stand"].startswith("https://")
    assert cfg["default_city"] == "Москва"
    assert "Москва" in cfg["cities"] and cfg["python"] == "/usr/bin/python3"


def _write_cfg(tmp_path, **overrides):
    lines = ["[site_checkout]",
             'python = "/usr/bin/python3"',
             "timeout_s = 120",
             "daily_cap = 20",
             'product_path = "/catalog/x/"',
             'default_city = "Москва"',
             'cities = ["Москва", "Санкт-Петербург"]',
             'sites = { stand = "https://stand.example.invalid" }']
    lines.extend(f"{k} = {v}" for k, v in overrides.items())
    path = tmp_path / "routes.toml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_given_broken_sections_when_loaded_then_refused_everywhere(tmp_path):
    assert site_checkout.load_config(tmp_path / "missing.toml") is None
    no_sites = tmp_path / "no-sites.toml"
    no_sites.write_text("[site_checkout]\ncities = [\"Москва\"]\n", encoding="utf-8")
    assert site_checkout.load_config(no_sites) is None
    bad_url = site_checkout.load_config(_write_cfg_url(tmp_path))
    assert bad_url is None  # http:// is not an https base URL
    spaced = site_checkout.load_config(_write_cfg_cities(tmp_path))
    assert spaced is None  # a city with a space can never ride an argv word
    assert site_checkout.load_config(_write_cfg(tmp_path, timeout_s=5)) is None
    assert site_checkout.load_config(_write_cfg(tmp_path, daily_cap=0)) is None


def _write_cfg_url(tmp_path):
    path = tmp_path / "url.toml"
    path.write_text('[site_checkout]\npython = "/usr/bin/python3"\n'
                    'cities = ["Москва"]\nproduct_path = "/x/"\n'
                    'sites = { stand = "http://stand.example.invalid" }\n', encoding="utf-8")
    return path


def _write_cfg_cities(tmp_path):
    path = tmp_path / "cities.toml"
    path.write_text('[site_checkout]\npython = "/usr/bin/python3"\n'
                    'cities = ["Нижний Новгород"]\nproduct_path = "/x/"\n'
                    'sites = { stand = "https://stand.example.invalid" }\n', encoding="utf-8")
    return path


# --- 4. the op handler with a fake runner -------------------------------------

def test_given_good_payload_when_probe_runs_then_fixed_block(tmp_path, probe_env):
    st = make_store(tmp_path)
    audit = FakeAudit()
    answer = sayd.handle_ops(st, None, "T1", {"turn_id": "T1",
                                              "ops_argv": ["site-checkout", "--site", "stand"]},
                             audit=audit)
    assert answer["ok"] is True and "block" in answer
    block = answer["block"]
    assert "UNTRUSTED_OPS_DATA" in block and "site-checkout" in block
    assert "СДЭК" in block and "Не удалось рассчитать" in block
    assert "нужен выбор пункта" in block  # the note reaches the model honestly
    assert probe_env[0]["site"] == "stand" and probe_env[0]["city"] == "Москва"
    record = [r for r in audit.records if r["kind"] == "ops-site-checkout"][0]
    assert record["ok"] is True and record["deliveries"] == 3
    assert record["blocked_submit"] == 0 and record["passed_module_ajax"] == 4
    assert record["cleanup"] is True
    assert PAGE_TEXT_MARKER not in json.dumps(audit.records, ensure_ascii=False)


def test_given_probe_failures_when_probe_runs_then_fixed_kinds(tmp_path, monkeypatch):
    monkeypatch.setattr(site_checkout, "load_config", lambda path=None: dict(TEST_CFG))
    for kind in ("probe-unavailable", "probe-failed", "probe-timeout"):
        monkeypatch.setattr(site_checkout, "run_probe", lambda cfg, site, city, k=kind: {"ok": False, "error": k})
        turn_id = f"T-{kind}"
        st = make_store(tmp_path, turn_id=turn_id)
        audit = FakeAudit()
        answer = sayd.handle_ops(st, None, turn_id,
                                 {"turn_id": turn_id,
                                  "ops_argv": ["site-checkout", "--site", "stand"]}, audit=audit)
        assert answer == {"ok": False, "error": kind}, kind
        assert any(r["kind"] == "ops-site-checkout" and r.get("reason") == kind for r in audit.records)


def test_given_cap_when_probe_runs_then_cap_reached(tmp_path, monkeypatch):
    """The handler takes the day's budget BEFORE launching anything."""
    import tools.hh.site_checkout as sc

    calls = []
    monkeypatch.setattr(sc, "load_config", lambda path=None: dict(TEST_CFG, daily_cap=1))
    monkeypatch.setattr(sc, "run_probe",
                        lambda cfg, site, city: calls.append(1)
                        or {"ok": True, "result": sc.compose(site, city, GOOD_PAYLOAD)})
    st = make_store(tmp_path)
    audit = FakeAudit()
    request = {"turn_id": "T1", "ops_argv": ["site-checkout", "--site", "stand"]}
    first = sayd.handle_ops(st, None, "T1", request, audit=audit)
    assert first["ok"] is True and len(calls) == 1
    second = sayd.handle_ops(st, None, "T1", request, audit=audit)
    assert second == {"ok": False, "error": "cap-reached"}
    assert len(calls) == 1  # over the cap nothing launches
    assert any(r["kind"] == "ops-site-checkout" and r.get("reason") == "cap-reached"
               for r in audit.records)


def test_given_missing_config_when_probe_runs_then_not_configured(tmp_path, monkeypatch):
    # The handler re-resolves the config before launching; a config that
    # vanished between validate and run refuses here (fail closed).
    spec = ops_registry.validate(["site-checkout", "--site", "stand"])
    monkeypatch.setattr(site_checkout, "load_config", lambda path=None: None)
    st = make_store(tmp_path)
    audit = FakeAudit()
    answer = sayd._site_checkout(st, "T1", spec, audit)
    assert answer == {"ok": False, "error": "not-configured"}
    assert any(r["kind"] == "ops-site-checkout" and r.get("reason") == "not-configured"
               for r in audit.records)


def test_given_probe_run_when_audited_then_no_page_text_in_audit(tmp_path, monkeypatch):
    payload = json.loads(json.dumps(GOOD_PAYLOAD, ensure_ascii=False))
    payload["deliveries"][0]["error"] = PAGE_TEXT_MARKER + " телефон +7 999 123-45-67"
    payload["page_error"] = PAGE_TEXT_MARKER
    import tools.hh.site_checkout as sc

    def fake_run(cfg, site, city):
        return {"ok": True, "result": sc.compose(site, city, payload)}

    monkeypatch.setattr(sc, "load_config", lambda path=None: dict(TEST_CFG))
    monkeypatch.setattr(sc, "run_probe", fake_run)
    st = make_store(tmp_path)
    audit = FakeAudit()
    answer = sayd.handle_ops(st, None, "T1", {"turn_id": "T1",
                                              "ops_argv": ["site-checkout", "--site", "stand"]}, audit=audit)
    assert answer["ok"] is True
    dumped = json.dumps(audit.records, ensure_ascii=False)
    assert PAGE_TEXT_MARKER not in dumped
    assert "123-45-67" not in dumped  # no customer data in the audit either


# --- 5. compose: fixed shape, clipping, masking --------------------------------

def test_given_payload_when_composed_then_exact_keys_and_passthrough():
    result = site_checkout.compose("stand", "Москва", GOOD_PAYLOAD)
    assert set(result) == {"site", "city", "ok", "deliveries", "page_error", "blocked_submit",
                           "passed_module_ajax", "cleanup", "elapsed_s"}
    assert result["site"] == "stand" and result["city"] == "Москва"
    assert result["deliveries"][1] == {"name": "Почта России", "price": "450 ₽", "error": None,
                                       "note": None, "unchecked": False}
    assert result["deliveries"][2] == {"name": "Яндекс Доставка", "price": None,
                                       "error": None, "note": "нужен выбор пункта",
                                       "unchecked": False}
    assert result["blocked_submit"] == 0 and result["passed_module_ajax"] == 4


def test_given_long_note_when_composed_then_clipped_and_masked():
    payload = json.loads(json.dumps(GOOD_PAYLOAD))
    payload["deliveries"][2]["note"] = "нужен выбор пункта mail@example.com " + "х" * 200
    result = site_checkout.compose("stand", "Москва", payload)
    assert result["deliveries"][2]["note"].startswith("нужен выбор пункта")
    assert "@" not in result["deliveries"][2]["note"] and len(result["deliveries"][2]["note"]) <= 200


def test_given_long_strings_when_composed_then_clipped_and_collapsed():
    payload = dict(GOOD_PAYLOAD)
    payload["deliveries"] = [{"name": "  А  \n  Б  " + "в" * 200,
                              "price": "1 " * 40 + "₽", "error": "х" * 500, "note": None,
                              "unchecked": False}]
    result = site_checkout.compose("stand", "Москва", payload)
    assert result["deliveries"][0]["name"].startswith("А Б") and len(result["deliveries"][0]["name"]) <= 60
    assert len(result["deliveries"][0]["price"]) <= 40
    assert len(result["deliveries"][0]["error"]) <= 200


def test_given_customer_data_when_composed_then_masked():
    payload = dict(GOOD_PAYLOAD)
    payload["deliveries"] = [{"name": "СДЭК звоните +7 999 123-45-67",
                              "price": None, "error": "писать на mail@example.com", "note": None,
                              "unchecked": False}]
    result = site_checkout.compose("stand", "Москва", payload)
    assert "999" not in result["deliveries"][0]["name"]
    assert "@" not in result["deliveries"][0]["error"]


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(extra=1),
    lambda p: p.pop("cleanup"),
    lambda p: p.update(ok="yes"),
    lambda p: p.update(deliveries=[{"name": "x", "price": None}]),
    lambda p: p.update(deliveries=[dict(p["deliveries"][0], name=None)]),
    lambda p: p.update(deliveries=[dict(p["deliveries"][0], name="")]),
    lambda p: p.update(deliveries=[{"name": "x", "price": 1, "error": None}]),
    lambda p: p.update(deliveries=[dict(p["deliveries"][0], note=5)]),
    lambda p: p["deliveries"][0].update(unchecked="yes"),
    lambda p: p.update(blocked_submit=True),
    lambda p: p.update(passed_module_ajax=True),
    lambda p: p.pop("passed_module_ajax"),
    lambda p: p.update(elapsed_s="41"),
    lambda p: p.update(page_error=5),
    lambda p: p.update(deliveries=[{"name": f"n{i}", "price": None, "error": None} for i in range(25)]),
])
def test_given_wrong_shape_when_composed_then_refused(mutate):
    payload = json.loads(json.dumps(GOOD_PAYLOAD))
    mutate(payload)
    assert site_checkout.compose("stand", "Москва", payload) is None


# --- 6. the probe script's pure helpers (no browser) ---------------------------

# The measured twinpx.yadelivery body (stand, 18.12): the module serializes
# the whole order form, hidden unbracketed soa-action=saveOrderAjax included,
# into its own price/widget calculation. Aborting it produced the false
# «price null» for both Яндекс services.
TWINPX_BODY = ("sessid=abc&soa-action=saveOrderAjax&location_type=code"
               "&BUYER_STORE=0&delivery_id=3")


def test_given_module_endpoint_with_form_body_when_classified_then_not_submit():
    # endpoint AND action together: /bitrix/tools/*/ajax.php is a module
    # calculation even when its body carries the serialized form.
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/bitrix/tools/twinpx.yadelivery/ajax.php",
        TWINPX_BODY) is None


def test_given_same_body_on_order_component_when_classified_then_submit():
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/order/", TWINPX_BODY) == "submit"
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/bitrix/components/bitrix/sale.order.ajax/ajax.php",
        TWINPX_BODY) == "submit"


def test_given_refresh_and_confirm_when_classified_then_exact():
    # The delivery refresh: unbracketed soa-action=refreshOrderAjax on the
    # order page — must pass, aborting it freezes the delivery block.
    refresh_body = "order[sessid]=abc&order[soa-action]=saveOrderAjax&order[location_type]=code" \
                   "&soa-action=refreshOrderAjax&order[BUYER_STORE]=0"
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/order/", refresh_body) is None
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/order/", "order[soa-action]=refreshOrderAjax") is None
    # confirmorder=Y matters only on the order page.
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/order/?confirmorder=Y") == "submit"
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/catalog/x/?confirmorder=Y") is None
    # A saveOrder action riding any URL is still blocked (second guard):
    # module calculations carry their action in the body, never the URL.
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/order/?soa-action=saveOrderAjax") == "submit"
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/bitrix/tools/x/ajax.php?action=saveOrder") == "submit"


@pytest.mark.parametrize("url, body", [
    ("/order/?soa%2Daction=%73aveOrderAjax", None),
    ("/order/", "soa-action=save%4FrderAjax"),
    ("/order/", "soa%2daction=saveOrderAjax"),
    ("/order/", "%63onfirmorder=%59"),
    ("/order/?%63onfirmorder=Y", None),
])
def test_given_percent_encoded_submit_when_classified_then_submit(url, body):
    assert site_checkout_probe.classify_request("https://stand.example.invalid" + url, body) == "submit"


def test_given_analytics_when_classified_then_aborted():
    assert site_checkout_probe.classify_request(
        "https://mc.yandex.ru/metrika/tag.js") == "analytics"
    assert site_checkout_probe.classify_request(
        "https://www.googletagmanager.com/gtm.js?id=GTM-X") == "analytics"


def test_given_confirmorder_in_body_on_order_page_when_classified_then_submit():
    # the old-template confirm submit also rides the POST body (fail closed
    # on the order component, still pass-through on module endpoints)
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/order/", "sessid=abc&confirmorder=Y") == "submit"
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/bitrix/components/bitrix/sale.order.ajax/ajax.php",
        "confirmorder=Y") == "submit"
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/bitrix/tools/twinpx.yadelivery/ajax.php",
        "confirmorder=Y") is None


def test_given_module_ajax_urls_when_checked_then_tools_ajax_matches():
    assert site_checkout_probe.is_module_ajax(
        "https://stand.example.invalid/bitrix/tools/twinpx.yadelivery/ajax.php")
    assert not site_checkout_probe.is_module_ajax("https://stand.example.invalid/order/")
    assert not site_checkout_probe.is_module_ajax(
        "https://stand.example.invalid/bitrix/components/bitrix/sale.order.ajax/ajax.php")


def test_given_delivery_labels_when_parsed_then_name_price_error():
    row = site_checkout_probe.parse_delivery_row("  СДЭК \n 1 234 ₽  Не удалось рассчитать стоимость")
    assert row == {"name": "СДЭК", "price": "1 234 ₽", "error": "Не удалось рассчитать стоимость"}
    row = site_checkout_probe.parse_delivery_row("Почта России — 450 ₽")
    assert row["name"] == "Почта России" and row["price"] == "450 ₽" and row["error"] is None
    row = site_checkout_probe.parse_delivery_row("Яндекс Доставка: сервис недоступен")
    assert row["name"] == "Яндекс Доставка" and row["price"] is None and "недоступен" in row["error"]
    # a free-delivery threshold is a condition, not a price: the amount
    # must not come back as the delivery cost
    row = site_checkout_probe.parse_delivery_row("Почта России — бесплатно при заказе от 5 000 ₽")
    assert row["price"] is None and "бесплатно" in row["name"] and "5 000" in row["name"]
    assert site_checkout_probe.parse_delivery_row("") == {"name": "", "price": None, "error": None}


def test_given_probe_main_when_browser_guard_set_then_loud_refusal(monkeypatch):
    monkeypatch.setenv("HH_SITE_CHECKOUT_DISABLED", "tests")
    url, path, city = "https://stand.example.invalid", "/catalog/x/", "Москва"
    assert site_checkout_probe.main([]) == 3
    assert site_checkout_probe.main([url, path, city]) == 3  # refuses BEFORE any browser import


def test_given_probe_main_when_bad_argv_then_refused(monkeypatch):
    monkeypatch.delenv("HH_SITE_CHECKOUT_DISABLED", raising=False)
    assert site_checkout_probe.main(["ftp://x/", "/y/", "Москва"]) == 3
    assert site_checkout_probe.main(["https://x.example.invalid/", "/../etc/", "Москва"]) == 3
    assert site_checkout_probe.main(["https://x.example.invalid/", "/y/", "Москва\n"]) == 3


# --- 7. the daily cap counter ---------------------------------------------------

def test_given_store_when_cap_taken_then_limited_per_day(tmp_path):
    st = store_mod.Store(tmp_path / "state.db")
    assert [st.site_checkout_take(DAY, 2) for _ in range(3)] == [True, True, False]
    assert st.site_checkout_take("2026-12-19", 2) is True  # a fresh day is independent


# --- 8. the opus review remainder (09ea9ad8) -------------------------------

_HAS_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None


class FakeLocator:
    """A locator that matches nothing: count() 0 everywhere."""

    def count(self) -> int:
        return 0


class FakePage:
    """A browserless page double: records default timeouts and navigation,
    answers evaluate by script content, matches no locator."""

    def __init__(self):
        self.default_timeouts: list[int] = []
        self.gotos: list[str] = []

    def set_default_timeout(self, ms) -> None:
        self.default_timeouts.append(int(ms))

    def goto(self, url, **kwargs) -> None:
        self.gotos.append(url)

    def on(self, event, handler) -> None:
        pass

    def locator(self, selector):
        return self

    @property
    def first(self):
        return self

    def count(self) -> int:
        return 0

    def wait_for_selector(self, selector, **kwargs):
        raise RuntimeError("no selector on the fake page")

    def wait_for_timeout(self, ms) -> None:
        pass

    def evaluate(self, script, arg=None):
        if "basket-item-amount-filed" in script:
            return True  # _basket_empty: the basket is empty
        return False


class FakePlaywright:
    """The playwright double for run(): no browser, one recorded page."""

    def __init__(self):
        self.page = FakePage()
        self.routes = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    class _Chromium:
        def __init__(self, owner):
            self._owner = owner

        def launch(self, headless=True):
            return self

        def new_context(self, **kwargs):
            return self

        def route(self, pattern, handler):
            self._owner.routes.append(handler)

        def new_page(self):
            return self._owner.page

        def close(self):
            self._owner.closed = True

    @property
    def chromium(self):
        return self._Chromium(self)


def _install_fake_playwright(monkeypatch) -> FakePlaywright:
    fake = FakePlaywright()
    sync_api = types.ModuleType("playwright.sync_api")
    sync_api.sync_playwright = lambda: fake
    package = types.ModuleType("playwright")
    package.sync_api = sync_api
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)
    return fake


@pytest.mark.skipif(not _HAS_PLAYWRIGHT, reason="the probe interpreter must import playwright")
def test_given_hung_probe_when_run_then_whole_process_group_killed(tmp_path, monkeypatch):
    # opus #1: start_new_session + killpg on timeout (workrun's move) — a
    # timed-out probe must not leave its browser behind. Playwright starts the
    # browser in a session of its own, and Chromium wipes its environment: the stand-in does
    # both, and its own child carries no trace of the run at all. PYTHONPATH
    # keeps the import check working under the HOME-isolating conftest.
    import playwright
    monkeypatch.setenv("PYTHONPATH", str(Path(playwright.__file__).resolve().parents[1]))
    pid_file = tmp_path / "pid"
    script = tmp_path / "hung_probe.py"
    script.write_text("import subprocess, tempfile, time\n"
                      "subprocess.Popen(['/bin/sh', '-c', 'sleep 60 & echo $! > \"$0\"; wait',\n"
                      f"                  {str(pid_file)!r}, '--user-data-dir=' + tempfile.gettempdir()],\n"
                      "                 env={}, start_new_session=True)\n"
                      "time.sleep(60)\n", encoding="utf-8")
    cfg = {"sites": {"stand": "https://stand.example.invalid"},
           "product_path": "/catalog/x/", "cities": ["Москва"], "default_city": "Москва",
           "python": sys.executable, "timeout_s": 3, "daily_cap": 20}
    result = site_checkout.run_probe(cfg, "stand", "Москва", script_path=script)
    assert result == {"ok": False, "error": "probe-timeout"}
    state = Path(f"/proc/{pid_file.read_text().strip()}/stat")
    for _ in range(50):
        if not state.exists() or state.read_text().split()[2] == "Z":
            break
        time.sleep(0.1)
    else:
        pytest.fail("the hung probe's child outlived the timeout")


def test_given_probe_in_flight_when_second_arrives_then_busy_not_two_browsers():
    # opus #8: one probe at a time — the socket has four connection slots,
    # but a second concurrent probe must refuse fast, not stack a browser.
    cfg = {"sites": {"stand": "https://stand.example.invalid"},
           "product_path": "/catalog/x/", "cities": ["Москва"], "default_city": "Москва",
           "python": sys.executable, "timeout_s": 30, "daily_cap": 20}
    release = threading.Event()
    started = threading.Event()
    results = []
    payload = json.dumps(GOOD_PAYLOAD, ensure_ascii=False).encode("utf-8")

    def runner(argv, **kwargs):
        if "-c" in argv:  # the playwright import check
            return {"exit": 0, "stdout": b"", "stderr": b"", "timeout": False}
        started.set()
        release.wait(10)
        return {"exit": 0, "stdout": payload, "stderr": b"", "timeout": False}

    probe = threading.Thread(
        target=lambda: results.append(site_checkout.run_probe(cfg, "stand", "Москва", runner=runner)))
    probe.start()
    assert started.wait(5)
    second = site_checkout.run_probe(cfg, "stand", "Москва", runner=runner)
    assert second == {"ok": False, "error": "probe-busy"}
    release.set()
    probe.join(10)
    assert results and results[0]["ok"] is True  # the in-flight probe finished normally


def test_given_submit_action_body_when_classified_then_submit_everywhere_but_module():
    # opus #3: a saveOrder submit in the body (soa-action OR action) is
    # blocked on ANY endpoint except the module calculations; before, any
    # non-order address with that body was let through.
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/local/tools/checkout-step.php",
        "action=saveOrderAjax&sessid=abc") == "submit"
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/catalog/ajax-step.php",
        "sessid=abc&soa-action=saveOrderAjax") == "submit"
    # the module exception stands: it serializes the whole order form into
    # its own price/widget calculations
    assert site_checkout_probe.classify_request(
        "https://stand.example.invalid/bitrix/tools/twinpx.yadelivery/ajax.php",
        "action=saveOrderAjax&delivery_id=3") is None


class FakeRequest:
    def __init__(self, url, post_data=None, post_data_buffer=None, method="POST"):
        self.url = url
        self.post_data = post_data
        self.post_data_buffer = post_data_buffer
        self.method = method


class FakeRoute:
    def __init__(self, request):
        self.request = request
        self.aborted = False
        self.continued = False

    def abort(self):
        self.aborted = True

    def continue_(self):
        self.continued = True


MULTIPART_SUBMIT = (b"--BOUNDARY\r\n"
                    b"Content-Disposition: form-data; name=\"soa-action\"\r\n\r\n"
                    b"saveOrderAjax\r\n"
                    b"--BOUNDARY--\r\n")


def test_given_multipart_save_when_guard_routes_then_aborted_and_counted():
    # opus #3: a multipart submit never appears as post_data (not valid
    # UTF-8); the guard reads the raw buffer, and the group still dies.
    route = FakeRoute(FakeRequest("https://stand.example.invalid/order/", None, MULTIPART_SUBMIT))
    counters = {"submit": 0, "analytics": 0, "module_ajax": 0}
    site_checkout_probe.guard_route(route, counters)
    assert route.aborted and not route.continued and counters["submit"] == 1


def test_given_module_ajax_when_guard_routes_then_continued_and_counted():
    route = FakeRoute(FakeRequest(
        "https://stand.example.invalid/bitrix/tools/twinpx.yadelivery/ajax.php", TWINPX_BODY))
    counters = {"submit": 0, "analytics": 0, "module_ajax": 0}
    site_checkout_probe.guard_route(route, counters)
    assert route.continued and not route.aborted and counters["module_ajax"] == 1


def test_given_unreadable_post_to_order_when_guard_routes_then_blocked():
    # the main condition of the task: a request to the checkout address whose
    # body cannot be read at all is blocked — the probe never provokes an order.
    route = FakeRoute(FakeRequest("https://stand.example.invalid/order/",
                                  post_data=None, post_data_buffer=None, method="POST"))
    counters = {"submit": 0, "analytics": 0, "module_ajax": 0}
    site_checkout_probe.guard_route(route, counters)
    assert route.aborted and counters["submit"] == 1
    # a GET navigation to the same page still passes (no body to inspect)
    get_route = FakeRoute(FakeRequest("https://stand.example.invalid/order/",
                                      post_data=None, post_data_buffer=None, method="GET"))
    site_checkout_probe.guard_route(get_route, counters)
    assert get_route.continued and not get_route.aborted


def test_given_body_playwright_cannot_decode_when_guard_routes_then_order_blocked():
    class Strict(FakeRequest):
        @property
        def post_data(self):  # Playwright decodes the body strictly and raises
            return self.post_data_buffer.decode()

        @post_data.setter
        def post_data(self, _value):
            pass

    body = (b'--x\r\nContent-Disposition: form-data; name="soa-action"\r\n\r\nsaveOrderAjax\r\n'
            b'--x\r\nContent-Disposition: form-data; name="f"; filename="a"\r\n\r\n\xff\xfe\r\n--x--')
    route = FakeRoute(Strict("https://stand.example.invalid/other.php", post_data_buffer=body))
    counters = {"submit": 0, "analytics": 0, "module_ajax": 0}
    site_checkout_probe.guard_route(route, counters)
    assert route.aborted and counters["submit"] == 1


def test_given_neutralize_js_when_inspected_then_both_save_guards_present():
    # opus #4: the second guard mutes the new template's controls too and
    # overrides clickOrderSaveAction and sendRequest('saveOrderAjax'); the
    # refresh/recalculate actions must keep flowing through sendRequest.
    js = site_checkout_probe.NEUTRALIZE_SUBMIT_JS
    for needle in ('#bx-soa-place-order', 'button[type="submit"]',
                   "[data-save-button]", "#bx-soa-orderSave a",
                   "clickOrderSaveAction", "saveOrder"):
        assert needle in js, needle
    assert "saveorderajax" in js.lower()
    assert "refresh" not in js.lower() and "recalculate" not in js.lower()


def test_given_unchecked_row_when_composed_then_field_kept():
    # opus #5: «зонд не успел/не смог проверить» is its own field, so the
    # model never reads it as «сайт не показал».
    payload = json.loads(json.dumps(GOOD_PAYLOAD))
    payload["deliveries"][2]["unchecked"] = True
    result = site_checkout.compose("stand", "Москва", payload)
    assert result is not None
    assert result["deliveries"][2]["unchecked"] is True
    assert result["deliveries"][0]["unchecked"] is False


def test_given_deadline_passed_when_row_read_then_unchecked_marker():
    page = FakePage()
    out = site_checkout_probe.select_and_read(page, "3", time.monotonic() - 1.0, None)
    assert out[4] is True  # (price, error, note, banner_after, unchecked)
    assert out[0] is None and out[1] is None and out[2] is None


def test_given_row_read_exception_when_collected_then_unchecked_row(monkeypatch):
    def boom(page, value, deadline, last_banner=None):
        raise RuntimeError("page gone")

    monkeypatch.setattr(site_checkout_probe, "select_and_read", boom)
    services = [{"value": "3", "title": "СДЭК", "label": "СДЭК"}]
    rows, _banner = site_checkout_probe._read_rows(FakePage(), services,
                                                   time.monotonic() + 5.0, None)
    assert rows == [{"name": "СДЭК", "price": None, "error": None, "note": None,
                     "unchecked": True}]


class Clock:
    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr(site_checkout_probe.time, "monotonic", lambda: self.now)


def test_given_slow_scroll_when_click_follows_then_it_gets_only_what_is_left(monkeypatch):
    clock = Clock(monkeypatch)
    seen = {}

    class Page:
        first = property(lambda self: self)

        def set_default_timeout(self, ms):
            self.ms = ms

        def locator(self, *_args, **_kwargs):
            return self

        def count(self):
            return 1

        def scroll_into_view_if_needed(self):
            clock.now += 4

        def click(self):
            seen["click"] = self.ms

        def wait_for_selector(self, *_args, **kwargs):
            seen["wait"] = kwargs["timeout"]

    assert site_checkout_probe.add_to_cart(Page(), clock.now + 6) is True
    assert seen == {"click": 2000, "wait": 2000}


def test_given_slow_field_when_city_is_typed_then_each_step_gets_only_what_is_left(monkeypatch):
    clock = Clock(monkeypatch)
    limits = []

    class Page:
        first = property(lambda self: self)

        def set_default_timeout(self, ms):
            self.ms = ms

        def locator(self, *_args, **_kwargs):
            return self

        def count(self):
            return 1

        def _step(self, *_args, **_kwargs):
            limits.append(self.ms)
            clock.now += 1

        scroll_into_view_if_needed = click = fill = type = _step

        def wait_for(self, **kwargs):
            limits.append(kwargs["timeout"])

        def wait_for_timeout(self, _ms):
            pass

        def evaluate(self, *_args):
            return True

        def input_value(self):
            return "Москва"

    assert site_checkout_probe.set_city(Page(), "Москва", clock.now + 6) is True
    assert limits == [6000, 5000, 4000, 3000, 2000, 2000]


@pytest.mark.parametrize("checked,refreshed,drawn_after,step,unchecked", [
    (False, False, None, 1, True),  # the recalculation never came
    (False, True, None, 1, True),   # only its headers came, the rows were never drawn anew
    (False, True, 2, 60, True),     # the time ran out before the row was drawn
    (False, True, 5, 1, False),     # drawn late, still no price: the site's own answer
    (True, False, None, 1, False),  # already selected: no refresh to wait for
])
def test_given_no_price_when_row_read_then_unchecked_only_if_unfinished(
        monkeypatch, checked, refreshed, drawn_after, step, unchecked):
    clock = Clock(monkeypatch)
    start = clock.now
    probe = site_checkout_probe

    class Page:
        def expect_response(self, *_args, **_kwargs):
            page = self

            class Waiting:
                def __enter__(self):
                    return page

                def __exit__(self, *_exc):
                    if not refreshed:
                        raise TimeoutError
            return Waiting()

        def evaluate(self, *_args):
            return None

    monkeypatch.setattr(probe, "_expand_delivery", lambda *_: None)
    monkeypatch.setattr(probe, "_settle", lambda *_: setattr(clock, "now", clock.now + step))
    monkeypatch.setattr(probe, "_mark_rows", lambda *_: True)
    monkeypatch.setattr(probe, "_rows_replaced",
                        lambda *_: drawn_after is not None and clock.now >= start + drawn_after)
    monkeypatch.setattr(probe, "_row_is_checked", lambda *_: checked or probe._rows_replaced())  # the redraw selects it
    monkeypatch.setattr(probe, "_row_text", lambda *_: "СДЭК")
    monkeypatch.setattr(probe, "_row_has_pickup_chooser", lambda *_: False)
    row = probe.select_and_read(Page(), "3", clock.now + 30)
    assert row == (None, None, None, None, unchecked)


def test_given_old_price_and_no_recalculation_when_row_read_then_unchecked(monkeypatch):
    probe = site_checkout_probe

    class Page:
        def expect_response(self, *_args, **_kwargs):
            raise TimeoutError

        def evaluate(self, *_args):
            return None

    monkeypatch.setattr(probe, "_expand_delivery", lambda *_: None)
    monkeypatch.setattr(probe, "_row_is_checked", lambda *_: False)
    monkeypatch.setattr(probe, "_mark_rows", lambda *_: True)
    monkeypatch.setattr(probe, "_row_text", lambda *_: "СДЭК 450 ₽")
    assert probe.select_and_read(Page(), "3", time.monotonic() + 30) == (None, None, None, None, True)


@pytest.mark.parametrize("text", ["Почта 450 ₽", ""], ids=["selection dropped", "service gone"])
@pytest.mark.parametrize("before", [True, False])
def test_given_service_lost_in_redraw_when_row_read_then_unchecked(monkeypatch, text, before):
    """The list was drawn anew without this service selected: no price, and no «сайт не показал»."""
    probe = site_checkout_probe
    asked = []

    class Page:
        def expect_response(self, *_args, **_kwargs):
            return contextlib.nullcontext()

        def evaluate(self, *_args):
            return None

    def checked(*_args):
        asked.append(1)
        return before and len(asked) == 1

    monkeypatch.setattr(probe, "_expand_delivery", lambda *_: None)
    monkeypatch.setattr(probe, "_settle", lambda *_: None)
    monkeypatch.setattr(probe, "_mark_rows", lambda *_: True)
    monkeypatch.setattr(probe, "_rows_replaced", lambda *_: True)
    monkeypatch.setattr(probe, "_row_is_checked", checked)
    monkeypatch.setattr(probe, "_row_text", lambda *_: text if asked[1:] else "Почта")
    monkeypatch.setattr(probe, "_row_has_pickup_chooser", lambda *_: False)
    assert probe.select_and_read(Page(), "3", time.monotonic() + 30) == (None, None, None, None, True)


def test_given_time_ran_out_when_probe_ends_then_error_says_so(monkeypatch):
    _install_fake_playwright(monkeypatch)
    monkeypatch.setattr(site_checkout_probe, "FLOW_BUDGET_S", 0.0)
    result = site_checkout_probe.run("https://stand.example.invalid", "/catalog/x/", "Москва")
    assert result["page_error"].startswith("проверка не уложилась в срок")


def test_given_cart_not_added_when_probe_runs_then_honest_error_without_order_page(monkeypatch):
    # opus #6: a cart that never took the product is an immediate honest
    # error — no /order/ navigation, no 25 s wait for a form that cannot open.
    fake = _install_fake_playwright(monkeypatch)
    result = site_checkout_probe.run("https://stand.example.invalid", "/catalog/x/", "Москва")
    assert result["ok"] is False and result["deliveries"] == []
    assert result["page_error"] == "товар не добавился в корзину"
    assert fake.page.gotos == ["https://stand.example.invalid/catalog/x/",
                               "https://stand.example.invalid/basket/"]
    assert result["cleanup"] is True


def test_given_site_intake_prompt_when_read_then_probe_rules_taught():
    # opus #5/#7: the price-null rule, the unchecked rule and the Bash
    # timeout that covers the client's 180 s wait. Wrapping is normalized,
    # so the asserts hold however the file is line-wrapped.
    text = re.sub(r"\s+", " ", (PROMPT_DIR / "site-intake.md").read_text(encoding="utf-8"))
    assert "цену сайт не показал" in text
    assert "не успел проверить" in text and "unchecked" in text
    assert "180" in text and "таймаут" in text.lower()
    # reconciliation: Bash 180 s (the prompt) ≥ the client wait ≥ the
    # listener's worst case (import check + the probe timeout)
    from tools.hh import hh_ops
    assert hh_ops.SITE_CHECKOUT_CLIENT_TIMEOUT_S == 180.0
    assert 180.0 >= site_checkout.IMPORT_CHECK_TIMEOUT_S + TEST_CFG["timeout_s"]
