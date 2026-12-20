"""Small-talk prefilter (26.11.2026): a bare «спасибо»/«ок»/👍 starts no model turn.

Given/When/Then per case. The listener decisions are real; Slack and the
turn runner are fakes. Fail-open cases (broken config, Slack errors, files,
pending questions) must reach the model exactly as before.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import pytest

from tools.hh import adjust, prefilter, roles
from tools.hh.listener import SlackError

from tests.test_hh_listener import BOT, OWNER, ROUTES, FakePoster, drain, make_listener

INTAKE = _HH_INTAKE
LIMITED = "U0LIMITED1"
SVETLANA = _HH_APPROVER
SHIPPED_ACKS = ROUTES["prefilter"]["acks"]
RULES = prefilter.ack_rules(ROUTES)


def toplevel(text, *, user=LIMITED, ts="100.0", **over):
    event = {"type": "message", "channel": INTAKE, "ts": ts, "user": user, "text": text}
    event.update(over)
    return event


def reply_event(text, *, user=LIMITED, ts="200.0", thread_ts="100.0", **over):
    return toplevel(text, user=user, ts=ts, thread_ts=thread_ts, **over)


def dm(text, *, user=LIMITED, ts="300.0", **over):
    event = {"type": "message", "channel_type": "im", "channel": "D0DM00001", "ts": ts,
             "user": user, "text": text}
    event.update(over)
    return event


def decide(eng, event, key="E1"):
    eng.receive(key, event)
    decisions = drain(eng)
    assert len(decisions) == 1
    return decisions[0][1]


def served_thread(st, poster, bot_text, *, channel=INTAKE, thread_ts="100.0"):
    """A thread the bot already served, whose last bot message is bot_text."""
    st.remember_thread(channel, thread_ts, "loyalty-intake", trigger_ts=thread_ts)
    poster.thread_messages[(channel, thread_ts)] = [
        {"ts": thread_ts, "user": LIMITED, "text": "вопрос про баллы"},
        {"ts": f"{thread_ts.split('.')[0]}.5", "user": BOT, "text": bot_text},
    ]


# --- the shipped list: every entry is small talk --------------------------

def test_shipped_routes_enable_the_prefilter_with_the_owner_list():
    # Given the shipped routes.toml / Then the filter is on with the owner's list.
    assert RULES is not None
    assert set(SHIPPED_ACKS) >= {"спасибо", "спс", "благодарю", "ок", "окей", "ok", "понял", "поняла",
                                 "ясно", "хорошо", "принято", "+", "👍", "🙏", "❤️"}


@pytest.mark.parametrize("text", SHIPPED_ACKS)
def test_every_listed_ack_from_staff_starts_no_turn(tmp_path, text):
    # Given a staff member's bare ack in the intake channel
    eng, st, poster, runner, audit = make_listener(tmp_path)
    # When it is processed
    decision = decide(eng, toplevel(text))
    # Then no turn is queued, nothing is posted and no eyes reaction appears.
    assert st.queue_length("loyalty-intake") == 0
    assert runner.calls == [] and poster.posts == [] and poster.reactions == []
    if roles.is_bare_approval(text):
        # A limited author's bare approval word was already ignored before
        # (no-auto gate): unchanged.
        assert decision == "ignored"
        assert audit.records[-1][0] == "bare-approval"
    else:
        assert decision == "prefiltered"
        assert audit.records[-1][0] == "prefiltered"


@pytest.mark.parametrize("text", [
    "Спасибо!", "СПАСИБО!!!", "спс)", "Понял.", "поняла, спасибо", "Хорошо, принято!",
    "ясно…", "🙏🙏", "👍🏽", "❤️❤️", ":pray:", ":thumbsup: спасибо", "+", "благодарю 🙏",
])
def test_case_punctuation_and_emoji_variants_are_small_talk(text):
    assert prefilter.is_ack(text, RULES)


@pytest.mark.parametrize("text", [
    "да", "Да!", "нет", "Нет.", "да, спасибо", "спасибо, нет", "спасибо, а что с баллами?",
    "понял, но не всё", "<@U0AAAAAAA> спасибо", "спасибо https://example.com", "1", "+1",
    "", "   ", "почему?", "спасибо " * 20,
])
def test_answers_questions_and_anything_else_are_not_small_talk(text):
    assert not prefilter.is_ack(text, RULES)


def test_a_mention_with_only_thanks_is_prefiltered_after_the_tag(tmp_path):
    # Given «@H_H спасибо» in some channel / Then the leading tag is not content.
    eng, st, poster, runner, _audit = make_listener(tmp_path)
    event = {"type": "app_mention", "channel": "COTHER", "ts": "10.0", "user": LIMITED,
             "text": f"<@{BOT}> спасибо!"}
    assert decide(eng, event) == "prefiltered"
    assert st.queue_length("general") == 0 and runner.calls == []


# --- never filtered ---------------------------------------------------------

@pytest.mark.parametrize("user", [OWNER, SVETLANA])
@pytest.mark.parametrize("text", ["да", "нет", "ок", "ok", "окей", "👍", "Да!"])
def test_owner_and_svetlana_short_answers_reach_the_model_as_before(tmp_path, user, text):
    # Given a task author's bare «да»/«нет»/«ок»/👍 (their own ask by no-auto)
    eng, st, _poster, runner, _audit = make_listener(tmp_path)
    # Then it is queued exactly as before the prefilter.
    assert decide(eng, toplevel(text, user=user)) == "queued"
    assert st.queue_length("loyalty-intake") == 1
    assert runner.calls == ["loyalty-intake"]


def test_a_staff_no_still_reaches_the_model(tmp_path):
    # Given a limited author's bare «нет» (not an approval word) / Then queued.
    eng, st, *_ = make_listener(tmp_path)
    assert decide(eng, toplevel("нет")) == "queued"
    assert st.queue_length("loyalty-intake") == 1


@pytest.mark.parametrize("over", [
    {"files": [{"id": "F1"}]},
    {"subtype": "file_share", "files": [{"id": "F1"}]},
    {"attachments": [{"fallback": "x"}]},
])
def test_thanks_with_a_file_or_attachment_reaches_the_model(tmp_path, over):
    eng, st, *_ = make_listener(tmp_path)
    assert decide(eng, toplevel("спасибо", **over)) == "queued"
    assert st.queue_length("loyalty-intake") == 1


@pytest.mark.parametrize("bot_text", [
    "Подскажите номер карты клиента?",
    f"<@{_HH_APPROVER}> <@{_HH_OWNER}>, " + roles.ACTION_NOTICE_MARK + ".",
])
def test_ack_after_a_bot_question_or_notice_reaches_the_model(tmp_path, bot_text):
    # Given a served thread whose last bot message asks something
    eng, st, poster, *_ = make_listener(tmp_path)
    served_thread(st, poster, bot_text)
    # When the staff member answers «ок, понял» / Then the answer is queued.
    assert decide(eng, reply_event("понял, спасибо")) == "queued"
    assert st.queue_length("loyalty-intake") == 1


def test_ack_after_a_bot_statement_is_prefiltered(tmp_path):
    eng, st, poster, *_ = make_listener(tmp_path)
    served_thread(st, poster, "Готово: баллы начислены.")
    assert decide(eng, reply_event("спасибо!")) == "prefiltered"
    assert st.queue_length("loyalty-intake") == 0


def test_ack_in_a_thread_with_a_pending_proposal_reaches_the_model(tmp_path):
    # Given a points proposal waiting for its button in the thread
    eng, st, poster, *_ = make_listener(tmp_path)
    served_thread(st, poster, "Готово.")
    payload = {"customer": "customer", "points": -5, "reason": "reason"}
    st.create_adjust_proposal({
        "op_id": "op-1", "payload": payload, "channel": INTAKE, "thread_ts": "100.0",
        "fingerprint": adjust.fingerprint(op_id="op-1", **payload, channel=INTAKE, thread_ts="100.0"),
        "proposal_ts": "100.6", "proposer_turn": "turn", "created_at": 100.0, "expires_at": 1900.0,
    })
    assert decide(eng, reply_event("спасибо")) == "queued"


def test_slack_error_while_reading_the_thread_fails_open(tmp_path):
    class Failing(FakePoster):
        def replies(self, *args, **kwargs):
            raise SlackError()

    eng, st, *_ = make_listener(tmp_path, poster=Failing())
    st.remember_thread(INTAKE, "100.0", "loyalty-intake", trigger_ts="100.0")
    assert decide(eng, reply_event("спасибо")) == "queued"


def test_dm_ack_after_a_bot_question_in_the_previous_dm_thread_reaches_the_model(tmp_path):
    # Given the bot asked a question in the thread of the previous DM
    eng, st, poster, *_ = make_listener(tmp_path)
    st.remember_thread("D0DM00001", "250.0", "general", trigger_ts="250.0")
    poster.thread_messages[("D0DM00001", "250.0")] = [
        {"ts": "250.0", "user": LIMITED, "text": "вопрос"},
        {"ts": "250.5", "user": BOT, "text": "Какой номер заказа?"},
    ]
    assert decide(eng, dm("ок, понял")) == "queued"


def test_dm_ack_with_no_open_question_is_prefiltered(tmp_path):
    eng, st, *_ = make_listener(tmp_path)
    assert decide(eng, dm("спасибо 🙏")) == "prefiltered"
    assert st.queue_length("general") == 0


def test_service_commands_are_untouched(tmp_path):
    eng, _st, poster, runner, _audit = make_listener(tmp_path)
    assert decide(eng, toplevel("ping")) == "service"
    assert len(poster.posts) == 1 and runner.calls == []


def test_a_redelivered_ack_is_decided_the_same_way(tmp_path):
    # Given the plain copy and a catch-up copy of one ack / Then no turn either way.
    eng, st, *_ = make_listener(tmp_path)
    assert decide(eng, toplevel("спасибо"), key="E1") == "prefiltered"
    assert eng.handle_envelope(f"catchup:{INTAKE}:100.0", toplevel("спасибо")) == "prefiltered"
    assert st.queue_length("loyalty-intake") == 0


# --- config: off, empty or broken = old behavior ---------------------------

@pytest.mark.parametrize("section", [
    None,
    {"enabled": False, "acks": ["спасибо"]},
    {"enabled": True, "acks": []},
    {"enabled": True},
    {"enabled": True, "acks": "спасибо"},
    {"enabled": True, "acks": ["спасибо", 5]},
    {"enabled": True, "acks": ["спасибо", ""]},
    {"enabled": "yes", "acks": ["спасибо"]},
    {"enabled": True, "acks": ["спасибо"], "emoji_only": "yes"},
])
def test_disabled_empty_or_broken_prefilter_lets_everything_through(tmp_path, section):
    routes = {key: value for key, value in ROUTES.items() if key != "prefilter"}
    if section is not None:
        routes["prefilter"] = section
    assert prefilter.ack_rules(routes) is None
    eng, st, *_ = make_listener(tmp_path, routes=routes)
    assert decide(eng, toplevel("спасибо")) == "queued"
    assert st.queue_length("loyalty-intake") == 1


def test_a_list_naming_yes_or_no_never_filters_them():
    rules = prefilter.ack_rules({"prefilter": {"enabled": True, "acks": ["да", "нет", "спасибо"]}})
    assert not prefilter.is_ack("да", rules) and not prefilter.is_ack("нет", rules)
    assert prefilter.is_ack("спасибо", rules)


def test_emoji_only_can_be_switched_off():
    rules = prefilter.ack_rules({"prefilter": {"enabled": True, "acks": ["спасибо"], "emoji_only": False}})
    assert not prefilter.is_ack("👍", rules)
    assert prefilter.is_ack("спасибо", rules)


# --- review fixes -----------------------------------------------------------

def test_dm_ack_skips_unanswered_batch_threads_to_the_bot_question(tmp_path):
    # Given a DM batch answered in its first thread with a question, and the
    # batch's second message recorded as a thread the bot never answered in
    eng, st, poster, *_ = make_listener(tmp_path)
    st.remember_thread("D0DM00001", "250.0", "general", trigger_ts="250.0")
    st.remember_thread("D0DM00001", "260.0", "general", trigger_ts="260.0")
    poster.thread_messages[("D0DM00001", "250.0")] = [
        {"ts": "250.0", "user": LIMITED, "text": "первое"},
        {"ts": "270.0", "user": BOT, "text": "Записать в задачи?"},
    ]
    # When the user answers «хорошо» at the top level / Then it reaches the model.
    assert decide(eng, dm("хорошо")) == "queued"


def test_ack_in_a_thread_with_an_open_cardinal_notice_reaches_the_model(tmp_path):
    # Given the notice followed by the read-only turn's own answer
    eng, st, poster, *_ = make_listener(tmp_path)
    st.remember_thread(INTAKE, "100.0", "loyalty-intake", trigger_ts="100.0")
    poster.thread_messages[(INTAKE, "100.0")] = [
        {"ts": "100.0", "user": LIMITED, "text": "начислите баллы"},
        {"ts": "100.2", "user": BOT, "text": f"<@{SVETLANA}> <@{OWNER}>, {roles.ACTION_NOTICE_MARK}."},
        {"ts": "100.3", "user": BOT, "text": "Посмотрел: клиент найден."},
    ]
    assert decide(eng, reply_event("принято", user=SVETLANA)) == "queued"


@pytest.mark.parametrize("text", ["ок 👍", "ок, спасибо", "👍🏻", ":+1::skin-tone-2:", "спасибо 🙏"])
def test_task_author_thumbs_and_ok_variants_are_never_filtered(tmp_path, text):
    eng, st, poster, *_ = make_listener(tmp_path)
    served_thread(st, poster, "Сделаю после подтверждения.")
    assert decide(eng, reply_event(text, user=OWNER)) == "queued"


@pytest.mark.parametrize("text", ["ок?", "понял?", "хорошо?"])
def test_short_questions_are_not_small_talk(text):
    assert not prefilter.is_ack(text, RULES)
