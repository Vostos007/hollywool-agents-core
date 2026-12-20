"""Ящик замечаний ревью (review_inbox, канон pr-review-dialog) — внешнее поведение.

gh, orca и публикация ответов подменяются адаптерами (monkeypatch): настоящие
GitHub и orca в тестах не вызываются, сеть не используется, комментарии в
настоящих PR не публикуются. Все данные вымышленные: example.invalid, alice.
Команды идут через review_inbox.main и через подкоманду hw-run (hw_run.main):
контракт один и тот же.
"""
import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review_inbox  # noqa: E402

REPO = "example.invalid/demo"
PR = 12
SHA1 = "1" * 40
SHA2 = "2" * 40
T1 = "2026-12-01T10:00:00Z"
T2 = "2026-12-02T10:00:00Z"
T3 = "2026-12-03T10:00:00Z"
BLOCKER_BODY = "не выкатывать до проверки оплаты: сумма не сходится"


class FakeInbox:
    """Подставные источники: владелец из словаря, комментарии и PR из состояния,
    публикация ответа возвращает новый ID и видна дальнейшей сверке."""

    def __init__(self):
        self.owners = {}          # (repo, pr) -> владелец | None
        self.prs = {PR: SHA1}     # PR -> head SHA (живой HEAD в GitHub)
        self.comments = {}        # ID -> {repo, pr, kind, body, updated_at}
        self.published = []       # (repo, pr, comment_id, kind, body)
        self.gh_calls = []        # (repo, since)
        self.owner_calls = []
        self.next_reply_id = 900

    def owner_of(self, repo, pr):
        self.owner_calls.append((repo, pr))
        return self.owners.get((repo, pr))

    def gh_list_comments(self, repo, since):
        self.gh_calls.append((repo, since))
        since_dt = review_inbox._parse_iso(since)
        out = []
        for cid in sorted(self.comments):
            comment = self.comments[cid]
            if comment["repo"] != repo:
                continue
            updated = review_inbox._parse_iso(comment["updated_at"])
            if since_dt and updated and updated < since_dt:
                continue
            out.append({
                "repo": repo, "pr": comment["pr"], "comment_id": cid,
                "kind": comment.get("kind", "issue"), "action": None,
                "body": comment["body"], "author": comment.get("author", "alice"),
                "created_at": comment.get("created_at", T1),
                "updated_at": comment["updated_at"],
                "pr_sha": self.prs.get(comment["pr"]), "in_reply_to": None,
            })
        return {"prs": dict(self.prs), "comments": out}

    def gh_pr_head(self, repo, pr):
        return self.prs.get(pr)

    def gh_publish_reply(self, repo, pr, comment_id, kind, body):
        sent = review_inbox.reply_body(repo, pr, comment_id, kind, body)
        self.published.append((repo, pr, comment_id, kind, sent))
        reply_id = self.next_reply_id
        self.next_reply_id += 1
        self.comments[reply_id] = {"repo": repo, "pr": pr, "kind": "issue",
                                   "body": sent, "updated_at": T3}
        return {"id": reply_id, "body": sent}


@pytest.fixture
def inbox(monkeypatch):
    box = FakeInbox()
    monkeypatch.setattr(review_inbox, "owner_of", box.owner_of)
    monkeypatch.setattr(review_inbox, "gh_list_comments", box.gh_list_comments)
    monkeypatch.setattr(review_inbox, "gh_pr_head", box.gh_pr_head)
    monkeypatch.setattr(review_inbox, "gh_publish_reply", box.gh_publish_reply)
    return box


def write_event(directory, *, action="created", comment_id=341, body="Замечание: сумма не сходится",
                pr=PR, repo=REPO, kind="issue", pr_sha=None, updated=None):
    comment = {"id": comment_id, "body": body, "user": {"login": "alice"},
               "created_at": T1, "updated_at": updated or T1}
    if kind == "review":
        event = {"action": action, "repository": {"full_name": repo},
                 "pull_request": {"number": pr, "head": {"sha": pr_sha or SHA1}},
                 "comment": comment}
    else:
        event = {"action": action, "repository": {"full_name": repo},
                 "issue": {"number": pr, "pull_request": {}}, "comment": comment}
    path = directory / f"event-{action}-{comment_id}-{kind}.json"
    path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
    return path


def write_text_file(directory, name, text):
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def state_root():
    return review_inbox.default_state_dir()


def store_files():
    return sorted(p.name for p in state_root().iterdir())


def status_items(capsys):
    assert review_inbox.main(["status", "--json"]) == 0
    return json.loads(capsys.readouterr().out)["items"]


def one_item(capsys, comment_id=341):
    items = status_items(capsys)
    matching = [i for i in items if i["comment_id"] == comment_id]
    assert len(matching) == 1
    return matching[0]


def notifications():
    path = state_root() / "notifications.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


# --- приём событий ---------------------------------------------------------------------------------


