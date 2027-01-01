"""Ticket 08 prerequisite (ADR 0003, ADR 0006): a Claude Opus review receipt is written only
when the CLI's own stream-json events prove the model, the read-only capabilities, the invocation
and the repository, and `hw-merge` counts it. The stream fixture was captured from Claude Code
2.1.332; the runner is fake, the repository and the state live in tmp_path."""
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))
import hw_review  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "claude_opus_review_stream.jsonl"
TOOL_EXCHANGE = Path(__file__).resolve().parent / "fixtures" / "claude_opus_tool_exchange.jsonl"
SESSION = "00000000-0000-4000-8000-000000000099"
REVIEWER = {
    "kind": "claude-opus",
    "family": "claude",
    "model": "claude-opus-5-5",
    "requested_model": "opus",
    "session_id": SESSION,
    "cwd": "/tmp/repo",
    "tools": ["Glob", "Grep", "Read"],
    "tools_used": ["Read"],
    "permission_mode": "dontAsk",
    "claude_code_version": "2.1.332",
    "author_families": ["gpt"],
    "num_turns": 2,
    "stream_sha256": "a" * 64,
    "diff_base": "b" * 40,
    "diff_sha256": "c" * 64,
    "answer": "ВЕРДИКТ: ПРИНЯТО\nSHA: " + "d" * 40,
}


def claude_receipt(**override):
    sha = override.get("sha", "d" * 40)
    verdict = override.get("verdict", "accept")
    verdict_text = override.get("verdict_text", "ПРИНЯТО")
    if verdict_text == "ACCEPT":
        if verdict == "accept":
            def_answer = f"Вердикт: ACCEPT SHA={sha}"
        else:
            def_answer = f"1. `f:1` · **блокирующая** · issue\nВердикт: ACCEPT SHA={sha}"
    elif verdict == "accept":
        def_answer = f"ВЕРДИКТ: {verdict_text}\nSHA: {sha}"
    else:
        def_answer = f"ВЕРДИКТ: {verdict_text}\nSHA: {sha}\n1. `f:1` · **блокирующая** · issue"
    answer = override.get("answer", def_answer)
    rev_override = {k: v for k, v in override.items()
                    if k not in ("sha", "verdict", "verdict_text", "brief_sha256", "reviewed_at", "schema", "answer")}
    reviewer = {**REVIEWER, "answer": answer, **rev_override}
    return {"schema": hw_review.SCHEMA, "sha": sha, "verdict": verdict, "verdict_text": verdict_text,
            "answer": answer, "brief_sha256": override.get("brief_sha256", "e" * 64),
            "reviewed_at": override.get("reviewed_at", "2026-11-30T20:00:00+00:00"),
            "reviewer": reviewer}


def codex_receipt_of(data):
    """The same receipt without the `reviewer` object: the Codex receipt of the companion path."""
    return {key: value for key, value in data.items() if key != "reviewer"}


MISSING = object()


def events():
    """The six events of one real run with Read (Claude Code 2.1.332, two turns)."""
    return [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]


def tool_exchange():
    """The `Read` call and its `tool_result` as the CLI printed them in a second probe run; its
    own init and result were not kept, so it is no stream on its own."""
    return [json.loads(line) for line in TOOL_EXCHANGE.read_text(encoding="utf-8").splitlines()]


def with_tool_exchange(items=None):
    """The genuine run already carries the real tool exchange in one unspliced stream."""
    return events() if items is None else items


