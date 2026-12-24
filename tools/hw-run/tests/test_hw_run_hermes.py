"""Программа hermes в hw-run (issue #1124): платный API OpenAI, узкий денежный допуск.

Подставные hermes и hw-secrets на PATH (настоящий Hermes, платный API и hw-secrets с
настоящими значениями не запускаются), синтетический ростер с блоком hermes: и ценами,
журнал расхода — во временном XDG_STATE_HOME каждого теста. Живые roster.yaml/models.yaml
проверяют денежные ворота и порядок замены как есть.
"""

import contextlib
import datetime as dt
import json
import os
import random
import re
import select
import signal
import sqlite3
import subprocess
import threading
import sys
import time
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hw_scores  # noqa: E402
import hw_run  # noqa: E402
import spend_cap  # noqa: E402
from test_hw_run import fake, plain_env, read  # noqa: E402, F401
from test_hw_run import no_prior_art_gate  # noqa: E402, F401  (autouse fixture)

ROOT = Path(__file__).resolve().parents[3]
FAKE_KEY = "hw-подставной-ключ"
SPARE_KEY = "hw-лишний-секрет"
ORPHAN = {"job_id": "job-orphan", "model": "gpt-6-luna"}

# Синтетический ростер: hermes и hermes-terra с узким допуском paid_route, glm-pi —
# основная лошадь, spare — следующая замена. Цены и потолок — круглые числа: бронь
# luna = предел задания 0.80 + запас 2 * 100000 * 1.00 / 1e6 = ровно $1.00.
ROSTER = """
models:
  - id: glm-pi
    can: [worker]
    cost: cheap
    hw_run:
      cli: pi
      provider: prov
      default_model: glm-5.3
      models:
        glm-5.3:
          efforts: {low: low, high: high}
          default_effort: high
  - id: spare
    can: [worker]
    cost: cheap
    hw_run:
      cli: pi
      provider: prov2
      default_model: spare-model
      models:
        spare-model:
          efforts: {low: low, high: high}
          default_effort: high
  - id: hermes
    can: [worker]
    cost: paid
    hw_run:
      cli: hermes
      provider: openai-api
      paid_route: openai-api
      paid_auto: true
      replaces: [glm-pi]
      quota: none
      quota_pool: openai-api
      family: luna
  - id: hermes-terra
    can: [worker]
    cost: paid
    hw_run:
      cli: hermes
      provider: openai-api
      paid_route: openai-api
      quota: none
      quota_pool: openai-api
      family: terra
scoring:
  min_samples: 5
  threshold: 0.7
  ladder:
    code: [glm-5.3, spare-model]
  fallback:
    code: [hermes, spare]
    large: [hermes, spare]
hermes:
  secrets:
    project: shared-services
    env: dev
    paths: [/hermes-worker, /hermes-worker-2]
    key: OPENAI_API_KEY
  spend:
    cap_usd_per_month: 1.00
    max_turns: 3
    window_tokens: 100000
    prices:
      gpt-6-luna:
        input: 0.10
        cached_input: 0.01
        cache_write: 0.125
        output: 1.00
        job_cap_usd: 0.80
      gpt-6.1-terra:
        input: 1.00
        cached_input: 0.05
        cache_write: 1.25
        output: 5.00
        job_cap_usd: 4
"""

MODELS = """
models:
  glm-5.3:
    runtimes: [pi]
  spare-model:
    runtimes: [pi]
  gpt-6-luna:
    runtimes: [pi, codex, hermes]
    cost: paid
  gpt-6.1-terra:
    runtimes: [pi, codex, hermes]
    paid_runtimes: [hermes]
families:
  glm:
    vendor: glm
    latest: glm-5.3
    recipes:
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low, high: high}
            default_effort: high
  spare:
    vendor: glm
    latest: spare-model
    recipes:
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low, high: high}
            default_effort: high
  luna:
    vendor: gpt
    latest: gpt-6-luna
    recipes:
      pi:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low, high: high}
            default_effort: low
      hermes:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low, medium: medium, high: high}
            default_effort: low
  terra:
    vendor: gpt
    latest: gpt-6.1-terra
    recipes:
      hermes:
        default_model: '{latest}'
        models:
          '{latest}':
            efforts: {low: low, medium: medium, high: high}
            default_effort: low
"""

FAKE_HERMES = """\
#!@python@
import json, os, sqlite3, sys, time

log = "@log@"  # окружение исполнителя чистое: настройка подставных программ — файлами
args = sys.argv[1:]
with open(os.path.join(log, "hermes.argv"), "w", encoding="utf-8") as f:
    json.dump(args, f, ensure_ascii=False)
with open(os.path.join(log, "hermes.env"), "w", encoding="utf-8") as f:
    f.write("\\n".join(f"{k}={v}" for k, v in sorted(os.environ.items())))
model = args[args.index("--model") + 1]
mode = open(log + "/mode", encoding="utf-8").read()
if mode in ("quota", "badkey", "throttle"):
    print({"quota": "Billing or credits exhausted: HTTP 429: You exceeded your current quota, please check your plan and billing details.",
           "badkey": "HTTP 401: Unauthorized: invalid api key",
           "throttle": "Rate limited: HTTP 429: Rate limit reached for requests"}[mode])
    print("\\nAdd credits or update billing with that provider, then retry.")
    sys.exit(1)
if mode != "no-store":
    db = sqlite3.connect(os.path.join(os.environ["HERMES_HOME"], "state.db"))
    db.execute("CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
               " api_call_count INTEGER, input_tokens INTEGER, output_tokens INTEGER,"
               " cache_read_tokens INTEGER, cache_write_tokens INTEGER, first_seen REAL)")
    rows = {"": [("", 1, 1000, 100)], "turns": [("", 3, 1000, 100)],
            "greedy": [("", 1, 0, 900000)], "aux": [("", 1, 1000, 100), ("compression", 1, 2000, 100)],
            "sleep": [("", 1, 1000, 100)], "fail": [("", 1, 1000, 100)]}[mode]
    for n, (task, calls, inp, out) in enumerate(rows):
        db.execute("INSERT INTO session_model_usage VALUES ('ses-h1', ?, ?, ?, ?, ?, 0, 0, ?)",
                   (model, task, calls, inp, out, n))
    db.commit()
    db.close()
if mode in ("greedy", "sleep"):
    time.sleep(30)
print("готово")
sys.exit(1 if mode == "fail" else 0)
"""

FAKE_HW_SECRETS = """\
#!@python@
import os, sys

log = "@log@"
args = sys.argv[1:]
if log:
    with open(os.path.join(log, "hw-secrets.calls"), "a", encoding="utf-8") as f:
        f.write(" ".join(args) + "\\n")
no_key = os.path.exists(log + "/no-key")
flags = {}
rest = []
i = 0
while i < len(args):
    if args[i] == "--":
        rest = args[i + 1:]
        break
    if args[i].startswith("--") and i + 1 < len(args):
        flags[args[i][2:]] = args[i + 1]
        i += 2
    else:
        i += 1
mode, _ = (args[0], args[1:]) if args else ("", [])
if mode == "names":
    if no_key:
        sys.exit(75)
    print("/hermes-worker\tOPENAI_API_KEY")
    print("/hermes-worker\tSPARE_SECRET")
    sys.exit(0)
if mode == "run":
    if no_key:
        print("hw-secrets: BLOCKED: OPENAI_API_KEY missing or empty in hermes-worker/dev", file=sys.stderr)
        sys.exit(75)
    env = dict(os.environ)
    source = flags.get("source", "")
    if source:
        if source not in ("/hermes-worker:OPENAI_API_KEY", "/hermes-worker-2:OPENAI_API_KEY"):
            print("hw-secrets: BLOCKED: source mismatch", file=sys.stderr)
            sys.exit(75)
        env["OPENAI_API_KEY"] = %r
    elif flags.get("path"):
        env["OPENAI_API_KEY"] = %r
        env["SPARE_SECRET"] = %r
    else:
        print("hw-secrets: BLOCKED: no source", file=sys.stderr)
        sys.exit(75)
    os.execvpe(rest[0], rest, env)
sys.exit(64)
""" % (FAKE_KEY, FAKE_KEY, SPARE_KEY)


def _write_fake(bin_dir: Path, name: str, body: str, log: Path) -> None:
    path = bin_dir / name
    path.write_text(body.replace("#!@python@", f"#!{sys.executable}").replace("@log@", str(log)), encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def hermes_env(plain_env, tmp_path, monkeypatch):
    roster = tmp_path / "roster-hermes.yaml"
    roster.write_text(ROSTER.lstrip(), encoding="utf-8")
    registry = tmp_path / "models-hermes.yaml"
    registry.write_text(MODELS.lstrip(), encoding="utf-8")
    monkeypatch.setenv("HW_RUN_ROSTER", str(roster))
    monkeypatch.setenv("HW_MODEL_REGISTRY", str(registry))
    log = tmp_path / "fake-log"
    log.mkdir()
    (log / "mode").write_text("", encoding="utf-8")
    monkeypatch.setenv("HW_HERMES_LOG", str(log))
    # Отказ Hermes живёт до конца процесса hw-run, а тесты идут в одном: сосед видел чужой отказ
    hw_run._HERMES_REFUSED.set(None)
    _write_fake(plain_env, "hw-secrets", FAKE_HW_SECRETS, log)
    _write_fake(plain_env, "hermes", FAKE_HERMES, log)
    _pi_ok(plain_env)
    monkeypatch.setattr(hw_run.live_limits, "snapshot",
                        lambda **_kw: {"available": False, "accounts": []})
    (tmp_path / "home" / ".hermes" / "sentinel").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "home" / ".hermes" / "sentinel").write_text("не трогай", encoding="utf-8")
    yield plain_env
    hw_run._HERMES_REFUSED.set(None)


def _store(home: Path, rows) -> None:
    """state.db с колонками настоящего Hermes 0.21.1: модель, задача, запросы, вход, кэш, запись, выход."""
    with contextlib.closing(sqlite3.connect(home / "state.db")) as db:
        db.execute("CREATE TABLE session_model_usage (session_id TEXT, model TEXT, task TEXT,"
                   " api_call_count INTEGER, input_tokens INTEGER, cache_read_tokens INTEGER,"
                   " cache_write_tokens INTEGER, output_tokens INTEGER, first_seen REAL)")
        db.executemany("INSERT INTO session_model_usage VALUES ('s', ?, ?, ?, ?, ?, ?, ?, 1)", rows)
        db.commit()


