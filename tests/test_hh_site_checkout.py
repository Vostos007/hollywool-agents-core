"""site-checkout: the read-only checkout probe op (task hh-probe).

The model can only name a site alias and a city from the routes.toml
allowlist; the probe itself runs listener-side (never ssh, never a URL
from the model), never places an order and is capped per day. These tests
open no site: the handler runs against an injected fake runner and
the probe script is exercised on its pure helpers and on local page templates.
"""
import importlib.util
import json
import os
import pwd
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
        {"name": "СДЭК", "price": "1 234 ₽", "error": "Не удалось рассчитать стоимость", "note": None},
        {"name": "Почта России", "price": "450 ₽", "error": None, "note": None},
        {"name": "Яндекс Доставка", "price": None, "error": None, "note": "нужен выбор пункта"},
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
    assert result["deliveries"][1] == {"name": "Почта России", "price": "450 ₽", "error": None, "note": None}
    assert result["deliveries"][2] == {"name": "Яндекс Доставка", "price": None,
                                       "error": None, "note": "нужен выбор пункта"}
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
                              "price": "1 " * 40 + "₽", "error": "х" * 500, "note": None}]
    result = site_checkout.compose("stand", "Москва", payload)
    assert result["deliveries"][0]["name"].startswith("А Б") and len(result["deliveries"][0]["name"]) <= 60
    assert len(result["deliveries"][0]["price"]) <= 40
    assert len(result["deliveries"][0]["error"]) <= 200


def test_given_customer_data_when_composed_then_masked():
    payload = dict(GOOD_PAYLOAD)
    payload["deliveries"] = [{"name": "СДЭК звоните +7 999 123-45-67",
                              "price": None, "error": "писать на mail@example.com", "note": None}]
    result = site_checkout.compose("stand", "Москва", payload)
    assert "999" not in result["deliveries"][0]["name"]
    assert "@" not in result["deliveries"][0]["error"]


@pytest.mark.parametrize("mutate", [
    lambda p: p.update(extra=1),
    lambda p: p.pop("cleanup"),
    lambda p: p.update(ok="yes"),
    lambda p: p.update(deliveries=[{"name": "x", "price": None}]),
    lambda p: p.update(deliveries=[dict(p["deliveries"][0], name=None)]),
    lambda p: p.update(deliveries=[{"name": "", "price": None, "error": None, "note": None}]),
    lambda p: p.update(deliveries=[{"name": "x", "price": 1, "error": None}]),
    lambda p: p.update(deliveries=[dict(p["deliveries"][0], note=5)]),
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


# --- 8. the product card templates, in a real browser ------------------------------

_BROWSERS = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache" / "ms-playwright"  # conftest moves HOME
_HAS_BROWSER = importlib.util.find_spec("playwright") is not None and any(_BROWSERS.glob("chromium*"))
_BAR = "<button class='hw-choice__go' data-act='{act}' onclick=\"{js}\">x</button>"
_CLICK = "window.added = this.dataset.act"
_ADDS = _CLICK + "; setTimeout(() => this.dataset.act = 'basket', 200)"
_LATE_BAR = ("<a data-hw-swatch>s</a><script>setTimeout(() => document.body.insertAdjacentHTML('beforeend', `"
             + _BAR.format(act="add", js=_ADDS) + "`), 300)</script>")
_TURNS_BY_ITSELF = (_BAR.format(act="add", js=_CLICK).replace("<button", "<button disabled")
                    + "<script>setTimeout(() => { const b = document.querySelector('button');"
                      " b.dataset.act = 'basket'; b.disabled = false }, 500)</script>")
_SHADES = ("<a data-hw-swatch data-stock='1' onclick=\"document.querySelector('.hw-d332-add').hidden = false\">s</a>"
           "<button class='hw-d332-add' hidden onclick=\"window.added = 'shade'; this.textContent = 'В корзине'\">"
           "Добавить</button>")


@pytest.mark.skipif(not _HAS_BROWSER, reason="playwright with chromium is not installed")
@pytest.mark.parametrize("html,added,clicked", [
    (_BAR.format(act="add", js=_ADDS), True, "add"),
    (_BAR.format(act="add", js=_CLICK), False, "add"),  # the site did not confirm
    (_BAR.format(act="add", js=_CLICK) + _BAR.format(act="basket", js=""), False, "add"),
    (_TURNS_BY_ITSELF, False, None),
    (_LATE_BAR, True, "add"),
    (_SHADES + _BAR.format(act="basket", js=""), True, "shade"),  # another product is in the cart already
], ids=["added", "not-confirmed", "other-in-basket", "turned-by-itself", "bar-after-shades", "shade-picker"])
def test_given_card_template_when_added_then_only_the_clicked_button_confirms(monkeypatch, html, added, clicked):
    from playwright.sync_api import sync_playwright

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(_BROWSERS))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.set_content(html)
            assert site_checkout_probe.add_to_cart(page) is added
            assert page.evaluate("() => window.added ?? null") == clicked
        finally:
            browser.close()