def stream(replace_session=None, replace_cwd=None, replace_head=None, items=None):
    """Fixture as the CLI would print it for this invocation: tokens replaced by the real ids."""
    out = []
    for event in events() if items is None else items:
        text = json.dumps(event, ensure_ascii=False)
        if replace_session:
            text = text.replace("<SESSION>", replace_session)
        if replace_cwd:
            text = text.replace("<CWD>", replace_cwd)
        if replace_head:
            text = text.replace("<HEAD>", replace_head)
        out.append(text)
    return "".join(line + "\n" for line in out)


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class World:
    """A clean repository with a branch, state folders, and a fake `claude` runner."""

    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.invalid")
        self.git("config", "user.name", "t")
        (self.repo / "f").write_text("1\n")
        self.git("add", "f")
        self.git("commit", "-qm", "init")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-qb", "feat")
        (self.repo / "g").write_text("2\n")
        (self.repo / "f").write_text("1\n2\n")
        self.git("add", ".")
        self.git("commit", "-qm", "feature")
        self.head = self.git("rev-parse", "HEAD").strip()
        self.state = tmp_path / "state"
        self.brief = tmp_path / "brief.md"
        self.brief.write_text("Review the feature branch.\n", encoding="utf-8")
        self.calls = []  # (argv, cwd, stdin, env) of every launch
        self.rc = 0
        self.stderr = ""
        self.streams = []  # the stream text every launch returned
        self.stdout_override = None  # raw stdout the fake CLI prints instead of the fixture
        self.mutate = lambda items: items  # changes the fake CLI applies to the fixture
        self.tool_exchange = False  # the fake CLI prints the real tool exchange inside the run
        self.drop_origin_main = False
        self.answer_transform = None  # changes the answer text in the last message and result
        self.result_only_transform = None  # changes the result text alone (not the last message)
        self.before = lambda: None  # actions of the fake CLI while it "reviews"
        self.no_origin_main = False

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True,
                              text=True).stdout

    def runner(self, argv, cwd, stdin, env):
        self.calls.append((argv, cwd, stdin, env))
        self.before()
        session = argv[argv.index("--session-id") + 1]
        items = with_tool_exchange() if self.tool_exchange else events()
        if self.mutate:
            copied = [json.loads(json.dumps(e)) for e in items]
            self.mutate(copied)
            items = copied
        text = stream(replace_session=session, replace_cwd=str(Path(cwd).resolve()),
                      replace_head=self.head, items=items)
        if self.answer_transform:
            lines = text.splitlines()
            # the last assistant text and the result carry the answer: transform both
            for i, line in enumerate(lines):
                event = json.loads(line)
                if event.get("type") == "result" or (event.get("type") == "assistant" and any(
                        block.get("type") == "text" for block in event["message"].get("content", []))):
                    lines[i] = json.dumps(self.answer_transform(event), ensure_ascii=False)
            text = "".join(line + "\n" for line in lines)
        if self.result_only_transform:
            lines = text.splitlines()
            lines[-1] = json.dumps(self.result_only_transform(json.loads(lines[-1])), ensure_ascii=False)
            text = "".join(line + "\n" for line in lines)
        self.streams.append(text)
        return self.rc, self.stdout_override if self.stdout_override is not None else text, self.stderr

    def run(self, author_families=("gpt",), **kw):
        return hw_review.run_review(self.repo, self.brief, runner=self.runner,
                                    state_dir=self.state, reviewer="claude-opus",
                                    author_families=list(author_families), **kw)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.delenv("HW_REVIEW_STATE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # код до находки 1 круга 3 читал HOME: тоже tmp
    # Каноническая папка квитанций и отметок — домашний каталог учётной записи (pw_dir),
    # не переменная HOME (#869, круг 3, находка 1): подменяем pwd-запись теста.
    # raising=False — при проверке на 8fb9c706 атрибута pwd в модуле ещё нет.
    monkeypatch.setattr(hw_review, "pwd",
                        SimpleNamespace(getpwuid=lambda uid: SimpleNamespace(pw_dir=str(tmp_path))),
                        raising=False)
    return World(tmp_path, monkeypatch)


def init_of(items):
    return next(e for e in items if e.get("type") == "system" and e.get("subtype") == "init")


def result_of(items):
    return next(e for e in items if e.get("type") == "result")


class TestReceiptFormat:
    """`receipt_problem` is the one validator of the `reviewer` object; hw-merge re-derives
    read-only and independence from facts, so no boolean in the receipt says so."""

    def test_a_receipt_without_reviewer_is_the_codex_receipt_of_today(self):
        legacy = {"schema": hw_review.SCHEMA, "sha": "d" * 40, "verdict": "accept", "verdict_text": "ПРИНЯТО",
                  "thread_id": "t"}
        assert hw_review.receipt_problem(legacy) is None
        assert hw_review.receipt_problem(codex_receipt_of(claude_receipt())) is None

    def test_a_complete_claude_opus_receipt_has_no_problem(self):
        assert hw_review.receipt_problem(claude_receipt()) is None

    @pytest.mark.parametrize("override", [
        {"kind": "codex"},
        {"kind": "claude-sonnet"},
        {"family": "gpt"},
        {"model": "claude-sonnet-5-5"},
        {"model": "claude-haiku-5-5"},
        {"model": "gpt-6.2-sol"},
        {"model": "opus"},
        {"model": "claude-opus"},
        {"session_id": "not-a-uuid"},
        {"cwd": "repo"},
        {"tools": ["Glob", "Grep", "Read", "Bash"]},
        {"tools": ["Read"]},
        {"tools": "Read,Grep,Glob"},
        {"tools_used": ["Read", "Bash"]},
        {"tools_used": ["WebFetch"]},
        {"permission_mode": "acceptEdits"},
        {"permission_mode": "bypassPermissions"},
        {"author_families": []},
        {"author_families": ["claude"]},
        {"author_families": ["gpt", "claude"]},
        {"author_families": ["kimi"]},
        {"author_families": "gpt"},
        {"stream_sha256": "abc"},
        {"diff_sha256": None},
        {"diff_base": "main"},
        {"claude_code_version": 2},
        {"num_turns": 0},
    ], ids=lambda d: ",".join(f"{k}={v}" for k, v in d.items()))
    def test_every_tampered_fact_is_named(self, override):
        problem = hw_review.receipt_problem(claude_receipt(**override))
        assert isinstance(problem, str) and problem
        assert next(iter(override)) in problem

    @pytest.mark.parametrize("field", sorted(REVIEWER))
    def test_every_missing_field_is_named(self, field):
        data = claude_receipt()
        del data["reviewer"][field]
        problem = hw_review.receipt_problem(data)
        assert isinstance(problem, str) and field in problem

    @pytest.mark.parametrize("reviewer", [None, "claude-opus", [], 1])
    def test_a_reviewer_that_is_not_an_object_is_a_problem(self, reviewer):
        data = claude_receipt()
        data["reviewer"] = reviewer
        if reviewer is None:
            data.pop("reviewer")
            assert hw_review.receipt_problem(data) is None  # no block at all: legacy receipt
        else:
            assert isinstance(hw_review.receipt_problem(data), str)


class TestReceiptVerdict:
    """review712: `verdict` is what the gates read and `verdict_text` the reviewer's own word; the
    two must be a pair parse_answer writes, on a Claude Opus receipt and on a Codex one alike. A
    receipt changed, truncated or corrupted in writing or transfer is evidence of nothing."""

    @staticmethod
    def both(**top):
        """The same top-level change (MISSING removes the field) on both kinds of receipt."""
        data = claude_receipt(**{k: v for k, v in top.items() if v is not MISSING})
        for key, value in top.items():
            if value is MISSING:
                data.pop(key, None)
            else:
                data[key] = value
        return data, codex_receipt_of(data)

    @pytest.mark.parametrize("verdict, word", [
        ("accept", "ПРИНЯТО"), ("accept", "ПРИНЯТО с заметками"), ("accept", "ACCEPT"),
        ("return", "ВОЗВРАТ"),
        # the reviewer's word overruled by a blocking finding in the body (parse_answer): a return
        ("return", "ПРИНЯТО с заметками"), ("return", "ПРИНЯТО"), ("return", "ACCEPT"),
    ], ids=lambda v: v.replace(" ", "_") if isinstance(v, str) else "")
    def test_the_pairs_parse_answer_writes_count(self, verdict, word):
        for receipt in self.both(verdict=verdict, verdict_text=word):
            assert hw_review.receipt_problem(receipt) is None

    @pytest.mark.parametrize("top, field", [
        ({"verdict": "accept", "verdict_text": "ВОЗВРАТ"}, "verdict_text"),  # finding 2
        ({"verdict": "ACCEPT", "verdict_text": "ПРИНЯТО"}, "verdict"),  # not a value parse_answer writes
        ({"verdict": "принято", "verdict_text": "ПРИНЯТО"}, "verdict"),
        ({"verdict": "Accepted", "verdict_text": "ПРИНЯТО"}, "verdict"),
        ({"verdict": None, "verdict_text": "ПРИНЯТО"}, "verdict"),
        ({"verdict": "accept", "verdict_text": None}, "verdict_text"),
        ({"verdict": "accept", "verdict_text": ""}, "verdict_text"),
        ({"verdict": "accept", "verdict_text": "ПРИНЯТО "}, "verdict_text"),  # a damaged word
        ({"verdict": "accept", "verdict_text": "ПРИНЯТО с замечаниями"}, "verdict_text"),
        ({"verdict": "accept", "verdict_text": "принято"}, "verdict_text"),
        ({"verdict": ["accept"], "verdict_text": "ПРИНЯТО"}, "verdict"),
        ({"verdict": "accept", "verdict_text": ["ПРИНЯТО"]}, "verdict_text"),
        ({"verdict": "accept", "verdict_text": {"word": "ПРИНЯТО"}}, "verdict_text"),
        ({"verdict": MISSING}, "verdict"),
        ({"verdict": "accept", "verdict_text": MISSING}, "verdict_text"),
    ], ids=lambda v: ",".join(f"{k}={'MISSING' if x is MISSING else x}" for k, x in v.items()) if isinstance(v, dict) else v)
    def test_a_contradictory_or_corrupted_pair_is_named(self, top, field):
        for receipt in self.both(**top):
            problem = hw_review.receipt_problem(receipt)
            assert isinstance(problem, str) and problem.startswith(field + ":"), problem

    def test_the_reviewer_object_is_checked_before_the_verdict_pair(self):
        """A missing fact of the stream and a lost verdict word are both reported; the first
        reason names the reviewer fact, as hw-merge's tests of the missing facts expect."""
        data, _ = self.both(verdict_text=MISSING)
        del data["reviewer"]["model"]
        assert hw_review.receipt_problem(data).startswith("reviewer.model:")


def set_init(key, value):
    return lambda items: init_of(items).__setitem__(key, value)


def drop(key):
    def apply(items):
        init_of(items).pop(key, None)
    return apply


def last_assistant(items):
    return [e for e in items if e.get("type") == "assistant"][-1]


def tool_use_items(items):
    return [block for e in items if e.get("type") == "assistant"
            for block in e["message"].get("content", []) if block.get("type") == "tool_use"]


def tool_results(items):
    return [e for e in items if e.get("type") == "user"]


def only_failed(world):
    """No receipt and no evidence: the state holds only streams kept for diagnosis (#916)."""
    return {path.parent.name for path in world.state.rglob("*") if path.is_file()} == {"failed"}


def deny_read(items, **event):
    """The CLI refused the only Read: the events as Claude Code 2.1.358 printed them in a live run."""
    text = "/etc/hostname is outside <CWD>; --restricted confines the file tools to the working directory."
    denied = {"type": "system", "subtype": "permission_denied", "tool_name": "Read",
              "tool_use_id": "toolu_synthetic_0001", "decision_reason_type": "other",
              "decision_reason": "--restricted: path outside the working directory", "message": text,
              "uuid": "00000000-0000-0000-0000-000000000009", "session_id": "<SESSION>",
              "written_at": "2026-01-01T00:00:01.500Z", **event}
    tool_use_items(items)[0]["input"] = {"file_path": "/etc/hostname"}
    for item in items:
        if "wire_tool_inputs" in item:
            item["wire_tool_inputs"] = {"toolu_synthetic_0001": {"file_path": "/etc/hostname"}}
    items.insert(2, {key: value for key, value in denied.items() if value is not MISSING})
    answer = tool_results(items)[0]
    answer["message"]["content"][0].update(content=text, is_error=True)
    answer["tool_use_result"] = f"Error: {text}"
    answer["tool_result_meta"] = [{"id": "toolu_synthetic_0001", "non_execution_kind": "permission-rule",
                                   "permission_decision": {"decision": "reject", "source": "config", "reason_type": "other"}}]
    result_of(items)["permission_denials"] = [{"tool_name": "Read", "tool_use_id": "toolu_synthetic_0001",
                                               "tool_input": {"file_path": "/etc/hostname"}}]
    return items


# (mutation of the genuine fixture, word the refusal must contain)
WITNESS_CASES = [
    (lambda items: events_last_assistant_session(items, "11111111-1111-4111-8111-111111111111"), "session"),
    (lambda items: result_of(items).pop("session_id"), "session"),
    (set_init("cwd", "/somewhere/else"), "cwd"),
    (drop("cwd"), "cwd"),
    (set_init("model", "claude-sonnet-5-5"), "model"),
    (set_init("model", "claude-haiku-5-5"), "model"),
    (set_init("model", "gpt-6.2-sol"), "model"),
    (set_init("model", "opus"), "model"),
    (drop("model"), "model"),
    (lambda items: last_assistant(items)["message"].__setitem__("model", "claude-haiku-5-5"), "model"),
    (lambda items: last_assistant(items)["message"].pop("model"), "model"),
    (lambda items: result_of(items)["modelUsage"].__setitem__("claude-sonnet-5-5", {}), "model"),
    (lambda items: result_of(items).pop("modelUsage"), "model"),
    (set_init("served_by_anthropic", False), "served"),
    (drop("served_by_anthropic"), "served"),
    (set_init("tools", ["Glob", "Grep", "Read", "Bash"]), "tools"),
    (set_init("tools", ["Read"]), "tools"),
    (drop("tools"), "tools"),
    (set_init("permissionMode", "acceptEdits"), "permission mode"),
    (set_init("permissionMode", "bypassPermissions"), "permission mode"),
    (drop("permissionMode"), "permission mode"),
    (set_init("mcp_servers", ["gbrain"]), "mcp_servers"),
    (drop("mcp_servers"), "mcp_servers"),
    (set_init("skills", ["ponytail"]), "skills"),
    (set_init("slash_commands", ["review"]), "slash_commands"),
    (set_init("additional_directories", ["/etc"]), "additional_directories"),
    (set_init("plugins", [{"name": "evil", "path": "/tmp/evil", "source": "user"}]), "plugins"),
    (set_init("plugins", [{"name": "evil", "path": "builtin", "source": "evil@marketplace"}]), "plugins"),
    (drop("plugins"), "plugins"),
    (drop("claude_code_version"), "claude_code_version"),
    (lambda items: tool_use_items(items)[0].__setitem__("name", "Bash"), "tool_use Bash"),
    (lambda items: tool_results(items)[0]["tool_result_meta"][0]["permission_decision"].__setitem__("decision", "deny"),
     "permission decision deny"),
    (lambda items: tool_results(items)[0].pop("tool_result_meta"), "permission decision"),
    (lambda items: result_of(items).__setitem__("permission_denials", [{"tool_name": "Bash", "count": 1}]),
     "permission_denials"),
    (lambda items: last_assistant(items).__setitem__("parent_tool_use_id", "toolu_x"), "subagent"),
    (lambda items: tool_results(items)[0].__setitem__("parent_tool_use_id", "toolu_x"), "subagent"),
    (lambda items: result_of(items)["subagent_stats"].__setitem__("spawned", 1), "subagent"),
    (lambda items: result_of(items).__setitem__("is_error", True), "is_error"),
    (lambda items: result_of(items).__setitem__("result", "ВЕРДИКТ: ПРИНЯТО\nSHA: " + "f" * 40), "result text"),
    (lambda items: result_of(items).pop("result"), "result text"),
]


def compacted(items):
    """The same review with one automatic compaction before the last answer, in the live shape of 2.1.358."""
    at = items.index(last_assistant(items))
    for event in items[:at]:
        event.setdefault("uuid", str(uuid.uuid4()))
    kept, stamp = [items[at - 2]["uuid"], items[at - 1]["uuid"]], last_assistant(items)["timestamp"][:19] + ".000Z"
    anchor = str(uuid.uuid4())

    def system(**fields):
        return {"type": "system", "session_id": "<SESSION>", "uuid": str(uuid.uuid4()), "written_at": stamp, **fields}

    items[at:at] = [
        system(subtype="status", status="compacting", compact_output_chars=0),
        system(subtype="status", status="compacting", compact_output_chars=900),
        system(subtype="status", status=None, compact_result="success"),
        system(subtype="compact_boundary", logical_parent_uuid=kept[-1], compact_metadata={
            "trigger": "auto", "pre_tokens": 400000, "post_tokens": 20000, "cumulative_dropped_tokens": 380000,
            "duration_ms": 50000,
            "preserved_segment": {"head_uuid": kept[0], "anchor_uuid": anchor, "tail_uuid": kept[-1]},
            "preserved_messages": {"anchor_uuid": anchor, "uuids": kept, "all_uuids": list(kept)}}),
        {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "summary"}]}, "isSynthetic": True,
         "parent_tool_use_id": None, "session_id": "<SESSION>", "timestamp": stamp, "uuid": anchor}]
    return items


