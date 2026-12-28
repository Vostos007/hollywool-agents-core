"""sayd: the listener resolves hh-say destinations from its own trusted state.

The model can only name a turn id and a slot; channels, threads and the owner
id come from the store and the listener config. Unknown/closed turn ids,
out-of-range slots and forged fields are refused.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import dataclasses
import errno
import json
import logging
import os
import socket
import threading
import time

import pytest

from tools.hh import hh_say, roles, sayd, store as store_mod


def hh_env(tmp_path, **fields) -> dict[str, str]:
    return {**fields}


@dataclasses.dataclass
class FakePoster:
    posts: list = dataclasses.field(default_factory=list)
    dms: list = dataclasses.field(default_factory=list)

    def post(self, channel, text, thread_ts=None, **style):
        self.posts.append((channel, thread_ts, text, style))
        return "9.9"

    def open_dm(self, user_id):
        self.dms.append(user_id)
        return "DOWNER"


def make(tmp_path, *, closed=False, targets=(["C1", "1.0"],)):
    st = store_mod.Store(tmp_path / "state.db")
    st.open_turn("T1", "general", list(targets), now="2026-11-02", authority="task")
    if closed:
        st.close_turn("T1")
    poster = FakePoster()
    style_fn = lambda profile: {"username": "H_H"}  # noqa: E731
    return st, poster, style_fn


def test_listener_resolves_the_bound_thread_and_counts_the_post(tmp_path):
    st, poster, style_fn = make(tmp_path)
    answer = sayd.handle_request(st, poster, _HH_OWNER, style_fn, {"turn_id": "T1", "text": "готово"})
    assert answer == {"ok": True}
    # The destination came from the store, not from the request.
    assert poster.posts == [("C1", "1.0", "готово", {"username": "H_H"})]
    assert st.turn_info("T1")["posts"] == 1


def test_report_turn_refuses_owner_and_foreign_slot(tmp_path):
    st, poster, style_fn = make(tmp_path)
    st.open_turn('REPORT', 'general', [['C1', '1.0']], authority='report')
    base = {'turn_id': 'REPORT', 'text': 'x', 'authority': 'task'}
    assert sayd.handle_request(st, poster, 'O', style_fn, {**base, 'owner_dm': True}) == {'ok': False}
    assert sayd.handle_request(st, poster, 'O', style_fn, {**base, 'slot': 2}) == {'ok': False}
    assert poster.posts == [] and poster.dms == []
    assert sayd.handle_request(st, poster, 'O', style_fn, {**base, 'slot': 1}) == {'ok': True}
    assert poster.posts[0][:2] == ('C1', '1.0')
    st.open_turn('BAD', 'general', [['C1', '1.0'], ['C2', '2.0']], authority='report')
    assert sayd.handle_request(st, poster, 'O', style_fn, {'turn_id': 'BAD', 'text': 'x', 'slot': 2}) == {'ok': False}
    assert len(poster.posts) == 1


def test_partial_delivery_returns_false_and_counts_no_complete_message(tmp_path):
    st, poster, style_fn = make(tmp_path)
    original = poster.post
    calls = []
    def post(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError('failure')
        original(*args, **kwargs)
    poster.post = post
    assert sayd.handle_request(st, poster, 'O', style_fn, {'turn_id': 'T1', 'text': 'x' * 4000}) == {'ok': False}
    assert len(calls) == 2
    assert st.turn_info('T1')['posts'] == 0


def test_rejected_post_counts_the_attempt_without_a_post(tmp_path):
    # r6 #832, P1-a: Slack rejecting the hh-say send still counts an
    # ATTEMPT. At the turn level that is a failed delivery (failure notice,
    # retry, failed_requests) — never the model's chosen silence.
    st, _poster, style_fn = make(tmp_path)

    class Rejecting(FakePoster):
        def post(self, *args, **kwargs):
            raise RuntimeError('slack rejected the post')

    rejecting = Rejecting()
    assert sayd.handle_request(
        st, rejecting, 'O', style_fn, {'turn_id': 'T1', 'text': 'ответ'}) == {'ok': False}
    info = st.turn_info('T1')
    assert info['posts'] == 0 and info['say_attempts'] == 1
    assert info['say_text_count'] == 0 and info['say_text'] is None


def test_refused_hh_say_still_counts_an_attempt(tmp_path):
    # r8 #832 P1: a listener-side refusal (owner_dm outside wrapup, a
    # foreign slot) still counts an ATTEMPT — attempted≥1 with posts==0 is
    # a failed delivery at turn settle, not the model's chosen silence.
    st, poster, style_fn = make(tmp_path)
    st.open_turn('REPORT', 'general', [['C1', '1.0']], authority='report')
    base = {'turn_id': 'REPORT', 'text': 'x', 'authority': 'task'}
    assert sayd.handle_request(st, poster, 'O', style_fn, {**base, 'owner_dm': True}) == {'ok': False}
    assert sayd.handle_request(st, poster, 'O', style_fn, {**base, 'slot': 2}) == {'ok': False}
    info = st.turn_info('REPORT')
    assert info['say_attempts'] == 2 and info['posts'] == 0
    assert info['say_text'] is None and info['say_text_count'] == 0


def test_delivered_post_is_counted_and_its_text_recorded(tmp_path):
    # r6 #832, P1-c: a delivered post records the text Slack actually saw —
    # the answer cache holds that text, never the model's final narration.
    # A second delivered post makes the turn's answer ambiguous: only the
    # counter grows past 1, and the turn runner then seeds no cache entry.
    st, poster, style_fn = make(tmp_path)
    assert sayd.handle_request(
        st, poster, 'O', style_fn, {'turn_id': 'T1', 'text': 'ответ'}) == {'ok': True}
    info = st.turn_info('T1')
    assert info['posts'] == 1 and info['say_attempts'] == 1
    assert info['say_text'] == 'ответ' and info['say_text_count'] == 1
    assert sayd.handle_request(
        st, poster, 'O', style_fn, {'turn_id': 'T1', 'text': 'уточнение'}) == {'ok': True}
    info = st.turn_info('T1')
    assert info['say_text_count'] == 2 and info['say_text'] == 'ответ'


def test_delivered_post_records_guarded_text_for_answer_cache(tmp_path):
    owner = roles.DEFAULT_OWNER_ID
    routes = {"roles": {"owner": owner}}
    st, poster, style_fn = make(tmp_path)
    st.open_turn("T1", "general", [["C1", "1.0", "U1"]], authority="report")
    raw = f"<@{owner}> ответ"
    assert sayd.handle_request(
        st, poster, owner, style_fn, {"turn_id": "T1", "text": raw}, routes=routes,
    ) == {"ok": True}
    assert "<@" not in (st.turn_info("T1")["say_text"] or "")
    assert "ответ" in st.turn_info("T1")["say_text"]


@pytest.mark.parametrize(
    "line",
    [
        "адрес доставки: Москва, улица Тверская, дом 7, кв. 8",
        "ФИО: Иванов Иван",
        "телефон: +7 999 123-45-67",
    ],
)
def test_mask_case_text_masks_labeled_contact_through_end_of_line(line):
    masked = sayd.mask_case_text(line)
    assert "[контакт скрыт]" in masked
    assert "Москва" not in masked and "Иванов" not in masked


@pytest.mark.parametrize("line", [
    "• Телефон: рамка 358×520 px (примерно 2 : 3). Загружай 716×1040 px.",
    "Телефон: 1080x1350",
    "Телефон: 716×1040 или 1080×1350 px",
    "Телефон: рамка 358×520px, в 2 раза больше",
    "Телефон: картинка 8×8 px",
    "Телефон: размер: 358×520 px",
    "Телефон: 358×520 / 716×1040 px!",
    "Телефон: рамка 358  ×  520 px",
])
def test_mask_case_text_keeps_picture_sizes_for_phones(line):
    # 27.12: the banner answer lost its phone sizes as «Телефон: [контакт скрыт]».
    assert sayd.mask_case_text(line) == line


@pytest.mark.parametrize("line, secret", [
    ("Телефон: 89991234567, фото 600x600", "89991234567"),
    ("Телефон: 999 123 45 67, баннер 600x600", "123"),
    ("Телефон: Мария Иванова, фото 600x600", "Мария"),
    ("Телефон: 600x600 доб. 4512", "4512"),
    ("Телефон: 8999x1234 567", "567"),
    ("Телефон: 8999x1234567", "4567"),
    ("Телефон: Иван600x600", "Иван"),
    ("Телефон: 600x600Иван", "Иван"),
    ("Телефон: 600x600 @ivan_k", "ivan"),
    ("Телефон: рамка 358×520 px, @800x600px", "800"),
    ("Клиент: 600x600 Мария", "Мария"),
    ("Адрес: дом 12x14", "12x14"),
    ("Телефон: 600x600 / t.me/ivan_k", "ivan"),
    ("Телефон: 600x600: +7 (999) 123", "999"),
])
def test_mask_case_text_still_hides_contacts_next_to_sizes(line, secret):
    assert secret not in sayd.mask_case_text(line)


def test_mask_case_text_stays_fast_on_a_long_line_with_sizes():
    started = time.monotonic()
    assert "Иван" not in sayd.mask_case_text("Телефон:" + " " * 3970 + "600x600 Иван")
    assert "Иван" not in sayd.mask_case_text("Телефон: " + "10x10 до на " * 330 + "Иван")
    assert time.monotonic() - started < 1


def test_slot_picks_among_the_trusted_targets_only(tmp_path):
    st, poster, style_fn = make(tmp_path, targets=(["C1", "1.0"], ["C2", "5.0"]))
    assert sayd.handle_request(st, poster, "O", style_fn, {"turn_id": "T1", "text": "x", "slot": 2}) == {"ok": True}
    assert poster.posts[-1][:2] == ("C2", "5.0")
    # Out of range: refused, nothing posted.
    poster.posts.clear()
    assert sayd.handle_request(st, poster, "O", style_fn, {"turn_id": "T1", "text": "x", "slot": 3}) == {"ok": False}
    assert poster.posts == []


def test_given_mention_flag_when_target_has_author_then_mention_prepended(tmp_path):
    """Given a slot target carrying the verified author id, when the request
    sets mention_author, then the posted text starts with the mention of
    that author and nothing else changes."""
    st, poster, style_fn = make(tmp_path, targets=(("C1", "1.0", "U1"),))
    ok = sayd.handle_request(st, poster, "O", style_fn,
                             {"turn_id": "T1", "text": "вопрос по задаче", "slot": 1, "mention_author": True})
    assert ok == {"ok": True}
    assert poster.posts == [("C1", "1.0", "<@U1> вопрос по задаче", {"username": "H_H"})]
    assert st.turn_info("T1")["posts"] == 1


def test_given_mention_flag_when_target_has_no_author_then_refused(tmp_path):
    """Given a target without a recorded author (legacy two-part target),
    when the request sets mention_author, then it is refused: no arbitrary
    mention ids exist, and a silent mention-less post would mislead."""
    st, poster, style_fn = make(tmp_path)
    answer = sayd.handle_request(st, poster, "O", style_fn,
                                 {"turn_id": "T1", "text": "вопрос", "slot": 1, "mention_author": True})
    assert answer == {"ok": False}
    assert poster.posts == [] and st.turn_info("T1")["posts"] == 0


def test_given_mention_flag_when_owner_dm_then_refused(tmp_path):
    """Given a wrap-up owner DM request, when it also sets mention_author,
    then it is refused: the owner DM has no slot author to mention."""
    st, poster, style_fn = make(tmp_path)
    st.open_turn("WRAP", "general", [], authority="wrapup")
    answer = sayd.handle_request(st, poster, "O", style_fn,
                                 {"turn_id": "WRAP", "text": "итог", "owner_dm": True, "mention_author": True})
    assert answer == {"ok": False}
    assert poster.dms == [] and poster.posts == []


def test_given_forged_author_fields_when_mention_requested_then_store_author_wins(tmp_path):
    """Given a request carrying model-supplied author/mention/user fields,
    when mention_author is set, then the mention still names the store's
    verified author; without the flag the forged fields never appear."""
    st, poster, style_fn = make(tmp_path, targets=(("C1", "1.0", "U1"),))
    forged = {"turn_id": "T1", "text": "вопрос", "slot": 1, "mention_author": True,
              "author": "UEVIL", "mention": "UEVIL", "user": "UEVIL"}
    assert sayd.handle_request(st, poster, "O", style_fn, forged) == {"ok": True}
    assert poster.posts[0][2] == "<@U1> вопрос"
    plain = {key: value for key, value in forged.items() if key != "mention_author"}
    assert sayd.handle_request(st, poster, "O", style_fn, plain) == {"ok": True}
    assert poster.posts[-1][2] == "вопрос"
    assert all("UEVIL" not in post[2] for post in poster.posts)


def test_given_non_bool_mention_flag_when_request_then_refused(tmp_path):
    """Given a mention_author field that is not a boolean, when the listener
    handles the request, then it is refused like every other forged field."""
    st, poster, style_fn = make(tmp_path, targets=(("C1", "1.0", "U1"),))
    answer = sayd.handle_request(st, poster, "O", style_fn,
                                 {"turn_id": "T1", "text": "x", "slot": 1, "mention_author": "UEVIL"})
    assert answer == {"ok": False}
    assert poster.posts == []


def test_given_report_turn_when_mention_author_then_works(tmp_path):
    """Given a report-authority turn whose single target carries the message
    author, when the request sets mention_author, then the mention lands in
    the report thread."""
    st, poster, style_fn = make(tmp_path)
    st.open_turn("REPORT", "general", [["C1", "1.0", "U2"]], authority="report")
    answer = sayd.handle_request(st, poster, "O", style_fn,
                                 {"turn_id": "REPORT", "text": "принял отчёт", "mention_author": True})
    assert answer == {"ok": True}
    assert poster.posts == [("C1", "1.0", "<@U2> принял отчёт", {"username": "H_H"})]


def test_given_long_text_when_mention_then_mention_leads_the_first_part(tmp_path):
    """Given a maximal text with mention_author, when the listener posts it,
    then the mention survives at the head of the first part: clipping cuts
    the tail, never the head."""
    st, poster, style_fn = make(tmp_path, targets=(("C1", "1.0", "U1"),))
    text = "x" * sayd.MAX_SAY_CHARS
    answer = sayd.handle_request(st, poster, "O", style_fn,
                                 {"turn_id": "T1", "text": text, "slot": 1, "mention_author": True})
    assert answer == {"ok": True}
    assert poster.posts[0][2].startswith("<@U1> ")
    assert all(len(post[2]) <= 3000 for post in poster.posts)


def test_unknown_or_closed_turn_id_is_refused(tmp_path):
    st, poster, style_fn = make(tmp_path)
    assert sayd.handle_request(st, poster, "O", style_fn, {"turn_id": "TNOPE", "text": "x"}) == {"ok": False}
    st.close_turn("T1")
    assert sayd.handle_request(st, poster, "O", style_fn, {"turn_id": "T1", "text": "x"}) == {"ok": False}
    assert poster.posts == []


def test_forged_channel_thread_and_owner_fields_are_ignored_or_refused(tmp_path):
    st, poster, style_fn = make(tmp_path)
    forged = {
        "turn_id": "T1", "text": "x",
        "channel": "CEVIL", "thread_ts": "999.9", "owner_id": "UEVIL",
        "channel_id": "CEVIL", "target": ["CEVIL", "999.9"],
    }
    assert sayd.handle_request(st, poster, _HH_OWNER, style_fn, forged) == {"ok": True}
    # The post went to the trusted binding; the forged ids never mattered.
    assert poster.posts == [("C1", "1.0", "x", {"username": "H_H"})]
    assert poster.dms == []
    # owner_dm on a task turn is refused: everything but the wrap-up summary
    # stays in the originating thread (owner's decision).
    assert sayd.handle_request(st, poster, _HH_OWNER, style_fn, {**forged, "owner_dm": True}) == {"ok": False}
    assert poster.dms == [] and poster.posts == [("C1", "1.0", "x", {"username": "H_H"})]


def test_owner_dm_is_wrapup_only_and_refusal_is_audited(tmp_path):
    # Bug caught: a task turn DM'ing the owner instead of asking in the thread
    # (live: «Нужно решение: …» went to DM during a thread task).
    st, poster, style_fn = make(tmp_path)
    records = []
    audit = type("A", (), {"record": staticmethod(lambda *a, **k: records.append((a, k)))})()
    base = {"turn_id": "T1", "text": "нужно решение"}
    assert sayd.handle_request(st, poster, "O", style_fn, {**base, "owner_dm": True}, audit) == {"ok": False}
    assert poster.dms == []
    assert records and records[0][1].get("reason") == sayd.OWNER_DM_REFUSED
    # The same request on a wrap-up turn goes to the COORDINATOR INBOX
    # (17.12.2026): the wrap-up authority stays, only the delivery moved.
    st.open_turn("WRAP", "general", [], now="2026-11-02", authority="wrapup")
    box_records = []

    class Box:
        def submit(self, key, title, body):
            box_records.append((key, title, list(body)))
            return True

    assert sayd.handle_request(st, poster, "O", style_fn, {"turn_id": "WRAP", "text": "итог", "owner_dm": True}, audit,
                               inbox=Box()) == {"ok": True}
    assert poster.dms == []
    assert len(box_records) == 1 and box_records[0][1] == "H_H: итог дня" and "итог" in box_records[0][2][0]


def test_given_inflight_post_when_turn_closes_then_close_waits_and_counts(tmp_path):
    st, poster, style_fn = make(tmp_path)
    other_store = store_mod.Store(tmp_path / "state.db")
    entered, finish, closed = threading.Event(), threading.Event(), threading.Event()

    def post(channel, text, thread_ts=None, **style):
        entered.set()
        assert finish.wait(3)
        poster.posts.append((channel, thread_ts, text, style))

    poster.post = post
    results = []
    worker = threading.Thread(target=lambda: results.append(sayd.handle_request(
        st, poster, "O", style_fn, {"turn_id": "T1", "text": "ответ"})))
    worker.start()
    assert entered.wait(3)
    closer = threading.Thread(target=lambda: (other_store.close_turn("T1"), closed.set()))
    closer.start()
    try:
        assert not closed.wait(0.3)
    finally:
        finish.set()
        worker.join(3)
        closer.join(3)
    assert closed.is_set()
    assert results == [{"ok": True}]
    assert st.turn_info("T1")["posts"] == 1
    assert len(poster.posts) == 1


def test_long_text_is_capped_then_split(tmp_path):
    st, poster, style_fn = make(tmp_path)
    text = "часть " + "x" * 20000
    assert sayd.handle_request(st, poster, "O", style_fn, {"turn_id": "T1", "text": text}) == {"ok": True}
    assert all(len(post[2]) <= 3000 for post in poster.posts)
    assert len(poster.posts) >= 5
    # The visible truncation marker survives the split, on the last part.
    assert "…обрезано" in poster.posts[-1][2]
    assert st.turn_info("T1")["posts"] == 1  # one logical post, several messages


def test_slack_failure_is_refused_without_leaking_text(tmp_path):
    st, poster, style_fn = make(tmp_path)

    class BoomPoster(FakePoster):
        def post(self, channel, text, thread_ts=None, **style):
            raise RuntimeError(f"chat.postMessage failed, header: xo{'xb-FAKE'}")

    answer = sayd.handle_request(st, BoomPoster(), "O", style_fn, {"turn_id": "T1", "text": "x"})
    assert answer == {"ok": False}
    assert st.turn_info("T1")["posts"] == 0


def test_live_socket_round_trip(tmp_path):
    st, poster, style_fn = make(tmp_path, targets=(["C1", "1.0"], ["C2", "5.0"]))
    sock_path = tmp_path / "runtime" / "hh-say.sock"
    sayd.start(sock_path, st, poster, _HH_OWNER, style_fn)
    env = hh_env(tmp_path, HH_SAY_SOCKET=str(sock_path), HH_TURN_ID="T1")
    assert hh_say.run(["--slot", "1"], stdin="первый", env=env) == 0
    # owner_dm on a task turn is refused by the listener now.
    assert hh_say.run(["--owner-dm"], stdin="итог", env=env) == 3
    assert hh_say.run(["--slot", "7"], stdin="мимо", env=env) == 3
    assert poster.posts[0][:3] == ("C1", "1.0", "первый")
    assert poster.dms == []
    assert len(poster.posts) == 1


@pytest.mark.parametrize("response, expected", [(b'{"ok": false}\n', 3), (b'', 1)])
def test_broken_pipe_still_reads_listener_response(tmp_path, response, expected):
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def sendall(self, data):
            raise BrokenPipeError()

        def recv(self, size):
            return response

    env = hh_env(tmp_path, HH_SAY_SOCKET="socket", HH_TURN_ID="T1")
    assert hh_say.run([], stdin="text", env=env, connect=lambda _: Connection()) == expected


def test_socket_refuses_peer_with_different_uid(tmp_path, monkeypatch):
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    sayd.start(path, st, poster, "OWNER", style_fn)
    actual_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: actual_uid + 1)
    env = hh_env(tmp_path, HH_SAY_SOCKET=str(path), HH_TURN_ID="T1")
    assert hh_say.run([], stdin="не публиковать", env=env) == 3
    assert poster.posts == []
    assert st.turn_info("T1")["posts"] == 0


def test_socket_refuses_when_peer_credentials_unavailable(tmp_path, monkeypatch):
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    sayd.start(path, st, poster, "OWNER", style_fn)
    original = socket.socket.getsockopt

    def fail_peer_credentials(sock, level, option, *args):
        if level == socket.SOL_SOCKET and option == socket.SO_PEERCRED:
            raise OSError("unavailable")
        return original(sock, level, option, *args)

    monkeypatch.setattr(socket.socket, "getsockopt", fail_peer_credentials)
    env = hh_env(tmp_path, HH_SAY_SOCKET=str(path), HH_TURN_ID="T1")
    assert hh_say.run([], stdin="не публиковать", env=env) == 3
    assert poster.posts == []


def test_given_wrapup_prompt_when_exact_command_runs_then_the_inbox_receives_summary(tmp_path, monkeypatch):
    st, poster, style_fn = make(tmp_path)
    st.open_turn("WRAP", "general", [], authority="wrapup")
    records = []
    monkeypatch.setattr(sayd, "_deliver_wrapup_inbox",
                        lambda text: records.append(text) or True)
    path = tmp_path / "runtime" / "hh-say.sock"
    sayd.start(path, st, poster, "OWNER", style_fn)
    env = hh_env(tmp_path, HH_SAY_SOCKET=str(path), HH_TURN_ID="WRAP")
    assert hh_say.run(["--owner-dm", "--summary", "итог…"], stdin="", env=env) == 0
    assert poster.posts == [] and poster.dms == []
    assert records == ["итог…"]
    assert st.turn_info("WRAP")["summary_delivered"] is True


def test_given_half_open_client_when_another_client_posts_then_it_is_not_blocked(tmp_path):
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    sayd.start(path, st, poster, "O", style_fn)
    stalled = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stalled.connect(str(path))
    try:
        env = hh_env(tmp_path, HH_SAY_SOCKET=str(path), HH_TURN_ID="T1")
        result = []
        worker = threading.Thread(target=lambda: result.append(hh_say.run([], stdin="ответ", env=env)))
        worker.start()
        worker.join(1)
        assert not worker.is_alive()
        assert result == [0]
        assert len(poster.posts) == 1
    finally:
        stalled.close()


def test_given_crashed_socket_when_listener_restarts_then_it_binds(tmp_path):
    path = tmp_path / "hh.sock"
    first = sayd.make_listener(path)
    first.close()  # crash leaves the filesystem socket behind
    second = sayd.make_listener(path)
    try:
        assert path.exists()
    finally:
        second.close()


def test_given_live_socket_when_second_listener_starts_then_refused(tmp_path):
    path = tmp_path / "hh.sock"
    first = sayd.make_listener(path)
    try:
        with pytest.raises(OSError):
            sayd.make_listener(path)
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(str(path))
        finally:
            probe.close()
    finally:
        first.close()


def test_given_eof_connections_when_handlers_finish_then_registry_is_empty(tmp_path):
    # Round 7, review finding 1 (Codex repro: 500 EOF connections through
    # real serve_forever, "additional completed: 500 retained: 599 alive:
    # 0"): a handler could finish before the serve loop registered it, so
    # done() removed nothing and the closed connection + dead thread were
    # retained until the service stopped. A handler that deregisters
    # ITSELF in finally leaves nothing behind once it finishes.
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handlers = sayd.LiveHandlers()
    server = sayd.make_listener(path)
    serve = threading.Thread(
        target=sayd.serve_forever,
        args=(server, st, poster, "O", style_fn),
        kwargs={"handlers": handlers},
        daemon=True,
        name="hh-say",
    )
    serve.start()
    try:
        for _ in range(500):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(path))
            client.close()  # EOF: the handler finishes at once
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if not [t for t in threading.enumerate() if t.name == "hh-say-conn" and t.is_alive()]:
                break
            threading.Event().wait(0.02)
        assert not [t for t in threading.enumerate() if t.name == "hh-say-conn" and t.is_alive()], \
            "EOF handlers still running after the deadline"
        assert len(handlers) == 0, \
            f"registry retained {len(handlers)} finished handlers"
    finally:
        handlers.stop()
        try:
            server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        server.close()
        serve.join(5)


def test_given_blocked_handler_when_serve_stops_then_no_handler_survives(tmp_path):
    # Round 5, review finding 2 (repro: accept alive False, handler alive
    # True): a connection accepted before the stop has its handler blocked
    # in recv(); the stop must shut every open connection down and
    # bounded-join the handlers, so nothing outlives the serve thread.
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    thread = sayd.start(path, st, poster, "O", style_fn)
    for _ in range(150):
        if path.exists():
            break
        threading.Event().wait(0.02)
    stalled = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stalled.connect(str(path))  # accepted; its handler blocks in recv()
    try:
        for _ in range(150):
            if [t for t in threading.enumerate() if t.name == "hh-say-conn"]:
                break
            threading.Event().wait(0.02)
        assert [t for t in threading.enumerate() if t.name == "hh-say-conn"]
        thread.stop()  # type: ignore[attr-defined]
        thread.join(5)
        assert not thread.is_alive()
        assert not [t for t in threading.enumerate() if t.name == "hh-say-conn"]
    finally:
        stalled.close()


def test_given_start_delayed_until_stop_when_handler_runs_then_no_request_dispatched(tmp_path, monkeypatch):
    # Round 7, review finding 2 (Codex repro "late-dispatch rc: 5 ... request
    # after stop: [True]"): an accepted connection whose thread starts only
    # after stop() returned used to read and dispatch its request. The
    # handler must see stopping at its first statement and exit without
    # reading or dispatching anything.
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    stopped = threading.Event()
    reached = threading.Event()
    original_start = threading.Thread.start

    def delayed_start(self):
        if self.name == "hh-say-conn":
            reached.set()  # the serve loop is between accept and Thread.start
            stopped.wait(10)
        original_start(self)

    monkeypatch.setattr(threading.Thread, "start", delayed_start)
    dispatched = threading.Event()
    original_handle_request = sayd.handle_request

    def spy_handle_request(*args, **kwargs):
        dispatched.set()
        return original_handle_request(*args, **kwargs)

    monkeypatch.setattr(sayd, "handle_request", spy_handle_request)
    thread = sayd.start(path, st, poster, "O", style_fn)
    for _ in range(150):
        if path.exists():
            break
        threading.Event().wait(0.02)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(path))  # accepted; its handler start is delayed
    try:
        assert reached.wait(5)  # the serve loop is holding the start
        try:
            client.sendall(b'{"op": "say", "turn": "T1", "slot": 0, "text": "late"}\n')
        except OSError:
            pass  # the late handler already closed its connection
        thread.stop()  # type: ignore[attr-defined]
        # Round 8 tightening: the handler state asserted at the MOMENT of
        # return, not after a grace wait (the 1 s dispatched probe below is
        # a different claim and stays after this).
        assert not [t for t in threading.enumerate() if t.name == "hh-say-conn" and t.is_alive()], \
            "handler thread alive at the moment the stop returned"
        stopped.set()  # the delayed Thread.start runs only now, after the stop
        thread.join(5)
        assert not thread.is_alive()
        assert not dispatched.wait(1), "request dispatched after the stop"
        assert not [t for t in threading.enumerate() if t.name == "hh-say-conn"], \
            "handler started after the stop outlives it"
    finally:
        client.close()
        for _ in range(150):  # let a leaked handler finish before the next test
            if not [t for t in threading.enumerate() if t.name == "hh-say-conn"]:
                break
            threading.Event().wait(0.02)


def test_given_register_stalled_across_stop_when_request_arrives_then_not_dispatched(tmp_path, monkeypatch):
    # Round 7, review finding 2 (Codex repro "late-dispatch rc: 5 ... request
    # after stop: [True]"): stop() can return while an accepted connection
    # has started but not registered yet; a request arriving in that gap was
    # read and dispatched after the stop. The handler must register ITSELF
    # as its first statement, see stopping there and exit without work.
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    reached = threading.Event()
    released = threading.Event()
    original_register = sayd.LiveHandlers.register

    def stalled_register(self, conn, thread=None):
        if not self._stopping and not reached.is_set():
            reached.set()  # the connection has started but not registered
            released.wait(10)  # stop() returns inside this gap
        if thread is None:
            return original_register(self, conn)
        return original_register(self, conn, thread)

    monkeypatch.setattr(sayd.LiveHandlers, "register", stalled_register)
    dispatched = threading.Event()
    original_handle_request = sayd.handle_request

    def spy_handle_request(*args, **kwargs):
        dispatched.set()
        return original_handle_request(*args, **kwargs)

    monkeypatch.setattr(sayd, "handle_request", spy_handle_request)
    thread = sayd.start(path, st, poster, "O", style_fn)
    for _ in range(150):
        if path.exists():
            break
        threading.Event().wait(0.02)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(path))  # accepted; its registration is stalled
    try:
        assert reached.wait(5)  # the handler has started, unregistered
        thread.stop()  # type: ignore[attr-defined]
        try:
            client.sendall(b'{"op": "say", "turn": "T1", "slot": 0, "text": "late"}\n')
        except OSError:
            pass  # the late handler already closed its connection
        assert not dispatched.wait(1), "request dispatched after the stop"
        released.set()  # let the stalled registration proceed
        thread.join(5)
        assert not thread.is_alive()
        for _ in range(150):  # the stalled handler exits without work
            if not [t for t in threading.enumerate() if t.name == "hh-say-conn"]:
                break
            threading.Event().wait(0.02)
        assert not [t for t in threading.enumerate() if t.name == "hh-say-conn"], \
            "handler registered after the stop outlives it"
    finally:
        released.set()
        client.close()
        for _ in range(150):
            if not [t for t in threading.enumerate() if t.name == "hh-say-conn"]:
                break
            threading.Event().wait(0.02)


def test_given_first_statement_barrier_when_stop_returns_then_no_handler_alive(tmp_path, monkeypatch):
    # Round 8, review finding (Codex repro "barrier rc: 5 accept: False
    # handler: True"): a handler thread delayed at its first statement until
    # the stop had begun was never registered, so stop() had no joiner for
    # it and main() returned with a live handler that only then exited
    # without work. The accept thread now tracks every handler BEFORE
    # start() and stop() joins the accept thread first and then every
    # tracked handler, so at the moment stop() returns no handler thread
    # is alive — asserted here IMMEDIATELY, with no grace wait.
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    entered = threading.Event()
    original_register = sayd.LiveHandlers.register

    def barriered_register(self, conn, thread=None):
        if not self._stopping and not entered.is_set():
            entered.set()  # this handler is alive and before registration
            deadline = time.monotonic() + 10  # the barrier: leave only
            while not self._stopping and time.monotonic() < deadline:  # once
                threading.Event().wait(0.02)  # the stop has begun
        if thread is None:
            return original_register(self, conn)
        return original_register(self, conn, thread)

    monkeypatch.setattr(sayd.LiveHandlers, "register", barriered_register)
    thread = sayd.start(path, st, poster, "O", style_fn)
    for _ in range(150):
        if path.exists():
            break
        threading.Event().wait(0.02)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.connect(str(path))  # accepted; its handler stops at the barrier
    try:
        assert entered.wait(5)  # the handler is alive, before registration
        thread.stop()  # type: ignore[attr-defined]
        thread.join(5)
        assert not thread.is_alive()
        assert not [t for t in threading.enumerate() if t.name == "hh-say-conn" and t.is_alive()], \
            "main() returned with a live handler thread"
    finally:
        client.close()


def test_socket_file_is_private(tmp_path):
    st, poster, style_fn = make(tmp_path)
    sock_path = tmp_path / "runtime" / "hh-say.sock"
    thread = sayd.start(sock_path, st, poster, _HH_OWNER, style_fn)
    for _ in range(50):
        if sock_path.exists():
            break
        threading.Event().wait(0.02)
    import os
    assert sock_path.exists()
    assert os.stat(sock_path.parent).st_mode & 0o777 == 0o700
    # The daemon owns the socket file; its mode is set by the bind+chmod pair.
    assert os.stat(sock_path).st_mode & 0o777 == 0o600


def test_report_turn_accepts_identical_targets_for_every_slot(tmp_path):
    """r8: a report turn is still ONE thread (r7-C), but each request of the
    turn registers its own identical target, so several IDENTICAL targets
    are the norm; targets outside the turn's single thread stay refused."""
    st, poster, style_fn = make(tmp_path)
    st.open_turn('REP', 'general', [['C1', '1.0', 'U1'], ['C1', '1.0', 'U1']], authority='report')
    base = {'turn_id': 'REP', 'text': 'x'}
    assert sayd.handle_request(st, poster, 'O', style_fn, {**base, 'slot': 2}) == {'ok': True}
    assert sayd.handle_request(st, poster, 'O', style_fn,
                               {**base, 'slot': 1, 'mention_author': True}) == {'ok': True}
    assert [post[:2] for post in poster.posts] == [('C1', '1.0'), ('C1', '1.0')]


