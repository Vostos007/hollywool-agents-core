"""Pin the two egress boundaries using synthetic card and contact text."""
import pytest
from test_hh_complaint import render
from test_hh_slack_ops import FakeWeb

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
