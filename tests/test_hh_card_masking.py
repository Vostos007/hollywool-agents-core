"""Pin the two egress boundaries using synthetic card and contact text."""
import html
import re

import pytest
from test_hh_complaint import render
from test_hh_slack_ops import FakeWeb

from tools.hh import pii
from tools.hh.slack_ops import Slack, guard_outgoing


class ProposalWeb(FakeWeb):
    def chat_postMessage(self, **kwargs):
        self._maybe_fail("chat.postMessage", **kwargs)
        return {"ts": self.reply_ts}

    def chat_update(self, **kwargs):
        self._maybe_fail("chat.update", **kwargs)


@pytest.mark.parametrize("egress", ["post_thread", "post_proposal", "update_proposal", "snapshot"])
@pytest.mark.parametrize("separator", [
    "\u2013", "\u2014", "\u2212", "\n", "\r\n", "\t", "\u00a0", "\u2009", "\u202f",
    "\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", ". -\n .",
    "\u2028", "\u2029", "\u0085", "\0", "\x1b", "\x7f", "/",
])
def test_card_redacted_in_text_and_blocks(egress, separator):
    card = separator.join(("4111", "1111", "1111", "1111"))
    raw = f"Подробности\nКарта: {card}\nКнопка не работает"
    expected = "Подробности\nКарта: [номер скрыт]\nКнопка не работает"
    assert_egress(egress, raw, expected)


@pytest.mark.parametrize("egress", ["post_thread", "post_proposal", "update_proposal", "snapshot"])
@pytest.mark.parametrize(("raw", "slack_text", "snapshot_text"), [
    ("4111 1111 1111 1111\n12/28 123", "[номер скрыт]\n12/28 123", "[номер скрыт]\n[ссылка] 123"),
    ("41111111111111112028", "[номер скрыт]2028", "[номер скрыт]2028"),
    ("4111 1111 1111 1111 12/28 123 98765", "[номер скрыт] 12/28 123 98765",
     "[номер скрыт] [ссылка] [номер скрыт]"),
    ("4111 1111 1111 1111\n12/28 123 98765", "[номер скрыт]\n12/28 123 98765",
     "[номер скрыт]\n[ссылка] [номер скрыт]"),
    ("99004111111111111111", "9900[номер скрыт]", "9900[номер скрыт]"),
    ("3782 822463 10005", "[номер скрыт]", "[номер скрыт]"),
    ("4000 0000 0000 0000 006", "[номер скрыт]", "[номер скрыт]"),
    # R13 excludes interior windows; the snapshot still masks the whole digit run.
    ("999941111111111111112028", "999941111111111111112028", "[номер скрыт]"),
], ids=["next-line-expiry", "contiguous-suffix", "same-line-order", "next-line-order",
        "contiguous-prefix", "amex-groups", "19-digit-groups", "interior-window"])
def test_card_candidates_preserve_adjacent_digits_in_slack(egress, raw, slack_text, snapshot_text):
    assert_egress(egress, raw, snapshot_text if egress == "snapshot" else slack_text)


@pytest.mark.parametrize("egress", ["post_thread", "post_proposal", "update_proposal"])
@pytest.mark.parametrize("raw", [
    "+7 912 345-67-89\n2026-11-23",
    "4601234567893\n4601234567893",
    "+7 (900) 000-00-00 2026-11-23",
    "8 900 000 00 00\n123456",
    "+79000000000 123456",
    "41 1111 1111 111111",   # Luhn passes only by using a two-digit group.
    "4111111 1111 11111",    # Luhn passes only by using a seven-digit group.
    "41111111111111119",     # A 17-digit group must pass as a whole.
    "+7 495 000-0000\n123457",  # Luhn passes across the landline and order.
    "+7 900 000-00-00 234567",
    "41111 111 1111 1111",   # Luhn passes with these non-card layouts.
    "4111 111111 111111",
], ids=["phone-date", "ean-lines", "parenthesized-phone", "local-phone-order",
        "contiguous-phone-order", "short-group", "long-group", "invalid-whole-group",
        "landline-order", "mobile-order", "nonstandard-three", "nonstandard-six"])
def test_slack_keeps_non_candidates_visible(egress, raw):
    assert_egress(egress, raw, raw)


