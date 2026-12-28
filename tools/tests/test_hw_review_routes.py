"""Offline receipt issuance and merge readback at the hw-run CLI seam."""
import json
import subprocess
from pathlib import Path

import pytest

from test_hw_review import World
import hw_review


def exception(sha: str, **change) -> dict:
    return {"sha": sha, "subject": "пример", "reviewer": "sol-pi", "author_families": ["claude", "gpt"],
            "risks": ["large", "security"], "decided_at": "2026-12-27", "decision": "слова владельца", **change}


def canonical(data) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def write_exceptions(tmp_path, monkeypatch, *rows) -> Path:
    path = tmp_path / "tool" / "config" / "review-exceptions.json"  # папка без git — как релиз
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical({"schema": 1, "exceptions": list(rows)}))
    monkeypatch.setattr(hw_review, "REVIEW_EXCEPTIONS", path)
    return path


SHA = "a" * 40
SOL = {"agent": "sol-pi", "cli": "pi", "resolved_model_id": "gpt-6.2-sol"}


@pytest.mark.parametrize("sha,kind,authors,risks,allowed", [
    (SHA, "sol-pi", ["claude", "gpt"], ["security", "large"], True),
    (SHA, "sol-pi", ["claude", "gpt"], ["security"], True),
    ("b" * 40, "sol-pi", ["claude", "gpt"], ["security"], False),            # другой коммит
    (SHA, "codex", ["claude", "gpt"], ["security"], False),                  # другой ревьюер
    (SHA, "sol-pi", ["gpt"], ["security"], False),                           # другие авторы
    (SHA, "sol-pi", ["claude", "glm", "gpt"], ["security"], False),
    (SHA, "sol-pi", ["claude", "gpt"], ["security", "money"], False),        # риск шире решения
])
def test_owner_exception_is_exact(tmp_path, monkeypatch, sha, kind, authors, risks, allowed):
    import hw_scores

    write_exceptions(tmp_path, monkeypatch, exception(SHA))
    context = {"author_families": authors, "risks": sorted(risks), "opus_unavailable": False}
    context = hw_review.with_owner_exception(context, sha, kind)
    assert ("owner_exception" in context) is allowed
    assert (hw_review.reviewer_policy(kind, "gpt", context) is None) is allowed
    if kind == "sol-pi":
        if allowed:
            hw_scores.check_exact_reviewer(SOL, authors, risks, False, head=sha)
        else:
            with pytest.raises(hw_scores.ScoresError, match="same vendor family"):
                hw_scores.check_exact_reviewer(SOL, authors, risks, False, head=sha)
    with pytest.raises(hw_scores.ScoresError, match="same vendor family"):
        hw_scores.check_exact_reviewer(SOL, authors, risks, False)  # коммит неизвестен — исключения нет


@pytest.mark.parametrize("text", [
    "{", "[]", '{"schema": 2, "exceptions": []}', '{"schema": 1}',
    canonical({"schema": True, "exceptions": [exception(SHA)]}),
    canonical({"schema": 1, "exceptions": [exception("b" * 40)]}).replace(
        '"subject"', f'"sha": "{SHA}", "subject"'),  # повтор поля: json взял бы последнее
    canonical({"schema": 1, "exceptions": []}).replace("{", '{"exceptions": [],', 1),
    canonical({"schema": 1, "exceptions": [exception(SHA)], "x": float("nan")}),
    canonical({"schema": 1, "exceptions": [exception(SHA)], "x": 1}),
    json.dumps({"schema": 1, "exceptions": [exception(SHA, decision="\ud800")]}, indent=2) + "\n",
    json.dumps({"schema": 1, "exceptions": [exception(SHA)]}),  # не каноническая запись
    canonical({"schema": 1, "exceptions": [exception(SHA), exception(SHA)]}),
    canonical({"schema": 1, "exceptions": [exception(SHA), exception("b" * 40), exception("b" * 40)]}),
    *(canonical({"schema": 1, "exceptions": [{**exception(SHA), **change}]}) for change in (
        {"sha": "aaaa"}, {"reviewer": "codex"}, {"author_families": []}, {"author_families": ["claude"]}, {"author_families": ["gpt", "claude"]},
        {"risks": ["other"]}, {"decision": " "}, {"extra": 1}))])
def test_invalid_exceptions_file_refuses(tmp_path, monkeypatch, text):
    write_exceptions(tmp_path, monkeypatch).write_text(text)
    with pytest.raises(hw_review.ReviewError, match="invalid record"):
        hw_review.owner_exception(SHA)


