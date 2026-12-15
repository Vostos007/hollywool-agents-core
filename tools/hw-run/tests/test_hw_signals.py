"""Три сигнала статьи: откаты, время от доказательства до слияния, пробы в срок (только чтение)."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hw_signals as s  # noqa: E402
import pytest  # noqa: E402

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc).timestamp()


def iso(seconds_ago):
    return datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def pr(number, merged_ago, checks_ago=(), sha=None, opened_ago=None):
    return {"number": number, "mergedAt": iso(merged_ago), "headRefOid": sha or f"{number:040x}",
            "createdAt": iso(merged_ago + 600 if opened_ago is None else opened_ago),
            "statusCheckRollup": [{"name": f"c{i}", "conclusion": "SUCCESS", "completedAt": iso(a)}
                                  for i, a in enumerate(checks_ago)]}


class Fake:
    def __init__(self, prs=None, log="", subjects=None, gh_rc=0, git_rc=0):
        self.prs, self.log, self.subjects = prs or [], log, subjects or {}
        self.gh_rc, self.git_rc = gh_rc, git_rc
        self.calls = []

    def __call__(self, argv, cwd=None, timeout=None):
        self.calls.append(argv)
        if argv[0] == "gh":
            return self.gh_rc, json.dumps(self.prs), ""
        if "-1" in argv:
            if argv[-1] not in self.subjects:
                return 128, "", "unknown revision"
            return 0, self.subjects[argv[-1]], ""
        return self.git_rc, self.log, ""


def entry(sha, subject, body=""):
    return f"{sha}\x00{subject}\x00{body}\x1e"


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    return state


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows) + "not json\n")


def _report(fake, tmp_path):
    return s.report(tmp_path, run=fake, now=NOW, receipts=tmp_path)


def test_revert_by_body_and_by_title_are_counted(tmp_path):
    prs = [pr(n, 3600, [3700]) for n in (10, 11, 12)]
    log = (entry("a" * 40, "Revert \"feat: x (#10)\" (#14)", "This reverts commit dddddddd.")
           + entry("b" * 40, "fix: y (#13)", "This reverts commit cccccccc."))
    fake = Fake(prs, log, subjects={"cccccccc": "feat: z (#11)"})
    line = _report(fake, tmp_path)[1]
    assert "2/3" in line and "мало данных" in line
    assert "hw-update" not in line


def test_revert_pr_own_number_is_not_counted(tmp_path):
    prs = [pr(10, 3600, [3700]), pr(11, 3000, [3100])]  # 11 — сам PR отката
    log = entry("a" * 40, "Revert \"feat: x (#10)\" (#11)")
    assert "1/2" in _report(Fake(prs, log), tmp_path)[1]


def test_unresolved_revert_is_marked_incomplete(tmp_path):
    prs = [pr(10, 3600, [3700]), pr(11, 3000, [3100])]
    log = entry("a" * 40, "fix: y (#12)", "This reverts commit eeeeeeee.")  # git -1 не находит
    line = _report(Fake(prs, log), tmp_path)[1]
    assert "0/2, не разобрано откатов 1 — неполно" in line


def test_revert_lookups_are_bounded(tmp_path):
    log = "".join(entry(f"{i:040x}", f"fix (#{900 + i})", f"This reverts commit {i:08x}{'f' * 4}.")
                  for i in range(s.REVERT_LOOKUPS + 5))
    fake = Fake([pr(1, 3600, [3700])], log)
    line = _report(fake, tmp_path)[1]
    assert sum("-1" in argv for argv in fake.calls) == s.REVERT_LOOKUPS
    assert f"не разобрано откатов {s.REVERT_LOOKUPS + 5}" in line


def test_query_is_main_only_and_truncation_is_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "PR_LIMIT", 2)
    fake = Fake([pr(1, 3600, [3700]), pr(2, 3600, [3700])])
    lines = _report(fake, tmp_path)
    assert fake.calls[0][fake.calls[0].index("--base") + 1] == "main"
    assert "упёрлась в лимит 2" in lines[1]


def test_gh_failure_is_unknown_not_zero(tmp_path):
    lines = _report(Fake(gh_rc=1), tmp_path)
    assert "неизвестно (gh не ответил)" in lines[1]
    assert not any("0/" in line for line in lines)


def test_git_failure_makes_rollbacks_unknown(tmp_path):
    lines = _report(Fake([pr(1, 3600, [3700])], git_rc=1), tmp_path)
    assert "неизвестно (git не ответил)" in lines[1]


def test_proof_is_latest_of_checks_and_accepted_review(tmp_path):
    sha = "d" * 40
    (tmp_path / f"{sha}.json").write_text(json.dumps(
        {"verdict": "accept", "reviewed_at": iso(3600 + 60)}), encoding="utf-8")
    item = s.merged_prs(Fake([pr(5, 3600, [3600 + 600], sha=sha)]), NOW - s.WEEK)[0][0]
    assert s.proof_delay(item, tmp_path) == (60, True)  # ревью позже проверок — оно и доказательство


def test_returned_review_is_not_proof(tmp_path):
    sha = "e" * 40
    (tmp_path / f"{sha}.json").write_text(json.dumps(
        {"verdict": "return", "reviewed_at": iso(3600 + 10)}), encoding="utf-8")
    item = s.merged_prs(Fake([pr(6, 3600, [3600 + 600], sha=sha)]), NOW - s.WEEK)[0][0]
    assert s.proof_delay(item, tmp_path) == (600, False)


def test_pr_without_checks_is_unknown_and_counted_in_total(tmp_path):
    prs = [pr(1, 3600, [3600 + 120]), pr(2, 3600)]
    line = _report(Fake(prs), tmp_path)[2]
    assert "медиана 2 мин" in line and "известно 1/2" in line and "мало данных" in line
    assert "мало по построению" in line


def test_all_merges_before_proof_keep_the_count(tmp_path):
    line = _report(Fake([pr(1, 3600, [3000]), pr(2, 3600, [3000])]), tmp_path)[2]
    assert "известно 0/2, слито раньше доказательства 2" in line


def test_open_to_merge_shows_full_cycle(tmp_path):
    prs = [pr(1, 3600, [3700], opened_ago=3600 + 7200), pr(2, 3600, [3700], opened_ago=3600 + 600)]
    line = _report(Fake(prs), tmp_path)[3]
    assert line.startswith("- От открытия PR до слияния") and "медиана 65 мин, p90 120 мин" in line


def test_merge_before_proof_is_shown_not_hidden(tmp_path):
    prs = [pr(1, 3600, [3000]), pr(2, 3600, [3700])]
    line = _report(Fake(prs), tmp_path)[2]
    assert "слито раньше доказательства 1" in line and "известно 1/2" in line


def test_weeks_are_split_and_compared(tmp_path):
    prs = [pr(1, 3600, [3700]), pr(2, s.WEEK + 3600, [s.WEEK + 3700]), pr(3, s.WEEK + 7200, [s.WEEK + 7300])]
    line = _report(Fake(prs), tmp_path)[1]
    assert line.startswith("- Откаты слитых PR (git revert в main): 0/1") and "прошлая неделя 0/2" in line


def test_old_prs_outside_two_weeks_are_dropped(tmp_path):
    prs = [pr(1, 3 * s.WEEK, [3 * s.WEEK + 60])]
    line = _report(Fake(prs), tmp_path)[1]
    assert "нет данных (слияний не было)" in line and "0/0" not in line


def test_probes_line_says_no_data(tmp_path):
    assert "нет данных (реестр проб не заведён)" in _report(Fake(), tmp_path)[-1]


def test_install_rollbacks_unknown_without_log(tmp_path):
    line = _report(Fake(), tmp_path)[-2]
    assert line.startswith("- Откаты установок hw-update: неизвестно (журнала выпусков hw-update нет)")


def test_install_rollbacks_count_rolled_back_installs_of_the_week(tmp_path, _state):
    day = 86400
    _write(_state / "hw-update" / "releases.jsonl", [
        {"kind": "install", "release": "r1", "at": iso(10 * day)},
        {"kind": "install", "release": "r2", "at": iso(3 * day)},
        {"kind": "install", "release": "r3", "at": iso(2 * day)},
        {"kind": "rollback", "release": "r2", "at": iso(1 * day)},
        {"kind": "rollback", "release": "elsewhere", "at": iso(1 * day)},
    ])
    line = _report(Fake(), tmp_path)[-2]
    assert "hw-update: 1/2, мало данных (прошлая неделя 0/1, мало данных, журнал с 02.12)" in line


def test_install_log_started_mid_week_is_marked_partial_and_earlier_week_unknown(tmp_path, _state):
    _write(_state / "hw-update" / "releases.jsonl",
           [{"kind": "install", "release": "r1", "at": iso(3600)}])
    line = _report(Fake(), tmp_path)[-2]
    assert "1/1" not in line and "0/1, мало данных, журнал с 12.12" in line
    assert "прошлая неделя неизвестно (журнал выпусков начат позже)" in line


def test_week_without_installs_says_so(tmp_path, _state):
    _write(_state / "hw-update" / "releases.jsonl",
           [{"kind": "install", "release": "r1", "at": iso(10 * 86400)}])
    assert "hw-update: установок не было" in _report(Fake(), tmp_path)[-2]


def _probe_events(_state, rows):
    _write(_state / "hw-probes" / "probes.jsonl", rows)


def test_failed_probes_closed_on_time_and_late(tmp_path, _state):
    day = 86400
    _probe_events(_state, [
        {"kind": "open", "id": "a", "due": "2026-12-10", "at": iso(9 * day)},
        {"kind": "close", "id": "a", "result": "failed", "at": iso(3 * day)},   # 09.12 ≤ 10.12
        {"kind": "open", "id": "b", "due": "2026-12-08", "at": iso(9 * day)},
        {"kind": "close", "id": "b", "result": "failed", "at": iso(2 * day)},   # 10.12 > 08.12
        {"kind": "open", "id": "c", "due": "2026-12-08", "at": iso(9 * day)},
        {"kind": "close", "id": "c", "result": "helped", "at": iso(2 * day)},   # helped: not counted
        {"kind": "open", "id": "d", "due": "2026-12-01", "at": iso(13 * day)},
        {"kind": "close", "id": "d", "result": "failed", "at": iso(9 * day)},   # last week, late
        {"kind": "close", "id": "d", "result": "helped", "at": iso(8 * day)},   # second close ignored
        {"kind": "open", "id": "e", "due": "2026-12-11", "at": iso(5 * day)},   # open, overdue
        {"kind": "open", "id": "f", "due": "2026-12-31", "at": iso(5 * day)},   # open, not due
    ])
    line = _report(Fake(), tmp_path)[-1]
    assert "в срок 1/2, мало данных (прошлая неделя в срок 0/1, мало данных)" in line
    assert line.endswith("просрочены и не закрыты: e.")


def test_probe_registry_without_failures_says_none_closed(tmp_path, _state):
    _probe_events(_state, [{"kind": "open", "id": "a", "due": "2026-12-31", "at": iso(3600)}])
    line = _report(Fake(), tmp_path)[-1]
    assert line == ("- Неудачные пробы, закрытые в срок: неудачных проб не закрывалось "
                    "(прошлая неделя неудачных проб не закрывалось).")


def test_unreadable_probe_registry_is_unknown(tmp_path, _state):
    (_state / "hw-probes").mkdir(parents=True)
    (_state / "hw-probes" / "probes.jsonl").symlink_to(tmp_path / "x")
    assert "неизвестно (реестр проб не читается)" in _report(Fake(), tmp_path)[-1]


def test_original_title_with_two_numbers_counts_only_the_last(tmp_path):
    prs = [pr(218, 3800, [3900]), pr(222, 3600, [3700]), pr(230, 3000, [3100])]
    log = entry("a" * 40, 'Revert "fix(hooks): gaps (#218) (#222)" (#230)')
    assert "1/3" in _report(Fake(prs, log), tmp_path)[1]
    assert s.reverted_numbers(Fake(prs, log), tmp_path, NOW - 7 * 86400) == ({222}, 0)


def test_reopened_probe_keeps_earlier_failed_attempt(tmp_path, _state):
    _probe_events(_state, [
        {"kind": "open", "id": "a", "due": "2026-12-11", "at": iso(4 * 86400)},
        {"kind": "close", "id": "a", "result": "failed", "at": "2026-12-11T20:00:00Z"},  # due day = on time
        {"kind": "open", "id": "a", "due": "2026-12-31", "at": iso(3600)},
    ])
    assert "в срок 1/1, мало данных (прошлая" in _report(Fake(), tmp_path)[-1]


def test_install_rollback_reinstall_counts_each_install(tmp_path, _state):
    day = 86400
    _write(_state / "hw-update" / "releases.jsonl", [
        {"kind": "install", "release": "old", "at": iso(13 * day)},
        {"kind": "rollback", "release": "a", "at": iso(5 * day)},   # before any install of a
        {"kind": "install", "release": "a", "at": iso(4 * day)},
        {"kind": "rollback", "release": "a", "at": iso(3 * day)},
        {"kind": "install", "release": "a", "at": iso(2 * day)},
    ])
    assert "hw-update: 1/2, мало данных (прошлая" in _report(Fake(), tmp_path)[-2]


def test_week_with_only_rollback_and_partial_log_says_partial(tmp_path, _state):
    _write(_state / "hw-update" / "releases.jsonl",
           [{"kind": "rollback", "release": "old", "at": iso(3600)}])
    assert "hw-update: установок не было, журнал с 12.12" in _report(Fake(), tmp_path)[-2]


def test_fifo_journals_are_unknown_not_hanging(tmp_path, _state):
    import os
    for sub in ("hw-update/releases.jsonl", "hw-probes/probes.jsonl"):
        (_state / sub).parent.mkdir(parents=True)
        os.mkfifo(_state / sub)
    lines = _report(Fake(), tmp_path)
    assert "неизвестно (журнала выпусков hw-update нет)" in lines[-2]
    assert "неизвестно (реестр проб не читается)" in lines[-1]


# --- границы, которые пропустил пилот мутаций 12.12 (5/12 пойманы) -------------------------

def test_sparse_boundary_is_ten():
    assert s._sparse(9) == ", мало данных" and s._sparse(10) == ""


def test_p90_is_nearest_rank():
    assert s._spread([60 * m for m in range(1, 11)]) == "медиана 6 мин, p90 9 мин"
    # нецелый 0.9·n: ближайший ранг даёт 30 мин; floor/round — 4, интерполяция — 20
    assert s._spread([60, 120, 180, 240, 1800]) == "медиана 3 мин, p90 30 мин"


def test_log_starting_exactly_at_week_end_is_unknown():
    rows = [{"kind": "install", "release": "r", "at": iso(0)}]
    assert s.install_rollbacks(rows, NOW - 7 * 86400, NOW) == "неизвестно (журнал выпусков начат позже)"


def test_log_starting_exactly_at_week_start_is_full_week():
    rows = [{"kind": "install", "release": "r", "at": iso(7 * 86400)}]
    assert s.install_rollbacks(rows, NOW - 7 * 86400, NOW) == "0/1, мало данных"


def test_log_starting_an_hour_into_the_week_is_partial():
    rows = [{"kind": "install", "release": "r", "at": iso(7 * 86400 - 3600)}]
    assert s.install_rollbacks(rows, NOW - 7 * 86400, NOW).endswith(", журнал с 05.12")


def test_reinstall_before_rollback_rolls_back_only_the_later_install():
    rows = [{"kind": "install", "release": "a", "at": iso(3 * 86400)},
            {"kind": "install", "release": "a", "at": iso(2 * 86400)},
            {"kind": "rollback", "release": "a", "at": iso(86400)}]
    assert s.install_rollbacks(rows, NOW - 7 * 86400, NOW).startswith("1/2")


def test_probe_due_today_is_not_overdue():
    probes = {"a": {"id": "a", "closed": None, "due": "2026-12-12"},
              "b": {"id": "b", "closed": None, "due": "2026-12-11"}}
    assert s.overdue_probes(probes, "2026-12-12") == ["b"]