def test_guard_outgoing_keeps_landline_and_next_line_order():
    text = "+7 495 000-0000\n123457"
    assert guard_outgoing(text) == text


def assert_egress(egress, raw, expected):
    if egress == "snapshot":
        assert render(raw) == f"Жалоба: {expected}\n\n".encode()
        return

    web = ProposalWeb()
    args = ("CEXAMPLE", "10.0", raw)
    if egress == "post_proposal":
        args += ("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",)
    getattr(Slack(web), egress)(*args)
    [(_, payload)] = web.calls
    assert payload["text"] == expected
    if egress != "post_thread":
        assert payload["blocks"][0]["text"]["text"] == expected


@pytest.mark.parametrize(("raw", "expected"), [
    ("Заказ: 4111111111111112\nТелефон: +7 (900) 000-00-00",
     "Заказ: 4111111111111112\nТелефон: +7 (900) 000-00-00"),
    ("До № ⑩\nКарта: ４１１１‐１１１１−１１１１.１１１１\nПосле — без изменений",
     "До № ⑩\nКарта: [номер скрыт]\nПосле — без изменений"),
    ("Карта: ٤١١١-١١١١-١١١١-١١١١", "Карта: [номер скрыт]"),
    ("Карты: 411111111111111½" + "0" * 14 + "6", "Карты: [номер скрыт]"),
    # R12: the valid 13-digit Luhn example is no longer treated as a card.
    ("Номера: 4222222222222 и 4000000000000000006.",
     "Номера: 4222222222222 и [номер скрыт]."),
    ("Штрихкод 4601234567893, телефон +7 900 000-00-00, заказ 7000000000000005",
     "Штрихкод 4601234567893, телефон +7 900 000-00-00, заказ 7000000000000005"),
    ("300000000000007 60000000000000004 500000000000000009",
     "[номер скрыт] [номер скрыт] [номер скрыт]"),
    ("41111111111111119876", "[номер скрыт]6"),
    ("2" * 22, "[номер скрыт]"),
    ("Карты: 4111111111111111 4111111111111111", "Карты: [номер скрыт] [номер скрыт]"),
    ("4111111111111111" * 2, "[номер скрыт]" * 2),
    ("44111111111111111228123", "[номер скрыт]8123"),
    ("Не PAN: 400000000002 и 40000000000000000002",
     "Не PAN: 400000000002 и 40000000000000000002"),
])
def test_slack_masks_only_luhn_valid_card_spans(raw, expected):
    web = FakeWeb()
    Slack(web).post_thread("CEXAMPLE", "10.0", raw)
    assert web.calls[-1][1]["text"] == expected


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\t"])
def test_snapshot_also_masks_non_card_digit_runs_across_whitespace(separator):
    raw = separator.join(("Код: 123", "45", "67"))
    assert render(raw) == "Жалоба: Код: [номер скрыт]\n\n".encode()


@pytest.mark.parametrize("text", [
    "Встреча 28.12.2026 в 19:00, 1 500 ₽", "2026-12-28 19:00:00", "28.12.2026 19:00 - 21:00",
    "Цены 1 500 ₽ / 2 500 ₽ / 3 500 руб.", "Размеры 36 38 40 42 44 46", "Размеры 36/38/40/42/44/46", "Размеры 36 38 40 42 44 46.",
    "В наличии размеры: 36 38 40 42 44 46",
    "от 1 500 рублей", "1 500 руб.", "10 500/12 500/14 500 ₽",
    "10 500 – 12 500 ₽", "28.12.2026 – 30.12.2026, 19:00-21:00", "28.12.2026 19:00:00",
])
def test_shop_text_keeps_dates_prices_and_sizes(text):
    assert pii.mask_shop_text(text) == text