def test_only_a_merged_record_counts_in_a_git_checkout(tmp_path, monkeypatch):
    path = write_exceptions(tmp_path, monkeypatch, exception(SHA))
    root = path.parents[1]

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
                       capture_output=True)

    git("init", "-q")
    assert hw_review.owner_exception(SHA) is None  # ссылки origin/main нет
    git("commit", "-q", "--allow-empty", "-m", "main")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("add", ".")
    git("commit", "-q", "-m", "запись в ветке")
    assert hw_review.owner_exception(SHA) is None  # запись есть только в ветке
    git("tag", "origin/main")
    git("branch", "origin/main")
    assert hw_review.owner_exception(SHA) is None  # тёзки ссылки не подменяют её
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert hw_review.owner_exception(SHA)["reviewer"] == "sol-pi"
    path.unlink()
    assert hw_review.owner_exception(SHA)["reviewer"] == "sol-pi"  # решает слитое, а не диск


def test_cross_family_review_does_not_depend_on_the_record(tmp_path, monkeypatch):
    write_exceptions(tmp_path, monkeypatch, exception(SHA)).write_text("{")
    context = {"author_families": ["claude", "gpt"], "risks": ["security"], "opus_unavailable": True}
    assert hw_review.reviewer_policy("gemini-4-neon", "gemini", context) is None
    assert hw_review.with_owner_exception(context, SHA, "gemini-4-neon") is context


def test_no_exceptions_file_means_no_exceptions(tmp_path, monkeypatch):
    write_exceptions(tmp_path, monkeypatch).unlink()
    assert hw_review.owner_exception(SHA) is None


@pytest.mark.parametrize("route,agent,cli,model,authors", [
    ("sol-pi", "sol-pi", "pi", "gpt-6.2-sol", ["glm"]),
    ("sol-pi", "sol-pi", "pi", "gpt-6.2-sol", ["claude", "gpt"]),  # только по записи владельца на SHA
    ("agy", "agy", "agy", "gemini-4-neon-low", ["glm"]),
    ("gemini-4-neon", "gemini-4-neon", "agy", "gemini-4-neon-high", ["gpt", "claude"]),
    ("glm-5.4", "glm-oc", "opencode2", "zai-coding-plan/glm-5.4", ["gpt"]),
])
@pytest.mark.parametrize("fault", [None, "mixed", "wrong-sha", "no-native", "no-read-only", "shadowed-mount",
                                   "flag-as-uid", "different-result"])