def run(agent: str, **kwargs) -> dict:
    """Hermes — только исполнитель: задание-правка в отдельной рабочей папке."""
    work = Path(os.environ["HW_HERMES_LOG"]).parent / "work"
    work.mkdir(exist_ok=True)
    return hw_run.run_task(agent, "hi", task_mode="implementation", workdir=work, **kwargs)


def journal() -> list[dict]:
    path = spend_cap.journal_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _seal(*records: dict) -> str:
    """Текст журнала с верными контрольными суммами: проверяем смысл полей, а не сумму."""
    lines, previous = [], ""
    for record in records:
        previous = spend_cap._link(previous, record)
        lines.append(json.dumps({**record, "link": previous}))
    return "".join(line + "\n" for line in lines)


def _pi_ok(env, model="spare-model", thinking="high"):
    message = {"role": "assistant", "model": model, "content": [{"type": "text", "text": "ok"}]}
    if thinking:
        message["thinkingLevel"] = thinking
    line = json.dumps({"type": "message_end", "message": message})
    fake(env, "pi", f"echo '{line}'\necho '{{\"type\":\"agent_end\"}}'\n")


def _mode(tmp_path, mode):
    (tmp_path / "fake-log" / "mode").write_text(mode, encoding="utf-8")


def _no_key(tmp_path):
    (tmp_path / "fake-log" / "no-key").write_text("", encoding="utf-8")


def _all_job_texts(job_dir: Path) -> str:
    parts = []
    for path in sorted(job_dir.rglob("*")):
        if path.is_file():
            try:
                parts.append(path.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    return "\n".join(parts)


class TestSpendJournal:
    def test_reservation_is_the_job_cap_plus_margin(self, hermes_env):
        conf = spend_cap.settings()
        assert spend_cap.reservation_usd("gpt-6-luna", conf) == Decimal("1.00")
        # terra дороже: 4 + 2 * 100000 * 5.00 / 1e6
        assert spend_cap.reservation_usd("gpt-6.1-terra", conf) == Decimal("5.00")

    def test_admission_exactly_at_cap_passes(self, hermes_env):
        state = spend_cap.admission("gpt-6-luna", "job-a1")
        assert state["reserved"] == "1.00"
        assert state["committed"] == "1.00"

    def test_one_cent_over_the_cap_refuses(self, hermes_env, tmp_path):
        path = spend_cap.journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_seal({"ts": time.time(), "month": spend_cap.month(), "job_id": "job-old",
                               "model": "gpt-6-luna", "event": "reserve", "usd": "0.01"}), encoding="utf-8")
        with pytest.raises(spend_cap.SpendError, match="потолок"):
            spend_cap.admission("gpt-6-luna", "job-a2")

    def test_torn_tail_refuses_and_failed_append_leaves_no_tail(self, hermes_env, monkeypatch):
        conf = {**spend_cap.settings(), "cap": Decimal("9")}
        spend_cap.admission("gpt-6-luna", "job-a1", conf=conf)
        path = spend_cap.journal_path()
        whole = path.read_bytes()
        real = os.write

        def full_disk(fd, data):
            if data.startswith(b'{"ts"'):
                return real(fd, data[:20])
            raise OSError(28, "no space")

        with monkeypatch.context() as patch:
            patch.setattr(spend_cap.os, "write", full_disk)
            with pytest.raises(spend_cap.SpendError, match="не пишется"):
                spend_cap.admission("gpt-6-luna", "job-a2", conf=conf)
        assert path.read_bytes() == whole
        path.write_bytes(whole[:-1])
        with pytest.raises(spend_cap.SpendError, match="оборвана"):
            spend_cap.admission("gpt-6-luna", "job-a2", conf=conf)
        assert path.read_bytes() == whole[:-1]

    def test_two_concurrent_launches_do_not_both_pass(self, hermes_env):
        spend_cap.admission("gpt-6-luna", "job-a1")
        with pytest.raises(spend_cap.SpendError, match="потолок"):
            spend_cap.admission("gpt-6-luna", "job-a2")

    def test_readmission_of_the_same_job_settles_the_old_reserve(self, hermes_env):
        # потолок шире: прежняя бронь задания списывается полностью, новая бронируется заново
        conf = {**spend_cap.settings(), "cap": Decimal("5")}
        spend_cap.admission("gpt-6-luna", "job-a1", conf=conf)
        state = spend_cap.admission("gpt-6-luna", "job-a1", conf=conf)
        records = journal()
        assert [r["event"] for r in records] == ["reserve", "settle", "reserve"]
        assert Decimal(records[1]["usd"]) == Decimal("1.00")
        assert state["committed"] == "2.00"

    def test_settle_without_store_charges_the_whole_reservation(self, hermes_env):
        spend_cap.admission("gpt-6-luna", "job-a1")
        record = spend_cap.settle("job-a1", None)
        assert Decimal(record["usd"]) == Decimal("1.00")
        assert Decimal(record["reserved"]) == Decimal("1.00")
        summary = spend_cap.summary()
        assert summary["spent"] == "1.00" and summary["running"] == "0.00"

    def test_running_reservation_is_counted_once(self, hermes_env):
        conf = {**spend_cap.settings(), "cap": Decimal("2")}
        spend_cap.admission("gpt-6-luna", "job-a1", conf=conf)
        # 1.00 идёт + 1.00 новая = ровно 2.00: прежний двойной счёт давал 3.00 и отказ
        state = spend_cap.admission("gpt-6-luna", "job-a2", conf=conf)
        assert (state["spent"], state["running"], state["committed"]) == ("0.00", "1.00", "2.00")

    def test_open_reservation_of_last_month_still_holds_money(self, hermes_env):
        december = dt.datetime(2026, 12, 31, 23, 59, tzinfo=dt.timezone.utc)
        spend_cap.admission("gpt-6-luna", "job-a1", now=december)
        with pytest.raises(spend_cap.SpendError, match="потолок"):
            spend_cap.admission("gpt-6-luna", "job-a2", now=december + dt.timedelta(minutes=2))

    def test_store_prices_every_stream_and_side_requests(self, tmp_path, hermes_env):
        conf = spend_cap.settings()
        _store(tmp_path, [("gpt-6-luna", "", 2, 1000, 2000, 3000, 100), ("gpt-6-luna", "compression", 1, 500, 0, 0, 10)])
        usage = spend_cap.store_usage(tmp_path, conf)
        # (1500*0.10 + 2000*0.01 + 3000*0.125 + 110*1.00) / 1e6
        assert usage["usd"] == Decimal("0.000655")
        assert usage["calls"] == 2 and usage["model"] == "gpt-6-luna"

    def test_dated_model_uses_its_price_and_unknown_the_dearest(self, tmp_path, hermes_env):
        conf = spend_cap.settings()
        _store(tmp_path, [("gpt-6-luna-2026-11-01", "", 1, 0, 0, 0, 1000)])
        assert spend_cap.store_usage(tmp_path, conf)["usd"] == Decimal("0.001000")
        (tmp_path / "state.db").unlink()
        for name in ("сюрприз", "gpt-6-luna-pro"):
            _store(tmp_path, [(name, "", 1, 0, 0, 0, 1000)])
            assert spend_cap.store_usage(tmp_path, conf)["usd"] == Decimal("0.005000")
            (tmp_path / "state.db").unlink()

    @pytest.mark.parametrize("kind", ["нет", "мусор", "пустая", "минус", "огромная", "ссылка"])
    def test_unusable_store_is_none_and_charges_the_reservation(self, tmp_path, hermes_env, kind):
        conf = spend_cap.settings()
        path = tmp_path / "state.db"
        if kind == "мусор":
            path.write_text("не база", encoding="utf-8")
        elif kind == "пустая":
            _store(tmp_path, [])
        elif kind == "минус":
            _store(tmp_path, [("gpt-6-luna", "", 1, -5, 0, 0, 0)])
        elif kind == "огромная":  # сумму такой длины журнал не принял бы и запер все запуски
            _store(tmp_path, [("gpt-6-luna", "", 1, 10**16, 0, 0, 0)])
        elif kind == "ссылка":
            other = tmp_path / "other"
            other.mkdir()
            _store(other, [("gpt-6-luna", "", 1, 5, 0, 0, 0)])
            path.symlink_to(other / "state.db")
        usage = spend_cap.store_usage(tmp_path, conf)
        assert usage is None
        assert spend_cap.final_cost("gpt-6-luna", usage, conf, clean=True) is None

    def test_final_cost_adds_the_margin_when_requests_may_be_uncounted(self, hermes_env):
        conf = spend_cap.settings()
        usage = {"usd": Decimal("0.10"), "calls": 1}
        assert spend_cap.final_cost("gpt-6-luna", usage, conf, clean=True) == Decimal("0.10")
        assert spend_cap.final_cost("gpt-6-luna", usage, conf, clean=False) == Decimal("0.30")
        assert spend_cap.final_cost("gpt-6-luna", {**usage, "calls": 3}, conf, clean=True) == Decimal("0.30")

    @pytest.mark.parametrize("usd", ["NaN", "Infinity", "-1", "x", None, "1e1000000", "1E+2", 1, "0"])
    def test_bad_amount_in_the_journal_refuses(self, hermes_env, usd):
        path = spend_cap.journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_seal({"ts": 1, "month": spend_cap.month(), "job_id": "job-a", "model": "gpt-6-luna",
                               "event": "reserve", "usd": usd}), encoding="utf-8")
        with pytest.raises(spend_cap.SpendError, match="повреждён.*сумма"):
            spend_cap.admission("gpt-6-luna", "job-a1")

    def test_unreadable_journal_is_a_refusal_not_a_crash(self, hermes_env):
        path = spend_cap.journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe\n")
        with pytest.raises(spend_cap.SpendError, match="не читается"):
            spend_cap.admission("gpt-6-luna", "job-a1")
        path.unlink()
        path.symlink_to("/dev/null")
        with pytest.raises(spend_cap.SpendError, match="не открывается"):
            spend_cap.admission("gpt-6-luna", "job-a1")

    def test_month_change_resets_the_count(self, hermes_env, tmp_path):
        path = spend_cap.journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        old = ({"ts": 0, "month": "2000-01", "job_id": "job-old", "model": "gpt-6-luna",
                          "event": "reserve", "usd": "1.00"})
        settled = ({"ts": 1, "month": "2000-01", "job_id": "job-old",
                              "event": "settle", "usd": "1.00", "reserved": "1.00"})
        path.write_text(_seal(old, settled), encoding="utf-8")
        assert spend_cap.summary()["spent"] == "0.00"
        assert spend_cap.admission("gpt-6-luna", "job-new")["reserved"] == "1.00"

    def test_corrupted_journal_refuses_admission(self, hermes_env):
        path = spend_cap.journal_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("не json\n", encoding="utf-8")
        with pytest.raises(spend_cap.SpendError, match="журнал"):
            spend_cap.admission("gpt-6-luna", "job-a1")
        assert "журнал" in spend_cap.would_refuse("gpt-6-luna", spend_cap.settings())

    def test_missing_price_refuses(self, hermes_env):
        with pytest.raises(spend_cap.SpendError, match="нет цены"):
            spend_cap.reservation_usd("unknown-model", spend_cap.settings())
        with pytest.raises(spend_cap.SpendError, match="нет цены"):
            spend_cap.admission("unknown-model", "job-a1")

    def test_release_returns_the_reservation(self, hermes_env):
        spend_cap.admission("gpt-6-luna", "job-a1")
        spend_cap.release("job-a1")
        assert spend_cap.summary()["spent"] == "0.00"

    def test_stale_outstanding_is_charged_before_admission(self, hermes_env):
        spend_cap.admission("gpt-6-luna", "job-gone")
        # задание исчезло: осиротевшая бронь списывается полностью перед новой бронью
        conf = {**spend_cap.settings(), "cap": Decimal("5")}
        state = spend_cap.admission("gpt-6-luna", "job-a2", conf=conf, stale=lambda reserve: Decimal("0"))
        assert state["reserved"] == "1.00"
        records = journal()
        assert [r["event"] for r in records] == ["reserve", "settle", "reserve"]
        assert Decimal(records[1]["usd"]) == Decimal("1.00") and records[1]["job_id"] == "job-gone"


