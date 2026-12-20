"""The hand-off contains complaint text, never link paths or email addresses."""
import pytest

from tools.hh.complaint import snapshot


@pytest.mark.parametrize(("raw", "expected"), [
    ("<https://example.invalid/order%3Fcomment=demo%20alice%2540example.invalid|заказ>",
     "[ссылка]"),
    ("<https://example.invalid/order%23private>", "[ссылка]"),
    ("<https&#58;//example.invalid/order?recipient=Alice%20Demo#demo|заказ>",
     "[ссылка]"),
    ("https&#x3a;//example.invalid/order?recipient=Alice%20Demo#demo",
     "[ссылка]"),
    ("https%3A%2F%2Fexample.invalid/order?recipient=Alice%20Demo#demo",
     "[ссылка]"),
    ("&lt;https&amp;#x3a;//example.invalid/order#demo|заказ&gt;",
     "[ссылка]"),
    ("https%253A%252F%252Fexample.invalid/order#demo", "[ссылка]"),
    ("//example.invalid/order?recipient=Alice#demo", "[ссылка]"),
    ("www.example.invalid/order#demo", "[ссылка]"),
    ("Кнопка не работает", "Кнопка не работает"),
    ("Сбой в 12:30", "Сбой в 12:30"),
    ("На сайте shop123.example не работает оплата", "На сайте [ссылка] не работает оплата"),
    ("Сайты: 1c-shop.ru x2.example.invalid", "Сайты: [ссылка] [ссылка]"),
    ("Сайт: (123.example),", "Сайт: [ссылка]"),
    ("цена 3.5 тыс, версия 1.2.3", "цена 3.5 тыс, версия 1.2.3"),
    ("Код shop123.example123", "Код shop123.example123"),
    # R15: an IDN (.рф) domain pasted in its ASCII punycode form is still a domain.
    ("Сбой на shop-demo.xn--p1ai", "Сбой на [ссылка]"),
    ("Сбой на xn--80ak6aa92e.xn--p1ai/order", "Сбой на [ссылка]"),
    ("https:%252F%252Fexample.invalid/order", "[ссылка]"),
    ("://example.invalid/order?recipient=Alice#demo", "[ссылка]"),
    ("://example.invalid?recipient=Alice", "[ссылка]"),
    ("://example.invalid#demo", "[ссылка]"),
    ("://example.invalid%2525252541", "[ссылка]"),
    ("Сбой: https://example.invalid/secret%20path%3Fquery=x%23hidden",
     "Сбой: [ссылка]"),
    ("<https://alice:demo@example.invalid/secret|alice%252540example.invalid>",
     "[ссылка]"),
    ("alice%40example.invalid", "[почта скрыта]"),
    ("alice%2540example.invalid", "[почта скрыта]"),
    ("alice%252540example.invalid", "[почта скрыта]"),
    ("Сбой alice%25252540example.invalid", "Сбой [почта скрыта]"),
    ("Сбой alice%2525252540example.invalid", "Сбой [ссылка]"),
    ("Кнопка не работает &amp; форма пуста", "Кнопка не работает [ссылка] форма пуста"),
    ("Почта &lt;mailto:alice@example.invalid|alice@example.invalid&gt;",
     "Почта [ссылка]"),
    ("<https://example.invalid/order|https://example.invalid/order>", "[ссылка]"),
    ("URL:www.example.invalid/order?recipient=Alice%20Demo", "[ссылка]"),
    ("<https://example.invalid/order|См. x.ru/a>", "[ссылка]"),
    ("<https://example.invalid/order%7Cdemo|заказ>", "[ссылка]"),
    ("x.ru/a //example.invalid/p example.invalid www.x", "[ссылка] [ссылка] [ссылка] [ссылка]"),
    ("mailto:alice@example.invalid tel:+79000000000 tel:12345 mailto:",
     "[ссылка] [ссылка] [ссылка] [ссылка]"),
    ("URL%253Awww.example.invalid%252Forder%253Frecipient%253DAlice%2520Demo", "[ссылка]"),
    ("https://example.invalid/order?recipient=Alice&#32;Demo", "[ссылка]"),
    ("Заказ 123456 не открывается в 12:30.", "Заказ 123456 не открывается в 12:30."),
    ("Шаги: пример.рф 收到 طلب ١٢٣٤", "Шаги: [ссылка] 收到 طلب ١٢٣٤"),
    ("Карта: 4111 1111 1111 1111", "Карта: [номер скрыт]"),
    ("Телефон: 8 (900) 000-00-00", "Телефон: …00-00"),
    ("<https://example.invalid/order?recipient=&vert;Alice>", "[ссылка]"),
    ("<https://example.invalid/order?recipient=&#124;Alice>", "[ссылка]"),
    ("<https://example.invalid/order?recipient=&#x7c;Alice>", "[ссылка]"),
    ("<https://example.invalid/order?recipient=%7CAlice>", "[ссылка]"),
    ("<https://example.invalid/order?recipient=&gt;Alice Demo>", "[ссылка]"),
    ("Проверить <@UEXAMPLE> <#CEXAMPLE|секрет> <mailto:alice@example.invalid>.",
     "Проверить [ссылка] [ссылка] [ссылка]."),
    ("Карта=4111 1111 1111 1111", "Карта=[номер скрыт]"),
    ("Карта:4111-1111-1111-1111 не проходит", "Карта:[номер скрыт] не проходит"),
    ("Номер=+7(900) 000-00-00", "Номер=…00-00"),
    ("Номер: 8 900 000 00 00.", "Номер: …00-00."),
    ("Код 123(45)-6.7 не подходит", "Код [номер скрыт] не подходит"),
    ("Код 123+45 67 не подходит", "Код [номер скрыт] не подходит"),
    ("Карта: 4111%201111&#32;1111%201111 не проходит", "Карта: [номер скрыт] не проходит"),
    ("Код 12345678. Проверьте", "Код [номер скрыт]. Проверьте"),
    ("Заказ № 123456 не открывается", "Заказ № 123456 не открывается"),
    ("Форма — пустая, кнопка — серая.", "Форма - пустая, кнопка - серая."),
    ("Карта: ４１１１&#x2009;１１１１%20１１１１%20１１１１", "Карта: [номер скрыт]"),
    ("Код 123–45\u202f67 не подходит", "Код [номер скрыт] не подходит"),
    (("&lt;https://example.invalid|label &gt; 8 (900) 000-00-00 "
      "alice@example.invalid https://example.invalid/demo&gt;"),
     "[ссылка] …00-00 [почта скрыта] [ссылка]"),
])
def test_complaint_snapshot_keeps_only_allowed_text_and_masks_pii(raw, expected):
    assert render(raw) == f"Жалоба: {expected}\n\n".encode()


@pytest.mark.parametrize("separator", ["\u2013", "\u2014", "\u2212", "\u2009", "\u00a0", "\u202f",
                                       "\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"])
@pytest.mark.parametrize(("label", "groups", "masked"), [
    ("Карта", ("4111", "1111", "1111", "1111"), "[номер скрыт]"),
    ("Телефон", ("8", "900", "000", "00", "00"), "…00-00"),
])
def test_snapshot_masks_numbers_with_unicode_separators(separator, label, groups, masked):
    assert render(f"{label}: {separator.join(groups)}") == f"Жалоба: {label}: {masked}\n\n".encode()


def render(raw):
    def replies(channel, thread_ts, *args):
        return [{"ts": thread_ts, "user": "USTAFF1", "text": raw}], None

    return snapshot(replies, channel="CEXAMPLE", thread_ts="10.0", trigger_ts="10.0", bot_user="UBOT")