@pytest.mark.parametrize("text", [
    "4111 1111 1111 1111", "06 12 34 56 78", "06.12.34.56.78", "+49 151 23456789", "+7 916 123-45-67",
    "8 (916) 123 45 67 ₽", "anna28.12.2026@example.org", "anna＠example.org", ("token" "=28.12.2026abcdef19:00"),
    "90 91 92 93 94", "Телефон: 90 91 92 93 94", "1 500 рублей89161234567", "1 500 рублей_4111111111111111",
    "4111/1111/1111/1111 рубашка", "4111/1111/1111/1111 ₽", "06.12.2026 78 90", "06.12.2026 (78) 90", "06.12.2026-7890", "19:00 06.12.2026 7",
    "+49 (30)    12 14 16 18", "+49 (30) / - .. 12 14 16 18.", "+49 30 2020-12-34", "+49 30 2020-12-14", "+49 30 20.12.2026", "+7 916 12:34 567", "8 916 123 4567 ₽",
])
def test_shop_text_still_hides_contacts_and_secrets(text):
    for around in ("{}", "28.12.2026 {}, 19:00", "1 500 ₽, {}"):
        assert text not in pii.mask_shop_text(around.format(text))


@pytest.mark.parametrize("price", ["900-1200 ₽", "500–1500 ₽", "1 500 ₽", "10 500 / 12 500 ₽"])
@pytest.mark.parametrize("phone", ["+7 (916) 123-45-67", "8 916 123-45-67", "89161234567"])
def test_an_ordinary_price_after_a_whole_phone_stays(phone, price):
    assert pii.mask_shop_text(f"{phone} {price}") == f"…45-67 {price}"


@pytest.mark.parametrize("phone", ["+7 (49624) 2-12-34", "8 (49624) 21234", "8(49624)2-12-34", "+7 (49624) 212-34",
                                   "+7 (4962) 12-12-34", "+7 (4962) 121-234", "+7 4962 121-234", "8 4962 121-234",
                                   "8 49624 2-12-34"])
def test_a_date_and_a_price_after_a_small_town_phone_stay(phone):
    shown = pii.mask_shop_text(f"{phone} 28.12.2026 19:00 1 500 ₽")
    assert shown.endswith(" 28.12.2026 19:00 1 500 ₽")
    assert "4962" not in shown


@pytest.mark.parametrize("order", ["912345", "495123", "8123456", "77810875", "123", "912-34-56"])
@pytest.mark.parametrize("phone", ["+7 (916) 123-45-67", "8 (916) 123-45-67", "(916) 1234567", "+7 (916) 123 45 67",
                                   "+7 (916) 123–45–67", "+7 916 123—45—67", "8 916 123/45/67", "8 916 - 123 - 45 - 67",
                                   "8 916 123-4567", "+7 916 123–4567",
                                   "8916 123-4567", "8916 12345-67", "8916 123–45-67", "8 916. 123-4567", "8 [916] 123-4567",
                                   "8 916: 123-4567", "+7 916 − 123-4567"])
@pytest.mark.parametrize("after", [" ₽", " р.", " 1 500 ₽"])
def test_a_phone_after_an_order_number_is_not_a_price(order, phone, after):
    """The order number and the start of the phone count ten digits together (#1336)."""
    shown = re.sub(r"\D", "", pii.mask_shop_text(f"Заказ {order} {phone}{after}"))
    assert "1234567" not in shown


@pytest.mark.parametrize("text", [
    "Телефон +7&nbsp;(916)&nbsp;123-45-67", "+7&amp;nbsp;916&amp;nbsp;123-45-67", "+7 9<b>16</b> 123-45-67",
    '<a href="tel:+79161234567">Звоните</a>', "<td>+7 916</td><td>123-45-67</td>", "8 916 123&shy;45&#8203;67",
    "anna&#64;example.org", "anna<b>@example.org</b>", '<a href="mailto:anna@example.org">Анна</a>',
    "+7 916 <b>123</b> 45 67, почта anna<b>@example.org</b>", "anna<b>@example.org</b>, 4111 <i>1111</i> 1111 1111",
    "anna@example.org, +7 9<b>16</b> 123-45-67", "+7 916 123-45-67, anna<b>@example.org</b>",
    "4111&nbsp;1111<br>1111&nbsp;1111", "&#43;&#55; 916 123 45 67",
])
def test_contacts_in_html_are_hidden(text):
    shown = html.unescape(html.unescape(pii.mask_shop_html("<p>Встреча 28.12.2026,</p>" + text)))
    words = "".join(char for char in re.sub("<[^<>]*>", "", shown) if char.isalnum() or char == "@")
    assert not any(part in words for part in ("916123", "9161234567", "anna@", "41111111"))
    assert "79161234567" not in shown and "anna@" not in shown and "28.12.2026" in shown