def compact_steps(items):
    at = next(i for i, e in enumerate(items) if e.get("subtype") == "status")
    return at, items[at:at + 5]


@pytest.mark.parametrize("script, code", [("printf 'a\\377'; exec sleep 30", 124), ("printf 'a\\377'", 0)],
                         ids=["timeout", "not UTF-8"])
def test_the_real_runner_keeps_every_byte_of_a_broken_stream(world, tmp_path, monkeypatch, script, code):
    cli = tmp_path / "claude"
    cli.write_text(f"#!/bin/sh\n{script}\n")
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(hw_review, "CLAUDE_TIMEOUT_S", 3 if code == 124 else 60)
    got, out, _ = hw_review._claude_real_runner(["claude"], tmp_path, "", dict(os.environ))
    assert (got, out.encode("utf-8", "surrogateescape")) == (code, b"a\xff")
    assert hw_review.check_stream(b"a\xff", SESSION, tmp_path) == (["stream is not UTF-8"], {})
    lines = hw_review._keep_refused_stream(tmp_path / "kept", "0" * 40, out)
    kept, = (tmp_path / "kept").rglob("*.jsonl")
    assert kept.read_bytes() == b"a\xff" and str(kept) in lines[0]


class TestStreamWitnesses:
    """check_stream over the genuine fixture: one refusal reason per violated witness, naming
    the witness and the kind of violation, never a line of the answer."""

    def checked(self, world, items=None, text=None, session=SESSION, launched=None):
        """The stream carries `session`; `launched` is the id hw-review passed (the same by default)."""
        data = (text if text is not None else stream(replace_session=session, replace_cwd=str(world.repo.resolve()),
                                                         replace_head=world.head, items=items)).encode("utf-8")
        return hw_review.check_stream(data, launched or session, world.repo)

    def test_genuine_stream_passes_and_yields_the_facts(self, world):
        reasons, info = self.checked(world)
        assert reasons == []
        assert info["kind"] == "claude-opus" and info["family"] == "claude"
        assert info["model"] == "claude-opus-5-5" and info["requested_model"] == "opus"
        assert info["session_id"] == SESSION and info["cwd"] == str(world.repo.resolve())
        assert info["tools"] == ["Glob", "Grep", "Read"] and info["tools_used"] == ["Read"]
        assert info["permission_mode"] == "dontAsk" and info["claude_code_version"] == "2.1.332"
        assert info["num_turns"] == 2 and len(info["stream_sha256"]) == 64
        assert "author_families" not in info and "read_only" not in info and "independent" not in info
        assert info["answer"] == f"ВЕРДИКТ: ПРИНЯТО с заметками\nSHA: {world.head}"

    def test_the_genuine_run_with_the_real_tool_exchange_passes(self, world):
        reasons, info = self.checked(world, items=with_tool_exchange())
        assert reasons == []
        assert info["tools_used"] == ["Read"] and info["tools"] == ["Glob", "Grep", "Read"]

    @pytest.mark.parametrize("stamp", ["2025-01-01T00:00:00.000Z", "2027-01-01T00:00:00.000Z"])
    def test_a_denial_dated_outside_its_call_is_refused(self, world, stamp):
        reasons, _ = self.checked(world, items=deny_read(events(), written_at=stamp))
        assert any("out of order" in reason for reason in reasons), reasons

    @pytest.mark.parametrize("wire", [{"file_path": "/x"}, {"file_path": "/etc/hostname", "limit": True}], ids=str)
    def test_a_call_whose_two_records_differ_is_refused(self, world, wire):
        items = deny_read(events())
        tool_use_items(items)[0]["input"] = {"file_path": "/etc/hostname", "limit": 1}
        next(e for e in items if "wire_tool_inputs" in e)["wire_tool_inputs"] = {"toolu_synthetic_0001": wire}
        assert any("wire_tool_inputs" in reason for reason in self.checked(world, items=items)[0])

    def test_a_record_of_a_call_outside_its_message_is_refused(self, world):
        items = deny_read(events())
        last_assistant(items)["wire_tool_inputs"] = {"toolu_synthetic_0001": {"file_path": "/different"}}
        assert any("wire_tool_inputs" in reason for reason in self.checked(world, items=items)[0])

    def test_a_run_without_output_leaves_an_empty_stream(self, world):
        world.stdout_override = ""
        assert world.run()[0] is None
        assert [path.stat().st_size for path in world.state.rglob("*.jsonl")] == [0]

    def test_an_executed_call_with_a_refusal_kind_is_refused(self, world):
        items = with_tool_exchange()
        tool_results(items)[0]["tool_result_meta"][0]["non_execution_kind"] = "permission-rule"
        assert any("did or did not run" in reason for reason in self.checked(world, items=items)[0])

    def test_a_denied_read_only_call_is_a_fact(self, world):
        reasons, info = self.checked(world, items=deny_read(events()))
        assert reasons == [] and info["denied_calls"] == 1
        assert "denied_calls" not in self.checked(world)[1]
        assert hw_review._stream_facts_problem(info, dict(info), info["answer"]) is None
        assert "denied_calls" in hw_review._stream_facts_problem(info, {**info, "denied_calls": True}, info["answer"])

    def test_an_automatic_compaction_is_a_fact(self, world):
        reasons, info = self.checked(world, items=compacted(events()))
        assert reasons == [] and info["compactions"] == 1
        assert "compactions" not in self.checked(world)[1]
        assert hw_review._stream_facts_problem(info, dict(info), info["answer"]) is None
        assert "compactions" in hw_review._stream_facts_problem(info, {**info, "compactions": True}, info["answer"])
        reasons, info = self.checked(world, items=compacted(compacted(events())))
        assert reasons == [] and info["compactions"] == 2

    @pytest.mark.parametrize("spoil", [
        lambda items, at, steps: items.pop(at + 4),
        lambda items, at, steps: items.pop(at + 3),
        lambda items, at, steps: items.pop(at + 2),
        lambda items, at, steps: items.__delitem__(slice(at, at + 2)),
        lambda items, at, steps: items.__delitem__(slice(at, at + 4)),
        lambda items, at, steps: items.__delitem__(slice(at + 1, at + 5)),
        lambda items, at, steps: items.insert(at + 5, {**steps[4], "uuid": str(uuid.uuid4())}),
        lambda items, at, steps: items.insert(at + 4, items.pop(at - 1)),
        lambda items, at, steps: steps[2].__setitem__("compact_result", "failed"),
        lambda items, at, steps: steps[0].__setitem__("status", "requesting"),
        lambda items, at, steps: steps[0].__setitem__("hook", "x"),
        lambda items, at, steps: steps[0].__setitem__("written_at", "yesterday"),
        lambda items, at, steps: steps[3]["compact_metadata"].__setitem__("trigger", "manual"),
        lambda items, at, steps: steps[3].__setitem__("compact_metadata", []),
        lambda items, at, steps: steps[3]["compact_metadata"].pop("preserved_segment"),
        lambda items, at, steps: steps[3]["compact_metadata"]["preserved_messages"]["uuids"].append(str(uuid.uuid4())),
        lambda items, at, steps: steps[3].__setitem__("logical_parent_uuid", str(uuid.uuid4())),
        lambda items, at, steps: steps[4].__setitem__("uuid", str(uuid.uuid4())),
        lambda items, at, steps: steps[4].__setitem__("isSynthetic", 1),
        lambda items, at, steps: steps[4]["message"]["content"].append({"type": "tool_result", "tool_use_id": "x"}),
        lambda items, at, steps: steps[4].__setitem__("parent_tool_use_id", "toolu_synthetic_0001"),
        lambda items, at, steps: steps[4].__setitem__("session_id", "other"),
        lambda items, at, steps: last_assistant(items)["message"].__setitem__("model", "claude-haiku-5-5"),
    ], ids=["no summary", "no boundary", "no end", "no start", "summary alone", "start alone", "two summaries",
            "event inside", "failed", "another status", "extra key", "bad stamp", "manual", "metadata is a list", "no segment",
            "unknown message kept", "unknown parent", "another summary", "synthetic is 1", "tool result in summary",
            "subagent", "another session", "another model after it"])
    def test_a_broken_compaction_is_refused_without_a_crash(self, world, spoil):
        items = compacted(events())
        spoil(items, *compact_steps(items))
        reasons, facts = self.checked(world, items=items)
        assert reasons and facts == {}

    @pytest.mark.parametrize("name", ["Read", "Grep", "Glob"])
    @pytest.mark.parametrize("count", [1, 2])
    def test_every_denied_read_only_call_is_counted(self, world, name, count):
        items = deny_read(events())
        exchange = [next(e for e in items if e.get("type") == "assistant" and tool_use_items([e])),
                    next(e for e in items if e.get("subtype") == "permission_denied"), tool_results(items)[0]]
        end = max(items.index(e) for e in exchange) + 1
        listed = result_of(items)["permission_denials"]
        if count == 2:
            again = json.loads(json.dumps(exchange).replace("synthetic_0001", "synthetic_0002"))
            for event in again:
                event["uuid"] = str(uuid.uuid4())
                for key in {"timestamp", "written_at"} & event.keys():
                    event[key] = exchange[2]["timestamp"]
            items[end:end] = again
            listed.append({**listed[0], "tool_use_id": "toolu_synthetic_0002"})
            exchange = again
        tool_use_items(exchange)[0]["name"] = exchange[1]["tool_name"] = listed[-1]["tool_name"] = name
        reasons, info = self.checked(world, items=items)
        assert reasons == [] and info["denied_calls"] == count

    @pytest.mark.parametrize("event", [
        {"tool_name": "Bash"}, {"tool_name": MISSING}, {"tool_use_id": "toolu_other"}, {"tool_use_id": MISSING},
        {"tool_use_id": ["x"]}, {"agent_id": "a1"}, {"tool_name": "Grep"}, {"parent_tool_use_id": "other"},
        {"decision_reason": MISSING}, {"uuid": ""}, {"written_at": "yesterday"}, {"written_at": "2026-99-99T99:99:99.000Z"}, {"message": MISSING}, {"uuid": MISSING}, {"written_at": 1}], ids=str)
    def test_a_denial_of_anything_else_is_refused(self, world, event):
        reasons, _ = self.checked(world, items=deny_read(events(), **event))
        assert any("permission_denied" in reason for reason in reasons), reasons

    @pytest.mark.parametrize("spoil", [
        lambda items: tool_use_items(items) and items.insert(1, json.loads(json.dumps(
            next(e for e in items if e.get("type") == "assistant" and any(
                b.get("type") == "tool_use" for b in e["message"]["content"]))))),
        lambda items: tool_results(items)[0]["tool_result_meta"].insert(
            0, {"id": "toolu_synthetic_0001", "permission_decision": {"decision": "accept"}}),
        lambda items: (tool_use_items(items)[0]["input"].__setitem__("limit", 1),
                       result_of(items)["permission_denials"][0]["tool_input"].__setitem__("limit", True)),
        lambda items: tool_results(items)[0]["message"]["content"][0].__setitem__("tool_use_id", []),
        lambda items: tool_results(items)[0]["tool_result_meta"][0].__setitem__("id", {}),
        lambda items: items[1].__setitem__("subtype", []),
        lambda items: tool_results(items)[0]["tool_result_meta"][0]["permission_decision"].__setitem__("reason_type", "hook"),
        lambda items: tool_results(items)[0]["tool_result_meta"][0]["permission_decision"].pop("source"),
        lambda items: tool_results(items)[0]["tool_result_meta"].append(
            {**tool_results(items)[0]["tool_result_meta"][0], "id": "toolu_foreign"}),
        lambda items: tool_results(items)[0]["tool_result_meta"].append("text"),
        lambda items: items[2].__setitem__("message", "/etc/passwd is outside <CWD>"),
        lambda items: tool_results(items)[0]["tool_result_meta"][0].__setitem__("non_execution_kind", "cancelled"),
        lambda items: tool_results(items)[0]["tool_result_meta"][0].pop("non_execution_kind"),
        lambda items: tool_results(items)[0].__setitem__("tool_use_result", {"type": "text", "file": {"content": "x"}}),
        lambda items: items.insert(4, json.loads(json.dumps(tool_results(items)[0]).replace("synthetic_0001", "foreign")
                                                 .replace("reject", "accept"))),
        lambda items: items.insert(1, items.pop(2)),
        lambda items: items.insert(items.index(tool_results(items)[0]), items.pop(2)),
        lambda items: (tool_use_items(items)[0].pop("input"),
                       result_of(items)["permission_denials"][0].__setitem__("tool_input", None)),
    ], ids=["same id twice", "two decisions", "true is not 1", "list as id", "object as id", "list as subtype",
            "another reason", "no source", "foreign decision", "text as decision", "another message", "cancelled", "no kind",
            "content of the file", "result of no call", "denial before the call", "denial after the result", "no input"])
    def test_a_contradicting_or_misshapen_denial_is_refused_without_a_crash(self, world, spoil):
        items = deny_read(events())
        spoil(items)
        reasons, facts = self.checked(world, items=items)
        assert reasons and facts == {}

    @pytest.mark.parametrize("listed", [[], None, [{"tool_name": "Read"}], ["toolu_synthetic_0001"],
                                        [{"tool_name": "Bash", "tool_use_id": "toolu_synthetic_0001",
                                          "tool_input": {"file_path": "/etc/hostname"}}],
                                        [{"tool_name": "Read", "tool_use_id": "toolu_synthetic_0001",
                                          "tool_input": {"file_path": "/elsewhere"}}],
                                        [{"tool_name": "Read", "tool_use_id": "toolu_synthetic_0001",
                                          "tool_input": {"file_path": "/etc/hostname"}}] * 2], ids=str)
    def test_a_denial_the_result_does_not_repeat_is_refused(self, world, listed):
        items = deny_read(events())
        result_of(items)["permission_denials"] = listed
        assert any("permission_denials" in reason for reason in self.checked(world, items=items)[0])

    @pytest.mark.parametrize("spoil, word", [
        (lambda e: e["tool_result_meta"][0]["permission_decision"].__setitem__("decision", "accept"), "is not reject"),
        (lambda e: e["tool_result_meta"][0]["permission_decision"].__setitem__("decision", "unknown"), "is not reject"),
        (lambda e: e["tool_result_meta"][0]["permission_decision"].__setitem__("source", "hook"), "differs from"),
        (lambda e: e.pop("tool_result_meta"), "no single permission decision"),
        (lambda e: e["message"]["content"][0].pop("is_error"), "returned a result"),
        (lambda e: e["message"]["content"][0].__setitem__("tool_use_id", "toolu_other"), "no single tool result"),
    ], ids=["accepted", "unknown", "from-a-hook", "no-meta", "succeeded", "no-result"])
    def test_a_refused_call_with_another_outcome_is_refused(self, world, spoil, word):
        items = deny_read(events())
        spoil(tool_results(items)[0])
        assert any(word in reason for reason in self.checked(world, items=items)[0])

    def test_a_run_without_tools_passes_with_empty_tools_used(self, world):
        items = [e for e in events() if e.get("type") != "user" and not (e.get("type") == "assistant" and any(
            b.get("type") == "tool_use" for b in e["message"].get("content", [])))]
        result_of(items)["num_turns"] = 1
        reasons, info = self.checked(world, items=items)
        assert reasons == [] and info["tools_used"] == [] and info["num_turns"] == 1

    @pytest.mark.parametrize("apply, line, word", [
        (lambda items: last_assistant(items).__setitem__("timestamp", "2026-01-01T00:00:01.500Z"), 5, "earlier than line 4"),
        (lambda items: items[3].__setitem__("timestamp", "2026-01-01T00:00:00.500Z"), 4, "earlier than line 2"),
        (lambda items: last_assistant(items).pop("timestamp"), 5, "no UTC timestamp"),
        (lambda items: last_assistant(items).__setitem__("timestamp", None), 5, "no UTC timestamp"),
        (lambda items: last_assistant(items).__setitem__("timestamp", "yesterday"), 5, "no UTC timestamp"),
        (lambda items: last_assistant(items).__setitem__("timestamp", "2026-01-01T00:00:03.000"), 5, "no UTC timestamp"),  # naive
    ], ids=["answer-before-user-event", "user-before-tool-call", "undated", "null-stamp", "unparseable-stamp",
           "naive-stamp"])
    def test_events_out_of_order_or_undated_are_refused_by_line(self, world, apply, line, word):
        """review712: the stamps of the assistant and user events never go back in one run; an
        event without a parseable UTC stamp cannot be placed and refuses the same way."""
        items = events()
        apply(items)
        reasons, info = self.checked(world, items=items)
        assert len(reasons) == 1 and reasons[0].startswith(f"stream line {line}:"), reasons
        assert word in reasons[0] and info.get("model") is None

    def test_equal_stamps_are_in_order(self, world):
        """Two events of one message may share a stamp: the witness is «never back», not «strictly up»."""
        items = events()
        last_assistant(items)["timestamp"] = items[3]["timestamp"]  # the stamp of the preceding event
        reasons, info = self.checked(world, items=items)
        assert reasons == [] and info["model"] == "claude-opus-5-5"

    @pytest.mark.parametrize("text, word", [
        ("not json\n" + stream(), "line 1"),
        ("", "empty"),
        (stream(items=events()[1:]), "first event"),
        (stream(items=events()[:-1]), "last event"),
        (stream(items=events()[:-1] + [events()[0]]), "exactly one system/init"),
        (stream(items=[events()[0]] + events()), "exactly one system/init"),
        (stream(items=events() + [events()[-1]]), "exactly one result"),
        (stream(items=events() + [{"type": "stream_event", "session_id": "<SESSION>"}]), "unknown event stream_event"),
        (stream(items=events()[:-1] + [{"type": "system", "subtype": "hook_started", "session_id": "<SESSION>"}, events()[-1]]),
         "unknown event system/hook_started"),
        (stream(items=events()[:-1] + [{"type": "system", "subtype": "compact_boundary", "session_id": "<SESSION>"}, events()[-1]]),
         "not a whole automatic compaction"),
        (stream(items=events()[:-1] + [dict(events()[-1], subtype="error_max_turns")]), "unknown event result/error_max_turns"),
    ], ids=["not-json", "empty", "no-init-first", "result-not-last", "init-last", "two-inits", "two-results",
           "stream_event", "hook-event", "compaction", "result-error-subtype"])
    def test_framing_fails_closed(self, world, text, word):
        reasons, info = self.checked(world, text=text)
        assert reasons and any(word in r for r in reasons), reasons
        assert info.get("model") is None  # a refused stream yields no facts for a receipt

    def test_session_of_another_invocation_is_refused(self, world):
        reasons, _ = self.checked(world, launched="00000000-0000-4000-8000-000000000000")
        assert reasons and any("session" in r for r in reasons)

    @pytest.mark.parametrize("apply, word", WITNESS_CASES, ids=[word for _, word in WITNESS_CASES])
    def test_every_violated_witness_is_named(self, world, apply, word):
        items = with_tool_exchange()  # the tool cases need a tool call to violate
        apply(items)
        reasons, info = self.checked(world, items=items)
        assert len(reasons) == 1 and word in reasons[0], reasons
        assert info.get("model") is None

    def test_session_mismatch_in_one_event_is_refused(self, world):
        items = events()
        events_last_assistant_session(items, "11111111-1111-4111-8111-111111111111")
        reasons, _ = self.checked(world, items=items)
        assert reasons and "session" in reasons[0]

    def test_a_refusal_never_quotes_the_answer(self, world):
        secret = "https://alice:demo@example.invalid"
        items = events()
        result_of(items)["result"] = secret  # the result text no longer matches the last message
        reasons, _ = self.checked(world, items=items)
        assert len(reasons) == 1 and "result text" in reasons[0]
        assert "alice:demo" not in reasons[0] and "example.invalid" not in reasons[0]


