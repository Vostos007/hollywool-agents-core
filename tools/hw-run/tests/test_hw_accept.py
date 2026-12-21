"""hw_accept: a reviewer verdict bound to one job and the exact diff (audit HWR-A06).

Fake reviewer CLIs on PATH, the real parse_verdict, no network.
"""

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_accept  # noqa: E402
import hw_run  # noqa: E402
from test_hw_run import _pi_says, env, fake, plain_env  # noqa: E402, F401  (env is a fixture)


def _diff(tmp_path: Path, text: str = "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n") -> Path:
    path = tmp_path / "change.diff"
    path.write_text(text, encoding="utf-8")
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _verdict(verdict: str, sha: str, reasons: list[str] | None = None) -> str:
    return json.dumps({"verdict": verdict, "sha": sha, "reasons": reasons or ["проверено"]})


def _review(env, diff: Path, answer: str) -> dict:
    fake(env, "pi", _pi_says(answer))
    return hw_accept.review("glm-pi", diff, timeout_s=10, start_timeout_s=5)


class TestReview:
    def test_prompt_carries_the_exact_diff_and_its_sha_as_untrusted_data(self, env, tmp_path):
        diff = _diff(tmp_path)
        prompt = hw_accept.review_prompt(diff.read_text(), _sha(diff))
        assert diff.read_text() in prompt and _sha(diff) in prompt
        assert "НЕДОВЕРЕННЫЕ" in prompt

    def test_accepted_verdict_is_bound_to_job_and_diff_sha(self, env, tmp_path):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
        assert receipt["verdict"] == "ПРИНЯТО"
        assert receipt["diff_sha256"] == _sha(diff)
        job = hw_run.jobs_root() / receipt["job_id"]
        assert json.loads((job / "acceptance.json").read_text()) == receipt
        assert receipt["reviewer"] == "glm-pi" and receipt["mode"] == "review"
        assert receipt["confinement"] == "bwrap_read_only"

    def test_verdict_on_another_sha_is_not_accepted(self, env, tmp_path):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, _verdict("ПРИНЯТО", "0" * 64))
        assert receipt["verdict"] == "НЕ ПРИНЯТО"
        assert "чужом SHA" in receipt["reasons"][0]

    def test_unparsable_answer_gives_no_verdict(self, env, tmp_path):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, "Looks good to me! " + _verdict("ПРИНЯТО", _sha(diff)))
        assert receipt["verdict"] is None and receipt["state"] == "no_verdict"
        assert "разбор ответа не удался" in receipt["reason"]

    def test_failed_reviewer_job_gives_no_verdict(self, env, tmp_path):
        fake(env, "pi", 'echo \'{"type":"agent_end"}\'\n')
        receipt = hw_accept.review("glm-pi", _diff(tmp_path), timeout_s=10, start_timeout_s=5)
        assert receipt["verdict"] is None and receipt["reason"] == "empty_answer"


