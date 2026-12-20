"""Fresh-session readback, attribution, delayed harm and blind calibration."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hw_outcomes as o


def release(name="color"):
    return {
        "kind": "release",
        "id": name,
        "project": "shop",
        "task": "task-234",
        "sha": "a" * 40,
        "at": "2026-01-01T10:00:00Z",
        "artifact": "Product gallery",
        "title": "Natural colors",
        "benefit": "Fewer color returns",
        "metric": "Returns per 1000 orders",
        "direction": "lower",
        "threshold": 5,
        "guard": "Loading ms",
        "ceiling": 1000,
        "days": 30,
        "risk": True,
    }


def event(name, kind="signal", **fields):
    return dict(
        kind=kind,
        id=name,
        project="shop",
        target="color",
        at="2026-02-02T00:00:00Z",
        **fields,
    )


def test_late_signal_reopens_but_does_not_replace_decision(tmp_path):
    o.record(tmp_path, release())
    o.record(tmp_path, event("closed", "decision", verdict="accept", source="chat"))
    late = event("report-123", source="staff", reason="bug")
    late["at"] = "2026-01-12T00:00:00Z"
    assert o.record(tmp_path, late)
    assert not o.record(tmp_path, late)
    rows = o.read(tmp_path)
    assert o.summary(rows)[0]["status"] == "recheck"
    assert rows[-1]["logged"] > late["at"]
    with pytest.raises(ValueError):
        o.record(tmp_path, dict(late, reason="speed"))
    o.record(tmp_path, dict(
        event("revised", "decision", verdict="partial", source="chat"),
        at=o.now().isoformat().replace("+00:00", "Z"),
    ))
    assert o.summary(o.read(tmp_path))[0]["status"] == "partial"
    assert len(o.read(tmp_path)) == 4


def test_wrong_release_or_cross_project_does_not_count(tmp_path):
    o.record(tmp_path, release())
    bad = event("wrong", source="customer", reason="color")
    for change in (
        {"project": "other"},
        {"target": "missing"},
        {"notes": "raw"},
        {"id": "../x"},
        {"at": "2025-01-01T00:00:00Z"},
        {"source": "bot"},
        {"at": "3025-01-01T00:00:00Z"},
    ):
        with pytest.raises(ValueError):
            o.record(tmp_path, dict(bad, **change))
    with pytest.raises(ValueError):
        o.record(tmp_path, event("fake", "decision", source="board", verdict="accept"))
    assert o.summary(o.read(tmp_path))[0]["status"] == "due"


def test_guard_and_weak_signals(tmp_path):
    o.record(tmp_path, release())
    measurement = event(
        "sample",
        "measure",
        sha="a" * 40,
        stage="after",
        confirmed=True,
        value=2,
        guard=1200,
    )
    for fields in ({"sha": "b" * 40}, {"value": float("nan")}, {"confirmed": 1}):
        with pytest.raises(ValueError):
            o.record(tmp_path, dict(measurement, **fields))
    o.record(tmp_path, measurement)
    assert o.summary(o.read(tmp_path))[0]["status"] == "recheck"
    assert o.summary(o.read(tmp_path))[0]["guard_breaches"] == 1
    run = {"kind": "run", "repo": "shop", "job_id": "job", "task_id": "task-234"}
    back = {"kind": "verdict", "job_id": "job", "verdict": "return"}
    assert o.returns([release()], [run, back]) == {"color": 1}
    assert not o.returns([release(), release("second")], [run, back])
    assert not o.returns([release()], [dict(run, repo="other"), back])


def test_blind_board_readback_and_late_harm(tmp_path):
    from uuid import uuid4

    import hw_outcome_cli as cli

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "decision-board"))
    from receiver import Store

    o.record(tmp_path, release())
    o.record(tmp_path, event("pred", "prediction", verdict="accept", source="judge"))
    packet = cli.snapshot(tmp_path, o.read(tmp_path), "batch")
    path = Path(packet["directory"])
    assert "pred" not in (path / "packet.json").read_text()
    store = Store(path / "receiver", create=True)
    store.init({}, packet["revision"])
    store.save(
        {
            "id": str(uuid4()),
            "revision": packet["revision"],
            "answers": {"q1": "accept", "c1": "PRIVATE"},
        }
    )
    assert "PRIVATE" not in str(cli.receipts(tmp_path, o.read(tmp_path)))
    result = cli.report(tmp_path)
    assert result["calibration"] == {
        "pairs": 1,
        "agree": 1,
        "both_classes": False,
        "advisory": True,
    }
    assert result["items"][0]["status"] == "accept"
    o.record(tmp_path, event("signal", reason="speed", source="monitor"))
    assert cli.report(tmp_path)["items"][0]["status"] == "recheck"
    assert "1 need follow-up" in cli.nightly(tmp_path, [])[0]


def test_chat_is_narrow_and_private(tmp_path):
    import hw_outcome_cli as cli

    for message in ("", "не принимаю", "цитата: принимаю", "принимаю, но ошибка"):
        with pytest.raises(ValueError):
            cli.chat("shop", "color", "private-turn", release()["at"], message)
    row = cli.chat("shop", "color", "private-turn", release()["at"], "Принимаю!")
    assert row["verdict"] == "accept" and "private-turn" not in str(row)
    o.record(tmp_path, release())
    o.record(tmp_path, row)
    with pytest.raises(ValueError):
        o.record(
            tmp_path, event("late", "prediction", verdict="accept", source="judge")
        )


def test_delayed_cross_session_attribution_never_guesses(tmp_path):
    import hw_outcome_cli as cli

    o.record(tmp_path, release())
    o.record(tmp_path, release("color2"))
    report = event("case", "unassigned", source="customer", reason="color")
    del report["target"]
    o.record(tmp_path, report)
    assert cli.report(tmp_path)["unassigned"][0]["candidates"] == ["color", "color2"]
    assert not any(i["signals"] for i in cli.report(tmp_path)["items"])
    o.record(tmp_path, event("identified", "link", signal="case"))
    assert not cli.report(tmp_path)["unassigned"]
    assert [i["signals"] for i in cli.report(tmp_path)["items"]] == [1, 0]
    with pytest.raises(ValueError):
        o.record(
            tmp_path, dict(event("double", "link", signal="case"), target="color2")
        )


def test_old_boards_survive_new_renderers_and_can_be_superseded(tmp_path, monkeypatch):
    from uuid import uuid4

    import hw_outcome_cli as cli

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "decision-board"))
    from receiver import Store

    def vote(key):
        packet = cli.snapshot(tmp_path, o.read(tmp_path), key)
        folder = Path(packet["directory"])
        store = Store(folder / "receiver", create=True)
        store.init({}, packet["revision"])
        store.save(
            {
                "id": str(uuid4()),
                "revision": packet["revision"],
                "answers": {"q1": "accept"},
            }
        )
        return folder

    o.record(tmp_path, release())
    first = vote("z")
    with pytest.raises(ValueError):
        o.record(
            tmp_path, event("pred", "prediction", source="judge", verdict="accept")
        )
    o.record(
        tmp_path,
        event(
            "good",
            "measure",
            sha="a" * 40,
            stage="after",
            confirmed=True,
            value=2,
            guard=300,
        ),
    )
    monkeypatch.setattr(cli.board, "STYLE", cli.board.STYLE.replace("760px", "771px"))
    assert cli.report(tmp_path)["items"][0]["status"] == "accept"
    o.record(tmp_path, event("bug", source="staff", reason="bug"))
    assert cli.report(tmp_path)["items"][0]["status"] == "recheck"
    vote("a")
    assert cli.report(tmp_path)["items"][0]["status"] == "accept"
    o.record(tmp_path, event("older", "decision", source="chat", verdict="return"))
    assert cli.report(tmp_path)["items"][0]["status"] == "accept"
    o.record(
        tmp_path,
        dict(
            event("update", "decision", source="chat", verdict="return"),
            at=o.now().isoformat().replace("+00:00", "Z"),
        ),
    )
    assert cli.report(tmp_path)["items"][0]["status"] == "return"
    (first / "board.html").write_text("corrupt")
    result = cli.report(tmp_path)
    assert result["unavailable_boards"] == 1
    assert result["items"][0]["board_votes"] == {"a": "accept"}
    assert "1 unavailable boards" in cli.nightly(tmp_path, [])[0]


def test_latest_fix_overrides_measurement_without_hiding_reports(tmp_path):
    o.record(tmp_path, release())
    harm = event(
        "harm",
        "measure",
        sha="a" * 40,
        stage="after",
        confirmed=True,
        value=9,
        guard=500,
    )
    fix = dict(
        harm, id="fixed", sha="b" * 40, stage="fix", value=2, at="2026-03-01T10:00:00Z"
    )
    for row in (fix, harm):
        o.record(tmp_path, row)
    assert o.summary(o.read(tmp_path))[0]["status"] == "due"
    o.record(tmp_path, event("staff", source="staff", reason="correction"))
    assert o.summary(o.read(tmp_path))[0]["status"] == "recheck"


def test_delayed_old_chat_cannot_close_a_newer_problem(tmp_path):
    o.record(tmp_path, release())
    o.record(tmp_path, event("notice", source="customer", reason="bug"))
    o.record(
        tmp_path,
        dict(
            event("old", "decision", source="chat", verdict="accept"),
            at="2026-01-02T00:00:00Z",
        ),
    )
    assert o.summary(o.read(tmp_path))[0]["status"] == "recheck"
    run = {"kind": "run", "repo": "Shop", "job_id": "job", "task_id": "task-234"}
    back = {"kind": "verdict", "job_id": "job", "verdict": "return"}
    assert o.returns([release()], [run, back]) == {"color": 1}
    assert not o.returns([release()], [run, back, dict(back, verdict="accept")])


def test_digest_finds_artifact_without_task_number(tmp_path):
    import hw_outcome_cli as cli

    o.record(tmp_path, release())
    o.record(tmp_path, event("notice", source="customer", reason="color"))
    o.record(tmp_path, release("color2"))
    data = cli.report(tmp_path)
    lines = cli.digest(data, "gallery natural", limit=1)
    assert "Проверяем повторно" in lines[1] and "Natural colors" in lines[1]
    assert "ещё 1" in lines[-1]
    assert "task-234" not in str(lines) and "a" * 40 not in str(lines)
    assert "пока нет" in cli.digest(data, "another")[-1]


def test_abstention_does_not_erase_a_prior_decision(tmp_path, monkeypatch):
    import hw_outcome_cli as cli

    o.record(tmp_path, release())
    votes = [
        {
            "target": "color",
            "verdict": v,
            "offset": n,
            "packet": key,
            "created": release()["at"],
        }
        for key, n, v in [
            ("one", 1, "accept"),
            ("one", 1, "unknown"),
            ("two", 2, "unknown"),
        ]
    ]
    monkeypatch.setattr(cli, "receipts", lambda *a: votes)
    assert cli.report(tmp_path)["items"][0]["status"] == "accept"
    scores = [
        {"kind": "run", "repo": "shop", "task_id": "task-234", "job_id": "j"},
        {"kind": "verdict", "job_id": "j", "verdict": "return"},
    ]
    assert "Возвращено" in str(cli.digest(cli.report(tmp_path, scores)))


def test_automated_acceptance_does_not_clear_a_real_return(tmp_path):
    run = {"kind": "run", "repo": "shop", "job_id": "job", "task_id": "task-234"}
    back = {"kind": "verdict", "job_id": "job", "verdict": "return", "source": "review"}
    for source in ("pr_merge", "pr_sequence"):
        assert o.returns(
            [release()], [run, back, dict(back, verdict="accept", source=source)]
        ) == {"color": 1}
    o.record(tmp_path, release())
    o.record(tmp_path, event("undecided", "decision", source="chat", verdict="unknown"))
    o.record(tmp_path, event("judge", "prediction", source="judge", verdict="accept"))
    o.record(
        tmp_path,
        event(
            "bad",
            "measure",
            sha="a" * 40,
            stage="after",
            value=3,
            guard=1500,
            confirmed=True,
        ),
    )
    o.record(
        tmp_path,
        dict(
            event(
                "good",
                "measure",
                sha="b" * 40,
                stage="fix",
                value=3,
                guard=500,
                confirmed=True,
            ),
            at="2026-03-01T10:00:00Z",
        ),
    )
    item = o.summary(o.read(tmp_path))[0]
    assert item["guard_breaches"] == 1 and not item["guard_active"]


def test_unmatched_evidence_and_interrupted_board(tmp_path, monkeypatch):
    import hw_outcome_cli as cli
    import hw_scores

    o.record(tmp_path, release())
    back = {"kind": "verdict", "job_id": "old", "verdict": "return"}
    assert cli.report(tmp_path, [back])["unmatched_returns"] == 1
    assert "Unmatched returns: 1" in str(cli.nightly(tmp_path, [back]))

    def interrupted(*args, **kwargs):
        raise OSError

    monkeypatch.setattr(cli.board, "build", interrupted)
    with pytest.raises(OSError):
        cli.snapshot(tmp_path, o.read(tmp_path), "failed")
    assert not list((tmp_path / "boards").iterdir())
    o.record(tmp_path, event("judge", "prediction", source="judge", verdict="accept"))

    def missing():
        raise hw_scores.ScoresError("missing")

    monkeypatch.setattr(hw_scores, "read_records", missing)
    assert cli.main(["brief"], tmp_path) == 2


def test_latest_bad_measurement_needs_attention_despite_approval(tmp_path):
    import hw_outcome_cli as cli

    o.record(tmp_path, release())
    o.record(
        tmp_path,
        event(
            "fixed",
            "measure",
            sha="b" * 40,
            stage="fix",
            value=2,
            guard=300,
            confirmed=True,
        ),
    )
    o.record(
        tmp_path,
        dict(
            event(
                "worse",
                "measure",
                sha="a" * 40,
                stage="after",
                value=9,
                guard=500,
                confirmed=True,
            ),
            at="2026-03-01T10:00:00Z",
        ),
    )
    o.record(
        tmp_path,
        dict(
            event("ok", "decision", source="chat", verdict="accept"),
            at="2026-04-01T10:00:00Z",
        ),
    )
    back = {"kind": "verdict", "job_id": "old", "verdict": "return"}
    data = cli.report(
        tmp_path, [back, dict(back, verdict="accept"), dict(back, job_id=None)]
    )
    assert data["unmatched_returns"] == 0
    assert data["items"][0]["status"] == "recheck"
    assert "— 9," in str(cli.digest(data))


def test_decision_made_before_delayed_disclosure_cannot_clear_it(tmp_path):
    import hw_outcome_cli as cli

    o.record(tmp_path, release())
    o.record(tmp_path, event("notice", source="staff", reason="color"))
    o.record(tmp_path, dict(
        event("imported", "decision", source="chat", verdict="accept"),
        at="2026-02-03T00:00:00Z",
    ))
    assert cli.report(tmp_path)["items"][0]["status"] == "recheck"
    packet = cli.snapshot(tmp_path, o.read(tmp_path), "after-report")
    page = (Path(packet["directory"]) / "board.html").read_text()
    assert "Проверяем повторно" in page and "цвет" in page
    assert "staff" not in page
    o.record(tmp_path, dict(
        event("fresh", "decision", source="chat", verdict="accept"),
        at=o.now().isoformat().replace("+00:00", "Z"),
    ))
    assert cli.report(tmp_path)["items"][0]["status"] == "accept"


def test_nightly_index_failure_preserves_summary(tmp_path, monkeypatch):
    import hw_outcome_cli as cli
    import hw_project_index

    o.record(tmp_path, release())

    def unavailable(*_):
        raise KeyError("private detail")

    monkeypatch.setattr(hw_project_index, "refresh", unavailable)
    lines = "\n".join(cli.nightly(tmp_path, [], repo=tmp_path))
    assert "Product outcomes: 1 releases" in lines and "private detail" not in lines
    assert "index unavailable" in lines


def test_nightly_missing_index_module_still_reports_follow_up(tmp_path, monkeypatch):
    import hw_outcome_cli as cli

    o.record(tmp_path, release())
    monkeypatch.setitem(sys.modules, "hw_project_index", None)
    lines = "\n".join(cli.nightly(tmp_path, [], repo=tmp_path))
    assert "Product outcomes: 1 releases" in lines and "index unavailable" in lines


def _track_outcome(root, name, stage, date, char, value, guard=500, confirmed=True):
    row = event(
        name,
        "measure",
        stage=stage,
        sha=char * 40,
        value=value,
        guard=guard,
        confirmed=confirmed,
    )
    row["at"] = date + "T12:00:00Z"
    o.record(root, row)


def test_night_preserves_numeric_failure_once_and_never_approves_a_fix(tmp_path):
    import runpy
    import hw_outcome_cli as cli

    o.record(tmp_path, release())
    _track_outcome(tmp_path, "baseline", "before", "2025-12-30", "b", 3)
    _track_outcome(tmp_path, "incident", "after", "2026-01-02", "a", 3, 1100)
    _track_outcome(tmp_path, "guess", "fix", "2026-01-03", "c", 1, confirmed=False)
    cases = tmp_path / "replays"
    assert cli.report(tmp_path)["items"][0]["missed"]
    assert not cases.exists()
    assert "1 captured" in "\n".join(cli.nightly(tmp_path, []))
    (red,) = cases.glob("*.py")
    with pytest.raises(AssertionError):
        runpy.run_path(str(red))["test_observed_outcome"]()
    previous = {f: f.stat().st_mtime_ns for f in cases.iterdir()}
    assert len(previous) == 2
    cli.nightly(tmp_path, [])
    assert previous == {f: f.stat().st_mtime_ns for f in cases.iterdir()}
    _track_outcome(tmp_path, "failedfix", "fix", "2026-01-04", "c", 7)
    assert "0 paired" in "\n".join(cli.nightly(tmp_path, []))
    _track_outcome(tmp_path, "fixed", "fix", "2026-01-05", "d", 3)
    assert "1 paired" in "\n".join(cli.nightly(tmp_path, []))
    (green,) = set(cases.glob("*.py")) - {red}
    replay = runpy.run_path(str(green))
    replay["test_observed_outcome"]()
    with pytest.raises(AssertionError):
        replay["check_value"](3, 1100)
    o.record(tmp_path, event("late", source="customer", reason="speed"))
    assert "1 need follow-up" in cli.nightly(tmp_path, [])[0]
    assert cli.report(tmp_path)["items"][0]["status"] == "recheck"
    _track_outcome(tmp_path, "again", "after", "2026-03-01", "a", 9)
    assert "0 paired" in "\n".join(cli.nightly(tmp_path, []))
    assert len(list(cases.glob("*.py"))) == 3


def test_night_no_baseline_or_unsafe_storage_preserves_followup(tmp_path):
    import hw_outcome_cli as cli

    root = tmp_path / "private"
    o.record(root, release())
    _track_outcome(root, "bad", "after", "2026-01-03", "a", 9)
    assert "1 missing baseline" in "\n".join(cli.nightly(root, []))
    assert not (root / "replays").exists()
    _track_outcome(root, "first", "before", "2025-12-30", "b", 3)
    (root / "replays").symlink_to(tmp_path, target_is_directory=True)
    lines = cli.nightly(root, [])
    assert "1 need follow-up" in lines[0]
    assert "1 unavailable" in "\n".join(lines)
    assert not list(tmp_path.glob("test_outcome*"))