class TestMoneyGate:
    def test_luna_through_pi_and_codex_is_still_refused(self, monkeypatch):
        monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
        monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))
        for agent in ("luna-pi", "luna-codex"):
            with pytest.raises(hw_run.HwRunError, match="платно разрешено"):
                hw_run.resolve_plan(agent)
        reg = hw_run.model_registry()
        assert reg.money_refusal("gpt-6-luna", reg.find("gpt-6-luna"), runtime="pi") is not None
        assert reg.money_refusal("gpt-6.1-terra", reg.find("gpt-6.1-terra"), runtime="hermes") is not None
        # узкий допуск: реестр пускает luna/terra только с allow_paid (его передаёт hw-run
        # одному маршруту hermes с paid_route)
        reg.check("gpt-6-luna", "hermes", allow_paid=True)
        reg.check("gpt-6.1-terra", "hermes", allow_paid=True)

    def test_hermes_resolves_paid_luna_through_the_narrow_route(self, monkeypatch):
        monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
        monkeypatch.setenv("HW_MODEL_REGISTRY", str(ROOT / "models.yaml"))
        plan = hw_run.resolve_plan("hermes", task_mode="implementation")
        assert plan["cli"] == "hermes" and plan["provider"] == "openai-api"
        assert plan["resolved_model_id"] == "gpt-6-luna"
        assert plan["requested_effort"] == "low" and plan["effort_source"] == "default"
        assert hw_run.resolve_plan("hermes-terra")["resolved_model_id"] == "gpt-6.1-terra"

    def test_hermes_is_the_first_fallback_for_code_and_large(self, monkeypatch):
        monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
        data = yaml.safe_load((ROOT / "roster.yaml").read_text(encoding="utf-8"))
        fallback = data["scoring"]["fallback"]
        assert fallback["code"][0] == "hermes"
        assert fallback["large"][0] == "hermes"
        # остальные списки и лестницы не изменились
        assert fallback["check"] == ["hydrogen-agy", "grok-cursor", "terra-pi"]
        assert fallback["review"] == ["grok-cursor", "sol-pi", "terra-pi"]
        assert data["scoring"]["ladder"]["code"][0] == "family:glm-flash@pi"
        assert all("hermes" not in entry for entries in data["scoring"]["ladder"].values() for entry in entries)
        assert "hermes-terra" not in fallback["code"] + fallback["large"] + fallback["check"] + fallback["review"]

    def test_terra_runs_by_name_only(self, monkeypatch):
        """Отказы входа у всех прочих воркеров: подбор берёт luna или никого, но не платную terra."""
        monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
        entries = {entry["id"]: entry for entry in hw_scores._roster()["models"]}
        for kind in ("code", "large"):
            assert hw_scores.route_refusal(entries["hermes"], kind, "implementation", "gpt-6-luna") is None
            assert hw_scores.route_refusal(entries["hermes-terra"], kind, "implementation",
                                           "gpt-6.1-terra") == "платный маршрут"
        monkeypatch.setattr(hw_scores, "auth_excluded", lambda agent, *_a: agent != "hermes-terra")
        try:
            chosen, _reason = hw_scores.suggest_choice("large", records=[])
        except hw_scores.ScoresError:
            chosen = (None,)
        assert chosen[0] != "hermes-terra"
        hw_run._check_route(hw_run.resolve_plan("hermes-terra"), "large", "implementation")  # по имени — можно

    @pytest.mark.parametrize("agent", ["hermes", "hermes-terra"])
    def test_hermes_never_reviews(self, monkeypatch, agent):
        """Роль reviewer у другой записи той же модели (terra-pi) Hermes не достаётся."""
        monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
        plan = hw_run.resolve_plan(agent)
        for kind in ("review", "check"):
            with pytest.raises(hw_run.HwRunError, match="reviewer"):
                hw_run._check_route(plan, kind, "review")
        with pytest.raises(hw_run.HwRunError, match="reviewer"):
            hw_run.check_route_role(agent, "review")
        entry = {**hw_run.roster_entry(agent), "id": agent}
        assert not hw_scores.route_allowed(entry, "review", "review", plan["resolved_model_id"])

    def test_no_model_names_in_code(self):
        names = re.compile(r"gpt-\d|glm-\d|grok-\d|claude-(?:opus|sonnet|haiku)|gemini-\d|deepseek-|composer-\d")
        for name in ("hw_run.py", "spend_cap.py"):
            code = (ROOT / "tools" / "hw-run" / name).read_text(encoding="utf-8")
            assert names.findall(code) == [], name

    def test_hermes_is_allowed_as_a_substitute_but_not_for_pick(self, hermes_env):
        entry = hw_run.roster_entry("hermes")
        assert hw_run.hw_scores.route_allowed({"id": "hermes", **entry}, "code", "implementation")
        assert not hw_run.hw_scores.route_allowed({"id": "hermes", **entry}, "review", "review")
        # ds-flash-pi (paid без допуска) по-прежнему недопустим как замена
        assert not hw_run.hw_scores.route_allowed(
            {"id": "ds-flash-pi", "cost": "paid", "hw_run": {"cli": "pi", "provider": "deepseek"}},
            "code", "implementation")

    def test_automatic_pick_never_takes_the_paid_route(self, hermes_env):
        """Лестница с моделью luna не повод платить: Hermes только заменяет агентов из replaces."""
        raw, skips = {**hw_run.roster_entry("hermes"), "id": "hermes"}, []
        entry = hw_run.model_registry().expand_roster({"models": [raw]})["models"][0]
        assert entry["hw_run"]["models"]
        for model in entry["hw_run"]["models"]:
            assert hw_scores.pick_agent_and_effort([entry], model, "code", records=[], skips=skips) == (None, None)
        assert skips and all("платный" in line for line in skips)

    def test_advisor_and_reviewer_never_take_the_paid_route(self, hermes_env, monkeypatch, tmp_path):
        """Роль reviewer и место в списке советников ростера тоже не повод платить."""
        roster = yaml.safe_load(Path(os.environ["HW_RUN_ROSTER"]).read_text(encoding="utf-8"))
        for entry in roster["models"]:
            if entry["id"] == "hermes":
                entry["can"] = ["worker", "reviewer"]
                del entry["hw_run"]["replaces"]
        roster["scoring"] = {"advisor": {"agy": {"source_vendor": "google", "candidates": ["hermes"]}}}
        path = tmp_path / "advisor-roster.yaml"
        path.write_text(yaml.safe_dump(roster, allow_unicode=True), encoding="utf-8")
        monkeypatch.setenv("HW_RUN_ROSTER", str(path))
        monkeypatch.setattr(hw_run, "_check_advisor_route", lambda *a: None)  # семейство подходит
        with pytest.raises(hw_run.HwRunError, match="платный"):
            hw_run.pick_advisor("agy", records=[])
        with pytest.raises(hw_scores.ScoresError) as refused:
            hw_scores.pick_reviewer("glm-pi", records=[], codex_limit=True)
        assert "hermes" not in str(refused.value)


class TestArgv:
    def test_argv_shape(self, hermes_env):
        argv = hw_run.build_argv("hermes", "hi", task_mode="implementation")
        assert argv[:2] == ["hw-secrets", "run"]
        source = argv[argv.index("--source") + 1]
        assert source == "/hermes-worker:OPENAI_API_KEY"
        dashdash = argv.index("--")
        assert argv[dashdash + 1] == "hermes"
        rest = argv[dashdash + 2:]
        assert rest[rest.index("--provider") + 1] == "openai-api"
        assert rest[rest.index("--model") + 1] == "gpt-6-luna"
        assert rest[rest.index("--reasoning") + 1] == "low"
        assert rest[rest.index("-t") + 1] == "terminal,file"
        # -z глотает --reasoning и предел ходов (проба 23.12): только chat
        assert rest[:2] == ["chat", "-Q"] and "-z" not in rest
        assert rest[rest.index("--max-turns") + 1] == "3"
        assert rest[-2] == "-q" and rest[-1] == "hi"

    def test_prompt_starting_with_dash_is_still_the_oneshot_value(self, hermes_env):
        argv = hw_run.build_argv("hermes", "-flag-like")
        assert argv[-1] == "\n-flag-like" and argv[-2] == "-q"