class TestAccept:
    def test_accepts_once_for_the_reviewed_diff(self, env, tmp_path):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
        accepted = hw_accept.accept(receipt["job_id"], diff)
        assert accepted["status"] == "accepted" and accepted["diff_sha256"] == _sha(diff)

    def test_duplicate_acceptance_is_refused(self, env, tmp_path):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
        hw_accept.accept(receipt["job_id"], diff)
        again = hw_accept.accept(receipt["job_id"], diff)
        assert again["status"] == "refused" and again["reason"] == "duplicate"

    def test_diff_changed_after_review_is_refused(self, env, tmp_path):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
        diff.write_text(diff.read_text() + "+sneaked in\n", encoding="utf-8")
        refused = hw_accept.accept(receipt["job_id"], diff)
        assert refused["status"] == "refused" and refused["reason"] == "wrong_sha"

    def test_older_attempt_is_stale_once_the_same_diff_was_reviewed_again(self, env, tmp_path):
        diff = _diff(tmp_path)
        first = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
        _review(env, diff, _verdict("НЕ ПРИНЯТО", _sha(diff), ["нашёл ошибку"]))
        refused = hw_accept.accept(first["job_id"], diff)
        assert refused["status"] == "refused" and refused["reason"] == "stale_attempt"

    def test_rejected_verdict_is_refused(self, env, tmp_path):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, _verdict("НЕ ПРИНЯТО", _sha(diff), ["ошибка"]))
        refused = hw_accept.accept(receipt["job_id"], diff)
        assert refused["status"] == "refused" and refused["reason"] == "not_accepted"

    def test_job_without_a_receipt_is_refused_as_lost(self, env, tmp_path):
        job = hw_run.jobs_root() / "job-no-receipt"
        job.mkdir(parents=True)
        refused = hw_accept.accept(job.name, _diff(tmp_path))
        assert refused["status"] == "refused" and refused["reason"] == "no_receipt"

    def test_cli_exit_code_is_zero_only_for_an_accepted_diff(self, env, tmp_path, capsys):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
        assert hw_accept.main(["accept", receipt["job_id"], "--diff", str(diff)]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "accepted"
        assert hw_accept.main(["accept", receipt["job_id"], "--diff", str(diff)]) == 1
        assert json.loads(capsys.readouterr().out)["reason"] == "duplicate"


def test_parse_verdict_accepts_only_one_json_object_on_the_same_sha():
    sha = "a" * 64
    good = json.dumps({"verdict": "ПРИНЯТО", "sha": sha, "reasons": ["ок"]}, ensure_ascii=False)
    assert hw_accept.parse_verdict(good, sha)["verdict"] == "ПРИНЯТО"
    other = good.replace(sha, "b" * 64)
    assert hw_accept.parse_verdict(other, sha)["verdict"] == "НЕ ПРИНЯТО"
    for broken in ("", "text " + good, good + good, "[]", '{"verdict": "ПРИНЯТО"}'):
        with pytest.raises(hw_accept.InfraError):
            hw_accept.parse_verdict(broken, sha)


class TestReviewConsistency:
    """Review 25.10 of A06: three local consistency holes (no attacker with the same UID)."""

    def test_verdict_is_bound_to_the_bytes_the_reviewer_saw(self, env, tmp_path, monkeypatch):
        diff = _diff(tmp_path)
        original = diff.read_bytes()
        real_read = hw_run.read_regular_bytes

        def read_then_change(path, *args):
            data = real_read(path, *args)
            if Path(path) == diff:  # the file changes right after the first read
                diff.write_text("--- a/y\n+++ b/y\n+evil\n", encoding="utf-8")
            return data

        monkeypatch.setattr(hw_run, "read_regular_bytes", read_then_change)
        receipt = _review(env, diff, _verdict("ПРИНЯТО", hashlib.sha256(original).hexdigest()))
        monkeypatch.setattr(hw_run, "read_regular_bytes", real_read)
        job = hw_run.jobs_root() / receipt["job_id"]
        assert receipt["diff_sha256"] == hashlib.sha256(original).hexdigest()
        assert (job / "diff.snapshot").read_bytes() == original
        assert original.decode() in json.loads((job / "request.json").read_text())["prompt"]
        assert "+evil" not in json.loads((job / "request.json").read_text())["prompt"]

    def _accepted_receipt(self, env, tmp_path):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
        return diff, receipt, hw_run.jobs_root() / receipt["job_id"]

    def test_receipt_copied_into_another_job_is_refused(self, env, tmp_path):
        diff, receipt, job = self._accepted_receipt(env, tmp_path)
        other = hw_run.jobs_root() / "job-other"
        other.mkdir()
        (other / "acceptance.json").write_bytes((job / "acceptance.json").read_bytes())
        refused = hw_accept.accept("job-other", diff)
        assert refused["status"] == "refused" and refused["reason"] == "receipt_mismatch"

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ({"status": "failed", "reason": "timeout"}, "job_not_ok"),
            ({"status": "failed", "reason": "cancelled"}, "job_not_ok"),
            ({"mode": "write"}, "not_review_mode"),
            ({"confinement": "full_access_bypass_flags"}, "reviewer_not_confined"),
            ({"confinement": None}, "reviewer_not_confined"),
            ({"confinement": ""}, "reviewer_not_confined"),
            ({"confinement": "made_up"}, "reviewer_not_confined"),
        ],
    )
    def test_receipt_of_a_job_that_did_not_finish_read_only_ok_is_refused(
        self, env, tmp_path, change, reason
    ):
        diff, _receipt, job = self._accepted_receipt(env, tmp_path)
        hw_run.write_json(job / "result.json", {**hw_run.read_json(job / "result.json"), **change})
        refused = hw_accept.accept(job.name, diff)
        assert refused["status"] == "refused" and refused["reason"] == reason

    def test_request_or_receipt_with_another_confinement_is_refused(self, env, tmp_path):
        diff, receipt, job = self._accepted_receipt(env, tmp_path)
        hw_run.write_json(job / "request.json", {**hw_run.read_json(job / "request.json"),
                                                 "confinement": "full_access_bypass_flags"})
        assert hw_accept.accept(job.name, diff)["reason"] == "reviewer_not_confined"

    def test_request_in_write_mode_is_refused(self, env, tmp_path):
        diff, _receipt, job = self._accepted_receipt(env, tmp_path)
        hw_run.write_json(job / "request.json", {**hw_run.read_json(job / "request.json"), "write": True})
        assert hw_accept.accept(job.name, diff)["reason"] == "not_review_mode"

    def test_receipt_verdict_must_match_the_raw_answer(self, env, tmp_path):
        diff = _diff(tmp_path)
        receipt = _review(env, diff, _verdict("НЕ ПРИНЯТО", _sha(diff), ["баг"]))
        job = hw_run.jobs_root() / receipt["job_id"]
        hw_run.write_json(job / "acceptance.json", {**receipt, "verdict": "ПРИНЯТО"})
        refused = hw_accept.accept(job.name, diff)
        assert refused["status"] == "refused" and refused["reason"] == "verdict_mismatch"

    def test_accepting_word_with_a_blocking_finding_never_accepts(self, env, tmp_path, monkeypatch):
        """Task #185 round 3: «ПРИНЯТО» together with a finding that has a break scenario is a
        contradiction — ВОЗВРАТ; and the accept step re-parses the raw answer for the word AND
        for the absence of blocking findings behind an accepting receipt."""
        diff = _diff(tmp_path)
        finding = {"file": "src/pay.py", "line": 12, "severity": "P1",
                   "scenario": "отмена оплаты уводит заказ в минус", "class": "деньги", "evidence": "test_refund"}
        answer = json.dumps({"verdict": "ПРИНЯТО", "sha": _sha(diff), "reasons": ["проверено"],
                             "findings": [finding]}, ensure_ascii=False)
        receipt = _review(env, diff, answer)
        assert receipt["verdict"] == "ВОЗВРАТ" and receipt["blocking"] == [finding]
        assert hw_accept.accept(receipt["job_id"], diff)["reason"] == "not_accepted"
        # a receipt of an older parse that kept the accepting word: the raw answer decides
        job = hw_run.jobs_root() / receipt["job_id"]
        hw_run.write_json(job / "acceptance.json", {**receipt, "verdict": "ПРИНЯТО"})
        assert hw_accept.accept(job.name, diff)["reason"] == "verdict_mismatch"
        real = hw_accept.parse_verdict
        monkeypatch.setattr(hw_accept, "parse_verdict", lambda raw, sha: {**real(raw, sha), "verdict": "ПРИНЯТО"})
        assert hw_accept.accept(job.name, diff)["reason"] == "blocking_findings"
        monkeypatch.setattr(hw_accept, "parse_verdict", real)
        plain = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
        assert hw_accept.accept(plain["job_id"], diff)["status"] == "accepted"  # a clean receipt still passes

    def test_snapshot_must_match_the_receipt_sha(self, env, tmp_path):
        diff, _receipt, job = self._accepted_receipt(env, tmp_path)
        (job / "diff.snapshot").write_bytes(b"other bytes")
        assert hw_accept.accept(job.name, diff)["reason"] == "snapshot_mismatch"

    def test_newer_review_cannot_publish_between_the_latest_check_and_the_accept(
        self, env, tmp_path, monkeypatch
    ):
        import threading

        diff, receipt, job = self._accepted_receipt(env, tmp_path)
        late = hw_run.jobs_root() / "job-zz-late"
        late.mkdir()
        late_receipt = {**receipt, "job_id": late.name, "verdict": "НЕ ПРИНЯТО"}
        order = []
        real_write = hw_run.write_json

        def write_with_rival(path, data):
            if path.name == "accepted.json":
                rival = threading.Thread(
                    target=lambda: order.append(("published", hw_accept._publish(late, late_receipt)))
                )
                rival.start()
                rival.join(0.5)  # the rival must still be waiting for the diff lock
                order.append(("rival_blocked", rival.is_alive()))
                real_write(path, data)
                order.append(("accepted", data["attempt"]))
                write_with_rival.rival = rival
                return
            real_write(path, data)

        monkeypatch.setattr(hw_run, "write_json", write_with_rival)
        accepted = hw_accept.accept(job.name, diff)
        write_with_rival.rival.join(5)
        monkeypatch.setattr(hw_run, "write_json", real_write)
        assert accepted["status"] == "accepted"
        assert order[0] == ("rival_blocked", True) and order[1][0] == "accepted"
        assert order[2][0] == "published" and order[2][1]["attempt"] > accepted["attempt"]
        assert hw_accept.accept(job.name, diff)["status"] == "refused"


