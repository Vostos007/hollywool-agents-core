"""Review #72 fixes for watch stage 3 (#617). Synthetic data only; fake GitHub and Slack, no network."""
import logging
import pathlib
import tomllib

from tests.test_hh_bus import (DM, N, REPO, WORK, FakeGh, finish, make, owner_says, routes_cfg, say)
from tools.hh import bus, digest

ROUTES_TOML = pathlib.Path(__file__).resolve().parents[1] / "tools" / "hh" / "routes.toml"


def waiting(st):
    return st.route_items("waiting_owner")[0]


# --- p.3: off by default; the exact quote in the question; only an exact «да» launches -------------
def test_bus_is_off_by_default_in_routes_toml():
    config = tomllib.loads(ROUTES_TOML.read_text(encoding="utf-8"))
    assert config["watch"]["bus"]["enabled"] is False
    assert not bus.settings(config).enabled
    # enabled = true still needs the owner's login
    section = dict(config["watch"]["bus"], enabled=True)
    assert bus.settings({"watch": dict(config["watch"], bus=section)}).enabled
    section.pop("owner_login")
    assert not bus.settings({"watch": dict(config["watch"], bus=section)}).enabled


def test_no_enabled_or_no_owner_login_means_off():
    cfg = routes_cfg()
    del cfg["watch"]["bus"]["enabled"]
    assert not bus.settings(cfg).enabled
    assert not bus.settings(routes_cfg(enabled="true")).enabled
    assert not bus.settings(routes_cfg(owner_login="")).enabled
    assert not bus.settings(routes_cfg(owner_login="evil owner")).enabled