def test_confined_review_needs_actual_native_witnesses(tmp_path, monkeypatch, route, agent, cli, model, authors, fault):
    world = World(tmp_path, monkeypatch)
    excepted = route == "sol-pi" and "gpt" in authors
    exceptions = write_exceptions(tmp_path, monkeypatch, *([exception(world.head)] if excepted else []))
    jobs = tmp_path / "jobs"
    monkeypatch.setenv("HW_RUN_JOBS", str(jobs))
    job = jobs / "job-review"
    job.mkdir(parents=True, mode=0o700)
    session = "ses-example"

    def fake(args, cwd):
        assert args[:4] == ["task", "--agent", agent, "--task-mode"]
        assert args[4] == "review" and cwd == world.repo
        assert args[args.index("--review-author-families") + 1] == ",".join(sorted(authors))
        prompt = Path(args[args.index("--prompt-file") + 1]).read_text()
        assert world.head in prompt
        native = {"source": "agy_conversation" if cli == "agy" else "opencode_session_export",
                  "session_id": session, "models": [model]}
        if fault == "mixed":
            native["models"].insert(0, "claude-opus-5-5")
        proof = {"model_match": True, "observed_model": model, "observed_models": [model],
                 "observed_providers": ["openai-codex"] if cli == "pi" else [],
                 "read_only_verified": True, "native_review": native}
        if fault == "no-native":
            proof = {"model_match": True, "expected_model": model}
        result = {"job_id": job.name, "job_dir": str(job), "session_id": session,
                  "mode": "review", "confinement": "bwrap_read_only", "workdir": str(cwd),
                  "status": "ok", "complete": True, "rc": 0, "agent": agent, "resolved_model_id": model,
                  "runtime_proof": proof, "head_start": world.head,
                  "head_end": ("b" * 40 if fault == "wrong-sha" else world.head), "answer": world.answer,
                  "review_admission": {"author_families": sorted(authors), "risks": [], "opus_unavailable": False}}
        request = {k: result[k] for k in ("agent", "workdir", "resolved_model_id", "review_admission")}
        (job / "request.json").write_text(json.dumps({**request, "task_mode": "review"}))
        (job / "result.json").write_text(json.dumps(result))
        sandbox = ["/usr/bin/pasta", "--", "/usr/bin/python3", "-I", "-c", "", "[]", "/usr/bin/bwrap",
                   "--unshare-user", "--unshare-pid", "--clearenv", "--ro-bind", str(cwd), str(cwd)]
        argv = [cli] if cli != "opencode2" else [cli, "run", "--standalone"]
        if fault == "shadowed-mount":
            sandbox += ["--tmpfs", str(cwd)]
        if fault == "flag-as-uid":
            sandbox.insert(sandbox.index("--unshare-user"), "--uid")
        command = {"sandbox": sandbox if fault != "no-read-only" else [], "cwd": str(cwd), "argv": argv}
        (job / "command.json").write_text(json.dumps(command))
        if cli == "pi":
            message = {"role": "assistant", "provider": "openai-codex", "model": model,
                       "stopReason": "stop", "content": [{"type": "text", "text": world.answer}]}
            messages = [{"type": "message_end", "message": message}]
            if fault == "mixed":
                messages.insert(0, {"type": "message_end", "message": {**message, "model": "gpt-6.2-astra"}})
            events = [{"type": "session", "id": session}, *messages, {"type": "agent_end"}]
        elif cli == "agy":
            events = [{"status": "SUCCESS", "response": world.answer, "conversation_id": session}]
        else:
            events = [{"type": "text", "sessionID": session, "part": {"text": world.answer}},
                      {"type": "step_finish", "sessionID": session, "part": {"reason": "stop"}}]
        (job / "stdout.txt").write_text("\n".join(map(json.dumps, events)))
        if fault == "different-result":
            result["answer"] += "\nDifferent final output"
        return 0, json.dumps(result), ""

    runtime_call = hw_review._runtime_call
    verified = route in ("agy", "sol-pi")
    author_job = "job-author"

    def runtime(args, repo):
        if args == ["authors", author_job]:
            return 0, json.dumps([{"job_id": author_job, "head_end": world.head, "families": authors,
                                    "risks": []}]), ""
        return runtime_call(args, repo)

    def launch(args, cwd):
        assert "--review-task-id" not in args and "--task-id" not in args
        return fake(args, cwd)

    monkeypatch.setattr(hw_review, "_runtime_call", runtime)
    monkeypatch.setattr(hw_review, "_hw_run_cli", launch)
    receipt, reasons = hw_review.run_review(world.repo, world.brief, runner=None, state_dir=world.state,
                                            reviewer=route, **({"author_jobs": [author_job]} if verified
                                                               else {"author_families": authors}))
    attribution = job / "review_authors.json"
    if fault:
        assert receipt is None and reasons and not world.state.exists()
        assert not attribution.exists()
        return
    assert reasons == [] and receipt["reviewer"]["model"] == model
    if verified:
        assert json.loads(attribution.read_text()) == {"job_id": job.name, "sha": world.head,
                                                       "author_jobs": [author_job]}
    else:
        assert not attribution.exists()
    assert hw_review.receipt_evidence_problem(receipt, state_dir=world.state, repo=world.repo) is None
    assert ("owner_exception" in receipt["review_context"]) is excepted
    if excepted:
        assert receipt["review_context"]["owner_exception"]["cross_family"] is False
        kept = exceptions.read_text()
        exceptions.write_text(canonical({"schema": 1, "exceptions": []}))  # решение отозвано
        assert hw_review.receipt_evidence_problem(receipt, state_dir=world.state, repo=world.repo)
        exceptions.write_text(kept)
    path = hw_review.receipt_path(world.state, world.repo, world.head)
    evidence = next(path.parent.glob("*.hw-run.json"))
    evidence.write_bytes(evidence.read_bytes() + b" ")
    assert "evidence" in hw_review.receipt_evidence_problem(receipt, state_dir=world.state, repo=world.repo)