class TestDiffLimits:
    """The diff rides in one argv string (Linux caps one argument near 128 KiB): too big or not
    UTF-8 is refused with a reason before any agent starts, not a launch_error or traceback."""

    def test_too_big_diff_is_refused_before_launch(self, env, tmp_path):
        diff = _diff(tmp_path, "+x\n" * (hw_accept.MAX_DIFF_BYTES // 3 + 1))
        with pytest.raises(hw_run.HwRunError, match="too big"):
            hw_accept.review("glm-pi", diff)
        assert not list(hw_run.jobs_root().glob("job-*"))

    def test_non_utf8_diff_is_refused_before_launch(self, env, tmp_path):
        diff = tmp_path / "bin.diff"
        diff.write_bytes(b"+\xff\xfe\n")
        with pytest.raises(hw_run.HwRunError, match="UTF-8"):
            hw_accept.review("glm-pi", diff)


class TestPublishCrash:
    """Review 25.10: a crash between the two writes of _publish must never let the older
    verdict through, nor accept the new job without its receipt; a new review repairs it."""

    @pytest.mark.parametrize("crash_before", ["attempts.json", "acceptance.json"])
    def test_crash_inside_a_newer_publication_never_accepts_the_old_verdict(
        self, env, tmp_path, monkeypatch, crash_before
    ):
        diff = _diff(tmp_path)
        old = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
        real = hw_run.write_json

        def crash(path, data):
            if path.name == crash_before:
                raise RuntimeError(f"crash before {crash_before}")
            real(path, data)

        monkeypatch.setattr(hw_run, "write_json", crash)
        with pytest.raises(RuntimeError):
            _review(env, diff, _verdict("НЕ ПРИНЯТО", _sha(diff), ["баг"]))
        monkeypatch.setattr(hw_run, "write_json", real)
        newer = max(hw_run.jobs_root().glob("job-*"), key=lambda p: p.stat().st_mtime_ns)
        assert newer.name != old["job_id"] and not (newer / "acceptance.json").exists()
        if crash_before == "acceptance.json":  # attempt reserved, receipt missing
            assert hw_accept.accept(old["job_id"], diff)["reason"] == "stale_attempt"
        assert hw_accept.accept(newer.name, diff)["reason"] == "no_receipt"
        again = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))  # repair: review again
        assert hw_accept.accept(again["job_id"], diff)["status"] == "accepted"
        assert hw_accept.accept(old["job_id"], diff)["status"] == "refused"