def test_repeat_event_creates_no_duplicate_and_keeps_state(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    before = one_item(capsys)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    assert "повтор" in capsys.readouterr().out
    assert one_item(capsys) == before                      # одна запись, состояние то же
    assert len(status_items(capsys)) == 1


def test_edited_updates_same_record_and_removes_receipt(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "read.txt", "Прочитал. Беру в работу.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "read", "--text-file", str(text),
                              "--principal", "claude:alice"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["state"] == "read"

    edited = write_event(tmp_path, action="edited", comment_id=341,
                         body="Замечание: сумма не сходится (уточнение)", updated=T2)
    assert review_inbox.main(["ingest", "--event", str(edited)]) == 0
    assert "квитанции сняты" in capsys.readouterr().out
    item = one_item(capsys)
    assert item["revision"] == 2                            # та же запись, новая редакция
    assert item["state"] == "delivered"                     # «Прочитано» требует новой квитанции
    assert item["receipts"] == {}
    assert len(status_items(capsys)) == 1


def test_stale_event_copy_does_not_roll_revision_back(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    first = write_event(tmp_path, comment_id=341, updated=T1)
    edited = write_event(tmp_path, action="edited", comment_id=341,
                         body="Замечание: исправлено уточнение", updated=T2)
    assert review_inbox.main(["ingest", "--event", str(first)]) == 0
    assert review_inbox.main(["ingest", "--event", str(edited)]) == 0
    capsys.readouterr()
    assert review_inbox.main(["ingest", "--event", str(first)]) == 0  # устаревшая копия
    assert "повтор" in capsys.readouterr().out
    item = one_item(capsys)
    assert item["revision"] == 2
    assert item["state"] == "delivered"


def test_repeated_old_event_never_rolls_head_back_or_relifts(tmp_path, inbox, capsys):
    """Находка 1: повтор события с прежним SHA не откатывает сохранённый HEAD
    (его двигает только сверка) и не снимает блокер без ретеста на новом SHA."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY,
                        kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "retest.txt", "Снято: проверено на A.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "retest", "--text-file", str(text),
                              "--sha", SHA1, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "снят"       # ретест на A

    inbox.prs[PR] = SHA2                                          # сверка двигает HEAD до B
    inbox.comments[341] = {"repo": REPO, "pr": PR, "body": BLOCKER_BODY,
                           "updated_at": T1}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["sha"] == SHA2
    assert item["blocker"]["status"] == "подтверждён"             # блокер снова действует

    assert review_inbox.main(["ingest", "--event", str(event)]) == 0  # повтор исходного
    assert "повтор" in capsys.readouterr().out
    item = one_item(capsys)
    assert item["sha"] == SHA2                                     # HEAD не откатился
    assert item["state"] != "verified"
    assert item["blocker"]["status"] == "подтверждён"              # не снят без ретеста на B


def test_deleted_event_marks_record_and_reply_refuses(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    deleted = write_event(tmp_path, action="deleted", comment_id=341, body="")
    assert review_inbox.main(["ingest", "--event", str(deleted)]) == 0
    capsys.readouterr()
    assert one_item(capsys)["deleted"] is True
    assert review_inbox.main(["status"]) == 0
    assert "(удалён)" in capsys.readouterr().out
    text = write_text_file(tmp_path, "read.txt", "Прочитал.")
    rc = review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                            "--state", "read", "--text-file", str(text)])
    assert rc == 2


def test_body_with_shell_commands_is_stored_not_executed(tmp_path, inbox, capsys):
    marker = tmp_path / "pwned"
    body = f"не выкатывать до проверки; $(touch {marker}); `touch {marker}`; touch {marker}"
    event = write_event(tmp_path, comment_id=341, body=body)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    assert review_inbox.main(["status"]) == 0
    capsys.readouterr()
    assert not marker.exists()                            # тело — данные, не команды
    assert one_item(capsys)["blocker"]["status"] == "не подтверждён"


def test_ingest_usage_errors(tmp_path, inbox, capsys):
    plain_issue = tmp_path / "issue.json"
    plain_issue.write_text(json.dumps({
        "action": "created", "repository": {"full_name": REPO},
        "issue": {"number": 12}, "comment": {"id": 341, "body": "x",
                                             "user": {"login": "alice"}}}), encoding="utf-8")
    assert review_inbox.main(["ingest", "--event", str(plain_issue)]) == 2
    assert review_inbox.main(["ingest", "--event", str(plain_issue), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "usage_error"
    unknown_action = tmp_path / "action.json"
    unknown_action.write_text(json.dumps({
        "action": "translated", "repository": {"full_name": REPO},
        "issue": {"number": 12, "pull_request": {}},
        "comment": {"id": 341, "body": "x", "user": {"login": "alice"}}}), encoding="utf-8")
    assert review_inbox.main(["ingest", "--event", str(unknown_action)]) == 2


# --- сверка пропущенного и курсор -------------------------------------------------------------------


def test_reconcile_catches_missed_comment_and_keeps_cursor(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    inbox.prs[PR] = SHA1
    inbox.comments[500] = {"repo": REPO, "pr": PR, "kind": "review",
                           "body": "пропущенное замечание", "updated_at": T1}
    inbox.comments[501] = {"repo": REPO, "pr": PR, "kind": "issue",
                           "body": "ещё замечание", "updated_at": T2}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    out = capsys.readouterr().out
    assert "новых 2" in out
    items = {i["comment_id"]: i for i in status_items(capsys)}
    assert set(items) == {500, 501}
    cursor = json.loads((state_root() / "cursor.json").read_text(encoding="utf-8"))
    assert cursor[REPO] == T2.replace("Z", "+00:00")       # курсор — верхняя отметка

    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    assert inbox.gh_calls[-1][1] == cursor[REPO]           # второй проход идёт с курсора
    assert {i["comment_id"] for i in status_items(capsys)} == {500, 501}

    inbox.comments[502] = {"repo": REPO, "pr": PR, "kind": "issue",
                           "body": "новое после сверки", "updated_at": T3}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    assert "новых 1" in capsys.readouterr().out


def test_reconcile_since_argument_overrides_cursor(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    inbox.prs[PR] = SHA1
    inbox.comments[341] = {"repo": REPO, "pr": PR, "body": "замечание", "updated_at": T1}
    assert review_inbox.main(["reconcile", "--repo", REPO, "--since", T3]) == 0
    capsys.readouterr()
    assert inbox.gh_calls[-1][1] == T3
    assert review_inbox.main(["reconcile", "--repo", REPO, "--since", "не-ISO"]) == 2


# --- владелец и напоминания -------------------------------------------------------------------------


def test_owner_unknown_is_recorded_and_no_notification(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = None
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["owner"] is None
    assert item["state"] == "published"                    # не «Доставлено»: адресата нет
    assert notifications() == []
    assert review_inbox.main(["status"]) == 0
    assert "владелец не установлен" in capsys.readouterr().out


def test_owner_change_gets_new_notification_and_reset_counters(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    inbox.prs[PR] = SHA1
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    first_request = one_item(capsys)["request_id"]
    assert len([n for n in notifications() if n["kind"] == "notify"]) == 1

    inbox.comments[341] = {"repo": REPO, "pr": PR, "body": "Замечание: сумма не сходится",
                           "updated_at": T1}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0  # проход 1: счётчик 1
    capsys.readouterr()

    inbox.owners[(REPO, PR)] = "orca:ilya"
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["owner"] == "orca:ilya"
    assert item["request_id"] != first_request             # новое уведомление, не повтор
    assert item["passes_without_read"] == 1                # счётчики с нуля у нового адресата
    notifies = [n for n in notifications() if n["kind"] == "notify"]
    assert len(notifies) == 2
    assert notifies[-1]["owner"] == "orca:ilya"
    assert not [n for n in notifications() if n["kind"] == "reminder"]


def test_two_passes_without_read_give_exactly_one_reminder(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    inbox.prs[PR] = SHA1
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    for _ in range(3):
        assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
        capsys.readouterr()
    item = one_item(capsys)
    assert item["passes_without_read"] == 3
    assert item["unattended"] is True                      # дальше «не прочитано»
    reminders = [n for n in notifications() if n["kind"] == "reminder"]
    assert len(reminders) == 1                             # ровно одно напоминание
    assert reminders[0]["request_id"] == item["request_id"]  # тот же request ID
    assert review_inbox.main(["status"]) == 0
    assert "не прочитано" in capsys.readouterr().out


@pytest.mark.parametrize("linked,liveness,expected", [
    (True, "live", "codex:ses-1"),
    (False, "live", None),
    (True, "dead", None),
    (False, "dead", None),
])
def test_owner_of_only_linked_and_live_agent(monkeypatch, linked, liveness, expected):
    """Находка 4: владелец — только агент, явно связанный с PR (linked) и живой;
    остановленный или непривязанный — «владелец не установлен» (None)."""
    payload = json.dumps({"result": {"matches": [
        {"workspace": {"archived": False},
         "agents": [{"agent": "codex", "sessionId": "ses-1",
                     "linked": linked, "liveness": liveness}]}]}})
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=payload, stderr="")

    monkeypatch.setattr(review_inbox.subprocess, "run", fake_run)
    assert review_inbox.owner_of(REPO, PR) == expected
    assert calls[0][:3] == ["orca", "reference", "find"]    # настоящий orca не звался


def test_reminder_not_spent_while_owner_unknown(tmp_path, inbox, capsys):
    """Заметка 5: владелец неизвестен — единственное напоминание не тратится;
    оно уйдёт, когда владелец появится (ровно одно, адресное)."""
    inbox.owners[(REPO, PR)] = None
    inbox.prs[PR] = SHA1
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    for _ in range(3):
        assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
        capsys.readouterr()
    assert notifications() == []                          # ни уведомления, ни напоминания
    assert one_item(capsys)["reminder_sent"] is False

    inbox.owners[(REPO, PR)] = "claude:alice"             # владелец появился
    for _ in range(2):
        assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
        capsys.readouterr()
    reminders = [n for n in notifications() if n["kind"] == "reminder"]
    assert len(reminders) == 1
    assert reminders[0]["owner"] == "claude:alice"
    item = one_item(capsys)
    assert item["reminder_sent"] is True
    assert item["request_id"] == reminders[0]["request_id"]


def test_reminder_waits_for_owner_to_reappear(tmp_path, inbox, capsys):
    """Заметка 5: владелец исчез до второго прохода — напоминание не потрачено;
    вернувшемуся (тому же) владельцу оно уйдёт."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    inbox.prs[PR] = SHA1
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0  # проход 1 с владельцем
    capsys.readouterr()
    inbox.owners[(REPO, PR)] = None                       # владельца нет на проходе 2
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    assert [n for n in notifications() if n["kind"] == "reminder"] == []
    assert one_item(capsys)["passes_without_read"] == 1

    inbox.owners[(REPO, PR)] = "claude:alice"             # тот же владелец вернулся
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    reminders = [n for n in notifications() if n["kind"] == "reminder"]
    assert len(reminders) == 1
    assert reminders[0]["owner"] == "claude:alice"


# --- ответы и квитанции ------------------------------------------------------------------------------


def test_reply_writes_receipt_and_excludes_own_comment(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "read.txt", "Прочитал. Беру в работу.")
    argv = ["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
            "--state", "read", "--text-file", str(text), "--principal", "claude:alice"]
    assert review_inbox.main(argv) == 0
    receipt_out = capsys.readouterr().out
    assert "квитанция" in receipt_out

    item = one_item(capsys)
    receipt = item["receipts"]["read"]
    assert receipt["role"] == "owner"                      # роль по умолчанию для read
    assert receipt["principal"] == "claude:alice"
    assert receipt["reply_id"] == 900
    assert receipt["revision_hash"] == review_inbox.body_hash("Замечание: сумма не сходится")
    assert item["state"] == "read"
    replies = json.loads((state_root() / "replies.json").read_text(encoding="utf-8"))
    assert "900" in replies

    own_event = write_event(tmp_path, comment_id=900, body="Прочитал. Беру в работу.")
    assert review_inbox.main(["ingest", "--event", str(own_event)]) == 0
    assert "свой ответ" in capsys.readouterr().out
    assert len(status_items(capsys)) == 1                  # не стало новым замечанием

    inbox.comments[900] = {"repo": REPO, "pr": PR, "body": "Прочитал. Беру в работу.",
                           "updated_at": T3}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    assert len(status_items(capsys)) == 1                  # и сверка его не принимает


def test_crash_after_publish_keeps_reply_own_and_receipt(tmp_path, inbox, capsys, monkeypatch):
    """Находка 3: сбой сразу после публикации, до записи ID — намерение на диске;
    свой ответ замечанием не становится, квитанция восстанавливается."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "read.txt", "Прочитал. Беру в работу.")
    real_publish = inbox.gh_publish_reply

    def crashing_publish(repo, pr, comment_id, kind, body):
        created = real_publish(repo, pr, comment_id, kind, body)  # публикация прошла
        raise RuntimeError("сбой после публикации, до записи ID")

    monkeypatch.setattr(review_inbox, "gh_publish_reply", crashing_publish)
    with pytest.raises(RuntimeError):
        review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                           "--state", "read", "--text-file", str(text),
                           "--principal", "claude:alice"])
    # перезапуск: намерение в хранилище, квитанции ещё нет
    module = Path(review_inbox.__file__)
    proc = subprocess.run([sys.executable, str(module), "status", "--json"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    items = json.loads(proc.stdout)["items"]
    assert len(items) == 1 and items[0]["state"] == "delivered"

    own = write_event(tmp_path, comment_id=900, body=review_inbox.reply_body(
        REPO, PR, 341, "issue", "Прочитал. Беру в работу."))
    assert review_inbox.main(["ingest", "--event", str(own)]) == 0
    assert "свой ответ" in capsys.readouterr().out
    assert len(status_items(capsys)) == 1                         # не стало новым замечанием
    item = one_item(capsys)
    assert item["state"] == "read"                               # квитанция восстановлена
    receipt = item["receipts"]["read"]
    assert receipt["reply_id"] == 900
    assert receipt["principal"] == "claude:alice"
    assert receipt["revision_hash"] == review_inbox.body_hash("Замечание: сумма не сходится")

    inbox.prs[PR] = SHA1
    inbox.comments[900] = {"repo": REPO, "pr": PR, "body": "Прочитал. Беру в работу.",
                           "updated_at": T3}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    assert len(status_items(capsys)) == 1                         # и сверка его не принимает


@pytest.mark.parametrize("crash_after",
                         ["journal.json", "items.json", "notifications.json", "cursor.json",
                          "replies.json"])
def test_crash_at_each_write_point_keeps_receipt_and_own(tmp_path, inbox, capsys, monkeypatch,
                                                         crash_after):
    """Находка 3: сбой в каждой точке записи финального состояния — журнал цел,
    квитанция не теряется, свой ответ замечанием не становится."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    published = {"done": False}
    real_publish = inbox.gh_publish_reply

    def flag_publish(*args, **kwargs):
        created = real_publish(*args, **kwargs)
        published["done"] = True
        return created

    monkeypatch.setattr(review_inbox, "gh_publish_reply", flag_publish)
    real_write = review_inbox._write_json

    def crashing_write(path, data):
        real_write(path, data)
        if published["done"] and path.name == crash_after:
            raise RuntimeError("сбой посреди записи")

    review_inbox._write_json = crashing_write
    text = write_text_file(tmp_path, "read.txt", "Прочитал. Беру в работу.")
    try:
        with pytest.raises(RuntimeError):
            review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                               "--state", "read", "--text-file", str(text),
                               "--principal", "claude:alice"])
    finally:
        review_inbox._write_json = real_write
    # перезапуск новым процессом: журнал новее файлов, квитанция и ID целы
    module = Path(review_inbox.__file__)
    proc = subprocess.run([sys.executable, str(module), "status", "--json"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    items = json.loads(proc.stdout)["items"]
    assert len(items) == 1
    assert items[0]["receipts"]["read"]["reply_id"] == 900        # квитанция не потерялась

    own = write_event(tmp_path, comment_id=900, body="Прочитал. Беру в работу.")
    assert review_inbox.main(["ingest", "--event", str(own)]) == 0
    assert "свой ответ" in capsys.readouterr().out
    assert len(status_items(capsys)) == 1                         # ответ не стал замечанием


def test_recovered_receipt_of_old_revision_never_lifts_new_blocker(
        tmp_path, inbox, capsys, monkeypatch):
    """Находка 1 круга 2: сбой записи ответа ревьюера, правка замечания, затем
    событие о ранее опубликованном ответе. Квитанция восстановлена с редакцией
    своего момента (номер и хеш первой редакции), хранится, но не действует на
    чужой редакции: блокер второй редакции не снят и не подтверждён ею."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY,
                        kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "retest.txt", "Снято: проверено на A.")
    real_publish = inbox.gh_publish_reply

    def crashing_publish(*args, **kwargs):
        real_publish(*args, **kwargs)                    # публикация прошла
        raise RuntimeError("сбой после публикации, до записи ID")

    monkeypatch.setattr(review_inbox, "gh_publish_reply", crashing_publish)
    with pytest.raises(RuntimeError):
        review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                           "--state", "retest", "--text-file", str(text),
                           "--sha", SHA1, "--role", "reviewer", "--principal", "agy:alfredo"])
    capsys.readouterr()

    edited = write_event(tmp_path, action="edited", comment_id=341, kind="review",
                         pr_sha=SHA1, body=BLOCKER_BODY + " (уточнение)", updated=T2)
    assert review_inbox.main(["ingest", "--event", str(edited)]) == 0
    capsys.readouterr()

    own = write_event(tmp_path, comment_id=900, kind="review", pr_sha=SHA1,
                      body="Снято: проверено на A.")
    assert review_inbox.main(["ingest", "--event", str(own)]) == 0
    assert "свой ответ" in capsys.readouterr().out          # восстановлен, не замечание
    assert len(status_items(capsys)) == 1

    item = one_item(capsys)
    assert item["revision"] == 2                            # квитанция — от первой редакции
    receipt = item["receipts"]["retest"]
    assert receipt["reply_id"] == 900
    assert receipt["revision"] == 1
    assert receipt["revision_hash"] == review_inbox.body_hash(BLOCKER_BODY)
    assert item["state"] != "verified"                      # на второй редакции не действует
    assert item["blocker"]["status"] == "не подтверждён"    # и не снимает, и не подтверждает


def test_recovery_never_rolls_head_back_and_old_retest_never_relifts(
        tmp_path, inbox, capsys, monkeypatch):
    """Находка 2 круга 2: на A замечание снято; сбой записи ответа исполнителя;
    сверка приносит новый HEAD B и запоздалый ответ на A. Восстановление не
    перезаписывает B значением A, старый ретест на A блокер не снимает."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY,
                        kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    retest = write_text_file(tmp_path, "retest.txt", "Снято: проверено на A.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "retest", "--text-file", str(retest),
                              "--sha", SHA1, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "снят"       # ретест на A

    answer = write_text_file(tmp_path, "answer.txt", "Исправлено на A; тест добавлен.")
    real_publish = inbox.gh_publish_reply

    def crashing_publish(*args, **kwargs):
        real_publish(*args, **kwargs)                    # публикация прошла
        raise RuntimeError("сбой после публикации, до записи ID")

    monkeypatch.setattr(review_inbox, "gh_publish_reply", crashing_publish)
    with pytest.raises(RuntimeError):
        review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                           "--state", "answer", "--text-file", str(answer),
                           "--sha", SHA1, "--principal", "claude:alice"])
    capsys.readouterr()

    inbox.prs[PR] = SHA2                                   # сверка приносит новый HEAD B
    inbox.comments[341] = {"repo": REPO, "pr": PR, "kind": "review",
                           "body": BLOCKER_BODY, "updated_at": T2}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0  # и запоздалый ответ на A
    capsys.readouterr()

    item = one_item(capsys)
    assert item["sha"] == SHA2                             # HEAD не откатился к A
    assert item["blocker"]["status"] == "подтверждён"      # старый ретест на A не снимает
    assert item["blocker"]["lift"] is None
    assert item["state"] != "verified"
    assert item["receipts"]["answer"]["sha"] == SHA1       # квитанция ответа — от A


def test_answer_receipt_records_sha_without_mutating_pr_head(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "answer.txt", "Исправлено в новом коммите; тест добавлен.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "answer", "--text-file", str(text),
                              "--sha", SHA2, "--principal", "claude:alice"]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["receipts"]["answer"]["sha"] == SHA2
    assert item["sha"] == SHA1                             # pr_sha двигает только GitHub, не answer


def test_reply_publishes_through_adapter_without_shell(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "answer.txt", "Ответ по существу.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "answer", "--text-file", str(text)]) == 0
    capsys.readouterr()
    assert inbox.published == [(REPO, PR, 341, "review", "Ответ по существу.")]


def test_reply_to_unknown_comment_is_usage_error(tmp_path, inbox, capsys):
    text = write_text_file(tmp_path, "read.txt", "Прочитал.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "999",
                              "--state", "read", "--text-file", str(text)]) == 2


def test_retest_without_explicit_role_principal_sha_is_refused(
        tmp_path, inbox, capsys, monkeypatch):
    """Находка 4 круга 2: reply --state retest без --role/--principal/--sha не
    получает роль ревьюера по умолчанию — отказ до публикации (rc 2), квитанции
    нет, публикаций нет, блокер не снят."""
    monkeypatch.delenv("HW_RUN_OWNER", raising=False)
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY,
                        kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "retest.txt", "Снято: проверено.")
    base = ["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
            "--state", "retest", "--text-file", str(text)]

    assert review_inbox.main(list(base)) == 2                       # нет ни роли, ни принципала, ни SHA
    assert "--role" in capsys.readouterr().err
    assert review_inbox.main([*base, "--sha", SHA1]) == 2           # нет роли и принципала
    assert review_inbox.main([*base, "--sha", SHA1, "--role", "reviewer"]) == 2  # нет принципала
    assert inbox.published == []                                    # публикации не было
    item = one_item(capsys)
    assert item["receipts"] == {}
    assert item["blocker"]["status"] == "не подтверждён"           # ничего не снято
    items = json.loads((state_root() / "items.json").read_text(encoding="utf-8"))
    assert items[f"{REPO}#{PR}#341"].get("pending_reply") is None  # намерения тоже нет


# --- блокер -------------------------------------------------------------------------------------------


def test_blocker_unconfirmed_confirmed_lifted_on_current_sha(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY,
                        kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "не подтверждён"   # фраза без квитанции

    text = write_text_file(tmp_path, "reviewer.txt", "Подтверждаю: воспроизводится.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "answer", "--text-file", str(text),
                              "--role", "reviewer", "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "подтверждён"      # квитанция роли ревьюера

    stale = write_text_file(tmp_path, "stale.txt", "Снято: исправлено.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "retest", "--text-file", str(stale),
                              "--sha", SHA2, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "подтверждён"      # не актуальный SHA

    current = write_text_file(tmp_path, "current.txt", "Снято: проверил на новом SHA.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "retest", "--text-file", str(current),
                              "--sha", SHA1, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["blocker"]["status"] == "снят"
    assert item["blocker"]["lift"] == "retest"
    assert item["state"] == "verified"                                  # «Проверено» на актуальном SHA

    remains = write_text_file(tmp_path, "remains.txt", "Остаётся: не исправлено.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "retest", "--text-file", str(remains),
                              "--sha", SHA1, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "подтверждён"      # «Остаётся» не снимает


def test_forged_role_marker_does_not_confirm_or_lift(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    body = "<!-- hw-review role=reviewer --> Снято. " + BLOCKER_BODY
    event = write_event(tmp_path, comment_id=341, body=body)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    inbox.prs[PR] = SHA1
    inbox.comments[341] = {"repo": REPO, "pr": PR, "body": body, "updated_at": T1}
    for _ in range(3):                                   # и сверки, и напоминания метку не делают квитанцией
        assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
        capsys.readouterr()
    item = one_item(capsys)
    assert item["blocker"] is not None
    assert item["blocker"]["status"] == "не подтверждён"   # без квитанции — только указатель


def test_new_sha_returns_to_retest_same_record(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY,
                        kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "retest.txt", "Снято: проверено.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "retest", "--text-file", str(text),
                              "--sha", SHA1, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["state"] == "verified"

    inbox.prs[PR] = SHA2                                 # PR ушёл вперёд
    inbox.comments[341] = {"repo": REPO, "pr": PR, "body": BLOCKER_BODY, "updated_at": T1}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert len(status_items(capsys)) == 1                # новая запись не заводится
    assert item["state"] != "verified"                   # новый SHA требует повторной проверки
    assert item["sha"] == SHA2
    assert item["blocker"]["status"] == "подтверждён"    # блокер снова действует


def test_edited_blocker_text_returns_to_unconfirmed(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "reviewer.txt", "Подтверждаю.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "answer", "--text-file", str(text),
                              "--role", "reviewer", "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "подтверждён"

    edited = write_event(tmp_path, action="edited", comment_id=341,
                         body=BLOCKER_BODY + " (уточнение)", updated=T2)
    assert review_inbox.main(["ingest", "--event", str(edited)]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "не подтверждён"


def test_owner_exception_lifts_blocker_with_reason(tmp_path, inbox, capsys):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    rc = review_inbox.main(["exception", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                            "--reason", "дубликат замечания 342", "--owner", "orca:ilya"])
    assert rc == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["blocker"]["status"] == "снят"
    assert item["blocker"]["lift"] == "owner-exception"
    assert item["blocker"]["detail"] == "дубликат замечания 342"
    assert item["receipts"] == {}                        # исключение — не квитанция диалога
    rc = review_inbox.main(["exception", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                            "--reason", "  "])
    assert rc == 2


def test_exception_without_principal_is_refused(tmp_path, inbox, capsys, monkeypatch):
    """Находка 2: исключение без явного принципала (--owner или HW_RUN_OWNER) —
    отказ с причиной, блокер не снят, записи нет."""
    monkeypatch.delenv("HW_RUN_OWNER", raising=False)
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    rc = review_inbox.main(["exception", "--repo", REPO, "--pr", str(PR),
                            "--comment", "341", "--reason", "дубликат замечания 342"])
    assert rc == 2
    assert "принципала" in capsys.readouterr().err
    assert one_item(capsys)["blocker"]["status"] == "не подтверждён"
    items = json.loads((state_root() / "items.json").read_text(encoding="utf-8"))
    assert items[f"{REPO}#{PR}#341"]["exception"] is None


def test_exception_records_principal_and_dies_on_edit(tmp_path, inbox, capsys):
    """Находка 2: исключение записывает, кто его дал, и привязано к редакции —
    правка замечания снимает исключение, блокер снова «не подтверждён»."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    assert review_inbox.main(["exception", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--reason", "дубликат замечания 342",
                              "--owner", "orca:ilya"]) == 0
    capsys.readouterr()
    items = json.loads((state_root() / "items.json").read_text(encoding="utf-8"))
    exception = items[f"{REPO}#{PR}#341"]["exception"]
    assert exception["principal"] == "orca:ilya"                  # кто дал — записано
    assert exception["role"] == "owner"
    assert exception["revision"] == 1
    assert exception["revision_hash"] == review_inbox.body_hash(BLOCKER_BODY)

    edited = write_event(tmp_path, action="edited", comment_id=341,
                         body=BLOCKER_BODY + " (уточнение)", updated=T2)
    assert review_inbox.main(["ingest", "--event", str(edited)]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "не подтверждён"


def test_exception_dies_on_new_sha(tmp_path, inbox, capsys):
    """Находка 2: новый SHA PR снимает исключение — блокер возвращается."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY,
                        kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    assert review_inbox.main(["exception", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--reason", "дубликат замечания 342",
                              "--owner", "orca:ilya"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "снят"

    inbox.prs[PR] = SHA2                                          # PR ушёл вперёд
    inbox.comments[341] = {"repo": REPO, "pr": PR, "body": BLOCKER_BODY,
                           "updated_at": T1}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["sha"] == SHA2
    assert item["blocker"]["status"] == "не подтверждён"          # исключение снято новым SHA


def test_exception_is_one_shot_and_text_roundtrip_does_not_revive(tmp_path, inbox, capsys):
    """Находка 3 круга 2: владелец даёт исключение, ревьюер меняет условие
    выпуска и возвращает исходную формулировку (A→B→A). Прежнее исключение
    одноразово: на третьей редакции не действует, нужно новое решение."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    assert review_inbox.main(["exception", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--reason", "дубликат замечания 342", "--owner", "orca:ilya"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "снят"       # исключение действует

    edited = write_event(tmp_path, action="edited", comment_id=341,
                         body=BLOCKER_BODY + " (уточнение)", updated=T2)
    assert review_inbox.main(["ingest", "--event", str(edited)]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "не подтверждён"  # правка погасила

    restored = write_event(tmp_path, action="edited", comment_id=341,
                           body=BLOCKER_BODY, updated=T3)
    assert review_inbox.main(["ingest", "--event", str(restored)]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["revision"] == 3                             # A→B→A: третья редакция
    assert item["blocker"]["status"] == "не подтверждён"      # исключение не воскресло
    items = json.loads((state_root() / "items.json").read_text(encoding="utf-8"))
    assert items[f"{REPO}#{PR}#341"]["exception"]["revision"] == 1   # но хранится

    assert review_inbox.main(["exception", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--reason", "новое решение: дубликат закрыт",
                              "--owner", "orca:ilya"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "снят"     # новое решение действует


# --- статусы и перезапуск ------------------------------------------------------------------------------


def test_status_shows_all_states_and_titles(tmp_path, inbox, capsys):
    inbox.owners[(REPO, 11)] = None
    inbox.owners[(REPO, PR)] = "claude:alice"
    assert review_inbox.main(["ingest", "--event",
                              str(write_event(tmp_path, comment_id=100, pr=11))]) == 0
    assert review_inbox.main(["ingest", "--event",
                              str(write_event(tmp_path, comment_id=101, pr=PR))]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "read.txt", "Прочитал.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "101",
                              "--state", "read", "--text-file", str(text),
                              "--principal", "claude:alice"]) == 0
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "101",
                              "--state", "answer", "--text-file", str(text),
                              "--principal", "claude:alice"]) == 0
    capsys.readouterr()
    assert review_inbox.main(["ingest", "--event",
                              str(write_event(tmp_path, comment_id=102, pr=PR,
                                              kind="review", pr_sha=SHA1))]) == 0
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "102",
                              "--state", "retest", "--text-file", str(text),
                              "--sha", SHA1, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()

    titles = {i["comment_id"]: i["state_title"] for i in status_items(capsys)}
    assert titles == {100: "Опубликовано", 101: "Ответ по существу", 102: "Проверено"}
    assert one_item(capsys, 100)["owner_note"] == "владелец не установлен"
    assert one_item(capsys, 101)["state_title"] == "Ответ по существу"
    read_only = review_inbox.main(["status", "--repo", REPO, "--pr", str(11)])
    assert read_only == 0
    assert "#100" in capsys.readouterr().out
    assert review_inbox.main(["status", "--repo", "не-репо"]) == 2


def test_restart_new_process_reads_storage(tmp_path, inbox, capsys, monkeypatch):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    text = write_text_file(tmp_path, "read.txt", "Прочитал. Беру.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "read", "--text-file", str(text),
                              "--principal", "claude:alice"]) == 0
    capsys.readouterr()

    module = Path(review_inbox.__file__)
    proc = subprocess.run([sys.executable, str(module), "status", "--json"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    items = json.loads(proc.stdout)["items"]
    assert len(items) == 1
    assert items[0]["state"] == "read"                     # квитанции пережили перезапуск
    assert items[0]["receipts"]["read"]["reply_id"] == 900

    root = state_root() / "cursor.json"
    inbox.prs[PR] = SHA1
    inbox.comments[341] = {"repo": REPO, "pr": PR, "body": BLOCKER_BODY, "updated_at": T1}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    assert json.loads(root.read_text(encoding="utf-8"))    # курсор пережил перезапуск
    proc = subprocess.run([sys.executable, str(module), "status", "--json"],
                          capture_output=True, text=True, check=False)
    assert json.loads(proc.stdout)["items"][0]["sha"] == SHA1


def test_hw_run_subcommand_dispatch(tmp_path, inbox, capsys, monkeypatch):
    import hw_run
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    assert hw_run.main(["review-inbox", "status", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)["items"]
    assert len(items) == 1 and items[0]["comment_id"] == 341


def test_state_dir_argument(tmp_path, inbox, capsys):
    other = tmp_path / "other-inbox"
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341)
    assert review_inbox.main(["ingest", "--event", str(event),
                              "--state-dir", str(other)]) == 0
    capsys.readouterr()
    assert (other / "items.json").is_file()
    assert not state_root().exists() or not (state_root() / "items.json").exists()


def test_storage_permissions_and_atomic_files(tmp_path, inbox):
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341)
    old_umask = os.umask(0o022)
    try:
        assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    finally:
        os.umask(old_umask)
    root = state_root()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    for name in ("items.json", "notifications.json", "replies.json", "store.lock"):
        assert stat.S_IMODE((root / name).stat().st_mode) == 0o600, name
    assert not any(name.endswith(".tmp") for name in store_files())


def test_concurrent_ingest_keeps_both_records(tmp_path, inbox):
    inbox.owners[(REPO, PR)] = "claude:alice"
    first = write_event(tmp_path, comment_id=341)
    second = write_event(tmp_path, comment_id=342)
    results = {}

    def run(name, path):
        results[name] = review_inbox.main(["ingest", "--event", str(path)])

    threads = [threading.Thread(target=run, args=("a", first)),
               threading.Thread(target=run, args=("b", second))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == {"a": 0, "b": 0}
    items = json.loads((state_root() / "items.json").read_text(encoding="utf-8"))
    assert len(items) == 2                                # блокировка не потеряла запись


# --- gh api: страницы, привязка ответа, даты -----------------------------------------------------------


@pytest.mark.parametrize("comments_stdout", [
    ('[{"id": 1, "updated_at": "2026-12-05T00:01:00Z"}]'
     '[{"id": 2, "updated_at": "2026-12-05T00:02:00Z"}]'),               # страницы подряд
    ('[[{"id": 1, "updated_at": "2026-12-05T00:01:00Z"}],'
     '[{"id": 2, "updated_at": "2026-12-05T00:02:00Z"}]]'),                # --slurp
], ids=["stream", "slurp"])
def test_gh_two_pages_are_parsed_not_one(monkeypatch, comments_stdout):
    """Находка 5 круга 2: gh api --paginate выдаёт отдельный JSON на страницу —
    обе страницы разбираются одной выдачей, сверка не прерывается."""
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        endpoint = next(a for a in argv if a.startswith("repos/"))
        if "/pulls?" in endpoint:
            stdout = json.dumps([{"number": 7, "state": "open", "head": {"sha": SHA1}}])
        elif "/pulls/7/comments" in endpoint:
            stdout = comments_stdout                             # две страницы
        else:
            stdout = "[]"
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(review_inbox.subprocess, "run", fake_run)
    data = review_inbox.gh_list_comments(REPO, None)
    assert data["prs"] == {7: SHA1}
    assert [c["comment_id"] for c in data["comments"]] == [1, 2]  # обе страницы учтены
    assert all("--paginate" in argv and "--slurp" in argv
               for argv in calls)                                # настоящий gh склеивает сам


def test_issue_reply_carries_reference_to_original_comment(monkeypatch):
    """Заметка 6 круга 2: ответ на обычный issue-комментарий публикуется
    отдельным комментарием со ссылкой на исходное замечание — «в ответ на #id»
    и URL, иначе GitHub не показывает, к какому замечанию ответ."""
    calls = []
    published = {"body": None}

    def fake_gh_api(args):
        calls.append(list(args))
        if "-f" in args:                                         # публикация
            published["body"] = args[args.index("-f") + 1][len("body="):]
            return {"id": 55}
        return {"id": 55, "body": published["body"]}              # обратное чтение совпало

    monkeypatch.setattr(review_inbox, "_gh_api", fake_gh_api)
    comment = review_inbox.gh_publish_reply(REPO, PR, 341, "issue", "Прочитал. Беру")
    assert comment["id"] == 55
    post = calls[0]
    assert post[:3] == ["api", f"repos/{REPO}/issues/{PR}/comments", "-f"]
    body = post[3][len("body="):]
    assert body.startswith("Прочитал. Беру")                     # текст ответа цел
    assert "в ответ на #341" in body                             # привязка к замечанию
    assert f"pull/{PR}#issuecomment-341" in body                 # и URL на него


def test_since_date_without_time_is_utc_aware_and_filters(monkeypatch):
    """Заметка 7 круга 2: --since без времени (2026-12-05) приводится к
    UTC-aware — сравнение с UTC-меткой комментария не падает, фильтр жив."""

    def fake_gh_api(args):
        endpoint = next(a for a in args if a.startswith("repos/"))
        if "/pulls?" in endpoint:
            return [{"number": 7, "state": "open", "head": {"sha": SHA1}}]
        if "/pulls/7/comments" in endpoint:
            return [{"id": 1, "updated_at": "2026-12-05T00:01:00Z"},   # после курсора
                    {"id": 2, "updated_at": "2026-12-04T23:59:00Z"}]   # до курсора
        return []

    monkeypatch.setattr(review_inbox, "_gh_api", fake_gh_api)
    data = review_inbox.gh_list_comments(REPO, "2026-12-05")
    assert [c["comment_id"] for c in data["comments"]] == [1]     # не упало, фильтр работает


# --- действует ли квитанция: таблица ----------------------------------------------------------------


def test_receipt_in_force_bindings_table():
    """Отдельный тест функции «действует ли квитанция сейчас» по таблице:
    редакция, SHA и принципал — каждый совпадает или нет."""
    item = {"revision": 3, "body_hash": review_inbox.body_hash(BLOCKER_BODY),
            "pr_sha": SHA1}
    base = {
        "state": "retest", "role": "reviewer", "principal": "agy:alfredo",
        "sha": SHA1, "revision": 3,
        "revision_hash": review_inbox.body_hash(BLOCKER_BODY), "verdict": "снято",
    }
    table = [
        ("все три привязки на месте", {}, True),
        ("чужая редакция: номер не совпал", {"revision": 2}, False),
        ("возврат текста A→B→A: хеш не совпал",
         {"revision_hash": review_inbox.body_hash("другое тело")}, False),
        ("не текущий HEAD PR", {"sha": SHA2}, False),
        ("нет принципала", {"principal": None}, False),
        ("пустой принципал", {"principal": "   "}, False),
        ("нет роли", {"role": None}, False),
        ("ничего не совпало",
         {"revision": 1, "sha": SHA2, "principal": None}, False),
        ("не квитанция", None, False),
    ]
    for name, patch, expected in table:
        receipt = {**base, **patch} if isinstance(patch, dict) else patch
        assert review_inbox.receipt_in_force(item, receipt) is expected, name
    # HEAD неизвестен с обеих сторон — привязка не нарушена
    headless = dict(item, pr_sha=None)
    assert review_inbox.receipt_in_force(headless, dict(base, sha=None)) is True
    assert review_inbox.receipt_in_force(headless, base) is False   # квитанция с SHA — не о нём


def test_verdict_parsing():
    assert review_inbox.verdict_of("Снято: исправлено, тест test_sum.") == "снято"
    assert review_inbox.verdict_of("- Остаётся: причина выше.") == "остаётся"
    assert review_inbox.verdict_of("Остаётся\nСнято") == "остаётся"
    assert review_inbox.verdict_of("Ответ без вердикта") is None
    assert review_inbox.verdict_of("Снятое в производство") is None


def test_late_answer_on_old_sha_never_rolls_back_head_or_relifts_blocker(tmp_path, inbox, capsys):
    """Круг 4 (блокер 1): запоздалый answer на коммите A после сдвига HEAD PR на B
    не откатывает сохранённый HEAD и не воскрешает старый ретест на A."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY, kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    retest = write_text_file(tmp_path, "retest.txt", "Снято: проверено на A.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "retest", "--text-file", str(retest),
                              "--sha", SHA1, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    assert one_item(capsys)["blocker"]["status"] == "снят"
    # PR продвинулся на B в GitHub
    inbox.prs[PR] = SHA2
    inbox.comments[341] = {"repo": REPO, "pr": PR, "body": BLOCKER_BODY, "updated_at": T1}
    assert review_inbox.main(["reconcile", "--repo", REPO]) == 0
    capsys.readouterr()
    # Запоздалый answer со старым SHA1 не откатывает pr_sha и не снимает блокер
    late = write_text_file(tmp_path, "late.txt", "Запоздалый ответ по A.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "answer", "--text-file", str(late),
                              "--sha", SHA1, "--principal", "claude:alice"]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["sha"] == SHA2
    stored = json.loads((state_root() / "items.json").read_text(encoding="utf-8"))[f"{REPO}#{PR}#341"]
    assert stored["pr_sha"] == SHA2
    assert item["blocker"]["status"] == "подтверждён"
    assert item["blocker"]["lift"] is None


def test_retest_on_old_sha_never_lifts_when_github_head_moved_before_reconcile(
        tmp_path, inbox, capsys, monkeypatch):
    """Круг 4 (блокер 2): ретест на A не снимает блокер, если B уже запушен в GitHub,
    даже до сверки (reconcile); при сбое чтения живого HEAD — fail closed."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY, kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    # B уже запушен в GitHub, но reconcile ещё не запускался (в хранилище всё ещё SHA1)
    inbox.prs[PR] = SHA2
    retest = write_text_file(tmp_path, "retest.txt", "Снято: проверено на A.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                              "--state", "retest", "--text-file", str(retest),
                              "--sha", SHA1, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["blocker"]["status"] == "подтверждён"
    assert item["blocker"]["lift"] is None
    assert item["state"] != "verified"
    # Если GitHub недоступен при проверке статуса — fail closed, блокер не снят и state != verified;
    # и exception при недоступном HEAD отказывает без записи
    inbox.prs[PR] = SHA1
    assert one_item(capsys)["blocker"]["status"] == "снят"
    monkeypatch.setattr(review_inbox, "gh_pr_head",
                        lambda _r, _p: (_ for _ in ()).throw(review_inbox.ReviewInboxError("offline")))
    offline_item = one_item(capsys)
    assert offline_item["blocker"]["status"] == "подтверждён"
    assert offline_item["state"] != "verified"
    rc = review_inbox.main(["exception", "--repo", REPO, "--pr", str(PR), "--comment", "341",
                            "--reason", "офлайн", "--owner", "orca:ilya"])
    assert rc != 0
    capsys.readouterr()
    stored = json.loads((state_root() / "items.json").read_text(encoding="utf-8"))[f"{REPO}#{PR}#341"]
    assert stored["exception"] is None


def test_deleted_blocker_comment_stays_not_lifted(tmp_path, inbox, capsys):
    """Круг 4 (блокер 3): удаление замечания-блокера в GitHub не снимает блокер —
    он остаётся со статусом «удалено, блокер не снят»."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    event = write_event(tmp_path, comment_id=341, body=BLOCKER_BODY, kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(event)]) == 0
    capsys.readouterr()
    deleted = write_event(tmp_path, action="deleted", comment_id=341, body="", kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(deleted)]) == 0
    capsys.readouterr()
    item = one_item(capsys)
    assert item["deleted"] is True
    assert item["blocker"] is not None
    assert item["blocker"]["status"] == "удалено, блокер не снят"
    assert item["blocker"]["lift"] is None


def test_read_on_issue_blocker_without_sha_and_stale_retest_on_non_blocker(tmp_path, inbox, capsys):
    """Круг 5: (1) reply --state read без --sha для issue-блокера до первой сверки даёт read;
    (2) устаревший retest для не-блокера и повторный ingest не возвращают verified при сдвиге HEAD."""
    inbox.owners[(REPO, PR)] = "claude:alice"
    # (1) issue_comment blocker без pr_sha: read без --sha остаётся "read"
    issue_ev = write_event(tmp_path, comment_id=401, body=BLOCKER_BODY, kind="issue", pr_sha=None)
    assert review_inbox.main(["ingest", "--event", str(issue_ev)]) == 0
    capsys.readouterr()
    read_txt = write_text_file(tmp_path, "read.txt", "Прочитано.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "401",
                              "--state", "read", "--text-file", str(read_txt),
                              "--principal", "claude:alice"]) == 0
    capsys.readouterr()
    assert review_inbox.main(["status", "--repo", REPO, "--pr", str(PR), "--json"]) == 0
    items = json.loads(capsys.readouterr().out)["items"]
    assert [i for i in items if i["comment_id"] == 401][0]["state"] == "read"
    # (2) non-blocker с retest на SHA1 после сдвига HEAD на SHA2: status и ingest != verified
    nb_ev = write_event(tmp_path, comment_id=402, body="Обычное замечание", kind="review", pr_sha=SHA1)
    assert review_inbox.main(["ingest", "--event", str(nb_ev)]) == 0
    capsys.readouterr()
    rt_txt = write_text_file(tmp_path, "rt.txt", "Снято: ок.")
    assert review_inbox.main(["reply", "--repo", REPO, "--pr", str(PR), "--comment", "402",
                              "--state", "retest", "--text-file", str(rt_txt),
                              "--sha", SHA1, "--role", "reviewer",
                              "--principal", "agy:alfredo"]) == 0
    capsys.readouterr()
    inbox.prs[PR] = SHA2
    assert review_inbox.main(["status", "--repo", REPO, "--pr", str(PR), "--json"]) == 0
    items = json.loads(capsys.readouterr().out)["items"]
    assert [i for i in items if i["comment_id"] == 402][0]["state"] != "verified"
    assert review_inbox.main(["ingest", "--event", str(nb_ev), "--json"]) == 0
    ing = json.loads(capsys.readouterr().out)
    assert ing["state"] != "Проверено"
