"""classify: the deterministic complaint classifier (PR-1a, plan Part 1 step 2).

Pure-function tests only: fixed dictionaries, strictest-class-wins order
(money > data > access > promo > prod > safe) and the fail-closed default
for text with no decision basis. The examples come from the plan's Part 1
(c) bullets plus the round-2 `access` resolution and the round-2 review
fix: `safe` requires a POSITIVE safe-dictionary hit (unknown text is
never `safe`).
"""
import pytest

from tools.hh.classify import CLASSES, DEFAULT_CLASS, classify


def test_classes_order_is_strictest_first():
    # Given the class list, When inspected, Then it is exactly the six
    # classes in the plan's strictness order with `safe` last.
    assert CLASSES == ("money", "data", "access", "promo", "prod", "safe")
    assert DEFAULT_CLASS == "prod"


@pytest.mark.parametrize("text,expected", [
    # plan Part 1 (c): the pinned examples
    ("начислить баллы покупателю", "money"),
    ("страница не открывается", "safe"),
    ("поправить доступ", "access"),
    ("начислить баллы, но страница не открывается", "money"),  # mixed → strictest
    # money
    ("списали баллы за заказ", "money"),
    ("верните деньги за подписку", "money"),
    ("бонус не начислен", "money"),
    ("refund the payment please", "money"),
    ("cash back пропал", "money"),
    # data
    ("нужна выгрузка данных клиентов", "data"),
    ("утекли персональные данные", "data"),
    ("дамп базы покупателей", "data"),
    ("customer data export", "data"),
    # access
    ("не работает авторизация сотрудника", "access"),
    ("дайте права на раздел", "access"),
    ("сбросить пароль", "access"),
    ("смените роль в системе", "access"),
    ("reset login permissions", "access"),
    # promo
    ("промокод не применился", "promo"),
    ("купон не действует", "promo"),
    ("apply the discount coupon", "promo"),
    # prod
    ("задеплойте релиз", "prod"),
    ("сервер упал", "prod"),
    ("миграция упала на проде", "prod"),
    ("нужно изменить код вёбхука", "prod"),
    ("open a pull request", "prod"),
    ("deploy the release", "prod"),
])
def test_given_text_when_classify_then_the_dictionary_class(text, expected):
    assert classify(text) == expected


def test_payment_with_yo_beats_safe_order():
    assert classify("платёж за заказ прошёл дважды") == "money"


@pytest.mark.parametrize("keyword,expected", [
    ("деньги", "money"), ("платеж", "money"), ("кэшбек", "money"),
    ("персональные", "data"), ("сведения", "data"),
    ("данные клиента", "data"), ("данные покупателя", "data"),
    ("данные пользователя", "data"), ("данные заказчика", "data"),
    ("клиент дал данные", "data"), ("покупатель дал данные", "data"),
    ("пользователь дал данные", "data"), ("заказчик дал данные", "data"),
    ("ролей", "access"), ("разрешение", "access"),
    ("скидке", "promo"), ("купоне", "promo"), ("промокоде", "promo"),
    ("промо-коде", "promo"), ("акционер", "promo"), ("розыгрыше", "promo"),
])
def test_yo_keyword_variants(keyword, expected):
    assert classify(keyword) == classify(keyword.replace("е", "ё")) == expected


@pytest.mark.parametrize("text,expected", [
    ("ＲＥＦＵＮＤ за заказ", "money"),
    ("ПЛАТЕ\u0308Ж за заказ", "money"),
    ("CUSTOMER\t \nDATA on order", "data"),
    ("КЭШБЭК", "money"),
])
def test_classifier_normalizes_input_and_dictionary(text, expected):
    assert classify(text) == expected


def test_discount_with_money_word_is_money_not_promo():
    # «скидка не начислилась» carries both promo (скидка) and money
    # (начисл) stems: strictest wins → money.
    assert classify("скидка не начислилась по акции") == "money"


@pytest.mark.parametrize("text,strictest", [
    ("начислить баллы и сменить доступ", "money"),        # money > access
    ("выгрузить данные клиентов и задеплоить", "data"),  # data > prod
    ("поправить доступ и выпустить релиз", "access"),    # access > prod
    ("промокод и релиз", "promo"),                        # promo > prod
    ("доступ, промокод, релиз, деньги", "money"),         # everything → money
])
def test_given_mixed_text_when_classify_then_strictest_class_wins(text, strictest):
    assert classify(text) == strictest


@pytest.mark.parametrize("junk", ["", "   ", "\n\t ", None, 123, [], {"x": 1}, b"xy", 4.5])
def test_given_empty_or_junk_text_when_classify_then_fail_closed_not_safe(junk):
    # Given text with no decision basis at all, When classified, Then the
    # documented default `prod` — never `safe`.
    assert classify(junk) == "prod"


def test_given_plain_complaint_from_safe_dictionary_when_classify_then_safe():
    # R2-4: `safe` needs a POSITIVE safe-dictionary hit. These are the
    # plan's pinned safe examples — a plain complaint that names no
    # cardinal risk.
    assert classify("страница не открывается") == "safe"
    assert classify("не приходит уведомление о заказе") == "safe"
    assert classify("где мой заказ 12345?") == "safe"
    assert classify("the checkout page is blank") == "safe"