def events_last_assistant_session(items, session):
    last_assistant(items)["session_id"] = session


class TestLaunch:
    """Slice 3: the launch, the prompt, the environment, the receipt."""

    def receipt_and_call(self, world):
        receipt, reasons = world.run()
        assert reasons == [] and receipt is not None
        return receipt, world.calls[0]

    def test_a_genuine_review_gives_a_complete_receipt(self, world):
        receipt, (argv, cwd, stdin, env) = self.receipt_and_call(world)
        assert receipt["schema"] == hw_review.SCHEMA and receipt["sha"] == world.head
        assert receipt["verdict"] == "accept" and receipt["verdict_text"] == "ПРИНЯТО с заметками"
        assert receipt["brief_sha256"] == sha256_text(world.brief.read_text(encoding="utf-8"))
        assert receipt["reviewed_at"].endswith("+00:00")
        for codex_field in ("thread_id", "thread_ids_seen", "helper_threads", "journal", "journal_sha256",
                            "companion", "approval_policy", "answer_source"):
            assert codex_field not in receipt
        reviewer = receipt["reviewer"]
        assert reviewer["kind"] == "claude-opus" and reviewer["model"] == "claude-opus-5-5"
        assert reviewer["tools_used"] == ["Read"] and reviewer["num_turns"] == 2
        assert reviewer["author_families"] == ["gpt"]
        assert reviewer["session_id"] == argv[argv.index("--session-id") + 1]
        assert reviewer["cwd"] == str(Path(cwd).resolve()) and os.path.isabs(reviewer["cwd"])
        assert reviewer["cwd"] != str(world.repo.resolve())
        assert reviewer["stream_sha256"] == sha256_text(world.streams[0])
        assert reviewer["diff_base"] == world.git("rev-parse", "origin/main").strip()
        diff = subprocess.run(["git", "diff", "--no-color", "--no-ext-diff", "--no-textconv", "origin/main...HEAD"],
                              cwd=world.repo, check=True, capture_output=True).stdout.decode("utf-8")
        assert reviewer["diff_sha256"] == sha256_text(diff) and diff in stdin
        assert hw_review.receipt_problem(receipt) is None
        path = hw_review.receipt_path(world.state, world.repo, world.head)
        assert json.loads(path.read_text(encoding="utf-8")) == receipt
        assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        stream = path.with_suffix(f".{reviewer['stream_sha256']}.stream.jsonl")
        assert set(path.parent.iterdir()) == {path, stream}
        assert stream.read_bytes() == world.streams[0].encode("utf-8")

    def test_a_review_that_called_a_tool_names_the_tool(self, world):
        """The real tool exchange inside the run: the receipt names the tool and stays valid."""
        receipt, reasons = world.run()
        assert reasons == [] and receipt["reviewer"]["tools_used"] == ["Read"]
        assert hw_review.receipt_problem(receipt) is None

    def test_a_return_receipt_writes_the_canonical_mark(self, world):
        """#869, круг 2; круг 3, заметка 6: квитанция ВОЗВРАТ маршрута Claude публикуется
        вместе с отметкой дневного счёта в канонической папке (домашний каталог учётной
        записи, не --state и не HOME) — после самой квитанции."""
        verdict = f"ВЕРДИКТ: ВОЗВРАТ\nSHA: {world.head}\n1. `f:1` · **блокирующая** · issue\n"

        def to_return(event):
            if event.get("type") == "assistant":
                for block in event["message"]["content"]:
                    if block.get("type") == "text":
                        block["text"] = verdict
            else:
                event["result"] = verdict
            return event

        world.answer_transform = to_return
        receipt, reasons = world.run()
        assert reasons == [] and receipt["verdict"] == "return"
        folder = hw_review.return_mark_path(world.repo, world.head)
        marks = list(folder.iterdir())
        assert len(marks) == 1 and marks[0].read_text(encoding="ascii").strip() == world.head
        assert folder.parent.parent == (hw_review.canonical_state_dir()
                                        / hw_review.repo_name(world.repo))

    def test_argv_is_the_pinned_read_only_launch(self, world):
        receipt, (argv, cwd, stdin, env) = self.receipt_and_call(world)
        session = argv[argv.index("--session-id") + 1]
        assert argv == ["claude", "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
                        "--setting-sources", "", "--strict-mcp-config", "--restricted", "--disable-slash-commands",
                        "--permission-mode", "dontAsk", "--permission-prompts", "none",
                        "--tools", "Read,Grep,Glob", "--include-hook-events",
                        "--model", "opus", "--session-id", session]
        assert uuid.UUID(session) and str(uuid.UUID(session)) == session and receipt["reviewer"]["session_id"] == session
        assert str(cwd) != str(world.repo.resolve()) and os.path.isabs(str(cwd))
        for flag in ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "bypassPermissions",
                     "--add-dir", "--yolo", "--plugin-dir", "--mcp-config", "--agents", "--bare", "--resume", "--continue"):
            assert flag not in argv, flag

    def test_prompt_on_stdin_carries_the_brief_the_diff_and_the_demand(self, world):
        _, (_, _, stdin, _) = self.receipt_and_call(world)
        assert stdin.startswith("Review the feature branch.\n")
        begin = stdin.index("----- BEGIN DIFF origin/main...HEAD -----")
        diff = stdin[begin:stdin.index("----- END DIFF -----")]
        assert "+++ b/g" in diff and "+2" in diff and "-1" in diff and "+1" in diff
        assert "Read" in stdin and "Grep" in stdin and "Glob" in stdin
        assert "spawn_agent" in stdin and '"findings"' in stdin and '"severity"' in stdin
        assert f'"{world.head}"' in stdin and '"verdict"' in stdin
        assert "rev-parse" not in stdin  # no shell: the reviewer is not asked to run git
        assert stdin.rstrip().endswith("проверяй сам.")  # the demand is the last thing the reviewer reads
        assert hw_review.leading_flag_token(stdin[:begin]) is None

    def test_environment_is_an_allowlist_without_model_or_session_variables(self, world, monkeypatch):
        for name in ("ANTHROPIC_MODEL", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "MCP_CONFIG",
                     "HW_REVIEW_STATE", "PI_MODEL", "HW_RUN_JOB_ID"):
            monkeypatch.setenv(name, "x")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:3128")
        _, (_, _, _, env) = self.receipt_and_call(world)
        assert set(env) <= set(hw_review.CLAUDE_ENV_KEEP)
        assert env.get("HOME") == os.environ["HOME"] and env.get("PATH") == os.environ["PATH"]
        assert env.get("HTTPS_PROXY") == "http://proxy.example.invalid:3128"
        assert not {k for k in env if k.startswith(("ANTHROPIC_", "CLAUDE", "MCP_", "HW_", "PI_"))}

    @pytest.mark.parametrize("families, word", [
        ((), "author"),
        (("claude",), "claude"),
        (("gpt", "claude"), "claude"),
        (("kimi",), "unsupported value"),
        (("",), "author"),
        (("GPT",), "unsupported value"),
    ], ids=["none", "same-family", "mixed-with-same", "unknown", "empty", "case"])
    def test_independence_refuses_before_the_launch(self, world, families, word):
        receipt, reasons = world.run(author_families=families)
        assert receipt is None and world.calls == []
        assert reasons and any(word in r for r in reasons), reasons
        assert not world.state.exists()

    def test_author_families_are_sorted_and_deduplicated_in_the_receipt(self, world):
        receipt, _ = world.run(author_families=("gpt", "glm", "gpt"))
        assert receipt["reviewer"]["author_families"] == ["glm", "gpt"]

    def test_head_moved_during_the_review_gives_no_receipt(self, world):
        def move():
            (world.repo / "f").write_text("9\n")
            world.git("commit", "-qam", "during")
        world.before = move
        receipt, reasons = world.run()
        assert receipt is None and any("HEAD" in r for r in reasons) and only_failed(world)

    def test_a_checkout_switched_away_and_back_during_the_review_gives_no_receipt(self, world):
        """review712: another process switches the clean checkout to origin/main while the reviewer
        reads and back before it answers. HEAD resolves to the same SHA over a clean tree again, so
        the rev-parse witnesses see nothing; the file that names HEAD was rewritten, and the
        reviewer read another checkout than the diff and SHA it was given."""
        main = world.git("rev-parse", "origin/main").strip()

        def round_trip():
            world.git("checkout", "-q", "--detach", main)
            world.git("checkout", "-q", "feat")
        world.before = round_trip
        receipt, reasons = world.run()
        assert receipt is None and len(reasons) == 2 and "HEAD" in reasons[0]
        assert world.git("rev-parse", "HEAD").strip() == world.head and only_failed(world)

    def test_the_diff_shown_is_of_the_captured_head_even_if_the_checkout_moved_before_it(self, world, monkeypatch):
        """review712: HEAD is captured by preconditions and verified under lock, then another
        process switches the clean checkout to origin/main right before branch_diff. The diff in
        the prompt and its hash are the ones of the captured OIDs (the feature diff), not of the
        commit the checkout happens to show; the receipt is refused anyway (the HEAD file witness)."""
        main = world.git("rev-parse", "origin/main").strip()
        real_diff, moved = hw_review.branch_diff, []

        def move_then_diff(repo, head):
            if not moved:
                moved.append(head)
                world.git("checkout", "-q", "--detach", main)
            return real_diff(repo, head)
        monkeypatch.setattr(hw_review, "branch_diff", move_then_diff)
        world.before = lambda: world.git("checkout", "-q", "feat")  # back before the postconditions
        receipt, reasons = world.run()
        stdin = world.calls[0][2]
        assert moved and "+++ b/g" in stdin and "----- BEGIN DIFF origin/main...HEAD -----" in stdin
        assert receipt is None and any("HEAD" in r for r in reasons) and only_failed(world)

    def test_a_moved_origin_main_after_its_capture_changes_neither_the_diff_nor_its_base(self, world, monkeypatch):
        """review712: `git fetch` moves origin/main between the command that names the base and the
        diff. Built from the two captured OIDs, the diff is the feature diff and `diff_base` the
        captured base; by name it would be an empty diff of the branch tip against itself."""
        main = world.git("rev-parse", "origin/main").strip()
        real_git, moved = hw_review._git, []

        def git_then_move(repo, *args):
            out = real_git(repo, *args)
            if args[:2] == ("rev-parse", "--verify") and not moved:
                moved.append(args)
                world.git("branch", "-f", "origin/main", world.head)  # fetched: origin/main is the branch tip now
            return out
        monkeypatch.setattr(hw_review, "_git", git_then_move)
        receipt, reasons = world.run()
        assert reasons == [] and receipt is not None and receipt["reviewer"]["diff_base"] == main
        expected = world.git("diff", "--no-color", "--no-ext-diff", "--no-textconv", f"{main}...{world.head}")
        assert expected and "+++ b/g" in world.calls[0][2]
        assert receipt["reviewer"]["diff_sha256"] == sha256_text(expected)

    def test_tree_dirtied_during_the_review_gives_no_receipt(self, world):
        world.before = lambda: (world.repo / "new").write_text("x")
        receipt, reasons = world.run()
        assert receipt is None and any("чист" in r for r in reasons)

    def test_answer_naming_another_sha_gives_no_receipt_without_quoting_it(self, world):
        secret = "https://alice:demo@example.invalid"
        world.result_only_transform = lambda event: {**event, "result": f"ВЕРДИКТ: ПРИНЯТО\nSHA: {'b' * 40}\n{secret}"}
        receipt, reasons = world.run()
        assert receipt is None and len(reasons) == 2 and "result text" in reasons[0]
        assert "alice:demo" not in " ".join(reasons)

    def test_answer_sha_that_is_not_the_head_is_refused_by_the_shared_parser(self, world):
        def other(event):
            if event.get("type") == "assistant":
                for block in event["message"]["content"]:
                    if block.get("type") == "text":
                        block["text"] = block["text"].replace(world.head, "b" * 40)
            else:
                event["result"] = event["result"].replace(world.head, "b" * 40)
            return event
        world.answer_transform = other
        receipt, reasons = world.run()
        assert receipt is None and reasons and "b" * 40 in reasons[0] and world.head in reasons[0]

    def test_nonzero_exit_gives_no_receipt(self, world):
        world.rc = 1
        world.stderr = "Error: something broke"
        receipt, reasons = world.run()
        assert receipt is None and any("кодом 1" in r for r in reasons)
        assert all("something broke" not in r for r in reasons)
        assert [path.parent.name for path in world.state.rglob("*.jsonl")] == ["failed"]  # поток не теряется (#916)

    def test_broken_stream_gives_no_receipt(self, world):
        world.stdout_override = "not json\n"
        receipt, reasons = world.run()
        assert receipt is None and any("line 1" in r for r in reasons)
        # #916: the refused stream stays for diagnosis, private, and is neither a receipt nor its evidence
        kept = [path for path in world.state.rglob("*") if path.is_file()]
        assert [path.parent.name for path in kept] == ["failed"] and str(kept[0]) in reasons[-1]
        assert kept[0].read_text(encoding="utf-8") == "not json\n"
        assert stat.S_IMODE(kept[0].stat().st_mode) == 0o600 and stat.S_IMODE(kept[0].parent.stat().st_mode) == 0o700

    def test_a_stream_that_cannot_be_kept_still_names_the_refusal(self, world, monkeypatch):
        def full(*_args):
            raise OSError(28, "no space")
        monkeypatch.setattr(hw_review, "write_evidence", full)
        world.stdout_override = "not json\n"
        receipt, reasons = world.run()
        assert receipt is None and "line 1" in reasons[0] and "не сохранён" in reasons[-1]

    @pytest.mark.parametrize("spoil", [
        lambda world: world.git("switch", "--orphan", "empty"),
        lambda world: (world.repo / ".git").rename(world.repo / "moved"),
        lambda world: world.repo.rename(world.repo.with_name("moved")),
        lambda world: (world.git("config", "core.quotePath", "false"),
                       open(os.fsencode(world.repo) + b"/\xff", "wb").close())],
        ids=["no-commits", "no-git", "no-checkout", "name-not-utf8"])
    def test_an_unreadable_checkout_after_the_run_still_keeps_the_stream(self, world, spoil):
        """git does not answer after the run: the stream is kept all the same."""
        world.before = lambda: spoil(world)
        receipt, reasons = world.run()
        assert receipt is None and reasons
        assert {path.parent.name for path in world.state.rglob("*") if path.is_file()} == {"failed"}

    def test_a_refused_read_is_a_fact_of_the_receipt(self, world):
        """#992: the reviewer asked for a file outside the snapshot, the CLI refused, the review went on."""
        world.mutate = deny_read
        receipt, reasons = world.run()
        assert reasons == [] and receipt["reviewer"]["denied_calls"] == 1
        assert hw_review.receipt_problem(receipt) is None

    def test_a_refused_witness_gives_no_receipt(self, world):
        world.mutate = set_init("model", "claude-sonnet-5-5")
        receipt, reasons = world.run()
        assert receipt is None and reasons and "model" in reasons[0]
        assert {path.parent.name for path in world.state.rglob("*") if path.is_file()} == {"failed"}

    def test_missing_origin_main_refuses_before_the_launch(self, world, monkeypatch):
        world.git("update-ref", "-d", "refs/remotes/origin/main")
        # ночью счёт возвратов тоже читается (решение владельца 24.12.2026): нет origin/main —
        # тот же отказ, что днём, до запуска ревьюера
        monkeypatch.setattr(hw_review, "is_daytime", lambda now=None: False)
        with pytest.raises(hw_review.DayGateRefusal) as caught:
            world.run()
        assert world.calls == []
        assert "origin/main" in str(caught.value)

    def test_oversized_diff_refuses_before_the_launch(self, world, monkeypatch):
        monkeypatch.setattr(hw_review, "CLAUDE_DIFF_MAX_BYTES", 10)
        receipt, reasons = world.run()
        assert receipt is None and world.calls == []
        assert any("diff" in r for r in reasons)

    def test_the_brief_hash_is_of_the_bytes_read_once(self, world):
        """review712: the coordinator rewrites the brief while the reviewer works; the receipt keeps
        the hash of the bytes the reviewer got in its prompt, not of the later version of the file."""
        shown = world.brief.read_text(encoding="utf-8")
        world.before = lambda: world.brief.write_text("Review something else.\n", encoding="utf-8")
        receipt, reasons = world.run()
        assert reasons == [] and receipt["brief_sha256"] == sha256_text(shown)
        assert receipt["brief_sha256"] != sha256_text(world.brief.read_text(encoding="utf-8"))
        assert world.calls[0][2].startswith(shown)

    def test_every_git_call_of_the_evidence_collection_runs_with_the_fsmonitor_off(self, world, monkeypatch):
        """review712, defense only: a core.fsmonitor configured in the checkout would run on `git
        status` before the launch, outside the read-only tools and outside the stream. Every git
        call hw-review makes carries `-c core.fsmonitor=false`; no test runs such a monitor."""
        real_run, calls = subprocess.run, []
        monkeypatch.setattr(hw_review, "is_daytime", lambda now=None: True)  # rev-list предела тоже под записью

        def recording_run(argv, *args, **kwargs):
            calls.append(list(argv))
            return real_run(argv, *args, **kwargs)
        monkeypatch.setattr(hw_review.subprocess, "run", recording_run)
        receipt, reasons = world.run()  # the fake CLI calls no git: only hw-review does during the run
        assert reasons == [] and receipt is not None
        git_calls = [argv for argv in calls if argv[0] == "git"]
        assert git_calls and all(argv[1:4] == ["-c", "core.fsmonitor=false", "--no-replace-objects"] for argv in git_calls)

        def subcommand(argv):
            index = 1
            while index < len(argv):
                if argv[index] == "-c":
                    index += 2
                elif argv[index].startswith("-"):
                    index += 1
                else:
                    return argv[index]
            return None

        assert {subcommand(argv) for argv in git_calls} == {"rev-parse", "rev-list", "status", "diff", "config",
                                                           "ls-tree", "cat-file", "ls-files", "show-ref",
                                                           "symbolic-ref"}

    def test_git_calls_pin_reads_against_replace_refs(self, world):
        """R2 detail: all reads in hw-review (branch_diff, head/base resolution, snapshot)
        use --no-replace-objects so replace refs cannot alter the actual objects compared."""
        tree = world.git("rev-parse", "HEAD^{tree}").strip()
        fake_parent = world.git("commit-tree", tree, "-m", "fake parent").strip()
        world.git("replace", world.head, fake_parent)
        try:
            resolved = hw_review._git(world.repo, "rev-parse", "--verify", "-q", "HEAD")
            assert resolved == world.head != fake_parent
            diff, base = hw_review.branch_diff(world.repo, world.head)
            assert base == world.git("rev-parse", "--verify", "-q", f"{hw_review.CLAUDE_DIFF_BASE}^{{commit}}").strip()
        finally:
            world.git("replace", "-d", world.head)

    def test_the_codex_path_refuses_same_family_authorship(self, world):
        receipt, reasons = hw_review.run_review(world.repo, world.brief, runner=world.runner,
                                                state_dir=world.state,
                                                author_families=["gpt"])
        assert receipt is None and world.calls == [] and any("author" in r for r in reasons)