def test_native_author_attempts_are_rechecked_at_merge(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    jobs = tmp_path / "jobs"
    monkeypatch.setenv("HW_RUN_JOBS", str(jobs))
    job = jobs / "job-one"
    attempt = job / "attempt-1"
    attempt.mkdir(parents=True)
    data = {"mode": "implementation", "status": "ok", "agent": "glm-oc",
            "model_key": "zai-coding-plan/glm-5.4", "head_end": world.head,
            "runtime_proof": {"observed_model": "zai-coding-plan/glm-5.4"}}
    for path in (job, attempt):
        (path / "result.json").write_text(json.dumps(data))
    receipt, reasons = hw_review.run_review(world.repo, world.brief, runner=world.runner, state_dir=world.state,
                                            sessions_dir=world.sessions, author_jobs=["job-one"])
    assert reasons == [] and receipt["review_context"]["author_families"] == ["glm"]
    assert hw_review.receipt_evidence_problem(receipt, state_dir=world.state, repo=world.repo) is None
    data["runtime_proof"]["observed_model"] = "gpt-6.2-sol"
    (attempt / "result.json").write_text(json.dumps(data))
    assert "actual author families" in hw_review.receipt_evidence_problem(
        receipt, state_dir=world.state, repo=world.repo)


@pytest.mark.parametrize("route,author,problem", [
    ("agy", "gpt", "requires Claude Opus"),
    ("glm-5.4", "gemini", "requires codex"),
    ("gemini-4-neon", "gpt", "fallback"),
    ("gemini-4-neon", "gemini", "same vendor family"),
])
def test_ineligible_high_risk_route_refuses_before_launch(tmp_path, monkeypatch, route, author, problem):
    world = World(tmp_path, monkeypatch)

    def unexpected(*args):
        pytest.fail("ineligible high-risk reviewer launched")

    monkeypatch.setattr(hw_review, "_hw_run_cli", unexpected)
    receipt, reasons = hw_review.run_review(world.repo, world.brief, runner=unexpected, state_dir=world.state,
                                            reviewer=route, author_families=[author], review_risks=["security"])
    assert receipt is None and problem in reasons[0]


def test_older_runner_rejection_does_not_retry_without_exact_flags(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    launches = []

    def older_runner(args, cwd):
        launches.append(args)
        return 2, "", "unrecognized arguments: --review-author-families"

    monkeypatch.setattr(hw_review, "_hw_run_cli", older_runner)
    receipt, reasons = hw_review.run_review(world.repo, world.brief, runner=None, state_dir=world.state,
                                            reviewer="agy", author_families=["glm"])
    assert receipt is None and "exact reviewer admission" in " ".join(reasons)
    assert len(launches) == 1 and "--review-author-families" in launches[0]
    assert not world.state.exists()


def _oc(message, text):
    return {"type": "text", "sessionID": "ses-x", "part": {"sessionID": "ses-x", "messageID": message, "text": text}}


@pytest.mark.parametrize("earlier,picked", [
    ("ВЕРДИКТ: ПРИНЯТО\nSHA: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", True),                           # ответ дважды
    ("ВЕРДИКТ: ВОЗВРАТ\nSHA: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n1. `a.py:1` · **блокирующая** · x", False),
])
def test_opencode_native_answer_matches_hw_run_pick(earlier, picked):
    """Ревью #800, раунд 9: hw-review собирает ответ из событий тем же выбором, что hw-run, иначе
    «native answer does not match result» и квитанции нет как раз в случае повтора ответа."""
    import hw_run
    acc = "ВЕРДИКТ: ПРИНЯТО\nSHA: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    events = [_oc("m1", earlier), _oc("m2", acc), _oc("m3", ""), _oc("m4", "\n")]  # пустые — не ответ
    proof = {"native_review": {"source": "opencode_session_export", "session_id": "ses-x", "models": ["m"]}}
    raw = "\n".join(json.dumps(e, ensure_ascii=False) for e in events).encode()
    projected = hw_review._native_review_events("opencode2", raw)  # то, что hw-review хранит
    native = hw_review._hw_run_native("opencode2", projected, proof, "ses-x", "m")
    parsed = hw_run.PARSERS["opencode2"](events, "")
    run_answer = hw_run.hw_verdict.review_last_message(parsed["last_message_answer"], parsed["earlier_messages"])
    assert native == (run_answer if run_answer is not None else parsed["answer"])
    assert native.strip() == (acc if picked else earlier + acc)


@pytest.mark.parametrize("message_id", ["\ud800", [], 5])
def test_opencode_projection_keeps_only_a_valid_message_id(message_id):
    """Ревью #800, раунд 16: негодный messageID не попадает в доказательства (их запись в JSON
    не падает), а выбор ответа совпадает с hw-run."""
    import hw_run
    acc = "ВЕРДИКТ: ПРИНЯТО\nSHA: " + "a" * 40
    events = [{"type": "text", "sessionID": "ses-x", "part": {"sessionID": "ses-x", "messageID": message_id, "text": acc}}]
    raw = json.dumps(events[0]).encode()
    projected = hw_review._native_review_events("opencode2", raw)
    json.dumps(projected, ensure_ascii=False).encode("utf-8")  # запись доказательств не падает
    proof = {"native_review": {"source": "opencode_session_export", "session_id": "ses-x", "models": ["m"]}}
    native = hw_review._hw_run_native("opencode2", projected, proof, "ses-x", "m")
    parsed = hw_run.PARSERS["opencode2"](events, "")
    assert native == hw_run.hw_verdict.review_last_message(parsed["last_message_answer"], parsed["earlier_messages"]) == acc


def test_evidence_that_does_not_encode_gives_no_receipt_instead_of_a_crash():
    """Ревью #800 на 610384a0: суррогат в верхнеуровневом text события opencode2 не участвует
    в выборе ответа, но остаётся в проекции; запись доказательств не должна падать."""
    acc = "ВЕРДИКТ: ПРИНЯТО\nSHA: " + "a" * 40
    event = {"type": "text", "sessionID": "ses-x", "text": "\ud800",
             "part": {"sessionID": "ses-x", "messageID": "m1", "text": acc}}
    projected = hw_review._native_review_events("opencode2", json.dumps(event).encode())
    assert hw_review._evidence_bytes({"events": projected}) is None
    assert hw_review._evidence_bytes({"events": [{"text": "ж"}]}) == '{"events": [{"text": "ж"}]}'.encode()


@pytest.mark.parametrize("bad", [False, True])
def test_confined_review_with_unencodable_evidence_refuses_without_a_crash(tmp_path, monkeypatch, bad):
    """Весь путь run_confined_review (opencode2, два одинаковых полных ответа): суррогат в
    верхнеуровневом text — нет квитанции и ничего не записано; без него — квитанция есть."""
    import hashlib
    head = "a" * 40
    acc = f"ВЕРДИКТ: ПРИНЯТО\nSHA: {head}"
    events = [{"type": "text", "sessionID": "ses-x", "part": {"sessionID": "ses-x", "messageID": m, "text": acc}}
              for m in ("m1", "m2")]
    if bad:
        events[0]["text"] = "\ud800"
    job_id = "job-x"
    job = tmp_path / "jobs" / job_id
    job.mkdir(parents=True)
    result = {"job_id": job_id, "job_dir": str(job), "answer": acc, "review_admission": None}
    files = {"result.json": json.dumps(result).encode(), "command.json": b"{}",
             "stdout.txt": "\n".join(json.dumps(e) for e in events).encode()}
    for name, data in files.items():
        (job / name).write_bytes(data)
    proof = {k: None for k in hw_review._HW_RUN_PROOF_FIELDS}
    proof.update(review_admission=None, native_review=None,
                 journal_hashes={n: hashlib.sha256(d).hexdigest() for n, d in files.items()})
    state = tmp_path / "state"
    monkeypatch.setattr(hw_review, "head_identity", lambda repo: (1, 1, 1, 1))
    monkeypatch.setattr(hw_review, "git_common_dir", lambda repo: str(tmp_path))
    monkeypatch.setattr(hw_review, "_hw_run_cli", lambda args, cwd: (0, json.dumps(result), ""))
    monkeypatch.setattr(hw_review, "_postconditions", lambda *a, **k: [])
    monkeypatch.setattr(hw_review, "_job_root", lambda: tmp_path / "jobs")
    monkeypatch.setattr(hw_review, "_runtime_call", lambda args, cwd, stdin=None: (0, json.dumps(proof), ""))
    monkeypatch.setattr(hw_review, "_confined_command", lambda *a: [])
    monkeypatch.setattr(hw_review, "_hw_run_facts", lambda *a: {"family": "glm", "answer": acc})
    monkeypatch.setattr(hw_review, "reviewer_policy", lambda *a: None)
    monkeypatch.setattr(hw_review, "receipt_problem", lambda receipt: None)
    monkeypatch.setattr(hw_review, "_hw_run_evidence_problem", lambda *a, **k: None)
    written = []
    monkeypatch.setattr(hw_review, "write_evidence", lambda path, data: written.append(path))
    monkeypatch.setattr(hw_review, "write_receipt", lambda path, receipt: written.append(path))
    context = {"author_families": ["claude"], "risks": [], "opus_unavailable": False, "author_jobs": []}
    receipt, problems = hw_review.run_confined_review(tmp_path, state_dir=state, head=head, text="бриф",
                                                      brief_sha256="0" * 64, kind="glm-5.4", context=context)
    if bad:
        assert receipt is None and problems == ["hw-run: invalid or unavailable native review artifacts"]
        assert written == []
    else:
        assert receipt is not None and problems == [] and len(written) == 2