def test_a_backlog_turn_keeps_its_low_slots_usable(tmp_path):
    """r8 review: a turn with more requests than the resolver's bound must
    keep its low slots usable - refusing the whole list (slot 1 included)
    would silence the entire answer of an otherwise healthy turn."""
    st, poster, style_fn = make(tmp_path)
    targets = [["C1", "1.0", "U1"]] * 65
    st.open_turn("BIG", "general", targets, authority="report")
    base = {"turn_id": "BIG", "text": "x"}
    assert sayd.handle_request(st, poster, "O", style_fn, {**base, "slot": 1}) == {"ok": True}
    assert sayd.handle_request(st, poster, "O", style_fn, {**base, "slot": 64}) == {"ok": True}
    assert sayd.handle_request(st, poster, "O", style_fn, {**base, "slot": 65}) == {"ok": False}
    assert sayd.handle_request(st, poster, "O", style_fn, {**base, "slot": 0}) == {"ok": False}


def _recv_line(client: socket.socket, timeout_s: float = 5.0) -> bytes | None:
    """Receive one line (or EOF) from a non-blocking-probed socket."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            chunk = client.recv(4096, socket.MSG_DONTWAIT)
        except BlockingIOError:
            threading.Event().wait(0.02)
            continue
        if not chunk:
            return b""  # EOF
        if b"\n" in chunk:
            return chunk
        # A partial line: keep this simple, requests here fit one packet.
        return chunk
    return None


def test_given_handler_start_failure_when_next_client_connects_then_it_is_served(tmp_path, monkeypatch, caplog):
    # Round 9, review finding 1 (repro: an exception from Thread.start()
    # killed the accept thread, the failed client's connection stayed open
    # in `started` and no later client was served): a failed handler start
    # must close that one connection, free its slot and keep accepting -
    # logged once by exception type only, no message text.
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handlers = sayd.LiveHandlers()
    server = sayd.make_listener(path)
    failing = threading.Event()
    original_start = threading.Thread.start

    def failing_start(self):
        if self.name == "hh-say-conn" and failing.is_set():
            raise RuntimeError("can't start new thread")
        original_start(self)

    monkeypatch.setattr(threading.Thread, "start", failing_start)
    serve = threading.Thread(
        target=sayd.serve_forever,
        args=(server, st, poster, "O", style_fn),
        kwargs={"handlers": handlers},
        daemon=True,
        name="hh-say",
    )
    serve.start()
    exhausted = []
    good = None
    try:
        failing.set()
        # Every connection slot fails its handler start; none may be retained.
        for _ in range(sayd.MAX_CONNECTIONS):
            bad = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            bad.connect(str(path))
            exhausted.append(bad)
        for bad in exhausted:
            assert _recv_line(bad) == b"", "the failed client's connection was not closed"
        assert not handlers._started, "failed handler threads are still tracked"
        assert not [t for t in threading.enumerate() if t.name == "hh-say-conn"]
        # The backoff must be bounded: the loop still accepts promptly.
        failing.clear()
        good = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        good.connect(str(path))
        good.sendall(b'{"turn_id": "T1", "text": "ok"}\n')
        answer = _recv_line(good)
        assert answer is not None and json.loads(answer.decode()) == {"ok": True}
        assert poster.posts == [("C1", "1.0", "ok", {"username": "H_H"})]
        assert serve.is_alive(), "the accept thread died on a failed handler start"
        assert not handlers.dead()
        joined = "\n".join(record.getMessage() for record in caplog.records)
        assert "RuntimeError" in joined, "the failure is logged by type"
        assert "can't start new thread" not in joined, "no exception message text in the log"
    finally:
        failing.clear()
        if good is not None:
            good.close()
        for bad in exhausted:
            bad.close()
        handlers.stop()
        try:
            server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        server.close()
        serve.join(5)


def test_given_unexpected_accept_exception_when_thread_ends_then_hh_say_is_dead(tmp_path, monkeypatch, caplog):
    # Round 9, review finding 1 (the other half): an unexpected exception
    # that ends the accept thread must mark hh-say dead - the listener then
    # stops covering the dead endpoint with fresh heartbeats. Never silent:
    # one error line with the exception type only.
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handlers = sayd.LiveHandlers()
    server = sayd.make_listener(path)
    exploded = threading.Event()
    original_track = sayd.LiveHandlers.track

    def exploding_track(self, conn, thread):
        if not exploded.is_set():
            exploded.set()
            raise ValueError("boom")
        return original_track(self, conn, thread)

    monkeypatch.setattr(sayd.LiveHandlers, "track", exploding_track)
    serve = threading.Thread(
        target=sayd.serve_forever,
        args=(server, st, poster, "O", style_fn),
        kwargs={"handlers": handlers},
        daemon=True,
        name="hh-say",
    )
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        with caplog.at_level(logging.ERROR):
            serve.start()
            client.connect(str(path))
            assert exploded.wait(5)
            serve.join(5)
            assert not serve.is_alive(), "the accept thread must end"
            assert handlers.dead(), "hh-say is marked dead"
        joined = "\n".join(record.getMessage() for record in caplog.records)
        assert "ValueError" in joined, "the death is logged by type"
        assert "boom" not in joined, "no exception message text in the log"
    finally:
        client.close()
        try:
            server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        server.close()
        serve.join(5)


def test_given_transient_accept_error_when_retried_then_accepting_continues(tmp_path, monkeypatch, caplog):
    # Round 10, review finding 1 (repro: accept() raising OSError(EMFILE)
    # ended the accept thread while is_dead stayed False and heartbeats kept
    # covering the dead endpoint): transient accept errors are retried in
    # place with a bounded backoff and the next client is served normally.
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handlers = sayd.LiveHandlers()
    server = sayd.make_listener(path)

    class FlakyAccept:
        """A real listener whose accept() fails twice with EMFILE first."""

        def __init__(self, sock: socket.socket, failures: int):
            self._sock = sock
            self._failures = failures

        def accept(self):
            if self._failures > 0:
                self._failures -= 1
                raise OSError(errno.EMFILE, "accept failing (fictional)")
            return self._sock.accept()

        def __getattr__(self, name):
            return getattr(self._sock, name)

    serve = threading.Thread(
        target=sayd.serve_forever,
        args=(FlakyAccept(server, 2), st, poster, "O", style_fn),
        kwargs={"handlers": handlers},
        daemon=True,
        name="hh-say",
    )
    client = None
    try:
        with caplog.at_level(logging.WARNING):
            serve.start()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(str(path))
            client.sendall(b'{"turn_id": "T1", "text": "ok"}\n')
            answer = _recv_line(client)
        assert answer is not None and json.loads(answer.decode()) == {"ok": True}
        assert poster.posts == [("C1", "1.0", "ok", {"username": "H_H"})]
        assert serve.is_alive(), "the accept thread died on transient accept errors"
        assert not handlers.dead()
        joined = "\n".join(record.getMessage() for record in caplog.records)
        assert "EMFILE" in joined, "the retry is logged with the errno NAME"
    finally:
        if client is not None:
            client.close()
        handlers.stop()
        try:
            server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        server.close()
        serve.join(5)


@pytest.mark.parametrize("accept_errno,expected_attempts", [(errno.EMFILE, 4), (errno.EACCES, 1)])
def test_given_persistent_accept_error_when_loop_ends_then_hh_say_is_dead(tmp_path, monkeypatch, accept_errno, expected_attempts):
    # Round 10, review finding 1 (the silent half-alive state): a persistent
    # EMFILE is retried a bounded number of times and then given up, an
    # unknown OSError is not retried at all - either way the loop ends and
    # the finally marks hh-say dead, so nobody accepts silently anymore.
    st, poster, style_fn = make(tmp_path)
    path = tmp_path / "runtime" / "hh-say.sock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handlers = sayd.LiveHandlers()
    server = sayd.make_listener(path)

    class NeverAccepts:
        def __init__(self, sock: socket.socket):
            self._sock = sock
            self.attempts = 0

        def accept(self):
            self.attempts += 1
            raise OSError(accept_errno, "accept failing (fictional)")

        def __getattr__(self, name):
            return getattr(self._sock, name)

    flaky = NeverAccepts(server)
    monkeypatch.setattr(sayd, "ACCEPT_RETRY_LIMIT", 3)
    monkeypatch.setattr(sayd, "ACCEPT_RETRY_BACKOFF_S", 0.01)
    monkeypatch.setattr(sayd, "ACCEPT_RETRY_BACKOFF_MAX_S", 0.02)
    serve = threading.Thread(
        target=sayd.serve_forever,
        args=(flaky, st, poster, "O", style_fn),
        kwargs={"handlers": handlers},
        daemon=True,
        name="hh-say",
    )
    try:
        serve.start()
        serve.join(5)
        assert not serve.is_alive(), "the accept thread must end"
        assert handlers.dead(), "hh-say is marked dead"
        assert flaky.attempts == expected_attempts
    finally:
        try:
            server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        server.close()
        serve.join(5)