class TestRun:
    def test_run_reaches_the_fake_hermes_with_clean_home(self, hermes_env, tmp_path):
        result = run("hermes", timeout_s=30, start_timeout_s=5)
        assert result["status"] == "ok" and result["answer"] == "готово"
        job = Path(result["job_dir"])
        request = read(job, "request.json")
        assert request["resolved_model_id"] == "gpt-6-luna"
        assert result["reported_model"] == "gpt-6-luna" and result["session_id"] == "ses-h1"
        # подставной hermes записал своё окружение и argv — в журнал теста, не задания
        log = tmp_path / "fake-log"
        env_text = (log / "hermes.env").read_text(encoding="utf-8")
        assert f"OPENAI_API_KEY={FAKE_KEY}" in env_text
        assert "SPARE_SECRET" not in env_text  # --source влил только именованный ключ
        assert "HERMES_HOME=" in env_text
        home = re.search(r"HERMES_HOME=(\S+)", env_text).group(1)
        assert home.startswith(str(job))  # свой чистый HERMES_HOME в папке задания
        config = yaml.safe_load(Path(home, "config.yaml").read_text(encoding="utf-8"))
        assert config["model"]["context_length"] == 100000
        assert config["agent"]["max_turns"] == 3
        assert config["auxiliary"]["title_generation"]["enabled"] is False
        assert config["auxiliary"]["background_review"]["enabled"] is False
        assert "HERMES_MANAGED_DIR=" in env_text
        # ~/.hermes не тронут
        assert (tmp_path / "home" / ".hermes" / "sentinel").read_text(encoding="utf-8") == "не трогай"
        assert not (tmp_path / "home" / ".hermes" / "config.yaml").exists()

    def test_the_key_value_never_reaches_job_files_or_journal(self, hermes_env, capsys, tmp_path):
        result = run("hermes", timeout_s=30, start_timeout_s=5)
        job = Path(result["job_dir"])
        capsys.readouterr()
        texts = _all_job_texts(job)
        for path in (spend_cap.journal_path(),):
            if path.exists():
                texts += path.read_text(encoding="utf-8", errors="replace")
        assert FAKE_KEY not in texts
        assert FAKE_KEY not in json.dumps(result, ensure_ascii=False)
        command = read(job, "command.json")
        assert FAKE_KEY not in json.dumps(command)
        assert "--source" in " ".join(command["argv"])  # адрес есть, значения нет

    def test_spend_is_settled_from_the_store(self, hermes_env):
        result = run("hermes", timeout_s=30, start_timeout_s=5)
        assert result["status"] == "ok"
        records = journal()
        assert [r["event"] for r in records] == ["reserve", "settle"]
        assert Decimal(records[0]["usd"]) == 1 and records[0]["model"] == "gpt-6-luna"
        assert Decimal(records[1]["usd"]) == Decimal("0.0002") and Decimal(records[1]["reserved"]) == 1
        assert spend_cap.summary()["spent"] == "0.0002"

    def test_side_requests_are_charged(self, hermes_env, monkeypatch, tmp_path):
        _mode(tmp_path, "aux")
        run("hermes", timeout_s=30, start_timeout_s=5)
        assert Decimal(journal()[1]["usd"]) == Decimal("0.0005")

    def test_no_store_charges_the_whole_reservation(self, hermes_env, monkeypatch, tmp_path):
        _mode(tmp_path, "no-store")
        result = run("hermes", timeout_s=30, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "model_unverified"
        assert Decimal(journal()[1]["usd"]) == 1

    def test_turn_limit_is_a_failure_and_adds_the_margin(self, hermes_env, monkeypatch, tmp_path):
        # Hermes на пределе ходов отвечает прощальным текстом и кодом 0
        _mode(tmp_path, "turns")
        result = run("hermes", timeout_s=30, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "turn_limit"
        assert Decimal(journal()[1]["usd"]) == Decimal("0.2002")

    def test_failed_run_adds_the_margin(self, hermes_env, monkeypatch, tmp_path):
        _mode(tmp_path, "fail")
        result = run("hermes", timeout_s=30, start_timeout_s=5)
        assert result["status"] == "failed"
        assert Decimal(journal()[1]["usd"]) == Decimal("0.2002")

    def test_job_over_its_cap_is_stopped(self, hermes_env, monkeypatch, tmp_path):
        _mode(tmp_path, "greedy")
        monkeypatch.setattr(hw_run, "HERMES_SPEND_CHECK_S", 0.1)
        started = time.monotonic()
        result = run("hermes", timeout_s=25, start_timeout_s=5)
        assert result["status"] == "failed" and result["reason"] == "job_spend_cap"
        assert time.monotonic() - started < 20
        assert Decimal(journal()[1]["usd"]) == Decimal("1.1")  # 0.90 из базы + запас 0.20

    def test_silent_store_stops_the_job(self, hermes_env, tmp_path):
        now = [0.0]
        check = hw_run._HermesSpendGuard(tmp_path, "gpt-6-luna", hw_run._hermes_limits(), clock=lambda: now[0])
        assert check() is None
        now[0] = check.blind_s + 1
        assert check() == "spend_unreadable"

    @pytest.mark.parametrize("change", ["меньше", "удалена"])
    def test_usage_that_shrinks_stops_the_job(self, hermes_env, tmp_path, change):
        home = tmp_path / "hermes-home"
        home.mkdir()
        _store(home, [("gpt-6-luna", "", 2, 0, 0, 0, 100000)])
        now = [0.0]
        guard = hw_run._HermesSpendGuard(tmp_path, "gpt-6-luna", hw_run._hermes_limits(), clock=lambda: now[0])
        assert guard() is None
        (home / "state.db").unlink()
        if change == "меньше":
            _store(home, [("gpt-6-luna", "", 2, 0, 0, 0, 5)])
        reasons = []
        for _ in range(hw_run.HERMES_MISSES):
            now[0] += hw_run.HERMES_SPEND_CHECK_S
            reasons.append(guard())
        assert reasons[-1] == "spend_tampered" and guard.peak["usd"] == Decimal("0.1")

    def test_replaced_store_file_stops_the_job(self, hermes_env, tmp_path):
        home, other = tmp_path / "hermes-home", tmp_path / "other"
        home.mkdir()
        other.mkdir()
        _store(home, [("gpt-6-luna", "", 1, 0, 0, 0, 10)])
        _store(other, [("gpt-6-luna", "", 2, 0, 0, 0, 20)])  # цифры растут, но файл чужой
        guard = hw_run._HermesSpendGuard(tmp_path, "gpt-6-luna", hw_run._hermes_limits())
        assert guard() is None
        (other / "state.db").replace(home / "state.db")
        guard.next_check = 0
        assert guard() == "spend_tampered"

    def test_guard_failure_never_starts_hermes(self, hermes_env, tmp_path, monkeypatch):
        def broken(*_args, **_kwargs):
            raise spend_cap.SpendError("нет настройки")
        monkeypatch.setattr(hw_run, "_HermesSpendGuard", broken)
        with pytest.raises(hw_run.HwRunError, match="нет настройки"):
            run("hermes", timeout_s=30, start_timeout_s=5)
        assert not (tmp_path / "fake-log" / "hermes.argv").exists() and journal() == []

    @pytest.mark.parametrize(("model", "cost"), [("gpt-6-luna-2026-11-01", "1.7"), ("сюрприз", "7.7")])
    def test_orphan_with_an_unlisted_model_name_keeps_its_cost(self, hermes_env, model, cost):
        home = hw_run.jobs_root() / "job-orphan" / "hermes-home"
        home.mkdir(parents=True)
        _store(home, [(model, "", 2, 0, 0, 0, 1500000)])
        assert hw_run._hermes_stale_job(ORPHAN) == Decimal(cost)

    def test_settle_never_goes_below_what_was_seen(self, hermes_env):
        spend_cap.admission("gpt-6-luna", "job-a1")
        assert Decimal(spend_cap.settle("job-a1", None, floor=Decimal("1.5"))["usd"]) == Decimal("1.5")

    def test_orphan_reservation_is_held_while_hermes_lives(self, hermes_env):
        job = hw_run.jobs_root() / "job-orphan"
        (job / "hermes-home").mkdir(parents=True)
        _store(job / "hermes-home", [("gpt-6-luna", "", 2, 0, 0, 0, 1500000)])
        child = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            (job / "status.json").write_text(json.dumps({
                "state": "running", "runner_pid": 2 ** 22 + 1, "runner_start": 1,
                "pid": child.pid, "pid_start": hw_run.start_ticks(child.pid)}), encoding="utf-8")
            assert hw_run._hermes_stale_job(ORPHAN) is None
        finally:
            child.kill()
            child.wait()
        # умер: 1.50 из базы + запас 0.20, больше брони 1.00
        assert hw_run._hermes_stale_job(ORPHAN) == Decimal("1.7")
        conf = {**spend_cap.settings(), "cap": Decimal("5")}
        spend_cap.admission("gpt-6-luna", "job-orphan", conf=conf)
        spend_cap.admission("gpt-6-luna", "job-next", conf=conf, stale=hw_run._hermes_stale_job)
        assert Decimal(journal()[1]["usd"]) == Decimal("1.7")

    def test_cancelled_job_keeps_its_reserve_while_the_runner_lives(self, hermes_env):
        """Отмену пишет другой процесс; раннер ещё закрывает бронь — соседний запуск её не списывает."""
        job = hw_run.jobs_root() / "job-orphan"
        job.mkdir(parents=True)
        status = {"state": "cancelled", "runner_pid": os.getpid(), "runner_start": hw_run.start_ticks(os.getpid())}
        (job / "status.json").write_text(json.dumps(status), encoding="utf-8")
        assert hw_run._hermes_stale_job(ORPHAN) is None
        (job / "status.json").write_text(json.dumps({**status, "runner_pid": 2 ** 22 + 1}), encoding="utf-8")
        assert hw_run._hermes_stale_job(ORPHAN) == Decimal("0")

    def test_hermes_dies_with_its_supervisor(self, hermes_env, tmp_path):
        code = (f"import sys; sys.path.insert(0, {str(ROOT / 'tools/hw-run')!r}); import hw_run\n"
                "import subprocess, sys, time; p = subprocess.Popen(hw_run._bound_to_parent(sys.argv[1:]), start_new_session=True);"
                " print(p.pid, flush=True); end = time.time() + 15\n"
                "while open(f'/proc/{p.pid}/comm').read() != 'sleep\\n' and time.time() < end: time.sleep(0.02)\n"
                "import os; os._exit(1)")  # надзор умирает, когда setpriv уже отдал место программе
        out = subprocess.run([sys.executable, "-c", code, "sleep", "30"], capture_output=True, text=True, timeout=20)
        deadline = time.monotonic() + 5
        while hw_run.pid_alive(int(out.stdout)) and time.monotonic() < deadline:
            time.sleep(0.05)
        state = ""
        with contextlib.suppress(OSError):
            state = Path(f"/proc/{int(out.stdout)}/status").read_text(encoding="utf-8")
        assert not hw_run.pid_alive(int(out.stdout)), state

    def test_orphan_before_the_death_signal_never_starts(self, tmp_path):
        """hw-run погиб между fork и setpriv: сигнала уже не будет, поэтому решает сверка родителя."""
        mark = tmp_path / "started"
        argv = hw_run._bound_to_parent(["touch", str(mark)])
        late = subprocess.run(["sh", "-c", '"$@"; exit $?', "sh", *argv], timeout=20)  # родитель — не мы
        assert late.returncode == 125 and not mark.exists()
        assert subprocess.run(argv, timeout=20).returncode == 0 and mark.exists()

    def test_spend_watch_does_not_wait_for_the_runner(self):
        """Раннер занят git или доской: лишний расход останавливает свой поток."""
        for guard, reason in ((lambda: "job_spend_cap", "job_spend_cap"), (lambda: 1 / 0, "spend_unreadable")):
            watch = hw_run._SpendWatch(guard)
            proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
            watch.watch(proc)
            assert proc.wait(timeout=20) != 0 and watch.finish() == reason
        assert hw_run._SpendWatch(lambda: "x").finish() is None  # процесса так и не было

    def test_spend_watch_stops_a_process_it_cannot_identify(self, monkeypatch):
        monkeypatch.setattr(hw_run, "start_ticks", lambda _pid: None)
        watch = hw_run._SpendWatch(lambda: "job_spend_cap")
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        watch.watch(proc)
        assert proc.wait(timeout=20) != 0 and watch.finish() == "job_spend_cap"

    def test_no_watch_thread_means_no_launch_and_no_reserve(self, hermes_env, tmp_path, monkeypatch):
        def exhausted(_self):
            raise RuntimeError("can't start new thread")

        class Thread(hw_run.threading.Thread):
            def start(self):
                if self.name == "hermes-spend":
                    exhausted(self)
                super().start()

        monkeypatch.setattr(hw_run.threading, "Thread", Thread)
        with pytest.raises(hw_run.HwRunError, match="надзор"):
            run("hermes", timeout_s=30, start_timeout_s=5)
        assert journal() == [] and not (tmp_path / "fake-log" / "hermes.argv").exists()

    @pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.1-terra"])
    def test_blind_spending_fits_the_reservation(self, monkeypatch, tmp_path, model):
        """Полное окно мимо кэша и ответ каждые 5 с, а база оживает в любую секунду или никогда:
        записанный итог не меньше расхода и не больше брони."""
        monkeypatch.setenv("HW_RUN_ROSTER", str(ROOT / "roster.yaml"))
        conf = spend_cap.settings()
        price = conf["prices"][model]
        request = (conf["limits"]["window_tokens"] * max(price["input"], price["cache_write"])
                   + 4000 * price["output"]) / 1_000_000
        for appears in range(0, 200, 5):
            now, spent = [0.0], [Decimal("0")]
            monkeypatch.setattr(spend_cap, "store_usage", lambda _home, _conf: None if now[0] < appears else {
                "usd": spent[0], "calls": 1, "model": model, "session_id": "s"})
            guard = hw_run._HermesSpendGuard(tmp_path, model, conf["limits"], clock=lambda: now[0])
            while (reason := guard()) is None:
                now[0] += 0.5
                if now[0] % 5 == 0:
                    spent[0] += request
            final = spend_cap.final_cost(model, guard.observe(), conf, clean=False)
            reserved = spend_cap.reservation_usd(model, conf)
            assert spent[0] <= (reserved if final is None else final) <= reserved, (appears, reason)
            assert appears >= now[0] or reason == "job_spend_cap"
        assert now[0] > 45  # база так и не ожила; обычный старт (база через 7 с) не задет

    def test_process_gone_between_the_two_checks_is_not_alive(self, monkeypatch):
        """Ядро ответило «есть», а к чтению /proc процесса уже нет: раньше выходило «жив»."""
        gone = subprocess.Popen(["true"])
        gone.wait()
        answers = iter([None])

        def kill(_pid, _sig):
            if next(answers, "нет") == "нет":
                raise ProcessLookupError

        monkeypatch.setattr(hw_run.os, "kill", kill)
        assert not hw_run.pid_alive(gone.pid)

    def test_killed_job_charges_the_store_plus_margin(self, hermes_env, monkeypatch, tmp_path):
        _mode(tmp_path, "sleep")
        result = run("hermes", timeout_s=2, start_timeout_s=5, stall_timeout_s=0)
        assert result["status"] == "failed" and result["reason"] == "timeout"
        assert Decimal(journal()[1]["usd"]) == Decimal("0.2002")

    def test_retry_in_the_same_job_gets_a_fresh_home(self, hermes_env, tmp_path):
        job = tmp_path / "job"
        job.mkdir()
        for _ in range(3):
            home = Path(hw_run._hermes_job_env(job, None, hw_run._hermes_limits())["HERMES_HOME"])
            assert not (home / "state.db").exists()
            (home / "state.db").write_text("x", encoding="utf-8")
        assert sorted(p.name for p in job.glob("hermes-home*")) == ["hermes-home", "hermes-home.1", "hermes-home.2"]

    @pytest.mark.parametrize("started", [False, True])
    def test_reserve_returns_only_when_no_process_was_created(self, hermes_env, monkeypatch, started):
        """Базы расхода нет в обоих случаях: решает, запустился ли Hermes, а не файл. Срыв сразу
        после Popen закрывает бронь на месте: открытую следующий запуск списал бы целиком."""
        _write_fake(hermes_env, "hermes", "#!/bin/sh\nexec sleep 30\n", hermes_env)
        real, watches = subprocess.Popen, []
        real_init = hw_run._SpendWatch.__init__
        monkeypatch.setattr(hw_run._SpendWatch, "__init__",
                            lambda self, guard: (real_init(self, guard), watches.append(self))[0])

        def popen(argv, *args, **kwargs):
            if argv[0] == "setpriv" and not started:
                raise OSError(11, "нет процессов")
            return real(argv, *args, **kwargs)

        def broken(*_args, **_kwargs):
            assert select.select([watches[-1]._mark], [], [], 20)[0]  # Hermes уже запускается
            raise OSError(28, "no space")

        monkeypatch.setattr(hw_run.subprocess, "Popen", popen)
        if started:
            monkeypatch.setattr(hw_run, "_record_launch", broken)
        with contextlib.suppress(Exception):
            run("hermes", timeout_s=30, start_timeout_s=5)
        state = spend_cap.summary()
        assert (state["running"], state["spent"]) == ("0.00", "1.00" if started else "0.00")
        assert [r["event"] for r in journal()] == ["reserve", "settle"]
        assert watches[-1]._mark.closed and watches[-1].mark_fd.closed

    def test_break_before_the_mark_returns_the_reserve(self, hermes_env, monkeypatch, tmp_path):
        """Срыв, пока hw-secrets ещё получает ключ: Hermes не запускался — бронь вернулась."""
        _write_fake(hermes_env, "hw-secrets", "#!/bin/sh\n[ \"$1\" = names ] && printf 'x\\tOPENAI_API_KEY\\n' && exit\n"
                    "exec sleep 30\n", hermes_env)

        def broken(*_args, **_kwargs):
            raise OSError(28, "no space")
        monkeypatch.setattr(hw_run, "_record_launch", broken)
        with contextlib.suppress(Exception):
            run("hermes", timeout_s=30, start_timeout_s=5)
        state = spend_cap.summary()
        assert ([r["event"] for r in journal()], state["running"], state["spent"]) == (["reserve", "settle"], "0.00", "0.00")

    def test_break_after_a_small_expense_keeps_the_full_charge(self, hermes_env, monkeypatch, tmp_path):
        """Hermes успел потратить немного, затем раннер сорвался: списывается не меньше брони."""
        _mode(tmp_path, "sleep")

        def broken(*_args, **_kwargs):
            end = time.time() + 20
            while time.time() < end and not any(
                    hw_run._hermes_usage(job) for job in hw_run.jobs_root().glob("job-*")):
                time.sleep(0.05)
            raise OSError(28, "no space")
        monkeypatch.setattr(hw_run, "_record_launch", broken)
        with contextlib.suppress(Exception):
            run("hermes", timeout_s=30, start_timeout_s=5)
        assert hw_run._hermes_usage(next(hw_run.jobs_root().glob("job-*"))) is not None
        assert ([r["event"] for r in journal()], spend_cap.summary()["spent"]) == (["reserve", "settle"], "1.00")

    @pytest.mark.parametrize("moment", ["_board_event", "_supervise", "classify", "_hermes_settle"])
    @pytest.mark.parametrize("started", [False, True])
    def test_interrupt_at_any_moment_closes_the_reserve(self, hermes_env, monkeypatch, moment, started):
        """Ctrl+C между публикацией running и итогом: бронь закрыта, канал метки тоже."""
        if not started:
            _write_fake(hermes_env, "hw-secrets", "#!/bin/sh\n[ \"$1\" = names ] && printf 'x\\tOPENAI_API_KEY\\n' && exit\n"
                        "exit 4\n", hermes_env)
        else:
            _write_fake(hermes_env, "hermes", "#!/bin/sh\nexit 1\n", hermes_env)
        watches, real, real_init = [], getattr(hw_run, moment), hw_run._SpendWatch.__init__
        monkeypatch.setattr(hw_run._SpendWatch, "__init__",
                            lambda self, guard: (real_init(self, guard), watches.append(self))[0])

        def interrupted(*args, **kwargs):
            if watches and watches[0].proc is not None and not getattr(watches[0], "hit", False):
                watches[0].hit = True
                watches[0].proc.wait(timeout=20)
                raise KeyboardInterrupt
            return real(*args, **kwargs)
        monkeypatch.setattr(hw_run, moment, interrupted)
        with contextlib.suppress(KeyboardInterrupt):
            run("hermes", timeout_s=30, start_timeout_s=5)
        state = spend_cap.summary()
        assert watches[0].hit and watches[0]._mark.closed
        assert ([r["event"] for r in journal()], state["running"]) == (["reserve", "settle"], "0.00")
        assert state["spent"] == ("1.00" if started else "0.00")

    @pytest.mark.parametrize("moment, spent", [("admission", "0.00"), ("start", "0.00"), ("Popen", None), ("set_blocking", "1.00")])
    def test_a_real_ctrl_c_never_separates_an_action_from_its_record(self, hermes_env, tmp_path, monkeypatch, moment, spent):
        """Настоящий SIGINT сразу после брони, запуска или первого чтения метки: бронь закрыта, Hermes остановлен."""
        _mode(tmp_path, "sleep")
        owner = {"admission": spend_cap, "start": threading.Thread, "Popen": subprocess, "set_blocking": os}[moment]
        real, procs, popen = getattr(owner, moment), [], subprocess.Popen

        def interrupted(*args, **kwargs):
            done = real(*args, **kwargs)
            if kwargs.get("pass_fds") or moment in ("admission", "set_blocking") or (
                    moment == "start" and args[0].name == "hermes-spend"):
                if moment == "Popen":
                    procs.append(done)
                monkeypatch.setattr(owner, moment, real)
                signal.raise_signal(signal.SIGINT)
            return done
        monkeypatch.setattr(owner, moment, interrupted)
        if moment == "admission":  # остановили до запуска — Hermes не запускается вовсе
            monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: (
                pytest.fail("запуск после Ctrl+C") if k.get("pass_fds") else popen(*a, **k)))
        with pytest.raises(KeyboardInterrupt):
            run("hermes", timeout_s=2, start_timeout_s=1)
        assert not [t for t in threading.enumerate() if t.name == "hermes-spend"]
        assert all(proc.poll() is not None for proc in procs)
        state = spend_cap.summary()
        events = [] if moment == "start" else ["reserve", "settle"]
        assert ([r["event"] for r in journal()], state["running"]) == (events, "0.00")
        # после Popen сигнал и метка наперегонки: списано всё или ничего, но не «открыто»
        assert state["spent"] == spent or (spent is None and state["spent"] in ("0.00", "1.00"))

    def test_the_start_mark_is_read_once(self, hermes_env, tmp_path):
        watch = hw_run._SpendWatch(lambda: None)
        os.write(watch.mark_fd.fileno(), b"1")
        watch.watch(subprocess.Popen(["true"]))
        watch.finish()
        watch.finish()
        assert watch.not_started is False

    def test_disk_error_before_the_reserve_returns_nothing(self, hermes_env, monkeypatch):
        """Бронь этой попытки не записана: чужая открытая бронь того же задания не обнуляется."""
        def broken(*_args, **_kwargs):
            raise OSError(5, "input/output error")
        monkeypatch.setattr(spend_cap, "admission", broken)
        monkeypatch.setattr(spend_cap, "release", lambda _job: pytest.fail("возврат без брони"))
        assert run("hermes", timeout_s=30, start_timeout_s=5)["reason"] == "launch_error"

    @pytest.mark.parametrize("moment", ["_hermes_job_env", "_HermesSpendGuard", "_hermes_settle"])
    def test_one_snapshot_of_the_limits_per_launch(self, hermes_env, tmp_path, monkeypatch, moment):
        """max_turns подняли в любой момент после сборки команды: Hermes упёрся в свой прежний предел,
        и итог это видит — незаконченная работа с запасом, а не успех без него."""
        _mode(tmp_path, "turns")
        roster, real = Path(os.environ["HW_RUN_ROSTER"]), getattr(hw_run, moment)

        def edited(*args, **kwargs):
            roster.write_text(roster.read_text(encoding="utf-8").replace("max_turns: 3", "max_turns: 9"), encoding="utf-8")
            return real(*args, **kwargs)
        monkeypatch.setattr(hw_run, moment, edited)
        result = run("hermes", timeout_s=30, start_timeout_s=5)
        assert result["reason"] == "turn_limit" and "max_turns: 9" in roster.read_text(encoding="utf-8")
        config = json.loads((Path(result["job_dir"]) / "hermes-home" / "config.yaml").read_text(encoding="utf-8"))
        assert config["agent"]["max_turns"] == 3
        assert Decimal(journal()[-1]["usd"]) > Decimal("0.2")  # запас на прощальные запросы прибавлен

    def test_watch_thread_is_gone_before_the_settlement(self, hermes_env, tmp_path, monkeypatch):
        """После таймаута поток надзора не читает базу одновременно с итогом."""
        _mode(tmp_path, "sleep")
        alive, real = [], hw_run._hermes_settle

        def settle(*args, **kwargs):
            alive.extend(t.name for t in threading.enumerate() if t.name == "hermes-spend")
            return real(*args, **kwargs)
        monkeypatch.setattr(hw_run, "_hermes_settle", settle)
        assert run("hermes", timeout_s=2, start_timeout_s=5)["reason"] == "timeout"
        assert alive == []

    def test_missing_key_refuses_the_launch_with_reason(self, hermes_env, monkeypatch, tmp_path):
        _no_key(tmp_path)
        with pytest.raises(hw_run.HwRunError, match="нет ключа"):
            run("hermes", timeout_s=30, start_timeout_s=5)
        assert journal() == []

    def test_spend_cap_refuses_the_launch(self, hermes_env):
        spend_cap.admission("gpt-6-luna", "job-other")
        with pytest.raises(hw_run.HwRunError, match="потолок"):
            run("hermes", timeout_s=30, start_timeout_s=5)

    def test_missing_key_moves_the_fallback_to_the_next_agent(self, hermes_env, monkeypatch, tmp_path):
        _no_key(tmp_path)
        monkeypatch.setattr(hw_run.hw_limits, "active",
                            lambda *a, **k: {"glm-5.3": {"reset_date": "2099-01-01", "job_id": "job-x",
                                                         "noticed_at": "2026-01-01T00:00:00+00:00"}})
        result = run("glm-pi", timeout_s=30, start_timeout_s=5)
        assert result["agent"] == "spare"
        job = Path(result["job_dir"])
        assert (job / "limits.log").is_file()
        assert "skip hermes" in (job / "limits.log").read_text(encoding="utf-8")

    @pytest.mark.parametrize("agent, line, expected", [
        ("glm-pi", "replaces: [glm-pi]", "hermes"), ("glm-pi", "", "spare"), ("other-pi", "replaces: [glm-pi]", "spare"),
        ("glm-pi", "replaces: my-glm-pi", "spare"), ("glm-pi", "replaces: glm-pi", "spare")])  # строка — не список
    def test_paid_replacement_only_for_the_named_agent(self, hermes_env, agent, line, expected):
        """Владелец 23.12: Hermes — замена glm-pi; исчерпанный лимит других денег не тратит."""
        roster = Path(os.environ["HW_RUN_ROSTER"])
        roster.write_text(roster.read_text(encoding="utf-8").replace("replaces: [glm-pi]", line), encoding="utf-8")
        original = {**hw_run.resolve_plan("glm-pi"), "requested_model": None, "agent": agent}
        plan = hw_run._fallback_plan(original, "code", "implementation", "лимит")
        assert plan["agent"] == expected
        assert expected == "hermes" or any("платная замена" in s for s in plan["limit_skips"])

    def test_live_roster_lets_hermes_replace_only_glm_pi(self):
        data = yaml.safe_load((Path(hw_run.__file__).parents[2] / "roster.yaml").read_text(encoding="utf-8"))
        assert {m["id"]: m["hw_run"].get("replaces") for m in data["models"]
                if (m.get("hw_run") or {}).get("cli") == "hermes"} == {"hermes": ["glm-pi"], "hermes-terra": None}

    def test_spend_cap_moves_the_fallback_to_the_next_agent(self, hermes_env, monkeypatch):
        spend_cap.admission("gpt-6-luna", "job-other")
        monkeypatch.setattr(hw_run.hw_limits, "active",
                            lambda *a, **k: {"glm-5.3": {"reset_date": "2099-01-01", "job_id": "job-x",
                                                         "noticed_at": "2026-01-01T00:00:00+00:00"}})
        result = run("glm-pi", timeout_s=30, start_timeout_s=5)
        assert result["agent"] == "spare"

    def test_hermes_terra_is_launchable_by_name_only(self, hermes_env, tmp_path):
        # потолок синтетического ростера $1: бронь terra $5 — запуск отказан потолком
        with pytest.raises(hw_run.HwRunError, match="потолок"):
            run("hermes-terra", timeout_s=30, start_timeout_s=5)


class TestLimitsDisplay:
    def test_limits_show_the_month_spend_and_warnings(self, hermes_env, capsys):
        run("hermes", timeout_s=30, start_timeout_s=5)
        capsys.readouterr()
        rc = hw_run.main(["limits"])
        out = capsys.readouterr().out
        assert rc == 0
        line = next(part for part in out.splitlines() if "hermes" in part and "openai-api" in part)
        assert "0.0002" in line and "1.00" in line
        assert spend_cap.month() in line
        assert "1" in line  # одно задание

    def test_json_limits_carry_the_summary(self, hermes_env, capsys):
        run("hermes", timeout_s=30, start_timeout_s=5)
        capsys.readouterr()
        hw_run.main(["limits", "--json"])
        out = json.loads(capsys.readouterr().out)
        assert out["hermes_spend"]["spent"] == "0.0002"
        assert out["hermes_spend"]["cap"] == "1.00"
        assert out["hermes_spend"]["jobs"] == 1


class TestKeyRotation:
    """Два ключа одного имени в двух папках: Hermes видит один, папку выбирает hw-run."""

    def _folder(self) -> str:
        return hw_run.hermes_key_folder(spend_cap.settings())

    @pytest.mark.parametrize("mode, reason", [("quota", "limit"), ("badkey", "key_rejected")])
    def test_refused_key_rests_and_the_next_job_takes_the_other(self, hermes_env, tmp_path, mode, reason):
        roster = Path(os.environ["HW_RUN_ROSTER"])
        roster.write_text(roster.read_text(encoding="utf-8").replace("cap_usd_per_month: 1.00", "cap_usd_per_month: 9"),
                          encoding="utf-8")
        assert self._folder() == "/hermes-worker"
        _mode(tmp_path, mode)
        first = run("hermes", timeout_s=30, start_timeout_s=5)
        assert (first["status"], first["reason"]) == ("failed", reason)
        assert "Traceback" not in (Path(first["job_dir"]) / "stderr.txt").read_text(encoding="utf-8")
        _mode(tmp_path, "")
        assert run("hermes", timeout_s=30, start_timeout_s=5)["status"] == "ok"
        launches = [line for line in (tmp_path / "fake-log" / "hw-secrets.calls").read_text(encoding="utf-8").splitlines()
                    if line.startswith("run ")]
        assert ["/hermes-worker-2:" in line for line in launches] == [False, True]

    @pytest.mark.parametrize("resting", [["/hermes-worker"], ["/hermes-worker", "/hermes-worker-2"]])
    def test_key_refused_while_the_job_was_waiting_is_not_used(self, hermes_env, tmp_path, monkeypatch, resting):
        """Команда уже собрана с первым ключом, а соседнее задание получило по нему отказ."""
        real = hw_run._hermes_job_env

        def neighbour(*args):
            for folder in resting:
                hw_run._hermes_key_rest(["--source", f"{folder}:OPENAI_API_KEY"], "auth", "job-x")
            return real(*args)

        monkeypatch.setattr(hw_run, "_hermes_job_env", neighbour)
        calls = tmp_path / "fake-log" / "hw-secrets.calls"
        if len(resting) == 2:
            with pytest.raises(hw_run.HwRunError, match="на паузе"):
                run("hermes", timeout_s=30, start_timeout_s=5)
            assert journal() == [] and not (tmp_path / "fake-log" / "hermes.argv").exists()
        else:
            result = run("hermes", timeout_s=30, start_timeout_s=5)
            assert result["status"] == "ok"
            argv = read(Path(result["job_dir"]), "command.json")["argv"]
            assert argv[argv.index("--source") + 1] == "/hermes-worker-2:OPENAI_API_KEY"
            launches = [line for line in calls.read_text(encoding="utf-8").splitlines() if line.startswith("run ")]
            assert ["/hermes-worker-2:" in line for line in launches] == [True]

    def test_reset_date_rests_the_key_and_not_the_model(self):
        """Дата сброса в отказе Hermes закрыла бы модель целиком и второй ключ вместе с ней."""
        day = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).strftime("%Y-%m-%d")
        text = f"Billing or credits exhausted: HTTP 429 quota reset at {day} 13:00:00\n"
        verdict = hw_run.classify("hermes", 1, text, "", None, provider="openai-api")
        assert verdict["reason"] == "limit"
        assert not {"limit_reset_at", "limit_reset_date"} & set(verdict)

    def test_failed_secret_service_rests_no_key(self, hermes_env, tmp_path, monkeypatch):
        """hw-secrets не дал ключ: Hermes не запускался, папка ключа и модель ни при чём."""
        fake = Path(hermes_env) / "hw-secrets"
        text = fake.read_text(encoding="utf-8").split("\n", 1)
        fake.write_text(text[0] + "\nimport sys\nif sys.argv[1] == 'run':\n"
                        "    print('hw-secrets: login failed (HTTP 401)', file=sys.stderr)\n    sys.exit(4)\n" + text[1],
                        encoding="utf-8")
        result = run("hermes", timeout_s=30, start_timeout_s=5)
        assert result["reason"] == "key_unavailable"
        assert self._folder() == "/hermes-worker"
        # Метки старта нет: бронь вернулась, потолок месяца не занят (issue #1139)
        assert (Decimal(result["hermes_spend"]["charged"]), result["hermes_spend"]["source"]) == (0, "not_started")
        assert [record["event"] for record in journal()] == ["reserve", "settle"]
        state = spend_cap.summary()
        assert (state["spent"], state["running"]) == ("0.00", "0.00")

    def test_hermes_pretending_it_never_started_is_charged(self, hermes_env):
        """Исполнитель убрал базу и повторил слова hw-secrets: метка старта уже стоит — вся бронь."""
        _write_fake(hermes_env, "hermes", "#!@python@\nimport sys\n"
                    "print('hw-secrets: login failed (HTTP 401)', file=sys.stderr)\nsys.exit(4)\n", hermes_env)
        result = run("hermes", timeout_s=30, start_timeout_s=5)
        assert result["reason"] == "key_unavailable"
        assert (Decimal(result["hermes_spend"]["charged"]), result["hermes_spend"]["source"]) == (1, "reservation")

    def test_hermes_does_not_inherit_the_start_mark(self, hermes_env, tmp_path):
        """Открытый у Hermes канал дал бы стереть метку: у него только обычные ввод и вывод."""
        seen = tmp_path / "fds"
        _write_fake(hermes_env, "hermes", "#!@python@\nimport os\n"
                    f"open({str(seen)!r}, 'w').write(' '.join(os.readlink(f'/proc/self/fd/{{n}}')"
                    " for n in os.listdir('/proc/self/fd') if os.path.exists(f'/proc/self/fd/{n}')))\n", hermes_env)
        run("hermes", timeout_s=30, start_timeout_s=5)
        assert seen.exists() and "pipe:" not in seen.read_text(encoding="utf-8")

    @pytest.mark.parametrize("body, mode", [(None, 0), ("#!/bin/sh\n", 0o644), ("#!/нет/такого\n", 0o755)])
    def test_hermes_that_cannot_be_executed_costs_nothing(self, hermes_env, body, mode):
        """Программы нет, она не исполняется или нет её интерпретатора: exec не удался — расхода нет."""
        fake = Path(hermes_env) / "hermes"
        real = hw_run._marked_start

        def spoiled(argv, fd):
            fake.unlink()
            if body is not None:
                fake.write_text(body, encoding="utf-8")
                fake.chmod(mode)
            return real([str(fake) if word == "hermes" else word for word in argv], fd)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(hw_run, "_marked_start", spoiled)
            result = run("hermes", timeout_s=30, start_timeout_s=5)
        assert result["status"] == "failed"
        assert (Decimal(result["hermes_spend"]["charged"]), result["hermes_spend"]["source"]) == (0, "not_started")

    def test_unwritable_start_mark_stops_the_launch(self, tmp_path):
        """Метка не записалась — программа не запускается: иначе «метки нет» врало бы."""
        touched = tmp_path / "started"
        argv = hw_run._marked_start(["env", "--", "touch", str(touched)], 77)
        assert subprocess.run(argv, capture_output=True, timeout=30).returncode == 125
        assert not touched.exists()

    @pytest.mark.parametrize("agent", ["hermes", "hermes-terra"])
    def test_subscription_limit_of_the_model_does_not_close_the_paid_api(self, hermes_env, agent):
        """Иначе названную hermes-terra молча заменила бы платная luna."""
        for model in ("gpt-6-luna", "gpt-6.1-terra"):
            hw_run.hw_limits.remember(model, hw_run.hw_limits.now() + hw_run.HERMES_KEY_REST, "job-x")
        plan = hw_run._task_plan(agent, None, None, "code", "implementation", False)
        assert (plan["agent"], plan.get("substituted_from")) == (agent, None)
        if agent == "hermes":
            hw_run.hw_limits.remember("glm-5.3", hw_run.hw_limits.now() + hw_run.HERMES_KEY_REST, "job-x")
            assert hw_run._task_plan("glm-pi", None, None, "code", "implementation", False)["agent"] == "hermes"

    def test_models_show_resting_keys_and_a_full_month(self, hermes_env):
        def row():
            return next(r for r in hw_run.available_models("hermes") if r["in_roster"])
        assert row()["available"]
        spend_cap.admission("gpt-6-luna", "job-a")
        assert "потрачено 0 $ + брони идущих 1.000000 $" in row()["status"]
        spend_cap.release("job-a")
        for folder in ("/hermes-worker", "/hermes-worker-2"):
            hw_run._hermes_key_rest(["--source", f"{folder}:OPENAI_API_KEY"], "limit", "job-x")
        assert not row()["available"] and "на паузе" in row()["reason"]

    def test_termination_before_the_launch_spends_nothing(self, hermes_env, tmp_path, monkeypatch):
        monkeypatch.setattr(hw_run, "_CLI_TERMINATED", True)
        with pytest.raises(hw_run.HwRunError, match="останавливают"):
            run("hermes", timeout_s=30, start_timeout_s=5)
        assert journal() == [] and not (tmp_path / "fake-log" / "hermes.argv").exists()

    def test_throttling_keeps_the_key(self, hermes_env, tmp_path):
        _mode(tmp_path, "throttle")
        assert run("hermes", timeout_s=30, start_timeout_s=5)["reason"] == "rate_limited"
        assert self._folder() == "/hermes-worker"

    def test_both_keys_resting_refuse_the_launch_and_expire(self, hermes_env, monkeypatch):
        now = hw_run.hw_limits.now()
        for folder in ("/hermes-worker", "/hermes-worker-2"):
            hw_run._hermes_key_rest(["--source", f"{folder}:OPENAI_API_KEY"], "limit", "job-x")
        assert "на паузе" in hw_run.hermes_key_reason()
        with pytest.raises(hw_run.HwRunError, match="на паузе"):
            run("hermes", timeout_s=30, start_timeout_s=5)
        assert journal() == []
        monkeypatch.setattr(hw_run.hw_limits, "now", lambda: now + hw_run.HERMES_KEY_REST * 1.1)
        assert self._folder() == "/hermes-worker"

    def test_quota_words_in_a_good_answer_are_not_a_refusal(self):
        verdict = hw_run.classify("hermes", 0, "HTTP 429 quota: разобрал\n", "", None, provider="openai-api")
        assert (verdict["status"], verdict["reason"]) == ("ok", None)

    @pytest.mark.parametrize("paths", ["[]", "/hermes-worker", "[/a, /a]", "[bad]", "[1]"])
    def test_bad_key_folders_are_refused(self, hermes_env, tmp_path, paths):
        roster = tmp_path / "bad.yaml"
        roster.write_text(ROSTER.lstrip().replace("[/hermes-worker, /hermes-worker-2]", paths), encoding="utf-8")
        with pytest.raises(spend_cap.SpendError, match="paths"):
            spend_cap.settings(roster)

    def test_rejected_key_keeps_hermes_in_the_fallback(self, hermes_env, tmp_path):
        roster = Path(os.environ["HW_RUN_ROSTER"])
        roster.write_text(roster.read_text(encoding="utf-8").replace("cap_usd_per_month: 1.00", "cap_usd_per_month: 9"),
                          encoding="utf-8")
        _mode(tmp_path, "badkey")
        assert run("hermes", timeout_s=30, start_timeout_s=5)["reason"] == "key_rejected"
        _mode(tmp_path, "")
        hw_run.hw_limits.remember("glm-5.3", hw_run.hw_limits.now() + hw_run.HERMES_KEY_REST, "job-x")
        assert run("glm-pi", timeout_s=30, start_timeout_s=5)["agent"] == "hermes"


