"""Owner digest of the watch queue (task #65). Synthetic items only; no Slack, no model."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tools.hh import digest, hh_say, sayd
from tools.hh import store as store_mod

PARIS = ZoneInfo("Europe/Paris")
OWNER = _HH_OWNER
WORK = "C0WORK0001"
STAFF = "U0STAFF001"
SINK = {"mode": "owner_dm_digest", "times": ["10:00", "13:00", "16:00", "19:00"],
        "tz": "Europe/Paris", "weekdays": ["mon", "tue", "wed", "thu", "fri"],
        "urgent_outside_hours": True}


def paris(*args) -> float:
    return datetime(*args, tzinfo=PARIS).timestamp()


class Audit:
    def __init__(self):
        self.records = []

    def record(self, kind, **fields):
        self.records.append((kind, fields))

    def kinds(self):
        return [k for k, _ in self.records]


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Sender:
    def __init__(self, fail=0):
        self.texts = []
        self.fail = fail

    def __call__(self, text):
        if self.fail:
            self.fail -= 1
            return False
        self.texts.append(text)
        return True


def add(st, ts, *, urgency="today", route="owner", summary="Синтетический вопрос", now=0.0):
    item = {"channel": WORK, "ts": ts, "who": STAFF, "summary": summary,
            "permalink": f"https://slack.com/archives/{WORK}/p{ts.replace('.', '')}",
            "route": route, "urgency": urgency}
    assert st.watch_settle([], item, now=now)


def make(tmp_path, t, *, sink=None, sender=None, db="state.db"):
    st = store_mod.Store(tmp_path / db)
    audit = Audit()
    clock = Clock(t)
    sender = sender or Sender()
    routes = {"watch": {"sink": dict(SINK, **(sink or {}))}}
    dg = digest.Digest(store=st, audit=audit, send=sender, routes=lambda: routes, now=clock)
    return dg, st, audit, clock, sender


# --- config ---------------------------------------------------------------------
def test_shipped_routes_turn_the_digest_on_with_paris_schedule():
    import tomllib
    from pathlib import Path
    routes = tomllib.loads((Path(__file__).resolve().parents[1] / "tools/hh/routes.toml").read_text())
    cfg = digest.sink_settings(routes)
    assert cfg.on and cfg.times == ((10, 0), (13, 0), (16, 0), (19, 0))
    assert cfg.weekdays == frozenset(range(7)) and cfg.urgent_outside_hours
    assert str(cfg.tz) == "Europe/Paris"


@pytest.mark.parametrize("bad", [{"mode": "none"}, {"times": ["25:00"]}, {"tz": "Mars/Base"},
                                 {"weekdays": ["funday"]}, {"times": "10:00"},
                                 {"urgent_outside_hours": "yes"}, {"weekdays": []}])
def test_broken_or_none_sink_is_off(bad):
    assert not digest.sink_settings({"watch": {"sink": dict(SINK, **bad)}}).on


# --- schedule in Paris, DST included --------------------------------------------
def test_last_slot_uses_paris_wall_clock_in_winter_and_summer():
    cfg = digest.sink_settings({"watch": {"sink": SINK}})
    # Winter (CET, UTC+1) and summer (CEST, UTC+2): 10:00 local both times.
    assert digest.last_slot(paris(2026, 11, 26, 10, 30), cfg) == paris(2026, 11, 26, 10, 0)
    assert digest.last_slot(paris(2026, 7, 2, 13, 0), cfg) == paris(2026, 7, 2, 13, 0)
    assert paris(2026, 11, 26, 10, 0) % 86400 != paris(2026, 7, 2, 10, 0) % 86400


def test_dst_switch_days():
    cfg = digest.sink_settings({"watch": {"sink": dict(SINK, weekdays=["mon", "tue", "wed", "thu", "fri", "sat", "sun"])}})
    # 29.03.2026: clocks go forward; 25.10.2026: clocks go back. 10:00 local stays 10:00.
    spring = digest.last_slot(paris(2026, 3, 29, 10, 1), cfg)
    autumn = digest.last_slot(paris(2026, 10, 25, 10, 1), cfg)
    assert datetime.fromtimestamp(spring, PARIS).hour == 10
    assert datetime.fromtimestamp(autumn, PARIS).hour == 10
    assert paris(2026, 3, 29, 10, 0) - paris(2026, 3, 28, 19, 0) == 14 * 3600
    assert digest.last_slot(paris(2026, 3, 29, 10, 1), cfg) - digest.last_slot(paris(2026, 3, 28, 19, 1), cfg) == 14 * 3600
    assert digest.last_slot(paris(2026, 10, 25, 10, 1), cfg) - digest.last_slot(paris(2026, 10, 24, 19, 1), cfg) == 16 * 3600


def test_weekend_slot_is_friday_evening():
    cfg = digest.sink_settings({"watch": {"sink": SINK}})
    assert digest.last_slot(paris(2026, 11, 29, 12, 0), cfg) == paris(2026, 11, 27, 19, 0)  # Sunday
    assert not digest.in_hours(paris(2026, 11, 29, 12, 0), cfg)
    assert digest.in_hours(paris(2026, 11, 26, 12, 0), cfg)
    assert not digest.in_hours(paris(2026, 11, 26, 22, 0), cfg)


# --- sending -------------------------------------------------------------------------
def test_empty_queue_sends_nothing(tmp_path):
    dg, _st, _a, clock, sender = make(tmp_path, paris(2026, 11, 26, 10, 0, 5))
    assert dg.tick() == 0
    clock.t = paris(2026, 11, 26, 13, 0, 5)
    assert dg.tick() == 0
    assert sender.texts == []


def test_off_mode_sends_nothing(tmp_path):
    dg, st, _a, _c, sender = make(tmp_path, paris(2026, 11, 26, 10, 0, 5), sink={"mode": "none"})
    add(st, "1000.000001", urgency="now")
    add(st, "1000.000002")
    assert dg.tick() == 0 and sender.texts == []


def test_urgent_item_goes_at_once_not_others(tmp_path):
    dg, st, audit, clock, sender = make(tmp_path, paris(2026, 11, 26, 11, 0))
    dg.tick()  # the 10:00 slot of an empty queue is closed
    add(st, "1000.000001", urgency="now", route="orca-bus")
    add(st, "1000.000002")
    assert dg.tick() == 1
    assert len(sender.texts) == 1 and sender.texts[0].startswith("Срочно из Slack: 1")
    assert "1000.000002".replace(".", "") not in sender.texts[0]
    assert dg.tick() == 0
    clock.t = paris(2026, 11, 26, 13, 0, 1)
    assert dg.tick() == 1
    assert sender.texts[1].startswith("Очередь из Slack: 1") and "*Передано дальше*" in sender.texts[1]
    assert "watch-digest-sent" in audit.kinds()


def test_urgent_outside_hours_flag(tmp_path):
    night = paris(2026, 11, 26, 23, 0)
    dg, st, _a, clock, sender = make(tmp_path, night, sink={"urgent_outside_hours": False})
    dg.tick()
    add(st, "1000.000001", urgency="now")
    assert dg.tick() == 0 and sender.texts == []
    clock.t = paris(2026, 11, 27, 7, 0)  # still outside the working hours
    assert dg.tick() == 0
    clock.t = paris(2026, 11, 27, 10, 0, 1)  # working hours: it goes once
    assert dg.tick() == 1 and len(sender.texts) == 1 and "1000000001" in sender.texts[0]
    assert dg.tick() == 0


def test_night_and_weekend_items_wait_for_next_summary(tmp_path):
    dg, st, _a, clock, sender = make(tmp_path, paris(2026, 11, 27, 19, 0, 1))  # Friday 19:00
    dg.tick()
    add(st, "1000.000001")
    clock.t = paris(2026, 11, 28, 12, 0)  # Saturday
    assert dg.tick() == 0
    clock.t = paris(2026, 11, 30, 9, 59)  # Monday before 10
    assert dg.tick() == 0
    clock.t = paris(2026, 11, 30, 10, 0, 3)
    assert dg.tick() == 1 and len(sender.texts) == 1


def test_no_resend_after_restart(tmp_path):
    t = paris(2026, 11, 26, 10, 0, 5)
    dg, st, _a, _c, sender = make(tmp_path, t)
    add(st, "1000.000001", urgency="now")
    add(st, "1000.000002")
    assert dg.tick() == 2  # urgent + the 10:00 summary
    st.close() if hasattr(st, "close") else None
    dg2, st2, _a2, _c2, sender2 = make(tmp_path, t + 30)
    assert dg2.tick() == 0 and sender2.texts == []
    rows = st2.watch_unsent_items(max_attempts=5)
    assert rows == []


def test_failed_send_retries_with_limit_and_never_duplicates(tmp_path):
    t = paris(2026, 11, 26, 11, 0)
    sender = Sender(fail=2)
    dg, st, audit, clock, _ = make(tmp_path, t, sender=sender)
    dg.tick()
    add(st, "1000.000001", urgency="now")
    assert dg.tick() == 0
    assert dg.tick() == 0  # backoff: no hammering
    clock.t += digest.RETRY_AFTER_S
    assert dg.tick() == 0  # second failure
    clock.t += digest.RETRY_AFTER_S
    assert dg.tick() == 1
    clock.t += digest.RETRY_AFTER_S
    assert dg.tick() == 0
    assert len(sender.texts) == 1
    assert audit.kinds().count("watch-digest-failed") == 2


def test_gives_up_after_max_attempts(tmp_path):
    sender = Sender(fail=100)
    dg, st, audit, clock, _ = make(tmp_path, paris(2026, 11, 26, 11, 0), sender=sender)
    dg.tick()
    add(st, "1000.000001", urgency="now")
    for _ in range(digest.MAX_ATTEMPTS + 3):
        dg.tick()
        clock.t += digest.RETRY_AFTER_S
    assert audit.kinds().count("watch-digest-failed") == digest.MAX_ATTEMPTS
    assert "watch-digest-gave-up" in audit.kinds()
    assert st.watch_unsent_items(max_attempts=digest.MAX_ATTEMPTS) == []
    assert len(st.watch_queue_items()) == 1  # still readable with hh-queue


def test_long_summary_is_clipped_with_tail(tmp_path):
    items = [{"channel": WORK, "ts": f"1000.{i:06d}", "who": STAFF, "summary": "x" * 150,
              "permalink": f"https://slack.com/archives/{WORK}/p1000{i:06d}", "route": "local",
              "urgency": "today"} for i in range(60)]
    text, included = digest.render(items, title="Очередь из Slack")
    assert len(text) <= digest.MESSAGE_LIMIT
    assert text.startswith("Очередь из Slack: 60")
    assert f"ещё {60 - len(included)} в hh-queue" in text
    assert 0 < len(included) < 60


def test_clipped_items_stay_for_the_next_summary(tmp_path):
    dg, st, _a, clock, sender = make(tmp_path, paris(2026, 11, 26, 10, 30))
    dg.tick()
    for i in range(40):
        add(st, f"1000.{i:06d}", summary="y" * 150, now=float(i))
    clock.t = paris(2026, 11, 26, 13, 0, 1)
    assert dg.tick() == 1
    left = len(st.watch_unsent_items(max_attempts=5))
    assert 0 < left < 40 and f"ещё {left} в hh-queue" in sender.texts[0]


def test_item_format_and_grouping():
    items = [{"channel": WORK, "ts": "1000.000001", "who": STAFF, "summary": "Вопрос <!channel> & ссылка",
              "permalink": "https://slack.com/archives/C0WORK0001/p1000000001", "route": "orca-bus", "urgency": "today"},
             {"channel": WORK, "ts": "1000.000002", "who": STAFF, "summary": "Местный вопрос",
              "permalink": "https://slack.com/archives/C0WORK0001/p1000000002", "route": "local", "urgency": "today"}]
    text, _ = digest.render(items, title="Очередь из Slack")
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text
    assert f"<#{WORK}> · <@{STAFF}>" in text
    assert "<https://slack.com/archives/C0WORK0001/p1000000001|сообщение>" in text
    assert text.index("*orca-bus*") < text.index("*Решить на месте*")


def test_item_line_collapses_model_whitespace_to_one_space():
    item = {"channel": WORK, "ts": "1000.000001", "who": STAFF,
            "summary": "Вопрос\r\nс \tпереносом\rи хвостом", "route": "owner", "urgency": "today"}
    line = digest.item_line(item)
    assert "\r" not in line and "\t" not in line and "\n" not in line
    assert "Вопрос с переносом и хвостом" in line


def test_routes_reader_picks_up_mode_none_without_restart(tmp_path):
    import os
    path = tmp_path / "routes.toml"
    path.write_text('[watch.sink]\nmode = "owner_dm_digest"\n')
    reader = digest.RoutesReader(path)
    assert digest.sink_settings(reader()).on
    path.write_text('[watch.sink]\nmode = "none"\n')
    os.utime(path, (1, 12345))
    assert not digest.sink_settings(reader()).on
    path.write_text('[watch.sink\nbroken')
    os.utime(path, (1, 23456))
    assert not digest.sink_settings(reader()).on


# --- sayd: the watch-digest kind --------------------------------------------------------
class Poster:
    def __init__(self):
        self.posts = []
        self.dms = []

    def open_dm(self, user):
        self.dms.append(user)
        return "D0OWNER001"

    def post(self, channel, text, thread_ts=None, **style):
        self.posts.append((channel, text, thread_ts))
        return "1.1"


def test_sayd_posts_digest_only_to_the_owner():
    poster, audit = Poster(), Audit()
    assert sayd.post_watch_digest(poster, OWNER, OWNER, "Очередь из Slack: 1", audit=audit)
    assert poster.dms == [OWNER] and poster.posts[0][0] == "D0OWNER001"
    assert not sayd.post_watch_digest(poster, OWNER, STAFF, "Очередь из Slack: 1", audit=audit)
    assert not sayd.post_watch_digest(poster, "", "", "Очередь из Slack: 1", audit=audit)
    assert not sayd.post_watch_digest(poster, OWNER, OWNER, "x" * 5000, audit=audit)
    assert len(poster.posts) == 1
    assert [f["reason"] for k, f in audit.records if k == "say-refused"] == [sayd.WATCH_DIGEST_REFUSED] * 3


def test_sayd_socket_refuses_watch_digest_kind_for_anyone(tmp_path):
    st = store_mod.Store(tmp_path / "state.db")
    poster, audit = Poster(), Audit()
    for request in ({"turn_id": "watch-digest", "text": "x", "owner_dm": True},
                    {"turn_id": "t-1", "kind": "watch-digest", "text": "x", "owner_dm": True},
                    {"turn_id": "watch-digest", "text": "x", "slot": 1}):
        assert sayd.handle_request(st, poster, OWNER, lambda p: {}, request, audit) == {"ok": False}
    assert poster.posts == [] and poster.dms == []
    assert [f["reason"] for _k, f in audit.records] == [sayd.WATCH_DIGEST_REFUSED] * 3


def test_sayd_owner_dm_outside_wrapup_still_refused(tmp_path):
    st = store_mod.Store(tmp_path / "state.db")
    poster, audit = Poster(), Audit()
    request = {"turn_id": "turn-x", "text": "x", "owner_dm": True}
    assert sayd.handle_request(st, poster, OWNER, lambda p: {}, request, audit) == {"ok": False}
    assert ("say-refused", {"reason": sayd.OWNER_DM_REFUSED, "turn_id": "turn-x"}) in audit.records
    assert poster.posts == []


def test_hh_say_client_has_no_digest_kind():
    built = hh_say.build_request(["--owner-dm", "x"], "", {"HH_SAY_SOCKET": "/s", "HH_TURN_ID": "t"})
    assert built is not None and "kind" not in built[0]
    with pytest.raises(SystemExit):
        hh_say.build_request(["--kind", "watch-digest", "x"], "", {"HH_SAY_SOCKET": "/s", "HH_TURN_ID": "t"})


def test_listener_wiring_sends_only_to_configured_owner(tmp_path, monkeypatch):
    from tools.hh import listener
    st = store_mod.Store(tmp_path / "state.db")
    poster, audit = Poster(), Audit()
    routes_file = tmp_path / "routes.toml"
    routes_file.write_text(f'[roles]\nowner = "{_HH_OWNER}"\n[watch.sink]\nmode = "owner_dm_digest"\n')
    monkeypatch.setattr(listener, "ROUTES_FILE", routes_file)
    import tomllib
    dg = listener._owner_digest(st, audit, poster, tomllib.loads(routes_file.read_text()))
    assert dg.send("Срочно из Slack: 1") is True
    assert poster.dms == [OWNER]
    bad = listener._owner_digest(st, audit, poster, {"roles": {"owner": "U0OTHER0001"}})
    assert bad.send("Срочно из Slack: 1") is False and len(poster.posts) == 1
