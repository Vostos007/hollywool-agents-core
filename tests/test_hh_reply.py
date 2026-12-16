"""Model replies are capped before posting: ~3000 chars, then parts in the thread."""
from tools.hh import reply


def test_short_reply_is_posted_as_is():
    assert reply.split_reply("короткий ответ") == ["короткий ответ"]


def test_long_reply_is_split_under_the_cap():
    # Given a 7000 character answer with paragraphs
    text = "\n\n".join("абзац %d " % i + "x" * 900 for i in range(7))
    parts = reply.split_reply(text)
    # Then every part fits the cap and no text is lost
    assert len(parts) > 1
    assert all(len(part) <= reply.REPLY_LIMIT for part in parts)
    assert "абзац 0" in parts[0] and "абзац 6" in parts[-1]


def test_unbreakable_word_is_hard_truncated():
    # Given one word longer than the cap
    parts = reply.split_reply("y" * 7000)
    # Then it is hard-cut into capped pieces; cut pieces are marked as continued
    assert all(len(part) <= reply.REPLY_LIMIT for part in parts)
    assert parts[0].endswith("…")
    assert not parts[-1].endswith("…")


def test_cap_is_three_thousand():
    assert reply.REPLY_LIMIT == 3000