class TestMonthEdge:
    DEC = dt.datetime(2026, 12, 31, 23, 59, tzinfo=dt.timezone.utc)
    JAN = dt.datetime(2027, 1, 1, 0, 30, tzinfo=dt.timezone.utc)

    @pytest.mark.parametrize("orphan", [False, True])
    def test_job_across_the_edge_counts_in_both_months(self, hermes_env, orphan):
        spend_cap.admission("gpt-6-luna", "job-edge", now=self.DEC)
        if orphan:
            with pytest.raises(spend_cap.SpendError, match="потолок"):
                spend_cap.admission("gpt-6-luna", "job-next", now=self.JAN, stale=lambda _reserve: Decimal("0"))
        else:
            spend_cap.settle("job-edge", Decimal("0.7"), now=self.JAN)
        spent = "1.00" if orphan else "0.70"
        assert [spend_cap.summary(now=now)["spent"] for now in (self.DEC, self.JAN)] == [spent, spent]
        assert spend_cap.summary(now=dt.datetime(2027, 2, 1, tzinfo=dt.timezone.utc))["spent"] == "0.00"

    def test_settlement_from_the_future_still_counts(self, hermes_env):
        """Часы прыгнули вперёд и вернулись: расход не пропадает из текущего месяца."""
        november, december = (dt.datetime(2026, m, 5, tzinfo=dt.timezone.utc) for m in (11, 12))
        spend_cap.admission("gpt-6-luna", "job-a", now=december)
        spend_cap.settle("job-a", Decimal("0.5"), now=december)
        assert spend_cap.summary(now=november)["spent"] == "0.50"

    @pytest.mark.parametrize("field, value", [("month", "2026-99"), ("month", "2026-00"), ("month", "2026-01"),
                                              ("reserved", "0.5"), ("ts", 1e300), ("ts", float("nan"))])
    def test_settlement_that_does_not_match_its_reserve_is_refused(self, hermes_env, field, value):
        spend_cap.admission("gpt-6-luna", "job-a", now=self.DEC)
        spend_cap.settle("job-a", Decimal("0.7"), now=self.DEC)
        path = spend_cap.journal_path()
        first, last = journal()
        path.write_text(_seal(first, {**last, field: value}), encoding="utf-8")
        with pytest.raises(spend_cap.SpendError, match="поля записи|время|не сходится"):
            spend_cap.summary(now=self.DEC)

    def test_unpaired_records_are_refused(self, hermes_env):
        spend_cap.admission("gpt-6-luna", "job-a", now=self.DEC)
        path = spend_cap.journal_path()
        line = journal()[0]
        settle = {**line, "event": "settle", "reserved": "1", "usd": "0"}
        for records in ((line, line), (settle,), (line, settle, settle)):
            path.write_text(_seal(*records), encoding="utf-8")
            with pytest.raises(spend_cap.SpendError, match="вторая бронь|не сходится"):
                spend_cap.summary(now=self.DEC)