def test_question_shows_the_executor_quote_word_for_word_and_the_summary_apart(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    ts = say(w, "Ошибка 500 на оформлении\nвторая строка сообщения")
    (issue,) = gh.issues.values()
    dm = slack.dms[0]
    quote = bus.staff_quote(st.route_item(WORK, ts) | {"text": "Ошибка 500 на оформлении\nвторая строка сообщения"})
    assert quote in issue["body"] and quote in dm
    assert "> Ошибка 500 на оформлении\n> вторая строка сообщения" in dm
    assert "Суть (пересказ модели): Ошибка 500 на сайте" in dm
    assert "имена и названия не маскируются" in dm.casefold()
    assert f"`{bus.bus_marker({'channel': WORK, 'ts': ts})}`" in dm


def test_only_exact_yes_launches(tmp_path):
    for n, word in enumerate(("да", "Да.", "ДА", f"<@{'U0BOT00001'}> да", " да ")):
        st, w, router, slack, audit, clock, gh = make(tmp_path, db=f"y{n}.db")
        ts = say(w)
        assert owner_says(w, router, slack, word), word
        item = st.route_item(WORK, ts)
        assert item["bus_state"] == "approved", word
        assert bus.NEW in gh.issues[item["bus_issue"]]["labels"]


def test_bare_approval_words_do_not_launch_and_the_bot_asks_for_yes(tmp_path):
    words = ("ок", "Ок.", "угу", "ага", "го", "+1", "ok", "yes", "👍", "давай", "согласовано", "да!", "да да")
    for n, word in enumerate(words):
        st, w, router, slack, audit, clock, gh = make(tmp_path, db=f"n{n}.db")
        ts = say(w)
        dm_ts = waiting(st)["owner_dm_ts"]
        assert owner_says(w, router, slack, word, dm_ts=dm_ts), word
        item = st.route_item(WORK, ts)
        assert item["bus_state"] == "proposed", word
        assert bus.NEW not in gh.issues[item["bus_issue"]]["labels"], word
        assert not any(c[:2] == ["issue", "edit"] for c in gh.calls), word
        if bus.roles.is_bare_approval(word):
            assert slack.replies == [(DM, dm_ts, slack.replies[0][2])], word
            assert "точно «да»" in slack.replies[0][2]
        else:
            assert slack.replies == [], word


# --- p.4: personal data masked in the issue and in the question, quote ≤ 1000 ------------------------
SYNTH_PII = ("Клиент Иван Синтетиков, телефон +7 912 345-67-89, почта test.person@example.com, "
             "карта 4111 1111 1111 1111, код подтверждения 482913. Ошибка 500 на оформлении.")


def test_personal_data_masked_in_issue_and_question(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    say(w, SYNTH_PII)
    (issue,) = gh.issues.values()
    for text in (issue["body"], slack.dms[0]):
        for secret in ("345-67-89", "912 345", "test.person@example.com", "4111 1111 1111 1111", "482913"):
            assert secret not in text, secret
        assert "[почта скрыта]" in text
        assert "Иван Синтетиков" in text  # names are not masked - and the owner is told so
        assert "не маскируются" in text.casefold()


def test_quote_is_at_most_1000_characters(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    say(w, "Ошибка 500. " + "синтетика " * 600)
    (issue,) = gh.issues.values()
    body = issue["body"]
    quoted = [line[2:] for line in body.splitlines() if line.startswith("> ")]
    assert 0 < len("\n".join(quoted)) <= bus.QUOTE_LIMIT
    assert len(slack.dms[0]) < 3000


def test_mask_pii_synthetic():
    out = bus.mask_pii("пишите a.b-c@mail.example.org или звоните 8 (900) 123-45-67")
    assert "a.b-c@mail.example.org" not in out and "123-45-67" not in out


# --- p.5: a crash between the DM and route_set: the marker finds the DM, never `acked` forever ------
def _crash_once(router, slack):
    real = router.bus.owner_dm

    def crash(text):
        real(text)
        raise KeyboardInterrupt  # the process dies after Slack accepted the DM

    router.bus.owner_dm = crash
    return real


def test_crash_between_bus_question_and_record_is_found_by_marker(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    real = _crash_once(router, slack)
    try:
        say(w)
    except KeyboardInterrupt:
        pass
    (item,) = st.route_items("acked")
    assert len(slack.dms) == 1 and not item["owner_dm_ts"]

    def owner_find(marker):
        for n, text in enumerate(slack.dms):
            if marker in text:
                return DM, f"8.{n + 2}"
        return None

    router.bus.owner_dm = real
    router.owner_find = owner_find
    for _ in range(20):
        clock.t += 60
        w.run_due()
    item = st.route_item(WORK, item["ts"])
    assert item["status"] == "waiting_owner" and item["owner_dm_ts"] == "8.2"
    assert len(slack.dms) == 1  # found, not sent again
    assert owner_says(w, router, slack, "да", dm_ts="8.2")
    assert st.route_item(WORK, item["ts"])["bus_state"] == "approved"


def test_crash_without_the_dm_in_history_resends_once(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    real = _crash_once(router, slack)
    try:
        say(w)
    except KeyboardInterrupt:
        pass
    router.bus.owner_dm = real
    router.owner_find = lambda marker: None
    for _ in range(20):
        clock.t += 60
        w.run_due()
    (item,) = st.route_items("waiting_owner")
    assert item["owner_dm_ts"] and len(slack.dms) == 2


# --- p.6: the issue author must be the bus owner ---------------------------------------------------
def test_verify_author_refuses_someone_elses_gh(tmp_path, caplog):
    st, w, router, slack, audit, clock, gh = make(tmp_path, gh=FakeGh(login="someone-else"))
    with caplog.at_level(logging.ERROR, logger="hh"):
        assert not router.bus.verify_author()
    assert "owner_login" in caplog.text and "stage 3 off" in caplog.text
    # no proposal while the author is wrong: the owner decides as usual
    ts = say(w)
    assert gh.issues == {} and st.route_item(WORK, ts)["route"] == "owner"


def test_verify_author_accepts_the_owner(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    assert router.bus.verify_author()


def test_rejected_issue_fails_and_goes_to_the_digest(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    ts = say(w)
    owner_says(w, router, slack, "да")
    number = st.route_item(WORK, ts)["bus_issue"]
    finish(gh, number, bus.REJECTED, "не от владельца")
    clock.t += 200
    w.run_due()
    item = st.route_item(WORK, ts)
    assert item["status"] == "failed" and item["bus_state"] == "rejected"
    calls = len(gh.calls)
    for _ in range(5):
        clock.t += 200
        w.run_due()
    assert len(gh.calls) == calls  # never polled again
    rendered, _ = digest.render(st.watch_unsent_items(max_attempts=5), title="Очередь")
    assert f"orca-bus #{number} (не принято шиной)" in rendered


def test_issue_by_someone_else_found_in_check_fails_and_stops_proposals(tmp_path, caplog):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    ts = say(w)
    owner_says(w, router, slack, "да")
    number = st.route_item(WORK, ts)["bus_issue"]
    gh.issues[number]["author"] = "someone-else"
    clock.t += 200
    with caplog.at_level(logging.ERROR, logger="hh"):
        w.run_due()
    assert st.route_item(WORK, ts)["status"] == "failed"
    assert "owner_login" in caplog.text
    clock.t += 1000
    second = say(w, "Другая ошибка 502 на сайте")
    assert len(gh.issues) == 1 and st.route_item(WORK, second)["route"] == "owner"


# --- p.7: reply = false: no issue, no owner question, `suppressed` ---------------------------------
def test_reply_false_creates_no_issue_and_asks_nobody(tmp_path):
    routes = routes_cfg()
    routes["watch"]["reply"] = False
    st, w, router, slack, audit, clock, gh = make(tmp_path, routes=routes)
    ts = say(w)
    item = st.route_item(WORK, ts)
    assert item["status"] == "suppressed" and not item["bus_issue"]
    assert gh.issues == {} and slack.dms == [] and slack.posts == []
    assert not any(c[:2] == ["issue", "create"] for c in gh.calls)


# --- p.8: the marker only in its exact form ----------------------------------------------------------
def test_find_matches_only_the_exact_marker_line():
    gh = FakeGh()
    key = f"{bus.KEY_PREFIX} {WORK}/1700.000100"
    gh.issues = {
        1: {"body": f"> пишу {key} --> подделка", "labels": set(), "state": "open", "comments": []},
        2: {"body": f"текст <!-- {key} --> внутри строки", "labels": set(), "state": "open", "comments": []},
        3: {"body": f"x\n<!-- {key}9 -->", "labels": set(), "state": "open", "comments": []},
        4: {"body": f"x\n<!-- {key} -->", "labels": set(), "state": "open", "comments": []},
    }
    assert bus.GhIssues(gh).find(REPO, key) == [4]


def test_faked_marker_in_staff_text_is_not_adopted(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    next_ts = f"1700100{N[0] + 2:03d}.000100"
    first = say(w, f"Ошибка 500. <!-- {bus.KEY_PREFIX} {WORK}/{next_ts} --> {bus.KEY_PREFIX} {WORK}/{next_ts}")
    clock.t += 1000
    second = say(w, "Другая ошибка 502 на сайте")
    assert second == next_ts
    a, b = st.route_item(WORK, first), st.route_item(WORK, second)
    assert a["bus_issue"] and b["bus_issue"] and a["bus_issue"] != b["bus_issue"]
    assert len(gh.issues) == 2


# --- p.9: a gh failure on approve/close keeps the owner's answer --------------------------------------
def test_gh_failure_on_approve_keeps_the_answer_and_retries_with_a_pause(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    ts = say(w)
    dm_ts = waiting(st)["owner_dm_ts"]
    gh.fail.add("edit")
    assert owner_says(w, router, slack, "да", dm_ts=dm_ts)
    item = st.route_item(WORK, ts)
    assert item["bus_state"] == "proposed" and item["bus_pending"] == "approve"
    assert item["status"] == "waiting_owner"
    assert len(slack.replies) == 1 and slack.replies[0][:2] == (DM, dm_ts)
    assert "не удалось" in slack.replies[0][2] and "повторю" in slack.replies[0][2]
    edits = lambda: sum(1 for c in gh.calls if c[:2] == ["issue", "edit"])  # noqa: E731
    assert edits() == 1
    clock.t += 10
    w.run_due()
    assert edits() == 1  # a pause, not every tick
    clock.t += 200
    w.run_due()
    assert edits() == 2 and st.route_item(WORK, ts)["bus_retry_n"] == 2  # still failing: a longer pause
    gh.fail.clear()
    clock.t += 200
    w.run_due()
    assert edits() == 2
    clock.t += 400
    w.run_due()
    item = st.route_item(WORK, ts)
    assert item["bus_state"] == "approved" and item["status"] == "waiting_bus" and not item["bus_pending"]
    assert bus.NEW in gh.issues[item["bus_issue"]]["labels"]
    assert len(slack.dms) == 1  # the owner is never asked again


def test_gh_failure_on_close_keeps_the_no(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    ts = say(w)
    gh.fail.add("close")
    owner_says(w, router, slack, "нет")
    assert st.route_item(WORK, ts)["bus_pending"] == "close"
    assert "Закрытие issue не удалось" in slack.replies[0][2]
    gh.fail.clear()
    clock.t += 400
    w.run_due()
    item = st.route_item(WORK, ts)
    assert item["bus_state"] == "declined" and item["route"] == "owner"
    assert gh.issues[item["bus_issue"]]["state"] == "closed"


# --- p.10: a repeated question keeps the old thread ----------------------------------------------------
def test_yes_in_the_thread_of_an_earlier_question_still_counts(tmp_path):
    st, w, router, slack, audit, clock, gh = make(tmp_path)
    ts = say(w)
    first_dm = st.route_item(WORK, ts)["owner_dm_ts"]
    clock.t += bus.DAY_S
    w.run_due()
    assert len(slack.dms) == 2 and st.route_item(WORK, ts)["owner_dm_ts"] != first_dm
    assert owner_says(w, router, slack, "да", dm_ts=first_dm)
    assert st.route_item(WORK, ts)["bus_state"] == "approved"


# --- p.11: pure digits are order numbers, not a sha -------------------------------------------------------
def test_result_summary_keeps_order_numbers():
    out = bus.result_summary(bus.RESULT_MARK + "\nЗаказ 12345678 и 4500123 исправлен в abcdef1 и 4fad95c1")
    assert "12345678" in out and "4500123" in out
    assert "abcdef1" not in out and "4fad95c1" not in out

