"""The real claude callers bind to ClaudeCli.__call__.

Finding B6: the runner and wrap-up passed `turn_dir` but the signature had no
such parameter — every real turn would die with a TypeError. Here the actual
ClaudeCli drives the actual callers with subprocess faked, so signature drift
fails in tests, not at 21:00.
"""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)
import inspect
import pathlib
import subprocess

from tools.hh import orchestrator, store as store_mod, turns, wrapup


def test_cli_signature_accepts_every_kwarg_the_callers_pass():
    params = inspect.signature(orchestrator.ClaudeCli.__call__).parameters
    # TurnRunner._model_turn passes exactly this set:
    for kwarg in ("turn_dir", "prompt", "session_id", "first", "authority", "settings_path", "env"):
        assert kwarg in params, kwarg


def make_runner(tmp_path, claude):
    st = store_mod.Store(tmp_path / "state.db")

    class FakePoster:
        def post_thread(self, channel, thread_ts, text, **style):
            return "1.5"

        def update(self, channel, ts, text):
            pass

    spy = type("A", (), {"record": staticmethod(lambda kind, **fields: None)})()
    return turns.TurnRunner(
        store=st, audit=spy, poster=FakePoster(), state_dir=tmp_path,
        claude=claude,
        replies=lambda channel, ts, limit, cursor=None: [], now=lambda: 1000.0,
        day=lambda: "2026-11-02", profile_style=lambda profile: {"username": "H_H"},
    ), st


def event():
    return {
        "event_id": "E1", "channel": "C1", "thread_ts": "1.0", "user": "U1",
        "ts": "10.0", "text": "вопрос", "profile": "general",
        "authority": "report", "ack_ts": "1.1",
    }


def test_turn_runner_drives_the_real_cli_without_signature_error(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["cwd"] = str(kwargs.get("cwd"))
        return subprocess.CompletedProcess(argv, 0, "ответ", "")

    monkeypatch.setattr(orchestrator.subprocess, "run", fake_run)
    runner, _st = make_runner(tmp_path, orchestrator.ClaudeCli())
    runner.run_batch("general", [event()])
    # The binary was really asked for, and it ran inside a turn directory.
    assert seen["argv"][0] == "claude"
    cwd = pathlib.Path(seen["cwd"])
    assert cwd.parent == tmp_path and cwd.name.startswith("turn-")
    assert seen["argv"][seen["argv"].index("--settings") + 1].endswith("settings.json")


def test_wrapup_drives_the_real_cli_without_signature_error(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["cwd"] = str(kwargs.get("cwd"))
        return subprocess.CompletedProcess(argv, 0, "итог", "")

    monkeypatch.setattr(orchestrator.subprocess, "run", fake_run)
    st = store_mod.Store(tmp_path / "state.db")
    st.begin_turn("general", "2026-11-02", "task")
    st.end_turn("general", "2026-11-02", authority="task")
    records = []
    audit = type("A", (), {"record": staticmethod(lambda kind, **fields: records.append((kind, fields)))})()
    # The real ClaudeCli must accept close_profile's exact keyword set; without
    # a listener the summary never posts, so the wrap-up honestly reports
    # "failed" instead of closing the day.
    result = wrapup.close_profile(
        "general",
        store=st,
        claude=orchestrator.ClaudeCli(),
        owner_id=_HH_OWNER,
        state_dir=tmp_path,
        socket_path=str(tmp_path / "hh-say.sock"),
        day=lambda: "2026-11-02",
        audit=audit,
    )
    assert result == "failed"
    assert seen["argv"][0] == "claude"
    assert seen["argv"][seen["argv"].index("--resume") + 1]
    assert st.day_status("general", "2026-11-02", authority="task")[0] == "open"