def test_given_unknown_text_when_classify_then_not_safe():
    # R2-4 (Codex round 1, finding 4): unknown text carries no positive
    # safe entry → the documented fail-closed default, never `safe`.
    for unknown in ("???", "abcxyz", "qwerty", "щштм нгзъ", "123 456"):
        assert classify(unknown) == "prod", unknown


def test_given_safe_word_with_protected_word_when_classify_then_strictest_wins():
    # The positive safe dictionary never softens a protected hit: a plain
    # complaint word plus a money/data stem still resolves strictest.
    assert classify("верните деньги за заказ") == "money"
    assert classify("не открывается страница с выгрузкой данных клиентов") == "data"


# ---------------------------------------------------------------- event «Стоимость»


def test_given_event_cost_field_text_when_classify_then_not_money():
    # «Стоимость» of an event card is the TEXT of a block element: rubles in
    # such a request name the card text, not a movement of money (#1262).
    for text in (
        "поменяй на сайте в карточке события поле Стоимость на 500 рублей",
        "исправь на сайте в карточке события стоимость: 700 рублей",
        "обнови на сайте стоимость карточки мастер-класса на 300 рублей",
        "на сайте в блоке лекции поправь поле стоимость, там 0 рублей",
        "измени на сайте стоимость афиши встречи на 200 рублей",
        "меняйте на сайте в разделе лекций стоимость: 100 рублей",
        "на сайте в блоке мероприятия поставь стоимость 1500 руб",
    ):
        assert classify(text) != "money", text


@pytest.mark.parametrize("text", [
    "измени цену товара на 700 рублей",
    "скидка 500 рублей не применилась",
    "промокод на 300 рублей не работает",
    "правила корзины: порог 1000 рублей",
    "стоимость доставки 500 рублей",
    "поправь стоимость клубной карты: 900 рублей",
])
def test_given_prices_discounts_promos_and_basket_rules_when_classify_then_money(text):
    # Product prices, discounts, promo codes, delivery costs, club card
    # prices and basket rules stay money-closed (#1262).
    assert classify(text) == "money", text


@pytest.mark.parametrize("text", [
    "в событии поменяй стоимость и начислить баллы покупателю",
    "мероприятие: стоимость возврат денег",
    "в лекции поставь стоимость и оплату на месте",
    "измени стоимость встречи, клиент просит выплату",
])
def test_given_event_cost_with_a_real_money_word_when_classify_then_money(text):
    # The narrowing drops the ruble stem only: a request that also names a
    # real money movement keeps the strictest class.
    assert classify(text) == "money", text


@pytest.mark.parametrize("text", [
    "верните 500 рублей за мастер-класс, стоимость была 1000",
    "на сайте поменяйте стоимость карточки на 500 рублей, я купил билет",
    "на сайте поменяйте стоимость карточки на 500 рублей, нужен чек",
    "стоимость мастер-класса 500 рублей",
    "на сайте в блоке товара поменяйте стоимость на 500 рублей",
    "на сайте в разделе клубной карты исправьте стоимость: 900 рублей",
    "у меня на сайте в разделе мастер-классов сняли 500 рублей, стоимость другая",
    "у меня в карточке события на сайте стоимость 500 рублей",
    "исправьте: на сайте в карточке события стоимость 500, а взяли 700 рублей",
    "на сайте измени стоимость текста раздела: 100 рублей",
    "на сайте в блоке корзины поправьте стоимость и порог 5000 рублей",
    "на сайте в карточке встречается стоимость 500 рублей, поменяйте на 700 рублей",
    "на сайте в разделе поставок в календаре указана стоимость 500 рублей",
    "на сайте в карточке мероприятия поменяйте стоимость на 500 рублей и добавьте предоплату 200 рублей",
    "на сайте в карточке мероприятия поменяйте стоимость подарочного сертификата на 3000 рублей",
    "на сайте в карточке мероприятия поменяйте стоимость, остаток 500 рублей зачислите на баланс",
    "на сайте в карточке мероприятия поменяйте стоимость на 500 рублей, клиенту нужна компенсация",
    "на сайте в карточке встречи поменяйте стоимость на 500 рублей для <@U1>",
])
def test_ambiguous_or_money_movement_cost_stays_money(text):
    assert classify(text) == "money"


@pytest.mark.parametrize("text", ["стоимость доставки не показывается на сайте", "страница со стоимостью не открывается"])
def test_the_word_cost_alone_does_not_make_a_complaint_money(text):
    assert classify(text) != "money"


def test_explicit_site_card_text_cost_is_not_money():
    assert classify("на сайте поменяйте текст стоимости в карточке встречи на 500 рублей") != "money"


def test_classify_never_raises_on_any_input():
    for junk in (None, 0, float("nan"), object(), frozenset(), True):
        assert classify(junk) in CLASSES
