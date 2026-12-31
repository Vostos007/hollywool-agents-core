"""Codex review of the bypass candidate (28.10): the runtime must prove the model for pi and agy,
the ub-mode body must reach the model, a malformed cursor proof is a terminal receipt, and
request.json keeps the old `effort` key. Fake CLIs on PATH, no network."""

import json
import shlex
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_run  # noqa: E402
from test_hw_run import _agy_db, env, fake, plain_env, read  # noqa: E402, F401

PI_MODEL = "glm-5.3-flash"  # resolved model of the glm-pi agent in the live roster


def _pi_reports(env, model, thinking="high"):
    # thinking по умолчанию high: без явного --effort исполнитель теперь идёт на high (#664)
    message = {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}
    if model is not None:
        message["model"] = model
    if thinking:
        message["thinkingLevel"] = thinking
    lines = [json.dumps({"type": "message_end", "message": message}), '{"type":"agent_end"}']
    fake(env, "pi", "".join(f"printf '%s\\n' {shlex.quote(x)}\n" for x in lines))


def test_pi_review_without_session_event_uses_job_id_as_session(env):
    from test_hw_run import _pi_says

    fake(env, "pi", _pi_says("ok"))
    result = hw_run.run_task("glm-pi", "hi", task_mode="review", timeout_s=10, start_timeout_s=5)
    assert result["status"] == "ok"
    assert result["session_id"] == result["job_id"]
    assert "--no-session" in read(Path(result["job_dir"]), "command.json")["argv"][1:]


class TestPiModelIsProved:
    def test_the_reported_model_equal_to_the_resolved_one_is_accepted(self, env):
        _pi_reports(env, PI_MODEL)
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok"
        assert result["runtime_proof"]["model_match"] is True

    def test_another_model_fails_the_job_and_keeps_the_answer(self, env):
        _pi_reports(env, "some-other-model")
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_mismatch"
        assert result["answer"] == "ok"

    def test_no_reported_model_is_unverified_never_ok(self, env):
        _pi_reports(env, None)
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"

    def test_a_model_that_is_not_a_string_is_unverified(self, env):
        _pi_reports(env, {"id": PI_MODEL})
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"


def _agy_ok(env):
    fake(env, "agy", """echo '{"status":"SUCCESS","response":"ok","conversation_id":"c1"}'\n""")


class TestAgyModelIsProvedWithoutTheOptInFlag:
    def _model(self):
        return hw_run.resolve_plan("agy")["resolved_model_id"]

    def test_model_found_in_the_conversation_metadata_is_accepted(self, env, tmp_path, monkeypatch):
        from test_hw_run import _agy_gen_row

        monkeypatch.setenv(
            "HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path, "gen_metadata", _agy_gen_row(self._model())))
        )
        _agy_ok(env)
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["runtime_proof"]["model_match"] is True
        assert result["effort_match"] is True

    def test_another_model_in_the_metadata_is_a_mismatch(self, env, tmp_path, monkeypatch):
        from test_hw_run import _agy_gen_row

        monkeypatch.setenv("HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path, "gen_metadata", _agy_gen_row("other-model"))))
        _agy_ok(env)
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_mismatch"
        assert result["runtime_proof"]["observed_model"] == "other-model"
        assert result["runtime_proof"]["model_match"] is False and result["effort_match"] is not True

    def test_missing_conversation_db_is_unverified(self, env, tmp_path, monkeypatch):
        monkeypatch.setenv("HW_RUN_AGY_DB_DIR", str(tmp_path / "no-such-dir"))
        _agy_ok(env)
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"
        assert result["answer"] == "ok"

    def test_a_broken_db_is_a_terminal_receipt_not_a_crash(self, env, tmp_path, monkeypatch):
        db_dir = tmp_path / "agy-db"
        db_dir.mkdir()
        (db_dir / "c1.db").write_bytes(b"not a database")
        monkeypatch.setenv("HW_RUN_AGY_DB_DIR", str(db_dir))
        _agy_ok(env)
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"
        assert read(Path(result["job_dir"]), "status.json")["state"] == "failed"




class TestMalformedCursorProof:
    @pytest.mark.parametrize("init_model", [{"id": "x"}, ["a"], 7])
    def test_non_string_init_model_gives_a_terminal_failed_receipt(self, env, init_model):
        from test_hw_run import CURSOR_MODELS

        init = json.dumps({"type": "system", "subtype": "init", "model": init_model, "session_id": "c1"})
        done = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok",
                           "session_id": "c1"})
        fake(env, "cursor-agent",
             'if [ "$1" = --list-models ]; then cat <<\'E\'\n' + CURSOR_MODELS + "\nE\nexit 0; fi\n"
             f"echo '{init}'\necho '{done}'\n")
        result = hw_run.run_task("grok", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"
        job = Path(result["job_dir"])
        assert read(job, "result.json")["reason"] == "model_unverified"
        assert read(job, "status.json")["state"] == "failed"


# Live acceptance 28.10: cursor-agent and opencode2 cut their stdout at 8 KiB when it is a pipe
# (the process exits before the pipe is drained) but write everything to a file. A catalog or a
# session export read through a pipe was therefore incomplete: cursor-haiku (its lines sit at the
# end of the catalog) and glm-flash in implementation (a long session export) got model_unverified.

def _cut_when_piped(path: Path, body_file: Path) -> str:
    return f'if [ -p /dev/stdout ]; then head -c 8192 {body_file}; else cat {body_file}; fi\n'


def _haiku_entry(monkeypatch):
    # can — как у haiku-cursor в roster: review идёт от агента с ролью reviewer (решение владельца 30.11)
    entry = {"id": "h", "can": ["reviewer"], "hw_run": {"cli": "cursor-agent", "default_model": "haiku-5.5-thinking", "models": {
        "haiku-5.5-thinking": {"efforts": {"medium": "claude-haiku-5-5-thinking-medium",
                                           "high": "claude-haiku-5-5-thinking-high"},
                               "default_effort": "medium"}}}}
    monkeypatch.setattr(hw_run, "roster_entry", lambda _: entry)


def _long_catalog(tmp_path):
    filler = "".join(f"filler-model-{i:03d} - Filler {i}\n" for i in range(400))
    catalog = tmp_path / "catalog.txt"
    catalog.write_text(
        "Available models\n\n" + filler
        + "claude-haiku-5-5-thinking-medium - Claude Haiku 5.5  Medium\n"
        + "claude-haiku-5-5-thinking-high - Claude Haiku 5.5  High\n", encoding="utf-8")
    assert catalog.stat().st_size > 8192
    return catalog


def _cursor_says(env, tmp_path, init_model):
    catalog = _long_catalog(tmp_path)
    init = json.dumps({"type": "system", "subtype": "init", "model": init_model, "session_id": "c1"})
    done = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "ok",
                       "session_id": "c1"})
    fake(env, "cursor-agent",
         f'if [ "$1" = --list-models ]; then {_cut_when_piped(catalog, catalog)}exit 0; fi\n'
         f"echo '{init}'\necho '{done}'\n")