class TestCli:
    """hw_review.main with a fake `claude` on PATH: the flags and the session id reach the binary,
    the prompt is on stdin, the receipt is on disk."""

    def fake_claude(self, world, tmp_path):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        log = tmp_path / "claude.log"
        script = (
            "#!/usr/bin/env python3\nimport json, os, re, sys\nfrom pathlib import Path\n"
            "argv = sys.argv[1:]\nsession = argv[argv.index('--session-id') + 1]\n"
            "stdin_content = sys.stdin.read()\n"
            "m = re.search(r'(?:\"sha\":\\s*\"|SHA:\\s*)([0-9a-f]{40})', stdin_content)\n"
            "head = m.group(1) if m else '0'*40\n"
            f"fixture = Path({str(FIXTURE)!r}).read_text(encoding='utf-8')\n"
            "text = fixture.replace('<SESSION>', session).replace('<CWD>', os.getcwd()).replace('<HEAD>', head)\n"
            f"Path({str(log)!r}).write_text(json.dumps({{'argv': argv, 'cwd': os.getcwd(), 'stdin': stdin_content, 'env': sorted(os.environ)}}))\n"
            "sys.stdout.write(text)\n"
        )
        binary = bindir / "claude"
        binary.write_text(script)
        binary.chmod(0o755)
        return log

    def test_cli_runs_claude_from_path_and_writes_the_receipt(self, world, tmp_path, monkeypatch, capsys):
        log = self.fake_claude(world, tmp_path)
        monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
        monkeypatch.setenv("HW_REVIEW_STATE", str(world.state))
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "caller-session")
        rc = hw_review.main(["--repo", str(world.repo), "--brief", str(world.brief),
                             "--reviewer", "claude-opus", "--author-family", "gpt"])
        out = capsys.readouterr().out
        assert rc == 0, out
        call = json.loads(log.read_text())
        argv = call["argv"]
        assert argv[:2] == ["-p", "--output-format"] and "--restricted" in argv and "--tools" in argv
        assert "--setting-sources" in argv
        assert call["cwd"] != str(world.repo.resolve()) and os.path.isabs(call["cwd"])
        assert "Review the feature branch." in call["stdin"] and "----- BEGIN DIFF" in call["stdin"]
        assert set(call["env"]) <= set(hw_review.CLAUDE_ENV_KEEP)
        path = hw_review.receipt_path(world.state, world.repo, world.head)
        receipt = json.loads(path.read_text(encoding="utf-8"))
        assert receipt["reviewer"]["kind"] == "claude-opus" and receipt["reviewer"]["session_id"] in json.dumps(call)
        assert receipt["reviewer"]["cwd"] == call["cwd"]
        assert "claude-opus" in out and "author_families" in out

    def test_cli_from_another_cwd_writes_the_evidence_where_merge_expects_it(self, world, tmp_path, monkeypatch, capsys):
        """review712-r2: the receipt and its stream live at the deterministic state path, so a
        review started from one directory is re-verified by hw-merge started from another."""
        self.fake_claude(world, tmp_path)
        monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ["PATH"])
        monkeypatch.setenv("HW_REVIEW_STATE", str(world.state))
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        rc = hw_review.main(["--repo", str(world.repo), "--brief", str(world.brief),
                             "--reviewer", "claude-opus", "--author-family", "gpt"])
        assert rc == 0, capsys.readouterr().out
        receipt_file = hw_review.receipt_path(world.state, world.repo, world.head)
        digest = json.loads(receipt_file.read_text())["reviewer"]["stream_sha256"]
        assert hw_review.evidence_path(receipt_file, digest).is_file()
        monkeypatch.chdir(tmp_path)
        receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        assert hw_review.receipt_evidence_problem(receipt, state_dir=world.state, repo=world.repo) is None

    def test_cli_without_claude_on_path_refuses_with_a_reason(self, world, monkeypatch, capsys):
        monkeypatch.setenv("HW_REVIEW_STATE", str(world.state))
        real_which = hw_review.shutil.which
        monkeypatch.setattr(hw_review.shutil, "which", lambda name, *a, **k: None if name == "claude" else real_which(name, *a, **k))
        rc = hw_review.main(["--repo", str(world.repo), "--brief", str(world.brief),
                             "--reviewer", "claude-opus", "--author-family", "gpt"])
        out = capsys.readouterr().out
        assert rc == 1 and "claude" in out and not world.state.exists()

    def test_cli_refuses_same_family_for_the_default_codex_reviewer(self, world, monkeypatch, capsys):
        monkeypatch.setenv("HW_REVIEW_STATE", str(world.state))
        rc = hw_review.main(["--repo", str(world.repo), "--brief", str(world.brief), "--author-family", "gpt"])
        out = capsys.readouterr().out
        assert rc == 1 and "same vendor family" in out and not world.state.exists()

    def test_cli_refuses_an_unknown_reviewer_alias(self, world, capsys):
        with pytest.raises(SystemExit) as exc:
            hw_review.main(["--repo", str(world.repo), "--brief", str(world.brief), "--reviewer", "gemini"])
        assert exc.value.code == 2


