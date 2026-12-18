"""hh-say client: stdin + turn id to the listener socket. No token anywhere (A3)."""
import json
import socket
import threading

from tools.hh import hh_say


class FakeServer:
    """A local accept loop standing in for the listener endpoint."""

    def __init__(self, tmp_path, reply=b'{"ok": true}\n', fail=False):
        self.requests = []
        self.reply = reply
        self.fail = fail
        path = str(tmp_path / "hh-say.sock")
        self.path = path
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(path)
        self.server.listen(4)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                self.requests.append(json.loads(data.decode("utf-8")))
                if self.fail:
                    conn.sendall(b"")
                else:
                    conn.sendall(self.reply)

    def close(self):
        self.server.close()


def env_for(server, turn_id="T1"):
    return {"HH_SAY_SOCKET": server.path, "HH_TURN_ID": turn_id}


def test_sends_turn_id_text_and_slot_to_the_socket(tmp_path):
    server = FakeServer(tmp_path)
    rc = hh_say.run(["--slot", "2"], stdin="готово", env=env_for(server))
    assert rc == 0
    assert server.requests == [{"turn_id": "T1", "text": "готово", "slot": 2,
                                "mention_author": False, "owner_dm": False, "summary": False}]
    server.close()


def test_given_mention_flag_when_run_then_request_carries_only_the_boolean(tmp_path):
    """Given the --mention-author flag, when hh-say runs, then the request
    carries the boolean and no author id of any kind: the id never comes
    from the model, it is resolved by the listener from trusted state."""
    server = FakeServer(tmp_path)
    rc = hh_say.run(["--slot", "1", "--mention-author"], stdin="вопрос", env=env_for(server))
    assert rc == 0
    assert server.requests[0]["mention_author"] is True
    assert not any(key in server.requests[0] for key in ("author", "mention", "user"))
    server.close()


def test_given_several_text_args_when_run_then_joined_as_paragraphs(tmp_path):
    """Given several positional text arguments, when hh-say runs, then the
    request text joins them with a blank line: the model never needs a
    newline the deny hook would reject."""
    server = FakeServer(tmp_path)
    rc = hh_say.run(["--slot", "1", "Первый абзац.", "Второй абзац."], stdin="", env=env_for(server))
    assert rc == 0
    assert server.requests[0]["text"] == "Первый абзац.\n\nВторой абзац."
    server.close()


def test_given_single_text_arg_when_run_then_text_is_unchanged(tmp_path):
    """Given one positional text argument, when hh-say runs, then the request
    text is that argument alone: no hidden joins or markers."""
    server = FakeServer(tmp_path)
    rc = hh_say.run(["--slot", "1", "Один абзац."], stdin="", env=env_for(server))
    assert rc == 0
    assert server.requests[0]["text"] == "Один абзац."
    server.close()


def test_given_live_reply_shape_when_run_then_request_is_clean(tmp_path):
    """Given the replayed live reply (mention flag plus two paragraph
    arguments), when hh-say runs, then the request text has no mention tag
    and carries the flag instead."""
    server = FakeServer(tmp_path)
    rc = hh_say.run(["--slot", "1", "--mention-author", "Задача принята.", "Начал разбор."],
                    stdin="", env=env_for(server))
    assert rc == 0
    assert server.requests[0]["mention_author"] is True
    assert server.requests[0]["text"] == "Задача принята.\n\nНачал разбор."
    server.close()


def test_owner_dm_flag_reaches_the_listener(tmp_path):
    server = FakeServer(tmp_path)
    rc = hh_say.run(["--owner-dm"], stdin="итог дня", env=env_for(server))
    assert rc == 0
    assert server.requests[0]["owner_dm"] is True
    server.close()


def test_given_file_argument_when_outside_turn_directory_then_refused(tmp_path):
    turn_dir = tmp_path / "turn"
    turn_dir.mkdir()
    inside = turn_dir / "message.txt"
    inside.write_text("готово", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("секрет", encoding="utf-8")
    server = FakeServer(tmp_path)
    env = {**env_for(server), "HH_TURN_DIR": str(turn_dir)}
    assert hh_say.run(["--file", str(inside)], stdin="", env=env) == 0
    assert server.requests[0]["text"] == "готово"
    assert hh_say.run(["--file", str(outside)], stdin="", env=env) == 2
    assert hh_say.run(["--file", str(inside), "и текст рядом"], stdin="", env=env) == 2
    assert len(server.requests) == 1
    server.close()


def test_refused_request_exits_non_zero(tmp_path):
    server = FakeServer(tmp_path, reply=b'{"ok": false}\n')
    assert hh_say.run([], stdin="x", env=env_for(server)) == 3
    server.close()


def test_given_refusal_reason_when_run_then_reason_printed_to_stderr(tmp_path, capsys):
    """The listener's fixed reason word reaches stderr: the model must see
    why the post was refused (review note 5), not guess between a guard
    refusal and a socket failure."""
    server = FakeServer(tmp_path, reply=b'{"ok": false, "reason": "handover-without-handoff"}\n')
    assert hh_say.run(["--slot", "1", "Передаю разработчикам."], stdin="", env=env_for(server)) == 3
    err = capsys.readouterr().err
    assert "listener refused the request: handover-without-handoff" in err
    server.close()


def test_dead_socket_is_a_type_only_failure(tmp_path, capsys):
    # No listener running: connect must fail with a type name, never a trace.
    rc = hh_say.run([], stdin="x", env={"HH_SAY_SOCKET": str(tmp_path / "absent.sock"), "HH_TURN_ID": "T1"})
    assert rc == 1
    err = capsys.readouterr().err
    assert "ConnectionRefusedError" in err or "FileNotFoundError" in err
    assert "Traceback" not in err


def test_bad_usage_reports_configured_socket_requirement(tmp_path, capsys):
    assert hh_say.run([], stdin="x", env={}) == 2
    assert "socket" in capsys.readouterr().err