@pytest.mark.parametrize(("text", "words"), [
    ("<p>Встреча&nbsp;28.12.2026 в&nbsp;19:00, 1&nbsp;500&nbsp;₽</p>", "Встреча 28.12.2026 в 19:00, 1 500 ₽"),
    ("<table><tr><td>28.12.2026</td><td>19:00</td></tr></table>", "28.12.2026 19:00"),
    ("<span>10:00</span><span>28.12.2026</span><span>19:00</span>", "10:00 28.12.2026 19:00"),
    ('<a href="/hollyclub/">Клуб &laquo;Холли&raquo;</a>', "Клуб «Холли»"), ("Вя&shy;жем вместе", "Вяжем вместе"),
    ("<li>Размеры 36 38 40 42 44 46</li>", "Размеры 36 38 40 42 44 46"), ("Пряжа 100 г < 200 м", "Пряжа 100 г < 200 м"), ("Скидка 10%, 100% хлопок", "Скидка 10%, 100% хлопок"),
    ("28.12.2026 19:00<br>1 500,00 ₽", "28.12.2026 19:00 1 500,00 ₽"),
    ("28.12.26 19.00-21.00 1500 р. 12+", "28.12.26 19.00-21.00 1500 р. 12+"),
    ("28 декабря 2026 19:00<br>1 500 ₽", "28 декабря 2026 19:00 1 500 ₽"),
    ("<p>Звонить +7 916 123-45-67</p><p>19:00–21:00</p>", "Звонить …45-67 19:00–21:00"),
    ("Состав 50%25%25% +7 916 123-45-67", "Состав 50%25%25% …45-67"),
    ("<p>+7 916 123 45 67</p><p>12 мест</p>", "…45-67 12 мест"),
    ("от 850,00–1 200,00 ₽, 28.12.2026 50–100 ₽", "от 850,00–1 200,00 ₽, 28.12.2026 50–100 ₽"),
    ("<p>Состав: 50%25%25%</p>", "Состав: 50%25%25%"), ("шерсть 50%50% акрил", "шерсть 50%50% акрил"),
    ("<p>28.12.2026</p><p>19:00-21:00</p><p>1 500 ₽</p>", "28.12.2026 19:00-21:00 1 500 ₽"),
    ("<td>28–30.12.2026</td><td>19:00 – 21:00</td><td>12 мест</td>", "28–30.12.2026 19:00 – 21:00 12 мест"),
    ("28.12.2026 - 30.12.2026 100 г 200 м 1 500 ₽", "28.12.2026 - 30.12.2026 100 г 200 м 1 500 ₽"),
    ("28.12.2026 19:00 1 500 ₽", "28.12.2026 19:00 1 500 ₽"),
])
def test_html_without_contacts_gives_its_words(text, words):
    assert pii.mask_shop_html(text).strip() == words