def _blocked_on_fifo(call, fifo):
    """Run `call` in a thread; True if it blocks on the FIFO (the reader is then freed)."""
    import os
    import threading

    box = {}

    def run():
        try:
            call()
        except hw_run.HwRunError as exc:
            box["err"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=3)
    if worker.is_alive():
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        worker.join(timeout=2)
        return True, None
    return False, box.get("err")


def _fifo(tmp_path):
    import os

    fifo = tmp_path / "d.fifo"
    os.mkfifo(fifo)
    return fifo


def test_review_refuses_a_fifo_diff_without_blocking(env, tmp_path):
    fifo = _fifo(tmp_path)
    blocked, err = _blocked_on_fifo(lambda: hw_accept.review("glm-pi", fifo), fifo)
    assert not blocked, "review blocked on a FIFO diff"
    assert "regular file" in str(err)


def test_accept_refuses_a_fifo_diff_without_blocking(env, tmp_path):
    diff = _diff(tmp_path)
    receipt = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))  # a real receipt: the diff is read
    fifo = _fifo(tmp_path)
    blocked, err = _blocked_on_fifo(lambda: hw_accept.accept(receipt["job_id"], fifo), fifo)
    assert not blocked, "accept blocked on a FIFO diff (under its locks)"
    assert "regular file" in str(err)


def test_review_and_accept_refuse_a_symlinked_diff(env, tmp_path):
    diff = _diff(tmp_path)
    link = tmp_path / "link.diff"
    link.symlink_to(diff)
    with pytest.raises(hw_run.HwRunError, match="regular file"):
        hw_accept.review("glm-pi", link)
    receipt = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
    with pytest.raises(hw_run.HwRunError, match="regular file"):
        hw_accept.accept(receipt["job_id"], link)


def test_accept_reads_the_diff_before_taking_any_lock(env, tmp_path, monkeypatch):
    order = []
    real_read, real_lock = hw_run.read_regular_bytes, hw_run.job_lock

    def read(path, *a):
        order.append("read")
        return real_read(path, *a)

    def lock(job):
        order.append("lock")
        return real_lock(job)

    diff = _diff(tmp_path)
    receipt = _review(env, diff, _verdict("ПРИНЯТО", _sha(diff)))
    monkeypatch.setattr(hw_run, "read_regular_bytes", read)
    monkeypatch.setattr(hw_run, "job_lock", lock)
    hw_accept.accept(receipt["job_id"], diff)
    assert order.index("read") < order.index("lock")