class TestLastDollarRace:
    """Предфильтр пропустил Hermes, а деньги под замком уже занял сосед."""

    def _neighbour_wins(self, monkeypatch):
        real = spend_cap.admission

        def admission(model_id, job_id, **kwargs):
            if not journal():
                real(model_id, "job-neighbour")
            return real(model_id, job_id, stale=lambda _reserve: None)
        monkeypatch.setattr(spend_cap, "admission", admission)

    def test_automatic_replacement_takes_the_next_agent(self, hermes_env, monkeypatch):
        self._neighbour_wins(monkeypatch)
        hw_run.hw_limits.remember("glm-5.3", hw_run.hw_limits.now() + hw_run.HERMES_KEY_REST, "job-x")
        result = run("glm-pi", timeout_s=30, start_timeout_s=5)
        assert (result["agent"], result["status"]) == ("spare", "ok")
        assert [record["job_id"] for record in journal()] == ["job-neighbour"]

    def test_refusal_the_prefilter_cannot_see_takes_the_next_agent(self, hermes_env, monkeypatch):
        """Поток надзора не создаётся никогда: замена не выбирает тот же Hermes снова."""
        def no_thread(_guard):
            raise RuntimeError("can't start new thread")
        monkeypatch.setattr(hw_run, "_SpendWatch", no_thread)
        hw_run.hw_limits.remember("glm-5.3", hw_run.hw_limits.now() + hw_run.HERMES_KEY_REST, "job-x")
        result = run("glm-pi", timeout_s=30, start_timeout_s=5)
        assert (result["agent"], result["status"]) == ("spare", "ok") and journal() == []

    def test_named_hermes_is_refused(self, hermes_env, monkeypatch):
        self._neighbour_wins(monkeypatch)
        with pytest.raises(hw_run.HermesRefused, match="потолок"):
            run("hermes", timeout_s=30, start_timeout_s=5)