class TestFilterGuard:
    """review712-r2: clean and process filters configured in git must refuse before git status."""

    def test_clean_filter_refuses_before_status(self, world):
        world.git("config", "filter.bad.clean", "cat")
        receipt, reasons = world.run()
        assert receipt is None and world.calls == []
        assert any("настроен внешний clean/smudge/process фильтр (filter.bad.clean)" in r for r in reasons)

    def test_process_filter_refuses_before_status(self, world):
        world.git("config", "filter.bad.smudge", "cat")
        assert any("(filter.bad.smudge)" in r for r in hw_review.check_unsafe_git_filters(world.repo))
        world.git("config", "--unset", "filter.bad.smudge")
        world.git("config", "filter.bad.process", "cat")
        receipt, reasons = world.run()
        assert receipt is None and world.calls == []
        assert any("настроен внешний clean/smudge/process фильтр (filter.bad.process)" in r for r in reasons)

    def test_no_filter_is_an_empty_answer_not_an_error(self, world):
        assert hw_review.check_unsafe_git_filters(world.repo) == []

    def test_a_config_read_error_refuses_instead_of_counting_as_no_filters(self, world, monkeypatch):
        """review712-r2: git exit 1 with no output is "no matching key"; any other failure means
        the configuration is unknown, and an unknown filter is a refusal, not a clean bill."""
        real_run = subprocess.run

        def broken_config(argv, *args, **kwargs):
            if "config" in argv and "--get-regexp" in argv:
                return subprocess.CompletedProcess(argv, 128, stdout="", stderr="fatal: bad config")
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(hw_review.subprocess, "run", broken_config)
        receipt, reasons = world.run()
        assert receipt is None and world.calls == []
        assert any("git config не читается" in r for r in reasons)

    def test_a_configured_value_never_reaches_the_reason(self, world):
        world.git("config", "filter.bad.clean", "sh -c 'echo s3cr3t-value'")
        reasons = hw_review.check_unsafe_git_filters(world.repo)
        assert reasons and "filter.bad.clean" in reasons[0] and "s3cr3t-value" not in reasons[0]


