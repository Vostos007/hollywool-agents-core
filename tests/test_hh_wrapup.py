"""21:00 wrap-up: same profile lock as turns; the day closes only after the summary posted."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import dataclasses
import json

import pytest

from tools.hh import deny_hook, lock, orchestrator, store as store_mod, wrapup


@dataclasses.dataclass
class FakeClaude:
    calls: list = dataclasses.field(default_factory=list)
    rc: int = 0
    post: bool = True
    stdout: str = '{"result": "итог дня"}'
    stderr: str = ""

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.post and self.store is not None:
            # The listener counts the hh-say post for the turn in flight.
            self.store.count_turn_post(kwargs["env"]["HH_TURN_ID"], summary=True)
        return self.rc, self.stdout, self.stderr

    store = None


def make(tmp_path, *, rc=0, post=True):
    st = store_mod.Store(tmp_path / "state.db")
    claude = FakeClaude(rc=rc, post=post)
    claude.store = st
    records = []

    def run_close(profile, *, lock_wait_s=0.5):
        return wrapup.close_profile(
            profile,
            store=st,
            claude=claude,
            owner_id=_HH_OWNER,
            state_dir=tmp_path,
            socket_path=str(tmp_path / "hh-say.sock"),
            day=lambda: "2026-11-02",
            audit=type("A", (), {"record": staticmethod(lambda kind, **fields: records.append((kind, fields)))})(),
            lock_wait_s=lock_wait_s,
        )

    return run_close, st, claude, records


def open_day(st):
    st.begin_turn("general", "2026-11-02", "task")
    st.end_turn("general", "2026-11-02", authority="task")


def test_never_resume_report_or_legacy_sessions_even_on_catchup(tmp_path):
    _, st, claude, _ = make(tmp_path)
    for authority in ('report', 'report/U1', 'legacy'):
        st.begin_turn('general', '2026-11-02', authority)
        st.end_turn('general', '2026-11-02', authority=authority)
    audit = type('A', (), {'record': staticmethod(lambda *a, **k: None)})()
    for authority in ('report', 'report/U1', 'legacy'):
        assert wrapup.close_profile('general', store=st, claude=claude, owner_id='O',
            state_dir=tmp_path, socket_path='', day=lambda: '2026-11-02',
            audit=audit, authority=authority) == 'skipped'
    wrapup.catch_up(st, '2026-11-03', claude=claude, owner_id='O',
        state_dir=tmp_path, socket_path='', audit=audit)
    assert claude.calls == []


def test_given_report_wrapup_when_following_prompt_then_hh_say_is_allowed():
    command = 'hh-say --owner-dm --summary "итог…"'
    assert command in wrapup.WRAPUP_PROMPT
    permissions = orchestrator.settings_for("report")["permissions"]
    assert "Bash(hh-say:*)" in permissions["allow"]
    assert "Bash" not in permissions["deny"]
    assert deny_hook.decide("Bash", {"command": command}, "report") is None


def test_summary_receives_only_audit_counts_not_audit_text(tmp_path):
    import json

    run_close, st, claude, _ = make(tmp_path)
    open_day(st)
    records = [
        {'kind': 'routed', 'profile': 'general', 'authority': 'task', 'text': 'PRIVATE TASK'},
        {'kind': 'routed', 'profile': 'general', 'authority': 'report', 'text': 'PRIVATE REPORT'},
        {'kind': 'routed', 'profile': 'other', 'authority': 'report'},
    ]
    (tmp_path / 'audit-2026-11-02.jsonl').write_text('\n'.join(map(json.dumps, records)))
    assert run_close('general') == 'closed'
    prompt = claude.calls[0]['prompt']
    assert 'task: 1' in prompt and 'report: 1' in prompt
    assert 'PRIVATE' not in prompt


def test_open_day_gets_a_resumed_wrapup_turn_and_closes(tmp_path):
    run_close, st, claude, records = make(tmp_path)
    open_day(st)
    assert run_close("general") == "closed"
    assert len(claude.calls) == 1
    assert claude.calls[0]["first"] is False  # resumes today's session
    assert "итог" in claude.calls[0]["prompt"].lower() or "wrap" in claude.calls[0]["prompt"].lower()
    # The turn was registered owner-DM-only and closed afterwards.
    turn_id = claude.calls[0]["env"]["HH_TURN_ID"]
    info = st.turn_info(turn_id)
    assert info["closed"] is True and info["targets"] == []
    assert st.day_status("general", "2026-11-02", authority="task") == ("closed", 1)
    assert any(kind == "wrapup" for kind, _ in records)


def test_day_without_a_session_is_skipped(tmp_path):
    run_close, st, claude, records = make(tmp_path)
    assert run_close("general") == "skipped"
    assert claude.calls == []


def test_already_closed_day_is_not_touched(tmp_path):
    run_close, st, claude, records = make(tmp_path)
    open_day(st)
    st.close_day("general", "2026-11-02", "task")
    assert run_close("general") == "skipped"
    assert claude.calls == []


def test_failed_wrapup_turn_does_not_close_the_day(tmp_path):
    # Finding C12: a failed wrap-up leaves the day open for the catch-up.
    run_close, st, claude, records = make(tmp_path, rc=1)
    open_day(st)
    assert run_close("general") == "failed"
    assert st.day_status("general", "2026-11-02", authority="task") == ("open", 1)
    assert any(kind == "wrapup-failed" for kind, _ in records)


@pytest.mark.parametrize("stdout", ['{"is_error": true}', 'not json', '[]'])
def test_posted_summary_with_invalid_model_result_does_not_close_day(tmp_path, stdout):
    run_close, st, claude, records = make(tmp_path)
    claude.stdout = stdout
    open_day(st)
    assert run_close("general") == "failed"
    assert st.day_status("general", "2026-11-02", authority="task") == ("open", 1)
    fields = next(fields for kind, fields in records if kind == "wrapup-failed")
    assert fields["posted"] is True
    assert fields["reason"] == ("unknown" if stdout.startswith('{') else "bad_json")


def test_wrapup_failure_records_safe_model_reason(tmp_path):
    run_close, st, claude, records = make(tmp_path, rc=1)
    claude.stdout = json.dumps({"is_error": True, "result": "does not support this model",
                                "terminal_reason": "fictitious_private_phrase"})
    open_day(st)
    assert run_close("general") == "failed"
    fields = next(fields for kind, fields in records if kind == "wrapup-failed")
    assert fields["reason"] == "model_unsupported"
    assert fields["terminal_reason"] == "other"
    assert "fictitious_private_phrase" not in str(records)


@pytest.mark.parametrize("status,expected", [
    (9876543210123456789, None), (429, 429), (True, None),
    (418, None), ("429", None), (429.0, None),
])
def test_wrapup_failure_status_allowlist(tmp_path, status, expected):
    run_close, st, claude, records = make(tmp_path)
    claude.stdout = json.dumps({"is_error": True, "api_error_status": status})
    open_day(st)
    assert run_close("general") == "failed"
    fields = next(fields for kind, fields in records if kind == "wrapup-failed")
    assert fields["api_error_status"] == expected
    assert "api_error_status_other" not in fields


def test_wrapup_without_a_posted_summary_does_not_close_the_day(tmp_path):
    # rc == 0 but the listener counted no hh-say post: nothing went out.
    run_close, st, claude, records = make(tmp_path, post=False)
    open_day(st)
    assert run_close("general") == "failed"
    assert st.day_status("general", "2026-11-02", authority="task") == ("open", 1)
    failed = [fields for kind, fields in records if kind == "wrapup-failed"]
    assert failed and failed[0]["posted"] is False


def test_given_open_previous_day_when_catchup_runs_then_summary_is_posted_before_close(tmp_path):
    run_close, st, claude, records = make(tmp_path)
    open_day(st)
    results = wrapup.catch_up(
        st, "2026-11-03", claude=claude, owner_id="O", state_dir=tmp_path,
        socket_path="", audit=type("A", (), {"record": staticmethod(lambda kind, **fields: records.append((kind, fields)))})(),
    )
    assert results == [("general", "task", "2026-11-02", "closed")]
    assert claude.calls[0]["session_id"] == orchestrator.session_id("general", "2026-11-02", "task")
    assert st.day_status("general", "2026-11-02", authority="task")[0] == "closed"


def test_legacy_catchup_never_resumes_mixed_session(tmp_path):
    _, st, claude, _ = make(tmp_path)
    st.begin_turn("general", "2026-11-02", "legacy")
    st.end_turn("general", "2026-11-02", authority="legacy")
    audit = type("A", (), {"record": staticmethod(lambda *a, **k: None)})()
    results = wrapup.catch_up(st, "2026-11-03", claude=claude, owner_id="O", state_dir=tmp_path,
                              socket_path="", audit=audit)
    assert results == [("general", "legacy", "2026-11-02", "skipped")]
    assert claude.calls == []


def test_catchup_wraps_each_authority_session(tmp_path):
    _, st, claude, _ = make(tmp_path)
    for authority in ("task", "report"):
        st.begin_turn("general", "2026-11-02", authority)
        st.end_turn("general", "2026-11-02", authority=authority)
    audit = type("A", (), {"record": staticmethod(lambda *a, **k: None)})()
    results = wrapup.catch_up(st, "2026-11-03", claude=claude, owner_id="O", state_dir=tmp_path,
                              socket_path="", audit=audit)
    assert {row[1] for row in results} == {"task", "report"}
    assert {row[1]: row[3] for row in results} == {"task": "closed", "report": "skipped"}
    assert {call["session_id"] for call in claude.calls} == {
        orchestrator.session_id("general", "2026-11-02", "task")
    }
    assert all(call["authority"] == "report" for call in claude.calls)


def test_given_failed_catchup_when_retried_then_previous_day_stays_open(tmp_path):
    run_close, st, claude, records = make(tmp_path, rc=1)
    open_day(st)
    results = wrapup.catch_up(st, "2026-11-03", claude=claude, owner_id="O", state_dir=tmp_path,
                               socket_path="", audit=type("A", (), {"record": staticmethod(lambda *a, **k: None)})())
    assert results == [("general", "task", "2026-11-02", "failed")]
    assert st.day_status("general", "2026-11-02", authority="task")[0] == "open"


def test_given_repeated_failed_catchup_when_owner_notified_then_only_one_dm(tmp_path, monkeypatch):
    from tools.hh import sayd

    run_close, st, claude, records = make(tmp_path, rc=1)
    open_day(st)
    class Poster:
        def __init__(self):
            self.messages = []
        def open_dm(self, user):
            return user
        def post(self, channel, text, **kwargs):
            self.messages.append((channel, text))

    poster = Poster()
    delivered = []
    monkeypatch.setattr(sayd, "_deliver_wrapup_inbox", lambda text: delivered.append(text) or True)
    socket_path = tmp_path / "runtime" / "say.sock"
    sayd.start(socket_path, st, poster, "OWNER", lambda profile: {})
    audit = type("A", (), {"record": staticmethod(lambda *a, **k: None)})()
    for _ in range(2):
        wrapup.catch_up(st, "2026-11-03", claude=claude, owner_id="OWNER", state_dir=tmp_path,
                        socket_path=str(socket_path), audit=audit)
    assert len(delivered) == 1  # one coordinator-inbox record, no owner DM
    assert poster.messages == []
    assert st.day_status("general", "2026-11-02", authority="task")[0] == "open"


def test_partial_summary_does_not_close_day_and_notifies_owner_once(tmp_path, monkeypatch):
    from tools.hh import hh_say, sayd

    run_close, st, claude, records = make(tmp_path)
    open_day(st)
    class Poster:
        def __init__(self):
            self.messages = []
            self.summary_parts = 0
        def open_dm(self, user):
            return user
        def post(self, channel, text, **kwargs):
            if text.startswith('S'):
                self.summary_parts += 1
                if self.summary_parts % 2 == 0:
                    raise RuntimeError('failure')
            self.messages.append(text)
    poster = Poster()
    sock = tmp_path / 'runtime' / 'say.sock'
    sayd.start(sock, st, poster, 'OWNER', lambda profile: {})
    # A failing inbox delivery: the summary record never lands, the ordinary
    # notice (no --summary) still does — no partial state with one record.
    inbox_records = []
    def flaky_inbox(text):
        if text.startswith('S'):
            return False
        inbox_records.append(text)
        return True
    monkeypatch.setattr(sayd, "_deliver_wrapup_inbox", flaky_inbox)
    responses = []
    def model(**kwargs):
        env = kwargs['env']
        assert hh_say.run(['--owner-dm', 'ordinary'], stdin='', env=env) == 0
        responses.append(hh_say.run(['--owner-dm', '--summary', 'S' * 4000], stdin='', env=env))
        return 0, ''
    audit = type('A', (), {'record': staticmethod(lambda *a, **k: None)})()
    for _ in range(2):
        assert wrapup.close_profile('general', store=st, claude=model, owner_id='OWNER',
            state_dir=tmp_path, socket_path=str(sock), day=lambda: '2026-11-02', audit=audit) == 'failed'
    assert responses == [3, 3]
    assert st.day_status('general', '2026-11-02', authority="task")[0] == 'open'
    assert sum('Не удалось отправить итог' in msg for msg in inbox_records) == 1
    assert poster.messages == []  # nothing is DM'd to anyone


def test_wrapup_waits_for_the_same_turn_lock_as_turns(tmp_path):
    # Finding C11: while a turn holds the profile lock, the wrap-up does not
    # barge in; when the lock frees within the wait, it proceeds.
    run_close, st, claude, records = make(tmp_path)
    open_day(st)
    lock_path = tmp_path / "turn-general.lock"

    def holder():
        fd = lock.acquire(lock_path)
        lock.release(fd)

    fd = lock.acquire(lock_path)
    # Held lock with a tiny wait: skipped, day untouched.
    assert run_close("general", lock_wait_s=0.1) == "skipped"
    assert claude.calls == []
    assert st.day_status("general", "2026-11-02", authority="task")[0] == "open"
    lock.release(fd)
    # Free lock: the wrap-up runs on the same lock.
    assert run_close("general") == "closed"
    assert len(claude.calls) == 1