@pytest.mark.usefixtures("permissive_registry")
class TestCursorCatalogLongerThanAPipe:
    def test_the_haiku_sample_from_live_acceptance_is_accepted(self, env, tmp_path, monkeypatch):
        _haiku_entry(monkeypatch)
        _cursor_says(env, tmp_path, "Claude Haiku 5.5 300K Medium")  # real init.model, 28.10
        result = hw_run.run_task("h", "hi", effort="medium", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["runtime_proof"]["model_match"] is True

    def test_another_level_is_still_refused(self, env, tmp_path, monkeypatch):
        _haiku_entry(monkeypatch)
        _cursor_says(env, tmp_path, "Claude Haiku 5.5 300K High")  # medium was requested
        result = hw_run.run_task("h", "hi", effort="medium", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_mismatch"

    def test_the_no_thinking_variant_does_not_pass_for_the_thinking_one(self, env, tmp_path, monkeypatch):
        _haiku_entry(monkeypatch)
        _cursor_says(env, tmp_path, "Claude Haiku 5.5 300K Medium No Thinking")
        result = hw_run.run_task("h", "hi", effort="medium", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_mismatch"


def test_opencode_native_review_tolerates_trailing_export_text(tmp_path, monkeypatch):
    from test_hw_run import export_json

    plan = {"agent": "glm-oc", "cli": "opencode2", "requested_effort": None, "native_effort_token": None,
            "efforts": {}, "resolved_model_id": "zai-coding-plan/glm-5.4", "task_mode": "review", "exact_review": True}
    verdict = {"status": "ok", "session_id": "ses_1"}
    tail = export_json("zai-coding-plan/glm-5.4", variant="high") + "\nExported session ses_1\n"
    monkeypatch.setattr(hw_run, "_stdout_of", lambda *a, **k: tail)
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"], tmp_path / "overlay")
    assert result["status"] == "ok" and proof["model_match"] is True


OCODE_REAL_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "opencode-2.4.1-export.sanitized.json"


def _load_opencode_fixture() -> dict:
    return json.loads(OCODE_REAL_FIXTURE.read_text(encoding="utf-8"))


def test_opencode_native_review_accepts_real_2_4_1_export_fixture():
    seen = hw_run._opencode_native_review(_load_opencode_fixture(), "ses_example")
    assert seen["model"] == "zai-coding-plan/glm-5.4" and seen["variant"] == "high"


def test_opencode_exact_review_verifies_real_2_4_1_export_fixture(tmp_path, monkeypatch):
    plan = {"agent": "glm-oc", "cli": "opencode2", "requested_effort": None, "native_effort_token": None,
            "efforts": {}, "resolved_model_id": "zai-coding-plan/glm-5.4", "task_mode": "review", "exact_review": True}
    verdict = {"status": "ok", "session_id": "ses_example"}
    monkeypatch.setattr(hw_run, "_stdout_of", lambda *a, **k: OCODE_REAL_FIXTURE.read_text(encoding="utf-8"))
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"], tmp_path / "overlay")
    assert result["status"] == "ok" and proof["model_match"] is True
    assert proof["observed_effort"] == "high"


def test_opencode_native_review_refuses_wrong_export_session_id():
    export = _load_opencode_fixture()
    export["info"]["id"] = "ses_other"
    with pytest.raises(ValueError, match="not for the completed"):
        hw_run._opencode_native_review(export, "ses_example")


def test_opencode_native_review_refuses_unknown_message_type():
    export = _load_opencode_fixture()
    export["messages"].append({"type": "tool", "id": "msg_tool"})
    with pytest.raises(ValueError, match="foreign"):
        hw_run._opencode_native_review(export, "ses_example")


def _compaction(model_id: str = "glm-5.4", provider: str = "zai-coding-plan") -> dict:
    """A 2.4.1 automatic summary of a long session: written by a model, named like an assistant."""
    return {"type": "compaction", "id": "msg_compaction", "status": "completed", "reason": "auto",
            "model": {"id": model_id, "providerID": provider, "variant": "high"}, "summary": "..."}


def test_opencode_native_review_accepts_compaction_and_service_messages():
    """A long review is compacted and gets tool-list notices: still the same verified model
    (model_unverified regression case)."""
    export = _load_opencode_fixture()
    export["messages"][1:1] = [
        {"type": "system", "id": "msg_sys", "text": "The available tools have changed."},
        _compaction(),
        {"type": "synthetic", "id": "msg_syn", "metadata": {"source": "shell"}, "text": "<shell>"},
        # as OpenCode writes it into a session continued after its server restarted (#742)
        {"type": "synthetic", "id": "msg_restart", "metadata": {"notice": "restart"}, "time": {"created": 1},
         "text": "The server restarted while you were working. Continue from where you left off without"
                 " repeating completed work.", "description": "Continuing after restart"},
    ]
    seen = hw_run._opencode_native_review(export, "ses_example")
    assert seen["model"] == "zai-coding-plan/glm-5.4"
    assert seen["observed_models"] == ["zai-coding-plan/glm-5.4"]


def test_opencode_compaction_by_another_model_is_observed():
    """The summary is a generation: a different model there shows up and is never hidden."""
    export = _load_opencode_fixture()
    export["messages"].insert(1, _compaction("deepseek-v4.1-flash-free", "opencode"))
    seen = hw_run._opencode_native_review(export, "ses_example")
    assert "opencode/deepseek-v4.1-flash-free" in seen["observed_models"]
    assert len(seen["observed_models"]) == 2
    proof = hw_run._opencode_proof(export, "ses_example")
    assert "opencode/deepseek-v4.1-flash-free" in proof["observed_models"]


def test_opencode_compaction_without_model_is_refused():
    export = _load_opencode_fixture()
    export["messages"].insert(1, {"type": "compaction", "id": "msg_c", "summary": "..."})
    with pytest.raises(ValueError, match="model is missing"):
        hw_run._opencode_native_review(export, "ses_example")


def test_opencode_compaction_never_decides_the_answer_level():
    """Ревью #798: сжатие на high после ответа на low не подменяет уровень ответа."""
    export = {"info": {"id": "ses_example", "model": {"providerID": "zai-coding-plan", "id": "glm-5.4"}},
              "messages": [{"type": "assistant", "id": "msg_a",
                            "model": {"providerID": "zai-coding-plan", "id": "glm-5.4", "variant": "low"}},
                           _compaction()]}
    assert hw_run._opencode_native_review(export, "ses_example")["variant"] == "low"
    assert hw_run._opencode_proof(export, "ses_example")["variant"] == "low"


def test_opencode_compaction_alone_is_not_an_answer():
    export = {"info": {"id": "ses_example"}, "messages": [_compaction()]}
    with pytest.raises(ValueError, match="no assistant generations"):
        hw_run._opencode_native_review(export, "ses_example")
    assert hw_run._opencode_proof(export, "ses_example")["model"] is None


@pytest.mark.parametrize("message", [
    {"type": "synthetic", "id": "msg_s", "text": "x"},
    {"type": "synthetic", "id": "msg_s", "metadata": {"source": "user"}, "text": "x"},
    {"type": "synthetic", "id": "msg_s", "metadata": {"source": "subagent", "childID": "ses_c", "agent": "general",
                                                      "state": "completed"}, "text": "x"},
    {"type": "synthetic", "id": "msg_s", "metadata": {"notice": "other"}, "text": "x"},
    {"type": "synthetic", "id": "msg_s", "metadata": {"notice": "restart", "source": "subagent"}, "text": "x"},
    {"type": "synthetic", "id": "msg_s", "metadata": {"notice": "restart"}, "text": "x", "modelID": "m"},
    {"type": "system", "id": "msg_y", "text": "x", "model": {"providerID": "p", "id": "m"}},
    {"type": "synthetic", "id": "msg_s", "metadata": {"source": "shell"}, "providerID": "p"},
])
def test_opencode_service_messages_with_unexpected_content_are_refused(message):
    export = _load_opencode_fixture()
    export["messages"].append(message)
    with pytest.raises(ValueError, match="names a model|not shell output"):
        hw_run._opencode_native_review(export, "ses_example")


@pytest.mark.parametrize("kind", ["shell", "agent-switched", "model-switched"])
def test_opencode_native_review_still_refuses_other_new_types(kind):
    export = _load_opencode_fixture()
    export["messages"].append({"type": kind, "id": "msg_x"})
    with pytest.raises(ValueError, match=f"foreign message \\(type {kind}\\)"):
        hw_run._opencode_native_review(export, "ses_example")


def test_opencode_native_review_refuses_foreign_session_id_on_message():
    export = _load_opencode_fixture()
    export["messages"][0]["sessionID"] = "ses_other"
    with pytest.raises(ValueError, match="foreign"):
        hw_run._opencode_native_review(export, "ses_example")


def test_opencode_native_review_accepts_messages_without_session_id():
    """2.4.1 does not write per-message sessionID; binding is export info.id only."""
    export = _load_opencode_fixture()
    seen = hw_run._opencode_native_review(export, "ses_example")
    assert seen["model"] == "zai-coding-plan/glm-5.4"


# --- round 3: OpenCode 2.4.1 names the model on the generating messages -------------------------


def test_opencode_proof_lets_generating_messages_decide_not_the_session_header():
    """2.4.1 reports model and level on flat assistant messages; the session header is default only."""
    export = {
        "info": {"id": "ses_example", "model": {"providerID": "example", "id": "demo", "variant": "high"}},
        "messages": [{"type": "assistant", "id": "msg_a",
                      "model": {"providerID": "example", "id": "other", "variant": "low"}}],
    }
    seen = hw_run._opencode_proof(export, "ses_example")
    assert seen["model"] == "example/other" and seen["variant"] == "low"
    assert seen["observed_models"] == ["example/other"] and seen["observed_providers"] == ["example"]


def test_opencode_proof_without_assistant_generations_is_no_model_proof():
    export = {"info": {"id": "ses_example", "model": {"providerID": "example", "id": "demo", "variant": "high"}}}
    seen = hw_run._opencode_proof(export, "ses_example")
    assert seen["model"] is None and seen["variant"] is None
    assert seen["observed_models"] == [] and seen["observed_providers"] == []


def test_opencode_proof_refuses_flat_and_nested_models_that_disagree():
    export = {
        "info": {"id": "ses_example"},
        "messages": [{"type": "assistant", "id": "msg_a", "providerID": "example", "modelID": "demo",
                      "model": {"providerID": "example", "id": "other"}}],
    }
    with pytest.raises(ValueError, match="disagree"):
        hw_run._opencode_proof(export, "ses_example")


def test_opencode_review_without_exact_admission_still_proves_from_generations(tmp_path, monkeypatch):
    """A direct hw-run review job (no exact admission) must not pass on the session default:
    the generation ran another model (Codex round 3)."""
    from test_hw_run import export_json

    plan = {"agent": "glm-oc", "cli": "opencode2", "requested_effort": None, "native_effort_token": None,
            "efforts": {}, "resolved_model_id": "zai-coding-plan/glm-5.4", "task_mode": "review",
            "exact_review": False}
    verdict = {"status": "ok", "session_id": "ses_1"}
    export = json.loads(export_json("zai-coding-plan/glm-5.4"))
    export["messages"][1]["model"] = {"providerID": "zai-coding-plan", "id": "glm-5.3", "variant": "high"}
    monkeypatch.setattr(hw_run, "_stdout_of", lambda *a, **k: json.dumps(export))
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"], tmp_path / "overlay")
    assert result["status"] == "failed" and result["reason"] == "model_mismatch"
    assert proof["observed_model"] == "zai-coding-plan/glm-5.3"


def test_opencode_implementation_mode_binds_the_export_info_id_to_the_run_session(
        tmp_path, monkeypatch):
    """Round 7, возврат Codex 5: экспорт чужой сессии (info.id) не принимается и в
    implementation — та же привязка, что у ревью-пути, при совпадающих модели и уровне."""
    from test_hw_run import export_json

    plan = {"agent": "glm-oc", "cli": "opencode2", "requested_effort": "low", "native_effort_token": "low",
            "efforts": {"low": "low"}, "resolved_model_id": "zai-coding-plan/glm-5.3",
            "task_mode": "implementation"}
    verdict = {"status": "ok", "session_id": "ses_1"}
    export = json.loads(export_json("zai-coding-plan/glm-5.3", variant="low"))
    export["info"]["id"] = "ses_other"
    monkeypatch.setattr(hw_run, "_stdout_of", lambda *a, **k: json.dumps(export))
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"], tmp_path / "overlay")
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert "not for the completed native session" in proof.get("error_message", "")


def test_opencode_native_review_refuses_flat_and_nested_models_that_disagree():
    """Flat providerID/modelID and the nested model object must name the same provider and
    model; a mixed record is refused, not confirmed with the flat pair and the nested level."""
    export = {
        "info": {"id": "ses_example"},
        "messages": [{"type": "assistant", "id": "msg_a", "providerID": "example", "modelID": "demo",
                      "model": {"providerID": "example", "id": "other", "variant": "high"}}],
    }
    with pytest.raises(ValueError, match="disagree"):
        hw_run._opencode_native_review(export, "ses_example")


def test_opencode_exact_review_refuses_disagreeing_flat_and_nested_models(tmp_path, monkeypatch):
    from test_hw_run import export_json

    plan = {"agent": "glm-oc", "cli": "opencode2", "requested_effort": None, "native_effort_token": None,
            "efforts": {}, "resolved_model_id": "zai-coding-plan/glm-5.4", "task_mode": "review", "exact_review": True}
    verdict = {"status": "ok", "session_id": "ses_1"}
    export = json.loads(export_json("zai-coding-plan/glm-5.4"))
    msg = export["messages"][1]
    msg["providerID"] = "zai-coding-plan"
    msg["modelID"] = "glm-5.4"
    msg["model"] = {"providerID": "zai-coding-plan", "id": "glm-5.3"}
    monkeypatch.setattr(hw_run, "_stdout_of", lambda *a, **k: json.dumps(export))
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"], tmp_path / "overlay")
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert proof.get("error") == "ValueError"


def test_opencode_exact_export_refuses_a_second_json_document(tmp_path, monkeypatch):
    from test_hw_run import export_json

    plan = {"agent": "glm-oc", "cli": "opencode2", "requested_effort": None, "native_effort_token": None,
            "efforts": {}, "resolved_model_id": "zai-coding-plan/glm-5.4", "task_mode": "review", "exact_review": True}
    verdict = {"status": "ok", "session_id": "ses_1"}
    two = export_json("zai-coding-plan/glm-5.4", variant="high") + '\n{"info":{"id":"ses_other"}}\n'
    monkeypatch.setattr(hw_run, "_stdout_of", lambda *a, **k: two)
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"], tmp_path / "overlay")
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert proof.get("error") == "ValueError"


def test_opencode_review_without_exact_admission_refuses_a_foreign_session(tmp_path, monkeypatch):
    from test_hw_run import export_json

    plan = {"agent": "glm-oc", "cli": "opencode2", "requested_effort": "high", "native_effort_token": "high",
            "efforts": {"high": "high"}, "resolved_model_id": "zai-coding-plan/glm-5.4",
            "task_mode": "review", "exact_review": False}
    verdict = {"status": "ok", "session_id": "ses_example"}
    export = json.loads(export_json("zai-coding-plan/glm-5.4"))
    export["messages"][1]["sessionID"] = "ses_other"
    monkeypatch.setattr(hw_run, "_stdout_of", lambda *a, **k: json.dumps(export))
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"], tmp_path / "overlay")
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert proof.get("error") == "ValueError"


def test_opencode_review_without_exact_admission_refuses_a_second_json_document(tmp_path, monkeypatch):
    from test_hw_run import export_json

    plan = {"agent": "glm-oc", "cli": "opencode2", "requested_effort": "high", "native_effort_token": "high",
            "efforts": {"high": "high"}, "resolved_model_id": "zai-coding-plan/glm-5.4",
            "task_mode": "review", "exact_review": False}
    verdict = {"status": "ok", "session_id": "ses_1"}
    two = export_json("zai-coding-plan/glm-5.4", variant="high") + '\n{"info":{"id":"ses_other"}}\n'
    monkeypatch.setattr(hw_run, "_stdout_of", lambda *a, **k: two)
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"], tmp_path / "overlay")
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert proof.get("error") == "ValueError"


def test_opencode_assistant_model_refuses_flat_model_id_that_disagrees_with_nested():
    export = {"providerID": None, "modelID": "other",
              "model": {"providerID": "example", "id": "demo", "variant": "low"}}
    with pytest.raises(ValueError, match="disagree"):
        hw_run._opencode_assistant_model(export)


def test_opencode_assistant_model_refuses_conflicting_variant_fields():
    export = {"providerID": "example", "modelID": "demo", "variant": "high",
              "model": {"providerID": "example", "id": "demo", "variant": "low"}}
    with pytest.raises(ValueError, match="disagree"):
        hw_run._opencode_assistant_model(export)


def test_opencode_proof_drops_an_earlier_generations_level_after_model_switch():
    export = {
        "info": {"id": "ses_example", "model": {"providerID": "example", "id": "other", "variant": "low"}},
        "messages": [
            {"type": "assistant", "id": "msg_a1", "providerID": "example", "modelID": "demo", "variant": "high"},
            {"type": "assistant", "id": "msg_a2", "providerID": "example", "modelID": "other"},
        ],
    }
    seen = hw_run._opencode_proof(export, "ses_example")
    assert seen["model"] == "example/other" and seen["variant"] == "low"


def test_opencode_exact_review_model_mismatch_on_real_fixture_assistant_id(tmp_path, monkeypatch):
    from test_hw_run import export_json

    plan = {"agent": "glm-oc", "cli": "opencode2", "requested_effort": None, "native_effort_token": None,
            "efforts": {}, "resolved_model_id": "zai-coding-plan/glm-5.4", "task_mode": "review", "exact_review": True}
    verdict = {"status": "ok", "session_id": "ses_example"}
    export = _load_opencode_fixture()
    export["messages"][1]["model"]["id"] = "glm-5.3"
    monkeypatch.setattr(hw_run, "_stdout_of", lambda *a, **k: json.dumps(export))
    result, proof = hw_run.verify_runtime(plan, verdict, {}, tmp_path, ["SANDBOX"], tmp_path / "overlay")
    assert result["status"] == "failed" and result["reason"] == "model_mismatch"


AGY_REAL_ROW = Path(__file__).resolve().parent / "fixtures" / "agy_gen_metadata_neon_low.bin"


def _agy_overlay_db(overlay: Path, rows: list[bytes], *, executor: bytes | None = None) -> None:
    """An agy conversation DB inside a review overlay layer, like the sandbox leaves it."""
    import sqlite3

    conv = overlay / "0" / "upper" / "antigravity-cli" / "conversations"
    conv.mkdir(parents=True)
    con = sqlite3.connect(conv / "c1.db")
    con.execute("create table gen_metadata (data blob)")
    for row in rows:
        con.execute("insert into gen_metadata values (?)", (row,))
    if executor is not None:
        con.execute("create table executor_metadata (data blob)")
        con.execute("insert into executor_metadata values (?)", (executor,))
    con.commit()
    con.close()


def _agy_review_plan() -> dict:
    return {"cli": "agy", "requested_effort": None, "native_effort_token": None,
            "efforts": {"low": "gemini-4-neon-low", "medium": "gemini-4-neon-medium",
                        "high": "gemini-4-neon-high"},
            "resolved_model_id": "gemini-4-neon-low", "task_mode": "review", "exact_review": True}






def test_agy_exact_review_neon_high_when_low_was_requested_is_a_mismatch(tmp_path):
    from test_hw_run import _agy_gen_row

    overlay = tmp_path / "overlay"
    _agy_overlay_db(overlay, [_agy_gen_row("gemini-4-neon-high")])
    verdict = {"status": "ok", "session_id": "c1"}
    result, proof = hw_run.verify_runtime(_agy_review_plan(), verdict, {}, tmp_path, ["SANDBOX"], overlay)
    assert result["status"] == "failed" and result["reason"] == "model_mismatch"
    assert proof["observed_model"] == "gemini-4-neon-high" and proof["model_match"] is False


def test_agy_exact_review_without_a_generation_row_is_unverified(tmp_path):
    """A per-invocation row (no field 3) is a request record, not a generation: without a
    generation-setup row there is no model proof."""
    from test_hw_run import _pb_bytes_field

    overlay = tmp_path / "overlay"
    _agy_overlay_db(overlay, [_pb_bytes_field(1, b"invocation request record without a model")])
    verdict = {"status": "ok", "session_id": "c1"}
    result, proof = hw_run.verify_runtime(_agy_review_plan(), verdict, {}, tmp_path, ["SANDBOX"], overlay)
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert proof["observed_models"] == []


def test_agy_exact_review_a_model_id_only_in_prompt_text_is_not_a_proof(tmp_path):
    """The row mentions the model in prompt/config text (the helper-model catalog lives there)
    and has no model at the generation field: model id in text alone is never proof."""
    from test_hw_run import _pb_bytes_field

    overlay = tmp_path / "overlay"
    catalog = (b"The lightest, fastest model: flash_lite gemini-3.5-flash-lite; "
               b"the requested model gemini-4-neon-low; a larger model gemini-4-hydrogen-tiered-high")
    _agy_overlay_db(overlay, [_pb_bytes_field(3, _pb_bytes_field(13, catalog))])
    verdict = {"status": "ok", "session_id": "c1"}
    result, proof = hw_run.verify_runtime(_agy_review_plan(), verdict, {}, tmp_path, ["SANDBOX"], overlay)
    assert result["status"] == "failed" and result["reason"] == "model_unverified"
    assert proof["observed_models"] == []


class TestOpencodeExportLongerThanAPipe:
    def test_a_long_session_export_is_read_whole(self, env, tmp_path):
        assistant = {"type": "assistant", "id": "msg_a", "agent": "build",
                     "model": {"id": "glm-5.3", "providerID": "zai-coding-plan", "variant": "high"}}
        export = tmp_path / "export.json"
        export.write_text(json.dumps({
            "info": {"id": "ses_1", "model": {"id": "glm-5.3", "providerID": "zai-coding-plan", "variant": "high"}},
            "messages": [{**assistant, "content": ["x" * 200]} for _ in range(100)],
        }), encoding="utf-8")
        assert export.stat().st_size > 8192
        fake(env, "opencode2",
             f'if [ "$1" = session ]; then {_cut_when_piped(export, export)}exit 0; fi\n'
             "echo '{\"type\":\"text\",\"part\":{\"text\":\"ok\",\"sessionID\":\"ses_1\"}}'\n"
             "echo '{\"type\":\"step_finish\",\"part\":{\"reason\":\"stop\"}}'\n")
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=tmp_path,
                                 timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["runtime_proof"]["model_match"] is True

    def test_a_truncated_export_is_still_unverified(self, env, tmp_path):
        fake(env, "opencode2",
             'if [ "$1" = session ]; then echo \'{"info": {"model": {"id": "glm\'; exit 0; fi\n'
             "echo '{\"type\":\"text\",\"part\":{\"text\":\"ok\",\"sessionID\":\"ses_1\"}}'\n"
             "echo '{\"type\":\"step_finish\",\"part\":{\"reason\":\"stop\"}}'\n")
        result = hw_run.run_task("glm-5.3", "hi", task_mode="implementation", workdir=env, timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"


GBRAIN_LINE = (
    "Не удаляй и не отменяй записи в gbrain (delete_page, forget, revert_version и т.п.); "
    "если нашёл несостыковку — опиши её в ответе для оркестратора."
)


class TestGbrainLineInEveryPrompt:
    @pytest.mark.parametrize("school", ["ecc", "ub", "matt", "poteto"])  # каждая школа (#665)
    @pytest.mark.parametrize("agent", ["glm-pi", "grok", "glm-5.3", "agy"])
    def test_the_line_sits_in_the_prompt_next_to_the_project_rules_line(self, env, tmp_path, agent, school):
        plan = hw_run.resolve_plan(agent)
        argv = hw_run.argv_for(plan, hw_run.load_skill_preamble(plan["cli"], school=school) + "TASK",
                               workspace=tmp_path)
        assert GBRAIN_LINE in argv[-1] and argv[-1].endswith("TASK")
        assert argv[-1].index(hw_run.SCHOOL_PRIORITY) < argv[-1].index(GBRAIN_LINE)


# Owner 28.10: every model has thinking levels. The level the program ran with is read from its own
# output (never copied from the request) and compared, not written as null or "default".

@pytest.mark.usefixtures("permissive_registry")
class TestObservedLevelFromTheProgramsOwnOutput:
    def test_cursor_level_comes_from_the_init_model_name(self, env, tmp_path, monkeypatch):
        _haiku_entry(monkeypatch)
        _cursor_says(env, tmp_path, "Claude Haiku 5.5 300K Medium")
        result = hw_run.run_task("h", "hi", effort="medium", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok"
        assert result["observed_effort"] == "medium" and result["effort_match"] is True

    def test_cursor_level_without_a_level_word_is_found_through_the_catalog(self, env, monkeypatch):
        entry = {"id": "o", "can": ["reviewer"], "hw_run": {"cli": "cursor-agent", "default_model": "opus", "models": {
            "opus": {"efforts": {"medium": "claude-opus-5-5-medium", "high": "claude-opus-5-5-high"},
                     "default_effort": "medium"}}}}
        monkeypatch.setattr(hw_run, "roster_entry", lambda _: entry)
        catalog = ("Available models\n\nclaude-opus-5-5-medium - Claude Opus 5.5 1M\n"
                   "claude-opus-5-5-high - Claude Opus 5.5 1M High\n")
        from test_hw_run import fake_cursor
        fake_cursor(env, "Claude Opus 5.5 1M", models=catalog)  # real: medium has no level word
        result = hw_run.run_task("o", "hi", effort="medium", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok" and result["observed_effort"] == "medium"
        assert result["effort_match"] is True

    def test_cursor_a_different_level_is_a_mismatch_with_the_observed_level_named(self, env, tmp_path, monkeypatch):
        _haiku_entry(monkeypatch)
        _cursor_says(env, tmp_path, "Claude Haiku 5.5 300K High")
        result = hw_run.run_task("h", "hi", effort="medium", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_mismatch"
        assert result["effort_match"] is not True

    def test_agy_level_comes_from_the_model_id_the_conversation_recorded(self, env, tmp_path, monkeypatch):
        from test_hw_run import _agy_gen_row

        monkeypatch.setenv("HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path, "gen_metadata", _agy_gen_row("gemini-4-neon-low"))))
        _agy_ok(env)
        result = hw_run.run_task("agy", "hi", effort="low", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok"
        assert result["observed_effort"] == "low" and result["effort_match"] is True

    def test_agy_another_level_in_the_conversation_is_effort_mismatch(self, env, tmp_path, monkeypatch):
        from test_hw_run import _agy_gen_row

        monkeypatch.setenv("HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path, "gen_metadata", _agy_gen_row("gemini-4-neon-low"))))
        _agy_ok(env)  # synthetic roster default is high on the leveled map
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "effort_mismatch"
        assert result["observed_effort"] == "low" and result["effort_match"] is False

    def test_agy_two_levels_recorded_is_not_a_proof(self, env, tmp_path, monkeypatch):
        from test_hw_run import _agy_gen_row, _pb_bytes_field

        blob = _agy_gen_row("gemini-4-neon-high") + _pb_bytes_field(3, _pb_bytes_field(28, b"gemini-4-neon-low"))
        monkeypatch.setenv("HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path, "gen_metadata", blob)))
        _agy_ok(env)
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "effort_unverified"
        assert result["effort_match"] is None


def _pi_two_messages(env, first, final):
    msgs = []
    for extra in (first, final):
        msgs.append({"role": "assistant", "content": [{"type": "text", "text": "ok"}], **extra})
    lines = [json.dumps({"type": "message_end", "message": m}) for m in msgs] + ['{"type":"agent_end"}']
    fake(env, "pi", "".join(f"printf '%s\\n' {shlex.quote(x)}\n" for x in lines))


class TestPiProofComesFromTheFinalMessage:
    """Codex P2 (28.10): an earlier message_end must not vouch for a final answer that carries no proof."""

    def test_stale_model_and_level_from_an_earlier_message_are_unverified(self, env):
        _pi_two_messages(env, {"model": PI_MODEL, "thinkingLevel": "max"}, {})
        result = hw_run.run_task("glm-pi", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"
        assert result["runtime_proof"]["model_match"] is False

    def test_stale_level_from_an_earlier_message_is_effort_unverified(self, env):
        _pi_two_messages(env, {"model": PI_MODEL, "thinkingLevel": "low"}, {"model": PI_MODEL})
        result = hw_run.run_task("glm-pi", "hi", effort="low", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "effort_unverified"

    def test_final_message_with_model_and_level_is_ok(self, env):
        _pi_two_messages(env, {}, {"model": PI_MODEL, "thinkingLevel": "low"})
        result = hw_run.run_task("glm-pi", "hi", effort="low", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "ok"
        assert result["runtime_proof"]["model_match"] is True

    def test_unexpected_mid_run_model_switch_across_messages_is_refused(self, env):
        _pi_two_messages(
            env,
            {"model": "gpt-6.1-terra", "provider": "openai-codex", "thinkingLevel": "low"},
            {"model": PI_MODEL, "provider": "zai-coding-cn", "thinkingLevel": "low"},
        )
        result = hw_run.run_task("glm-pi", "hi", effort="low", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_mismatch"
        assert set(result["runtime_proof"]["observed_models"]) == {"gpt-6.1-terra", PI_MODEL}

    def test_agy_a_foreign_model_in_the_generation_field_is_a_mismatch(self, env, tmp_path, monkeypatch):
        """A foreign model recorded at the generation field is observed as-is (never unverified
        just because it is unknown), and a second level in the row keeps the level unproven."""
        from test_hw_run import _agy_gen_row, _pb_bytes_field

        monkeypatch.delenv("HW_MODEL_REGISTRY", raising=False)
        monkeypatch.delenv("HW_RUN_ROSTER", raising=False)
        blob = _agy_gen_row("gemini-3.8-flash-high") + _pb_bytes_field(3, _pb_bytes_field(28, b"gemini-4-neon-high"))
        monkeypatch.setenv("HW_RUN_AGY_DB_DIR", str(_agy_db(tmp_path, "gen_metadata", blob)))
        _agy_ok(env)
        result = hw_run.run_task("agy", "hi", timeout_s=10, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_mismatch"
        assert "gemini-4-neon-high" in result["runtime_proof"]["observed_models"]


class TestJobFilesAreNotReadThroughLinks:
    """Review 30.10: status/result followed a symlinked job file and showed outside data."""

    def _job(self, tmp_path):
        job = tmp_path / "jobs" / "job-20260101T000000-abcdef"
        job.mkdir(parents=True)
        outside = tmp_path / "outside.json"
        outside.write_text(json.dumps({"state": "done", "status": "ok",
                                       "reason": "OUTSIDE_DEMO_REASON", "answer": "x"}))
        return job, outside

    def test_result_link_is_refused(self, tmp_path):
        job, outside = self._job(tmp_path)
        (job / "result.json").symlink_to(outside)
        with pytest.raises(OSError):
            hw_run.job_result(job)

    def test_status_link_is_refused(self, tmp_path):
        job, outside = self._job(tmp_path)
        (job / "status.json").symlink_to(outside)
        with pytest.raises(OSError):
            hw_run.job_status(job)

    def test_linked_job_dir_is_refused(self, tmp_path):
        job, outside = self._job(tmp_path)
        real = tmp_path / "real-job"
        real.mkdir()
        (real / "result.json").write_text(outside.read_text())
        link = tmp_path / "jobs" / "job-20260101T000000-fedcba"
        link.symlink_to(real)
        with pytest.raises(OSError):
            hw_run.read_json(link / "result.json")

    def test_regular_files_are_read(self, tmp_path):
        job, outside = self._job(tmp_path)
        (job / "result.json").write_text(outside.read_text())
        assert hw_run.job_result(job)["reason"] == "OUTSIDE_DEMO_REASON"

    def test_runner_output_through_linked_job_dir_is_refused(self, tmp_path):
        """Review prev-rev: stdout/stderr of the runner are read with the job dir itself
        opened without following a link."""
        import hw_scores
        real = tmp_path / "real-job"
        real.mkdir()
        (real / "stderr.txt").write_text("OUTSIDE_DEMO_STDERR")
        link = tmp_path / "jobs-link"
        link.symlink_to(real)
        with pytest.raises(OSError):
            hw_scores._read_small(link / "stderr.txt", 1024)
        handle, _ = hw_scores._read_small(real / "stderr.txt", 1024)
        with handle:
            assert handle.read() == b"OUTSIDE_DEMO_STDERR"


def test_review_substitution_admits_opencode2_reviewers_and_keeps_the_model_rules(monkeypatch, tmp_path):
    """SEC-07 (owner 30.11): the launch no longer refuses opencode2 in review, so the substitution
    filter and it agree again — by the roster, not by the program. An opencode2 agent with the
    reviewer role is a review substitute; without the role, without the worker role in
    implementation (astra-oc), fast (-fst/-ufst), paid or unavailable it is not. A declared review
    asks the same roster through hw_scores.reviewer_refusal: that is the launch's own check."""
    import yaml

    import hw_scores

    roster = Path(hw_run.__file__).resolve().parents[2] / "roster.yaml"
    data = yaml.safe_load(roster.read_text(encoding="utf-8"))
    by_id = {e["id"]: e for e in data["models"] if (e.get("hw_run") or {}).get("cli") == "opencode2"}
    assert {"glm-oc", "luna-oc", "astra-oc", "sol-oc-fst", "sol-oc-ufst"} <= set(by_id)  # the cases are in the live roster
    worker_only = {**by_id["glm-oc"], "id": "oc-worker", "can": ["worker"]}  # the glm-5.4 route without the reviewer role
    data["models"].append(worker_only)
    copy = tmp_path / "roster.yaml"
    copy.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(copy))
    assert hw_run._substitute_allowed("glm-oc", "check", "review") is True
    assert hw_run._substitute_allowed("glm-oc", "review", "review") is True
    assert hw_run._substitute_allowed("glm-oc", "code", "implementation") is True
    assert hw_run._substitute_allowed("oc-worker", "review", "review") is False  # can: [worker]
    assert hw_run._substitute_allowed("luna-oc", "review", "review") is False  # can: [worker]
    assert hw_run._substitute_allowed("astra-oc", "code", "implementation") is False  # no worker role
    for fast in ("sol-oc-fst", "sol-oc-ufst", "luna-oc-fst"):
        assert hw_run._substitute_allowed(fast, "review", "review") is False
        assert hw_run._substitute_allowed(fast, "code", "implementation") is False
    paid = {**by_id["glm-oc"], "id": "paid-oc", "cost": "paid"}
    assert hw_run._substitute_allowed("paid-oc", "review", "review", entry=paid) is False
    off = {**by_id["glm-oc"], "available": False}
    assert hw_run._substitute_allowed("glm-oc", "review", "review", entry=off) is False
    # a declared review: the launch's check (check_reviewer) reads the same roles — у запускаемой
    # модели (решение владельца, вариант Б 30.11): oc-worker (запись worker) несёт glm-5.4, чья роль
    # reviewer приходит через glm-oc, — допущен, как и при прямом запуске; без роли у модели маршрут
    # не допущен ни одному носителю (review-pick: «нет допущенного», носитель без роли — glm-oc ниже)
    assert hw_scores.reviewer_refusal("glm-oc", "sol-pi") is None
    assert hw_scores.reviewer_refusal("oc-worker", "sol-pi") is None
    assert "--fast-ok" in hw_scores.reviewer_refusal("sol-oc-fst", "sol-pi")


def test_suggest_review_picks_an_opencode2_reviewer_by_priority_and_skips_the_rest(monkeypatch):
    """SEC-03/TEST-04 (owner 30.11): подсказка и запуск делят один фильтр маршрута
    (hw_scores.route_allowed): review/check советует opencode2-агента с ролью reviewer по приоритету;
    агент с available: false, без роли reviewer и быстрый не советуются; без роли worker — не
    советуется в implementation. Что подсказка отсеяла, подмена запуска отсеивает тем же предикатом."""
    import hw_limits
    import hw_scores
    import limits as live_limits

    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    spec = {"efforts": {"low": "m-low", "high": "m-high"}}

    def entry(agent, can, cli="opencode2", **extra):
        return {"id": agent, "can": can, "priority": {"worker": 1, "reviewer": 1},
                "hw_run": {"cli": cli, "models": {"m": dict(spec)}}, **extra}

    glm_oc = entry("glm-oc", ["worker", "reviewer"])
    off_pi = entry("off-pi", ["worker", "reviewer"], "pi", available=False)
    luna_oc = entry("luna-oc", ["worker"])
    sol_fst = entry("sol-oc-fst", ["worker", "reviewer"])
    sol_fst["hw_run"]["speed"] = "fast"
    glm_pi = {**entry("glm-pi", ["worker", "reviewer"], "pi"), "priority": {"worker": 2, "reviewer": 2}}
    astra_oc = entry("astra-oc", ["reviewer"])
    entries = [glm_oc, off_pi, luna_oc, sol_fst, glm_pi]
    assert hw_scores.pick_agent_and_effort(entries, "m", "review") == ("glm-oc", "high")
    assert hw_scores.pick_agent_and_effort(entries, "m", "check") == ("glm-oc", "low")
    assert hw_scores.pick_agent_and_effort(entries, "m", "code") == ("glm-oc", "high")
    rest = entries[1:]  # the best route gone: what the hint refused, it does not offer now either
    assert hw_scores.pick_agent_and_effort(rest, "m", "review") == ("glm-pi", "high")
    no_luna = [off_pi, sol_fst, glm_pi, astra_oc]
    assert hw_scores.pick_agent_and_effort(no_luna, "m", "review") == ("astra-oc", "high")
    assert hw_scores.pick_agent_and_effort(no_luna, "m", "code") == ("glm-pi", "high")  # astra-oc has no worker role
    # Review default medium (10.12.2026), same rule as the launch; agy keeps its roster default.
    full = {"efforts": {"low": "m-low", "medium": "m-medium", "high": "m-high"}}
    med = {"id": "rev-oc", "can": ["reviewer"], "priority": {"reviewer": 1},
           "hw_run": {"cli": "opencode2", "models": {"m": dict(full)}}}
    assert hw_scores.pick_agent_and_effort([med], "m", "review") == ("rev-oc", "medium")
    agy = {"id": "rev-agy", "can": ["reviewer"], "priority": {"reviewer": 1},
           "hw_run": {"cli": "agy", "models": {"m": {**full, "default_effort": "high"}}}}
    assert hw_scores.pick_agent_and_effort([agy], "m", "review") == ("rev-agy", "high")
    for e, kind, mode, expected in ((glm_oc, "review", "review", True), (off_pi, "review", "review", False),
                                    (luna_oc, "review", "review", False), (sol_fst, "review", "review", False),
                                    (astra_oc, "review", "review", True), (astra_oc, "code", "implementation", False)):
        assert hw_run._substitute_allowed(e["id"], kind, mode, entry=e) is expected, (e["id"], kind, mode)


def test_every_review_ladder_candidate_would_pass_the_launch_filter(monkeypatch):
    """TEST-04 (property, живой roster.yaml): каждой модели лестниц review/check советуемый
    кандидат проходит _substitute_allowed(..., task_mode='review') — подсказка не предлагает
    маршрут, который запуск отверг бы (сверка двух мест через один предикат)."""
    import hw_limits
    import hw_scores
    import limits as live_limits
    import yaml

    monkeypatch.setattr(hw_limits, "active", lambda: {})
    monkeypatch.setattr(live_limits, "snapshot", lambda **kw: {"available": False, "accounts": []})
    root = Path(hw_run.__file__).resolve().parents[2]
    entries = hw_scores._expand_roster(yaml.safe_load((root / "roster.yaml").read_text(encoding="utf-8")))["models"]
    ladder = hw_scores.load_scoring(root / "roster.yaml", warn=lambda *_: None)["ladder"]
    for kind in ("review", "check"):
        picked = []
        for model in ladder[kind]:
            agent, _ = hw_scores.pick_agent_and_effort(entries, model, kind)
            assert agent is not None, (kind, model)
            assert hw_run._substitute_allowed(agent, kind, "review"), (kind, model, agent)
            # и с моделью итогового плана — как проверяет запуск (решение владельца 30.11)
            resolved = hw_run.resolve_plan(agent, model, task_mode="review")["resolved_model_id"]
            assert hw_run._substitute_allowed(agent, kind, "review", model=resolved), (kind, model, agent, resolved)
            picked.append(agent)
        assert picked


def test_answer_verdict_is_only_the_exact_anchor_line():
    """SEC-05(а): arbitrary answer text never becomes a verdict — only an exact verdict line:
    the last non-empty line (the anchor), or since the current Codex format (task #185) the
    first one, «ВЕРДИКТ: …» in any case of the word ВЕРДИКТ. The middle of an answer is still
    nothing, and so is an unknown word on either line. Since round 5 the observation has no
    expected SHA, so an accepting word is never reported as «accept» — only «return» is."""
    assert hw_run._answer_verdict("сделано\nВердикт: ПРИНЯТО") is None  # accepting word: no SHA to bind it to
    assert hw_run._answer_verdict("Вердикт: ВОЗВРАТ") == "return"
    assert hw_run._answer_verdict("Вердикт: ACCEPT\nPS: ещё строка") is None  # first line = current format
    assert hw_run._answer_verdict("**ВЕРДИКТ: ВОЗВРАТ**\nSHA: 0123456\n1. **Блокирующее.** Сценарий.") == "return"
    for text in ("итог: принято", "Вердикт: ПРИНЯТО!", "Вердикт: принято", "Вердикт: НЕИЗВЕСТНО",
                 "часть 1\nВердикт: ACCEPT\nPS: ещё строка", "ВЕРДИКТ: CHANGES\nблокер", "", None):
        assert hw_run._answer_verdict(text) is None


SECRET_VALUE = "demo-" + "secret-value-123"  # фиктивное значение без литерала NAME=value (no_secrets)


def test_retry_prompt_answer_echo_is_clipped_and_scrubbed(tmp_path, monkeypatch):
    """SEC-05(б): the previous answer is untrusted data — its echo in the retry prompt is
    clipped to PREMATURE_RETRY_ANSWER_CHARS and passed through the secret scrubber."""
    monkeypatch.setattr(hw_run, "_git_read", lambda *a: "")
    answer = "API_" + "TOKEN=" + SECRET_VALUE + "\n" + "строка ответа\n" * 300
    prompt = hw_run._retry_prompt("задание", answer, tmp_path)
    head, _, rest = prompt.partition("Начало прошлого ответа:\n```text\n")
    assert head and "```" in rest
    echo = rest.partition("\n```")[0]
    assert len(echo) <= hw_run.PREMATURE_RETRY_ANSWER_CHARS
    assert "demo-secret-value-123" not in prompt and "строка ответа" in echo


def test_a_confinement_refusal_is_recorded_for_the_route(plain_env, tmp_path, monkeypatch):
    """FAIL-03: отказ «review refused (confinement…)» при запуске review пишется в хранилище
    оценок (kind: run, status: refused) без текста ответа и без путей $HOME в reason — только
    первая часть сообщения до детали с путём."""
    import hw_scores

    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))

    def refused_prefix(tools, exe, cwd, job, extra=None, **kwargs):
        raise hw_run.RouteRefusal(
            "review refused (confinement: refused): " + str(Path.home() / ".pi") + " is a symlink")

    monkeypatch.setattr(hw_run, "bwrap_prefix", refused_prefix)
    fake(plain_env, "pi", "exit 0\n")
    work = tmp_path / "repo"
    work.mkdir()
    with pytest.raises(hw_run.HwRunError, match="review refused"):
        hw_run.run_task("glm-pi", "hi", task_mode="review", workdir=work, timeout_s=10)
    [record] = hw_scores.read_records()
    assert record["kind"] == "run" and record["status"] == "refused"
    assert record["agent"] == "glm-pi" and record["task_type"] == "review"
    assert record["reason"] == "review refused (confinement: refused)"
    assert "/" not in record["reason"]


@pytest.mark.parametrize("stalled", [True, False])
def test_opencode_interrupts_only_abnormal_stop(plain_env, tmp_path, monkeypatch, stalled):
    marker = tmp_path / "interrupt"
    fake(plain_env, "opencode2", f'''\
if [ "$1" = api ]; then printf '%s\\n' "$*" > {marker}; echo '{{"interrupted":true}}'; exit 0; fi
if [ "$1" = session ]; then echo '{{}}'; exit 0; fi
echo '{{"type":"text","part":{{"sessionID":"ses_test123","text":"ok"}}}}'
''' + ('sleep 30\n' if stalled else 'echo \'{"type":"step_finish","part":{"reason":"stop"}}\'\n'))
    monkeypatch.setattr(hw_run, "PROGRESS_CHECK_S", 0.05)
    monkeypatch.setattr(hw_run, "POLL_S", 0.02)
    result = hw_run.run_task("zen-deepseek", "hi", task_mode="implementation",
                             workdir=tmp_path, stall_timeout_s=0.2, timeout_s=10)
    if stalled:
        assert result["reason"] == "stalled"
        assert marker.read_text().strip() == "api POST /api/session/ses_test123/interrupt"
    else:
        assert not marker.exists()


@pytest.mark.parametrize("service", [False, True])
def test_only_route_confinement_refusals_are_recorded(plain_env, tmp_path, monkeypatch, service):
    import hw_scores

    monkeypatch.setattr(hw_run, "require_sandbox", lambda: ("pasta", "bwrap"))
    home = Path.home()
    home.mkdir()
    work = tmp_path / "repo"
    work.mkdir()
    if service:
        (home / ".pi").symlink_to(home)
    else:
        (work / ".mcp.json").write_text('{"mcpServers":')
    fake(plain_env, "pi", "exit 0\n")
    with pytest.raises(hw_run.HwRunError, match="review refused"):
        hw_run.run_task("glm-pi", "hi", task_mode="review", workdir=work, timeout_s=10)
    assert bool(hw_scores.read_records()) is service


def test_opencode_interrupt_failure_is_reported(plain_env, tmp_path):
    fake(plain_env, "opencode2", "exit 1\n")
    import os
    output = '{"sessionID":"ses_test123"}'
    assert hw_run._interrupt_opencode2(output, "opencode2", dict(os.environ), tmp_path) == "opencode2 interrupt: failed"


REAL_REQUIRE_SANDBOX = hw_run.require_sandbox


def test_a_refusal_reason_is_only_the_fixed_prefix(plain_env, tmp_path, monkeypatch):
    """FAIL-03: хранилище оценок читают не только мы — в reason идут только фиксированные
    слова отказа. Проба песочницы печатает хвост своего вывода, а там бывают значения
    окружения (`API_TOKEN=…`): в записи их нет, деталь остаётся в сообщении об отказе."""
    import hw_scores

    monkeypatch.setattr(hw_run, "require_sandbox", REAL_REQUIRE_SANDBOX)
    monkeypatch.setattr(hw_run, "_host_addresses", lambda: [])  # the probe's network part is SEC-10's own test
    fake(plain_env, "bwrap", "exit 0\n")
    fake(plain_env, "pasta", "echo 'API_TOKEN=fictional' >&2\nexit 1\n")
    work = tmp_path / "repo"
    work.mkdir()
    with pytest.raises(hw_run.HwRunError, match="sandbox probe rc 1") as exc:
        hw_run.run_task("glm-pi", "hi", task_mode="review", workdir=work, timeout_s=10)
    assert "API_TOKEN=fictional" in str(exc.value)  # the refusal itself still says what failed
    [record] = hw_scores.read_records()
    assert record["status"] == "refused"
    assert record["reason"] == "review refused (confinement: refused)"


def test_opencode_interrupt_never_targets_a_foreign_session(tmp_path, monkeypatch):
    """FAIL-06 (ревью 2): чужой sessionID перед своим в выводе — службу не трогаем, только
    заметка; один и тот же id во всех событиях — прерываем именно его."""
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return hw_run.subprocess.CompletedProcess(argv, 0, stdout='{"interrupted": true}', stderr="")

    monkeypatch.setattr(hw_run.subprocess, "run", fake_run)
    foreign = '{"sessionID":"ses_foreign"}\n{"type":"text","sessionID":"ses_own","part":{"sessionID":"ses_own","text":"x"}}\n'
    assert hw_run._interrupt_opencode2(foreign, "opencode2", {}, tmp_path) == "opencode2 interrupt: ambiguous session id"
    assert calls == []
    own = '{"type":"step_start","sessionID":"ses_own"}\n{"type":"text","sessionID":"ses_own","part":{"sessionID":"ses_own","text":"x"}}\n'
    assert hw_run._interrupt_opencode2(own, "opencode2", {}, tmp_path) is None
    assert calls == [["opencode2", "api", "POST", "/api/session/ses_own/interrupt"]]
    for odd in ('{"sessionID":{}}', '{"sessionID":[]}', '{"sessionID":5}'):  # ревью 3: не падать
        assert hw_run._interrupt_opencode2(odd, "opencode2", {}, tmp_path) == "opencode2 interrupt: session id unavailable"
    assert len(calls) == 1