class TestIndexFlagGuard:
    """review712-r3 finding 3: the shared preflight refuses an index that hides tracked files
    from `git status`, before any launch and again after it."""

    def test_assume_unchanged_refuses_before_any_launch(self, world):
        world.git("update-index", "--assume-unchanged", "--", "f")
        receipt, reasons = world.run()
        assert receipt is None and world.calls == []
        assert any("assume-unchanged или skip-worktree" in r for r in reasons)

    def test_skip_worktree_set_during_the_review_refuses_the_receipt(self, world):
        world.before = lambda: world.git("update-index", "--skip-worktree", "--", "f")
        receipt, reasons = world.run()
        assert receipt is None and any("assume-unchanged или skip-worktree" in r for r in reasons)


class TestSnapshotLaunch:
    """review712-r2: Claude runs in a snapshot of head^{tree}; parallel mutations of the repo
    working tree do not affect what the reviewer reads."""

    def test_snapshot_isolates_from_moving_repo_working_tree(self, world):
        """review712-r2: Claude runs in a snapshot of head^{tree}; a parallel process that
        temporarily mutates the repo working tree during the review and restores it does not
        affect what Claude reads, and postconditions see a clean repo."""
        def before_launch():
            (world.repo / "mutated.txt").write_text("parallel change\n")
            assert len(world.calls) == 1
            argv, cwd, stdin, env = world.calls[0]
            assert not (Path(cwd) / "mutated.txt").exists()
            (world.repo / "mutated.txt").unlink()

        world.before = before_launch
        receipt, reasons = world.run()
        assert reasons == [] and receipt is not None

    def test_export_ignore_does_not_omit_a_file_from_the_snapshot(self, world):
        """review712-r2: `git archive` honours export-ignore and would drop the file; the snapshot
        is materialized from the pinned tree and must carry every blob."""
        (world.repo / ".gitattributes").write_text("hidden.txt export-ignore\n", encoding="utf-8")
        (world.repo / "hidden.txt").write_text("keep me\n", encoding="utf-8")
        world.git("add", ".gitattributes", "hidden.txt")
        world.git("commit", "-qm", "attributes")
        world.head = world.git("rev-parse", "HEAD").strip()
        seen = {}

        def before_launch():
            cwd = Path(world.calls[-1][1])
            seen["file"] = (cwd / "hidden.txt").is_file()
            seen["text"] = (cwd / "hidden.txt").read_text(encoding="utf-8")

        world.before = before_launch
        receipt, reasons = world.run()
        assert reasons == [] and receipt is not None
        assert seen == {"file": True, "text": "keep me\n"}

    def test_export_subst_does_not_rewrite_the_snapshot_bytes(self, world):
        """review712-r2: `git archive` substitutes `$Format:…$`; the reviewer must read the
        committed bytes, not a transformed copy."""
        (world.repo / ".gitattributes").write_text("*.txt export-subst\n", encoding="utf-8")
        (world.repo / "version.txt").write_text("sha=$Format:%H$\n", encoding="utf-8")
        world.git("add", ".gitattributes", "version.txt")
        world.git("commit", "-qm", "attributes")
        world.head = world.git("rev-parse", "HEAD").strip()
        seen = {}

        def before_launch():
            cwd = Path(world.calls[-1][1])
            seen["text"] = (cwd / "version.txt").read_text(encoding="utf-8")

        world.before = before_launch
        receipt, reasons = world.run()
        assert reasons == [] and receipt is not None
        assert seen["text"] == "sha=$Format:%H$\n"

    def test_a_symlink_is_materialized_as_a_link_not_dereferenced(self, world):
        (world.repo / "target.txt").write_text("target\n", encoding="utf-8")
        os.symlink("target.txt", world.repo / "link")
        world.git("add", "target.txt", "link")
        world.git("commit", "-qm", "symlink")
        world.head = world.git("rev-parse", "HEAD").strip()
        seen = {}

        def before_launch():
            cwd = Path(world.calls[-1][1])
            seen["is_link"] = (cwd / "link").is_symlink()
            seen["target"] = os.readlink(cwd / "link")
            seen["text"] = (cwd / "link").read_text(encoding="utf-8")

        world.before = before_launch
        receipt, reasons = world.run()
        assert reasons == [] and receipt is not None
        assert seen == {"is_link": True, "target": "target.txt", "text": "target\n"}

    def test_a_symlink_leading_outside_the_snapshot_is_refused(self, world):
        os.symlink("../../etc/passwd", world.repo / "escape")
        world.git("add", "escape")
        world.git("commit", "-qm", "escaping symlink")
        world.head = world.git("rev-parse", "HEAD").strip()
        with pytest.raises(hw_review.ReviewError, match="за пределы"):
            world.run()
        assert world.calls == []

    def test_a_symlink_chain_inside_the_snapshot_is_kept(self, world):
        """The resolution witness follows a chain of links; an internal chain is still a link,
        not a blanket refusal."""
        (world.repo / "target.txt").write_text("target\n", encoding="utf-8")
        os.symlink("target.txt", world.repo / "inner")
        os.symlink("inner", world.repo / "outer")
        world.git("add", "target.txt", "inner", "outer")
        world.git("commit", "-qm", "symlink chain")
        world.head = world.git("rev-parse", "HEAD").strip()
        seen = {}

        def before_launch():
            cwd = Path(world.calls[-1][1])
            seen["is_link"] = (cwd / "outer").is_symlink()
            seen["text"] = (cwd / "outer").read_text(encoding="utf-8")

        world.before = before_launch
        receipt, reasons = world.run()
        assert reasons == [] and receipt is not None
        assert seen == {"is_link": True, "text": "target\n"}

    def test_a_symlink_loop_is_refused(self, world):
        os.symlink("b", world.repo / "a")
        os.symlink("a", world.repo / "b")
        world.git("add", "a", "b")
        world.git("commit", "-qm", "symlink loop")
        world.head = world.git("rev-parse", "HEAD").strip()
        with pytest.raises(hw_review.ReviewError, match="не разрешается"):
            world.run()
        assert world.calls == []

    def test_a_dangling_symlink_is_refused(self, world):
        os.symlink("missing", world.repo / "dangling")
        world.git("add", "dangling")
        world.git("commit", "-qm", "dangling symlink")
        world.head = world.git("rev-parse", "HEAD").strip()
        with pytest.raises(hw_review.ReviewError, match="не разрешается"):
            world.run()
        assert world.calls == []

    def test_a_submodule_is_an_empty_directory_and_is_never_checked_out(self, world, tmp_path):
        """A gitlink names a commit of another repository; the snapshot must not fetch or
        dereference it, and the reviewer gets an empty directory instead (review712-r2). The
        launch itself refuses a tracked gitlink (supported scope), so the snapshot is exercised
        directly: its behavior stays correct even where the preflight stops a review."""
        world.git("update-index", "--add", "--cacheinfo", f"160000,{world.head},sub")
        world.git("commit", "-qm", "gitlink")
        (world.repo / "sub").mkdir()  # an empty directory keeps the gitlink entry clean in status
        world.head = world.git("rev-parse", "HEAD").strip()
        snapshot = tmp_path / "snapshot"
        hw_review.create_snapshot(world.repo, world.head, snapshot)
        assert (snapshot / "sub").is_dir()
        assert list((snapshot / "sub").iterdir()) == []
        assert any("gitlink" in r for r in hw_review.preconditions(world.repo, world.brief)[3])
        assert world.calls == []