class TestLedgerModel:
    """Случайные жизни журнала против простой модели: сколько на самом деле ушло и когда."""

    def _life(self, seed: int, past: bool = True):
        """Одна жизнь; возвращает правду {месяц: деньги} — расход каждого задания в месяце, где он был."""
        rnd = random.Random(seed)
        now = dt.datetime(2026, 11, 28, tzinfo=dt.timezone.utc)
        conf = {**spend_cap.settings(), "cap": Decimal("5")}
        limit = spend_cap.reservation_usd("gpt-6-luna", conf)
        truth, alive, dead = {}, {}, {}
        for step in range(40):
            now += dt.timedelta(hours=rnd.choice([0, 1, 9, 40]))
            for job in alive:  # Hermes тратит, пока жив, но не больше брони
                extra = min(Decimal(rnd.randrange(0, 300000)) / 10**6, limit - alive[job])
                alive[job] += extra
                truth[spend_cap.month(now)] = truth.get(spend_cap.month(now), Decimal("0")) + extra
            action = rnd.choice(["start", "start", "settle", "blind", "crash", "restart"])
            if action in ("start", "restart"):
                job = f"job-{step}" if action == "start" or not dead else rnd.choice(sorted(dead))
                try:
                    spend_cap.admission("gpt-6-luna", job, conf=conf, now=now,
                                        stale=lambda reserve: dead.get(reserve["job_id"]))
                except spend_cap.SpendError as exc:
                    assert "потолок" in str(exc)
                else:
                    alive[job] = Decimal("0")
                    dead = {}
                    held = spend_cap.summary(now=now)
                    assert Decimal(held["committed"]) <= conf["cap"]
            elif alive:
                job = rnd.choice(sorted(alive))
                spent = alive.pop(job)
                if action == "crash":
                    dead[job] = spent
                else:
                    spend_cap.settle(job, spent if action == "settle" else None, now=now)
            for month in truth if past else {spend_cap.month(now)} & set(truth):
                shown = spend_cap.summary(now=dt.datetime.strptime(month + "-15", "%Y-%m-%d"))
                assert Decimal(shown["committed"]) >= truth[month], (seed, step, month)
        return truth

    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch):
        monkeypatch.setattr(spend_cap.os, "fsync", lambda _fd: None)

    def test_rotation_keeps_the_month_and_open_reserves(self, hermes_env, monkeypatch):
        """То же правило денег, когда журнал архивируется на каждом запуске; из архива ничего не пропало."""
        monkeypatch.setattr(spend_cap, "ROTATE_BYTES", 0)
        path, rotated = spend_cap.journal_path(), 0
        for seed in range(15):
            self._life(seed, past=False)
            archives = sorted(path.parent.glob("hermes-spend.archive-*.jsonl"))
            rotated += bool(archives)
            for item in (*archives, path):
                with open(item, encoding="utf-8") as handle:
                    spend_cap._read_journal(handle)
                item.unlink()
            assert not list(path.parent.glob("hermes-spend.new-*"))
        assert rotated > 5

    def test_overgrown_journal_never_locks_hermes_out(self, hermes_env):
        """Журнал больше 8 МиБ: подбор замены, показ, итог и запуск работают, старое уходит в архив."""
        november, december = (dt.datetime(2026, m, 5, tzinfo=dt.timezone.utc) for m in (11, 12))
        spend_cap.admission("gpt-6-luna", "job-a", now=november)
        reserve = {**{key: value for key, value in journal()[0].items() if key != "link"}, "ts": november.timestamp()}
        settle = {**{k: v for k, v in reserve.items() if k != "model"}, "event": "settle",
                  "usd": "0", "reserved": reserve["usd"]}
        pairs = [{**line, "job_id": f"job-{n}-" + "x" * 70} for n in range(16000) for line in (reserve, settle)]
        path, conf = spend_cap.journal_path(), {**spend_cap.settings(), "cap": Decimal("9")}
        path.write_text(_seal(*pairs, reserve), encoding="utf-8")
        assert path.stat().st_size > 8 * 1024 * 1024
        assert spend_cap.would_refuse("gpt-6-luna", conf, now=november) is None
        assert spend_cap.settle("job-a", Decimal("0.5"), now=november)
        assert spend_cap.would_refuse("gpt-6-luna", conf, now=december) is None
        spend_cap.admission("gpt-6-luna", "job-b", now=december)
        assert [record["job_id"] for record in journal()] == ["job-b"]
        assert spend_cap.summary(now=december)["spent"] == "0.00"

    def test_failed_rotation_leaves_the_journal(self, hermes_env, monkeypatch):
        conf = {**spend_cap.settings(), "cap": Decimal("9")}
        november = dt.datetime(2026, 11, 5, tzinfo=dt.timezone.utc)
        spend_cap.admission("gpt-6-luna", "job-a", conf=conf, now=november)
        spend_cap.settle("job-a", Decimal("0.5"), now=november)
        before = spend_cap.journal_path().read_bytes()
        monkeypatch.setattr(spend_cap, "ROTATE_BYTES", 0)

        def broken(*_args):
            raise OSError(28, "no space")

        with monkeypatch.context() as patch:
            patch.setattr(spend_cap.os, "replace", broken)
            spend_cap._rotate("2026-12")
        assert spend_cap.journal_path().read_bytes() == before
        assert [p.name for p in spend_cap.journal_path().parent.glob("hermes-spend*")] == ["hermes-spend.jsonl"]
        real = spend_cap._lock_file
        waited = []

        def late(path):  # открыл прежний файл, а к замку его уже сменили
            handle = real(path)
            if not waited:
                waited.append(handle)
                path.with_suffix(".tmp").write_bytes(before)
                os.replace(path.with_suffix(".tmp"), path)
            return handle

        with monkeypatch.context() as patch:
            patch.setattr(spend_cap, "_lock_file", late)
            with spend_cap._open_locked() as handle:
                assert os.fstat(handle.fileno()).st_ino == spend_cap.journal_path().stat().st_ino
        assert waited[0].closed
        spend_cap._rotate("2026-12")
        assert journal() == [] and len(list(spend_cap.journal_path().parent.glob("hermes-spend.archive-*"))) == 1

    def test_journal_never_shows_less_than_was_spent(self, hermes_env):
        crossed = 0
        for seed in range(25):
            crossed += len(self._life(seed)) > 1
            spend_cap.journal_path().unlink()
        assert crossed > 10  # жизни действительно переходят границу месяца

    def test_any_damaged_line_is_refused_or_never_frees_money(self, hermes_env):
        self._life(7)
        path = spend_cap.journal_path()
        lines = path.read_text(encoding="utf-8").splitlines()
        months = sorted({json.loads(line)["month"] for line in lines})

        def committed():
            return [Decimal(spend_cap.summary(now=dt.datetime.strptime(m + "-15", "%Y-%m-%d"))["committed"]) for m in months]
        committed()
        for i, line in enumerate(lines):
            edited = [re.sub(r'"usd": "[^"]*"', f'"usd": "{usd}"', line) for usd in ("0", "0.000001")]
            for damaged in ([], [line, line], [line[:len(line) // 2]], *([bad] for bad in edited if bad != line)):
                path.write_text("\n".join(lines[:i] + damaged + lines[i + 1:]) + "\n", encoding="utf-8")
                try:
                    committed()
                except spend_cap.SpendError:
                    continue
                assert (i, damaged) == (len(lines) - 1, [])  # не видна только пропажа последней строки