@pytest.mark.parametrize("text", [
    "anna&copy@example.org", "anna@<br>example.org", "anna<br>@example<br>.org", "anna<b>@exa</b>mple.org",
    "Ключ<b>sk-abcdefghijkl</b>, почта anna@example.org", "sk-abcd<b>efghijkl</b>, anna<b>@example.org</b>",
    "+7 9<b><i><u><s><em>\n\n      </em></s></u></i></b>16 123 45 67",
    'Клуб <a title="1 > 0" href="https://example.org/invite/abcDEF',  # the server cuts a long text anywhere
    "<p>token=<br>abcdefghijkl</p>", "sk-abcd\u200befghijkl",
    "anna@exam\u00adple.org", "anna\u200b@example.org", "<p>token=x<wbr>abcdefghijklmnop</p>", "<p>token=x<wbr>abcd<b>efgh</b>, anna<i>@example</i>.org</p>",
    '<a title="Цена &gt; 100" href="https://example.org/invite/abcDEF">Клуб</a>',
    '&lt;a title="1 &amp;gt; 0" href="https://example.org/invite/abcDEF"&gt;Клуб&lt;/a&gt;', "<!-- anna@example.org -->",
    "<span>Ключ</span><code>sk-abcd<wbr>efghijkl</code>", "Ключ<br>sk-abcd<br>efghijkl", "Ключ\u200bsk-abcdefghijkl",
    "anna%40example.org.jpg", "exa.abcd+<br>shop@mail.example", "exa<br>abcd@mail.example",
    "<code>sk-abcd<wbr>\nefghijklmnopqrstuvwx</code>", "<p>sk-abcd </p>\r\n<p> efghijkl</p>", "token= <b>abcdefgh</b>",
    "Bearer <b>abcd</b>efghijkl", "<p>Bearer </p><p>abcd<wbr>efghijkl</p>", "Bearer<br>abcd<b>efghijkl</b>", "Bearer:<br>\nabcdefgh", "Bearer: abcdefgh", "<p>Bearer : <b>abcd</b>efgh</p>", "bearer=abcdefgh",
    "exa.abcd\n+shop@mail.example", "sk-abcd\r\n5678efghijkl", "50%25%25% exa%40mail.example", "exa%4<wbr>0mail.example", "sk%2<b>D</b>abcdefghijkl",
    "8 916–123–4567 р.", "8 916/123/4567 р", "495 916-45-67 р.", "812 916-45-67 ₽", "800 916-45-67 руб", "8 916-123.45-67 ₽", "916 123.45-67 р", "495-916-4567 ₽", "812/9164/567 р.", "09.16.12.20 21.25", "Телефон 09.16.12 20.21.", "09.16.12–20.21", "(09) 16 – 12 — 20/21", "09.16.12<br>20.21", "Телефон.09.16.12 20.21, до 19:00", "28.12.2026 09.16.20.21 25",
    '<a href="tel:0916122021">09.16.12 20.21</a>', "09.12.20 21.25 916 123 45 67", "8 916 – 123 456 – 7 ₽", "/invite?to=Anna%20%3Cexa%40mail.example%3E", "Authorization%3A Basic abcdefgh", "me@mail.example<br>+<b>exa</b>shop@mail.example", "Cookie%253A sid=1 abcdefgh", "bearer%3A abcdefgh", 'token=&lt;span class="code"&gt;abcdefghijkl&lt;/span&gt;',
    'Bearer &amp;lt;a href="/x/exa"&amp;gt;abcdefgh&amp;lt;/a&amp;gt;', "Bearer%20 abcdefgh", "Authorization%EF%BC%9A Basic abcdefgh",
    "Author%C2%ADization%3A Basic abcdefgh", "Cookie%E2%80%8B: sid=1 abcdefgh", "Ключ<b>Authorization%3A Basic abcdefgh</b>",
    "Ключ\u200bCookie%3A sid=1 abcdefgh",
    "%D0%A4%FFtoken%3D%22 abcd%40mail.example", "/x?a=%253Cexa%2540mail.example%253E", "89 161–234 567 руб.",
    "19:00-21:00 916 123 45 67", "+7 916 123 45 67 мест", "28-30.12.2026 8 916 123 45 67 г", "https://shop.ru/?token=x%26abcdefgh", "?token=<b>x</b>y%2526abcdefgh", "token=x%20abcdefgh", "sk-xxxxxxxxxx%65abcdefgh", "Bearer xxxx&amp;#101;abcdefgh",
    "abcdefghijkl%2F" + "x" * 45, "x" * 45 + "%2Babcdefghijkl", "Bearer abcdefgh%2Cefghijkl", "sk-xxxxxxxxxx&amp;#101;abcdefgh", "%D0%A4%D0%BE%D1%82%D0%BE anna&#37;40example.org", "tel:%2B7%20916%20123-45-67", "sk%2Dabcdefghijkl", "код<i>token=<b>abcd</b>efgh</i>",
    '<script>window.link="https://example.org/invite/abcDEF";</script>', "<style>.abcd{}</style>Клуб",
    "token=<b>abcdefghijkl</b>, +7 916 <b>123</b> 45 67", '<img alt="anna@example.org" title="sk-abcdefghijkl">',
])
def test_nothing_of_a_broken_up_secret_is_left(text):
    shown = pii.mask_shop_html(text)
    assert "@" not in shown and not any(part in shown for part in ("abcd", "efgh", "exa", "45 67", "916"))