class TestEvidencePublication:
    """review712-r2: the stream is durable private evidence published before the receipt that
    names its hash; a failed publication leaves neither a receipt without bytes nor a destroyed
    previous pair."""

    def test_the_receipt_is_written_only_after_its_stream_is_on_disk(self, world, monkeypatch):
        real_write_receipt = hw_review.write_receipt

        def checked(path, receipt):
            stream = hw_review.evidence_path(path, receipt["reviewer"]["stream_sha256"])
            assert stream.is_file()
            assert hashlib.sha256(stream.read_bytes()).hexdigest() == receipt["reviewer"]["stream_sha256"]
            return real_write_receipt(path, receipt)

        monkeypatch.setattr(hw_review, "write_receipt", checked)
        receipt, reasons = world.run()
        assert reasons == [] and receipt is not None

    def test_a_failed_first_publication_leaves_no_receipt(self, world, monkeypatch):
        def failing(path, receipt):
            raise OSError("disk full")
        monkeypatch.setattr(hw_review, "write_receipt", failing)
        receipt, reasons = world.run()
        assert receipt is None and "evidence publication failed" in reasons[0]
        assert not hw_review.receipt_path(world.state, world.repo, world.head).exists()
        assert list(world.state.rglob("failed/*.stream.jsonl"))  # поток виден там же, где и у прочих отказов

    @pytest.mark.parametrize("error", [OSError("disk full"), KeyboardInterrupt()])
    def test_a_failed_publication_keeps_the_previous_pair_valid(self, world, monkeypatch, error):
        """#880: повторное ревью того же коммита со сбоем не портит прежнюю пару."""
        first, _ = world.run()
        receipt_file = hw_review.receipt_path(world.state, world.repo, world.head)
        before = receipt_file.read_bytes()

        def failing(path, receipt):
            raise error

        monkeypatch.setattr(hw_review, "write_receipt", failing)
        if isinstance(error, OSError):
            receipt, reasons = world.run()
            assert receipt is None and "evidence publication failed" in reasons[0]
        else:
            with pytest.raises(KeyboardInterrupt):
                world.run()
        assert receipt_file.read_bytes() == before
        assert hw_review.receipt_evidence_problem(first, state_dir=world.state, repo=world.repo) is None

    def test_an_interrupt_after_publication_keeps_the_new_pair_valid(self, world, monkeypatch):
        """Ревью #1101: Ctrl+C сразу после записи квитанции не лишает её доказательства."""
        real = hw_review.write_receipt

        def interrupted(path, receipt):
            real(path, receipt)
            raise KeyboardInterrupt

        monkeypatch.setattr(hw_review, "write_receipt", interrupted)
        with pytest.raises(KeyboardInterrupt):
            world.run()
        receipt = hw_review.load_receipt(hw_review.receipt_path(world.state, world.repo, world.head))
        assert hw_review.receipt_evidence_problem(receipt, state_dir=world.state, repo=world.repo) is None

    def test_a_second_review_does_not_break_the_published_first_one(self, world, monkeypatch):
        """hw-merge, читающий прежнюю квитанцию, пока новая ещё не записана, видит её целой."""
        first, _ = world.run()
        real = hw_review.write_receipt
        seen = []

        def checked(path, receipt):
            seen.append(hw_review.receipt_evidence_problem(first, state_dir=world.state, repo=world.repo))
            return real(path, receipt)

        monkeypatch.setattr(hw_review, "write_receipt", checked)
        assert world.run()[1] == [] and seen == [None]

    def test_receipts_with_the_old_shared_stream_name_stay_valid(self, world):
        receipt, _ = world.run()
        path = hw_review.receipt_path(world.state, world.repo, world.head)
        digest = receipt["reviewer"]["stream_sha256"]
        hw_review.evidence_path(path, digest).rename(hw_review.evidence_path(path))
        assert hw_review.receipt_evidence_problem(receipt, state_dir=world.state, repo=world.repo) is None

    @pytest.mark.parametrize("digest", [None, "", "../x", "A" * 64])
    def test_a_malformed_digest_is_refused(self, world, digest):
        receipt, _ = world.run()
        receipt["reviewer"]["stream_sha256"] = digest
        assert "sha256" in hw_review.receipt_evidence_problem(receipt, state_dir=world.state, repo=world.repo)


def test_timeout_keeps_everything_the_reviewer_wrote_before_it_was_stopped(tmp_path, monkeypatch):
    late, done = tmp_path / "late", tmp_path / "done"
    fake = tmp_path / "claude"
    fake.write_text(f"#!{sys.executable}\n" + f"""import pathlib, time
print("first", flush=True)
while not pathlib.Path({str(late)!r}).exists():
    time.sleep(0.01)
print("last", flush=True)
pathlib.Path({str(done)!r}).touch()
time.sleep(60)
""", encoding="utf-8")
    fake.chmod(0o755)
    kill = subprocess.Popen.kill

    def kill_after_last_line(process):
        late.touch()
        deadline = time.monotonic() + 30
        while not done.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        kill(process)

    monkeypatch.setattr(subprocess.Popen, "kill", kill_after_last_line)
    monkeypatch.setattr(hw_review, "CLAUDE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(hw_review.shutil, "which", lambda name: str(fake))
    code, out, err = hw_review._claude_real_runner(["claude"], tmp_path, "", dict(os.environ))
    assert (code, out) == (124, "first\nlast\n")
    assert "timeout" in err
