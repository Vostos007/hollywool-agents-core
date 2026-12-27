"""Смена модели у идущего задания pi без остановки.

pi запускается в режиме rpc: prompt уходит строкой JSON в stdin, ответы читаются из stdout.txt
задания. Процесс-владелец (runner) держит поток Driver: между событиями он смотрит в каталог
задания, нет ли файла switch.request.json, шлёт pi команду set_model и пишет ответ в
switch.reply.json. Команда `hw-run switch` только кладёт запрос файлом и ждёт ответа; в чужой
процесс она ничего не пишет. Остановка и перезапуск ради смены модели не предусмотрены.

Одно место правды о смене — запись switch.json в папке задания (рядом со status.json): цель,
отметка «после какого завершённого хода отправлен запрос», состояние и счётчик замен. Driver
читает её при старте (новый Driver автоповтора наследует) и пишет при каждом переходе. Ответ pi
на set_model ничего не подтверждает: «подтверждена» запись становится только после завершённого
хода, чьё поле model равно цели.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import time
import uuid
from pathlib import Path

ENV_ONESHOT = "HW_RUN_PI_ONESHOT"  # 1 возвращает старый разовый режим (--mode json), смена недоступна
REQUEST = "switch.request.json"
REPLY = "switch.reply.json"
RECORD = "switch.json"  # запись о смене в папке задания: общая для всех попыток и процессов
# ожидает | подтверждена | model_mismatch | model_unverified | отказ — смигрировано в README
WAITING, CONFIRMED, MISMATCH, UNVERIFIED, REFUSED = "ожидает", "подтверждена", "model_mismatch", "model_unverified", "отказ"
ACTIVE = (CONFIRMED,)
TRANSITIONS = {
    WAITING: {"target": CONFIRMED, "unsigned": UNVERIFIED, "other": MISMATCH, "end": UNVERIFIED},
    CONFIRMED: {"target": CONFIRMED, "unsigned": UNVERIFIED, "other": MISMATCH, "end": CONFIRMED},
    UNVERIFIED: {"target": UNVERIFIED, "unsigned": UNVERIFIED, "other": MISMATCH, "end": UNVERIFIED},
    MISMATCH: {event: MISMATCH for event in ("target", "unsigned", "other", "end")},
}
for transitions in TRANSITIONS.values():
    transitions["storage_failure"] = UNVERIFIED
    transitions["turn_unsigned"] = transitions["unsigned"]
    transitions["end_without_turn"] = transitions["end"]


def next_state(state, event):
    return TRANSITIONS[state][event]

REPLY_WAIT_S = 30.0
SETTLED_DRAIN_S = 5.0  # после agent_settled: не дольше этого ждать хода с целью
POLL_S = 0.05
PROMPT_ID = "hw-prompt"
SECOND_SWITCH = "одна замена уже была: дождись конца задания и запусти новое на следующей ступени"
UNVERIFIED_REPLY = "смена не подтверждена ходом к концу задания"
REQUEST_LIMIT = 65536

# Автопродолжение незаконченного исполнителя (владелец 10.12): агент в том же rpc-сеансе
# получает продолжение до закрытия stdin. Маркер HW-INCOMPLETE модель пишет по инструкции
# в суффиксе задания; фразы — запасной признак самоотчёта, малый и проверенный список.
MAX_AUTO_CONTINUE = 2
CONTINUE_START_S = 60.0  # после дубля agent_settled ждать первого события продолжения не дольше
# stopReason хода, текст которого — отчёт: только нормальный конец (белый список, а не
# перечень исключений: toolUse, length, error, aborted и будущие значения отчётом не считаются)
REPORT_STOPS = ("stop", None)
# события, которыми pi начинает прогон: только они снимают ожидание продолжения
RUN_START_EVENTS = ("agent_start", "turn_start", "message_start")
CONTINUE_PROMPT = (
    "Продолжай ту же задачу с того места, где остановился: сделай оставшееся. "
    "Не перепроверяй уже сделанное. Закончи, только когда всё сделано или упёрся "
    "в настоящий блокер (назови его)."
)
HW_INCOMPLETE_RE = re.compile(r"^\s*(?:\*\*)?HW-INCOMPLETE(?:\*\*)?\s*:", re.IGNORECASE)
INCOMPLETE_LEAD_CHARS = 300  # итог отчёта: первая фраза-две
INCOMPLETE_PHRASES = ("не реализован", "не завершён", "не завершен", "не сделан",
                       "не выполнил", "не выполнено", "не выполнена", "выполнена частично",
                       "выполнен частично", "выполнено частично", "выполнен только",
                       "выполнена только", "выполнено только", "коммит не создан",
                       "остановлена без изменений",
                       "not implemented", "not finished", "partially done", "remaining work")
# «не готов» — только целым словом: «не готовил» (работа могла быть сделана) не в счёт
NOT_READY_RE = re.compile(r"не готов(?:а|о|ы)?(?![а-яё])")
# Внешний блокер (доступ, окружение, слот, красный набор) продолжением не снимается:
# второй и третий ход только потратят токены, отчёт идёт координатору как есть. Признак —
# тот же формат, что у честного блокера hw-run: строка, начатая с «Блокер:/Blocker:» или
# ENV_PROBLEM, вне блоков кода. Слово «блокер» внутри фразы не считается: «остальные
# блокеры остаются» пишут и о своей недоделанной работе (сверка по архиву заданий).
BLOCKER_LINE_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:Блокер|Blocker|ENV_PROBLEM)(?:\*\*)?\s*:",
                             re.IGNORECASE)
# Отчёт, начатый словом «Готово»/«Done», — сданная работа: «по условию коммит не создан» или
# «экспорт не реализован — вне задачи» ниже не повод для продолжения (ревью sol-pi 10.12).
DONE_LEAD_RE = re.compile(r"^\s*(?:\*\*)?(?:готово|done)(?![\w-])", re.IGNORECASE)


FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")  # CommonMark: отступ ограды не больше трёх пробелов


def _blocker_line(text: str) -> bool:
    """Строка «Блокер:/Blocker:/ENV_PROBLEM:» в начале строки вне блоков кода. Ограду
    закрывает только строка из того же знака не короче открывшей (как в CommonMark):
    вложенные ``` внутри ```` — часть примера."""
    fence = None
    for line in text.splitlines():
        match = FENCE_RE.match(line)
        if match:
            mark = match.group(1)
            if fence is None:
                fence = mark
                continue
            if mark[0] == fence[0] and len(mark) >= len(fence) and not line.strip()[len(mark):].strip():
                fence = None
            continue
        if fence is None and BLOCKER_LINE_RE.match(line):
            return True
    return False


def incomplete_report(text) -> bool:
    """Сообщает ли финальный ответ, что задача не сделана и её стоит продолжить: маркер
    HW-INCOMPLETE в первой строке или одна из фраз самоотчёта в итоге. Пустой и нестроковый
    текст — нет; строка блокера или ENV_PROBLEM — нет (продолжение их не снимет); отчёт,
    начатый с «Готово», без маркера — нет."""
    if not isinstance(text, str) or not text.strip():
        return False
    # фразы ищутся только в начале отчёта (итог): «X не реализован — вне задачи» глубже в
    # готовом отчёте не стоит лишнего продолжения и токенов
    stripped = text.strip()
    if _blocker_line(text):  # исходный текст: отступ первой строки решает, ограда ли это
        return False  # блокер важнее маркера: продолжение его не снимет
    if HW_INCOMPLETE_RE.search(stripped.split("\n", 1)[0]):
        return True
    if DONE_LEAD_RE.match(stripped):
        return False
    lead = stripped[:INCOMPLETE_LEAD_CHARS].lower()
    return any(phrase in lead for phrase in INCOMPLETE_PHRASES) or bool(NOT_READY_RE.search(lead))


def reply_path(job: Path, request_id) -> Path:
    if not isinstance(request_id, str) or not request_id:
        return job / REPLY
    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
    return job / f"switch.reply.{digest}.json"


def oneshot() -> bool:
    return os.environ.get(ENV_ONESHOT, "") not in ("", "0")


def rpc_argv(argv: list[str]) -> list[str]:
    """Старая команда pi (--mode json, промпт последним) -> rpc без промпта: он идёт через stdin."""
    out = list(argv[:-1])
    out[out.index("--mode") + 1] = "rpc"
    return out


def write_private_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    os.replace(tmp, path)


def create_private_json(path: Path, data: dict) -> None:
    """Атомарно создать файл, а если он уже есть, FileExistsError: чужой запрос не затирается."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    write_private_json(tmp, data)
    try:
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def _read_json(path: Path) -> dict:
    """Только обычный файл своего владельца с правами 0600: FIFO и ссылки не открываются и не виснут."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > REQUEST_LIMIT):
            raise ValueError("not a private regular file")
        data = json.loads(handle.read(REQUEST_LIMIT).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def read_record(job: Path) -> tuple[dict | None, str | None]:
    """(запись о смене, причина отказа). Отсутствие файла не ошибка; больной или чужой файл
    счётчик не обнуляет, а запрещает новые смены: вторая замена опаснее отказа."""
    try:
        data = _read_json(Path(job) / RECORD)
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError):
        return None, "запись о смене не читается"
    if not isinstance(data.get("to"), str) or not data["to"] or not isinstance(data.get("state"), str):
        return None, "запись о смене не разобрана"
    return data, None


def confirmed_key(job: Path) -> str | None:
    """Действующая модель задания по записи: цель подтверждённой смены, иначе None."""
    record, _ = read_record(job)
    return record["to"] if record is not None and record["state"] in ACTIVE and record.get("count", 1) else None


class Driver(threading.Thread):
    """Ведёт один rpc-сеанс pi: prompt, события, set_model, закрытие stdin по agent_settled."""

    def __init__(self, proc, job: Path, prompt: str, current_key: str, on_switch=None, resolve=None,
                 inherited_record=None, task_mode=None, on_continue=None, may_continue=None,
                 continues_used=0):
        super().__init__(daemon=True, name="hw-run-pi-rpc")
        self.proc, self.job, self.prompt = proc, Path(job), prompt
        self.key = current_key
        self.on_switch = on_switch  # вызывается при каждом переходе записи о смене
        self.task_mode = task_mode  # автопродолжение — только для исполнителя (implementation)
        self.on_continue = on_continue  # вызывается при каждом автопродолжении
        # спрашивается прямо перед отправкой: задание не отменено и срок не вышел (отмену и
        # таймаут надзор пишет раньше, чем драйвер узнаёт о смерти процесса)
        self.may_continue = may_continue
        self._continues_used = continues_used  # продолжения прежних попыток того же задания
        self.resolve = resolve  # ключ ростера -> план (provider, resolved_model_id), иначе исключение
        self.plans: dict[str, dict] = {}
        self.switches: list[dict] = []
        self.stop = threading.Event()
        self._lock = threading.Lock()  # всё, что отдаётся наружу, копируется под этим замком
        self._out = bytearray()
        self._buf = b""
        self._settled = False
        self._drain_until: float | None = None
        self._ord = 0  # место события в потоке: важен только порядок, не момент чтения
        self.turns: list[dict] = []  # завершённые ходы: модель из события самого хода
        self._inflight = 0  # место в потоке начала идущего хода
        self.auto_continues = 0  # отправленные автопродолжения: не больше MAX_AUTO_CONTINUE
        self._final_text = ""  # текст последнего хода: по нему решается автопродолжение
        self._final_stop = None  # stopReason последнего хода: error/aborted не продолжаются
        # Последний финальный отчёт исполнителя (не стирается при продолжении): по нему в
        # finish() решается incomplete_reported — одно правило для всех путей конца (предел,
        # отказ pi, обрыв stdin, выход процесса, отмена), а не флаг в каждой ветке.
        self._last_report = ""
        # продолжение отправлено, новый прогон ещё не дал событий: повторный agent_settled
        # прошлого прогона не закрывает stdin
        self._continue_pending = False
        self._stale_settled_at: float | None = None  # момент отправки продолжения, до его начала
        self._epipe = False
        self._initial_key = current_key
        self._record: dict | None = None  # запись о смене: память зеркалит диск
        self._sent: dict | None = None  # отправленная команда set_model: id и чей это запрос
        self._after = 0  # отметка: место в потоке отправки; ходы, начатые раньше, смену не доказывают
        self._response_at: int | None = None  # успешный ответ pi отмечает границу для чужих подписей
        self._confirmed_before_start = False  # запись унаследована уже подтверждённой
        self._stop_deadline: float | None = None
        record, _ = read_record(self.job)
        record = inherited_record if inherited_record is not None else record
        if record is not None:
            self._inherit(record)

    def _inherit(self, record: dict) -> None:
        """Запись прошлой попытки: все ходы здесь начаты после отметки, план для итога известен."""
        self._record = record
        self.switches = [record]
        self.plans[record["to"]] = record["plan"]
        self._confirmed_before_start = record["state"] in ACTIVE
        self.key = record["to"] if self._confirmed_before_start else self.key

    # --- запись в stdin без блокировки: pi может ещё не читать, а промпт до 125 КБ ---
    def _send(self, obj: dict) -> None:
        self._out += json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"

    def _flush(self) -> None:
        if not self._out or self.proc.stdin is None or self.proc.stdin.closed:
            return
        try:
            written = os.write(self.proc.stdin.fileno(), bytes(self._out))
            del self._out[:written]
        except BlockingIOError:
            pass
        except OSError:  # pi уже закрыл stdin или умер: дальше только дочитать вывод
            self._out.clear()
            self._settled = True
            self._epipe = True

    def _close_stdin(self) -> None:
        try:
            if self.proc.stdin is not None and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except OSError:
            pass

    def _reply(self, ok: bool, **fields) -> None:
        with_job = {"ok": ok, "at": time.time(), **fields}
        try:
            write_private_json(reply_path(self.job, fields.get("request_id")), with_job)
        except OSError:
            pass

    def _announce(self, record: dict) -> None:
        if self.on_switch is not None:
            try:
                self.on_switch(dict(record), [dict(record)])  # действующая, не опоздавшая
            except Exception:  # след не должен ронять задание
                pass

    def _announce_continue(self, key: str) -> None:
        if self.on_continue is not None:
            try:
                self.on_continue(self._continues_used + self.auto_continues, key)
            except Exception:  # след не должен ронять задание
                pass

    def _store(self) -> None:
        try:
            write_private_json(self.job / RECORD, dict(self._record))
        except OSError:
            state = self._record["state"]
            self._record.update(state=next_state(state, "storage_failure") if state in TRANSITIONS else UNVERIFIED,
                                storage_failed=True, reason="не удалось сохранить запись о смене")
            self.key = self._record["from"]
            try:
                fd = os.open(self.job / RECORD, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                        raise OSError("небезопасная запись о смене")
                    os.ftruncate(fd, 0)
                finally:
                    os.close(fd)
            except OSError:
                pass  # не удалять запись: на диске остаётся счётчик, в памяти отзыв

    def _queue(self, ident: str, request: dict) -> None:
        """Отправить смену: запись становится «ожидает» в момент отправки, счётчик тратится
        здесь и только здесь (инварианты A, C, E)."""
        plan = request["_plan"]
        record = {"state": WAITING, "to": request["to_key"], "from": self.key,
                  "by": request.get("by") or "unknown", "at": time.time(),
                  "after_turn": len(self.turns), "count": 1, "from_turn": None,
                  "request_id": request.get("id"),
                  "plan": {k: plan[k] for k in (
                      "provider", "quota", "quota_key", "resolved_model_id", "model_key",
                      "agent", "efforts", "human_effort", "effort_reason_in", "choice_named",
                      "effort_fallbacks", "effort_adopt", "effort_proposed", "requested_effort",
                      "native_effort_token", "effort_source", "effort_reason", "warnings") if k in plan}}
        with self._lock:
            write_private_json(self.job / RECORD, record)
            self._record, self.switches = record, [record]
            self.plans[record["to"]] = record["plan"]
            self._sent = {"id": ident, "request_id": record["request_id"]}
            self._after = self._ord
        self._send({"id": ident, "type": "set_model", "provider": plan["provider"],
                    "modelId": plan["resolved_model_id"]})
        self._announce(record)

    # --- события pi ---
    def _event(self, event: dict) -> None:
        self._ord += 1
        kind = event.get("type")
        message = event.get("message") or {}
        if self._continue_pending and kind in RUN_START_EVENTS:
            self._continue_pending = False  # продолженный прогон начался
            self._stale_settled_at = None
            self._settled = False  # дубль settled прошлого прогона не закрывает stdin этому
        if kind == "message_start" and message.get("role") == "assistant":
            self._inflight = self._ord
        elif kind == "message_end" and message.get("role") == "assistant":
            self._turn(message.get("model"))  # ход завершён только по его концу: подпись решает
            self._final_turn(message)  # финальный текст хода: решение автопродолжения на agent_settled
        elif kind == "agent_settled":
            self._settled_event(event)
        elif kind == "response":
            self._response(event)

    def _final_turn(self, message: dict) -> None:
        """Текст и stopReason последнего хода: финал текущего прогона, им решается продолжение."""
        self._final_stop = message.get("stopReason")
        self._final_text = "".join(
            part.get("text", "") for part in (message.get("content") or [])
            if isinstance(part, dict) and part.get("type") == "text")
        if self._final_text.strip() and self._final_stop in REPORT_STOPS:
            # отчёт — только текст нормально законченного хода: пустой ход, реплика перед
            # инструментом, обрезка по длине, обрыв с ошибкой или прерыванием прежний отчёт
            # не затирают
            self._last_report = self._final_text

    def _settled_event(self, event: dict) -> None:
        """agent_settled: конец прогона. Исполнитель с отчётом о незаконченной задаче получает
        ещё одно продолжение в том же сеансе (до MAX_AUTO_CONTINUE). Аварийный конец (отмена,
        убийство, отказ хода), идущая смена и закрытый stdin продолжения не получают; пометку
        итога ставит finish() по последнему отчёту."""
        if self._continue_pending:
            # agent_settled до начала продолжения — дубль прошлого прогона: stdin не закрываем;
            # срок начала (CONTINUE_START_S) идёт с отправки продолжения
            return
        self._settled = True
        if self.task_mode != "implementation":
            return  # ревью/совет/проверка не продолжаются: это судьба только исполнителя
        if (event.get("aborted") or self._final_stop in ("error", "aborted")
                or self.stop.is_set()
                or (self.proc is not None and self.proc.poll() is not None)):
            return  # конец не по отчёту исполнителя: продолжение неуместно
        if (self.proc is None or self.proc.stdin is None or self.proc.stdin.closed):
            return  # отправить продолжение уже некуда
        if self._record is not None and self._record["state"] == WAITING:
            return  # смена модели важнее: поток и так ждёт ход с целью
        if not incomplete_report(self._final_text):
            return
        if self._continues_used + self.auto_continues >= MAX_AUTO_CONTINUE:
            return  # предел: пометку итога ставит finish() по последнему отчёту
        if self._send_continue():
            self._announce_continue(self.key)

    def _send_continue(self) -> bool:
        """Продолжение пишется в stdin изнутри may_continue(send): hw_run держит замок задания
        (тот же, под которым cancel пишет cancelled) от проверки статуса и срока до записи.
        Отказ или сбой проверки — продолжения нет."""
        sent = False

        def send() -> None:
            # Одна попытка записи под замком вызывающего, сразу после его проверки статуса и
            # срока: строка промпта короче PIPE_BUF, write в трубу атомарен — либо вся, либо
            # EAGAIN. Не ушла — продолжения нет, в очереди она не остаётся (запись после отмены
            # или срока невозможна).
            nonlocal sent
            if self._out or self.proc.stdin is None or self.proc.stdin.closed:
                return  # в очереди чужая команда или писать некуда: не смешиваем
            self._send({"id": PROMPT_ID, "type": "prompt", "message": CONTINUE_PROMPT})
            self._flush()
            if self._out:
                self._out.clear()
                return
            if self.proc.stdin.closed or self._epipe:
                return
            self._final_text = ""  # повторный agent_settled без нового хода не продолжает дважды
            self._settled = False
            self._drain_until = None
            self.auto_continues += 1
            self._continue_pending = True
            self._stale_settled_at = time.monotonic()  # срок начала продолжения
            sent = True
        if self.may_continue is None:
            send()
        else:
            try:
                self.may_continue(send)
            except Exception:
                pass
        if not sent:
            self._settled = True
            self._final_text = ""  # дубль agent_settled не повторяет попытку по тому же отчёту
        return sent

    def _turn(self, model) -> None:
        """Завершённый ход помощника: подпись решает подтверждение и липкое расхождение (B, C, D)."""
        with self._lock:
            self.turns.append({"model": model, "start": self._inflight})
            record, state = self._record, None
            if (record is not None and not record.get("storage_failed")
                    and record["state"] in TRANSITIONS and self._inflight > self._after):
                target = record["plan"]["resolved_model_id"]
                event = "turn_unsigned" if not model else "target" if model == target else "other"
                if (record["state"] == WAITING and event != "target"
                        and (self._response_at is None or self._inflight <= self._response_at)):
                    return  # ход мог начаться до обработки команды, даже если прочитан позже
                state = next_state(record["state"], event)
                if state != record["state"]:
                    record["state"] = state
                    if state == UNVERIFIED:
                        record["unverified_cause"] = "turn"
                    if state == CONFIRMED:
                        record["from_turn"], self.key = len(self.turns), record["to"]
                    self._store()
                    state = record["state"]
                else:
                    state = None
        if state == CONFIRMED:
            self._reply(True, request_id=record.get("request_id"), **{"from": record["from"], "to": record["to"],
                                                                       "from_turn": record["from_turn"]})
        if state is not None:
            self._announce(record)

    def _response(self, event: dict) -> None:
        if event.get("id") == PROMPT_ID:
            handled = (event.get("data") or {}).get("disposition") == "handled"
            if event.get("success") is False or handled:
                self._settled = True  # запуска не будет: agent_settled ждать нечего
                self._continue_pending = False  # продолжение не принято: ждать его нечего
            return
        if self._sent is None or event.get("id") != self._sent["id"]:
            return
        if event.get("success") is True:
            if self._response_at is None:
                self._response_at = self._ord
            return  # ответ — только отметка в потоке, не подтверждение смены
        record = self._record
        if record is None or record["state"] != WAITING:
            return  # опоздавший ответ не перекрывает ни ход с целью, ни более ранний отказ
        reason = "pi отклонил смену: " + str(event.get("error") or "без причины")[:200]
        with self._lock:
            record["state"], record["reason"] = REFUSED, reason
            self._store()
        self._announce(record)
        self._reply(False, request_id=self._sent["request_id"], reason=record["reason"])
    def _ingest(self, data: bytes) -> None:
        self._buf += data
        *lines, self._buf = self._buf.split(b"\n")  # только LF: U+2028 внутри строки JSON допустим
        for raw in lines:
            raw = raw.strip()
            if raw.startswith(b"{"):
                try:
                    event = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict):
                    self._event(event)

    # --- запрос на смену ---
    def _take_request(self) -> None:
        path = self.job / REQUEST
        if not os.path.lexists(path):
            return
        try:
            request = _read_json(path)
        except Exception:  # любой сбой разбора (в т.ч. RecursionError) = отказ, задание живёт
            request = None
        try:
            os.unlink(path)
        except OSError:
            pass
        expires = request.get("expires_at") if request else None
        if isinstance(expires, (int, float)) and not isinstance(expires, bool) and time.time() > expires:
            return  # команда уже сдалась и никого не ждёт
        if request is None or not isinstance(request.get("to_key"), str) or not request["to_key"]:
            self._reply(False, reason="запрос смены не разобран")
            return
        record, error = read_record(self.job)  # счётчик читается с диска до отправки (инвариант E)
        if error is not None:
            self._reply(False, request_id=request.get("id"), reason=error)
        elif ((self._record is not None and self._record.get("count", 1) >= 1)
              or (record is not None and record.get("count", 1) >= 1)):
            self._reply(False, request_id=request.get("id"), reason=SECOND_SWITCH)  # лимит замен первый
        elif self._settled or (self.proc is not None and self.proc.poll() is not None):
            self._reply(False, request_id=request.get("id"), reason="задание уже заканчивается")
        elif request["to_key"] == self.key:
            self._reply(False, request_id=request.get("id"), reason=f"задание уже идёт на {self.key}")
        else:
            try:  # provider и model_id берутся только из ростера, файл их не задаёт
                plan = self.resolve(request["to_key"]) if self.resolve else None
                if not plan:
                    raise ValueError("проверка ростера недоступна")
            except Exception as exc:
                self._reply(False, request_id=request.get("id"), reason=str(exc)[:200] or "замена не прошла проверку")
                return
            request["_plan"] = plan
            try:
                self._queue("hw-switch-1", request)
            except OSError as exc:
                self._reply(False, request_id=request.get("id"), reason=f"не удалось сохранить запись: {exc}")

    def _settle(self) -> None:
        """Конец задания без хода с целью: явное «не подтверждена», новая модель нигде не публикуется."""
        record = self._record
        if record is None or record["state"] != WAITING:
            return
        with self._lock:
            record["state"], record["reason"] = next_state(record["state"], "end_without_turn"), UNVERIFIED_REPLY
            record["unverified_cause"] = "end_without_turn"
            self._store()
        self._reply(False, request_id=record.get("request_id"), reason=UNVERIFIED_REPLY)
        self._announce(record)

    def run(self) -> None:
        try:
            self._loop()
        finally:
            self._settle()
            self._close_stdin()

    def _loop(self) -> None:
        try:
            if self.proc.stdin is not None:
                os.set_blocking(self.proc.stdin.fileno(), False)
        except OSError:
            return
        self._send({"id": PROMPT_ID, "type": "prompt", "message": self.prompt})
        try:
            fd = os.open(self.job / "stdout.txt", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            handle = os.fdopen(fd, "rb")  # на каталоге/особых файлах бросает OSError сразу
        except OSError:
            return
        with handle:
            while True:
                self._flush()  # момент записи команды не участвует в расчёте ходов: подпись хода решает
                try:
                    data = handle.read(65536)
                except OSError:  # stdout стал нечитаем: поток кончается, не роняя задание
                    return
                if data:
                    self._ingest(data)
                # Срок начала продолжения — после разбора уже пришедших событий (начало, успевшее
                # в stdout, засчитывается) и на каждом круге (поток дублей его не откладывает).
                if (self._continue_pending and self._stale_settled_at is not None
                        and time.monotonic() - self._stale_settled_at >= CONTINUE_START_S):
                    # перед решением — всё, что pi уже записал (драйвер мог быть занят замком):
                    # ограниченная дочитка, начало в ней снимает ожидание
                    self._read_available(handle)
                if (self._continue_pending and self._stale_settled_at is not None
                        and time.monotonic() - self._stale_settled_at >= CONTINUE_START_S):
                    # продолжение отправлено, а новый прогон за срок не начался: конец без него
                    # (run закроет stdin)
                    self._continue_pending = False
                    self._stale_settled_at = None
                    self._settled = True
                    return
                if data:
                    continue
                if self.stop.is_set():
                    self._drain(handle, self._stop_deadline or float("inf"))  # хвост до конца файла
                    return
                if self._settled and not self._out:
                    if self._record is None or self._record["state"] != WAITING:
                        return
                    if self._drain_until is None:
                        self._drain_until = time.monotonic() + SETTLED_DRAIN_S  # предел, не бесконечность
                    elif time.monotonic() >= self._drain_until:
                        return  # наконец отметит смену без хода с целью не подтверждённой
                if self.proc.poll() is not None:
                    self._drain(handle, float("inf"))  # писатель мёртв: хвост окончателен
                    return
                self._take_request()
                time.sleep(POLL_S)

    def _read_available(self, handle, limit: int = 64) -> None:
        """Разобрать уже записанное в stdout, не дольше limit порций: поток дублей не держит."""
        for _ in range(limit):
            try:
                data = handle.read(65536)
            except OSError:
                return
            if not data:
                return
            self._ingest(data)
            if not self._continue_pending:
                return

    def _drain(self, handle, deadline: float) -> None:
        """Хвост до конца файла; общий срок не даёт зависнуть на живом писателе."""
        while True:
            try:
                tail = handle.read(65536)
            except OSError:  # закрытый или заменённый stdout: то же, что конец файла
                return
            if tail:
                self._ingest(tail)
                continue
            if self.proc.poll() is not None or time.monotonic() >= deadline:
                return
            time.sleep(POLL_S)

    def _final_key_locked(self) -> str:
        """Модель последнего хода по подписям: смена без хода на новой модели не действовала."""
        record = self._record
        if record is not None and record["state"] in ACTIVE and (
                self._confirmed_before_start or record["from_turn"] <= len(self.turns)):
            return record["to"]
        return record["from"] if record is not None else self._initial_key

    def final_key(self) -> str:
        with self._lock:
            return self._final_key_locked()

    def finish(self, wait_s: float = 3.0) -> dict:
        """Итог смен к остановке: поток чтения ждём до конца, снимок один и под замком.
        incomplete=True значит, что поток не завершился за срок: итогу верить нельзя."""
        self._stop_deadline = time.monotonic() + wait_s  # общий срок дочитки для потока чтения
        self.stop.set()
        self.join(wait_s)
        self._close_stdin()
        with self._lock:  # копия: итог и ключ из одного снимка, поток их больше не меняет
            return {"switches": [dict(record) for record in self.switches],
                    "plans": {key: dict(plan) for key, plan in self.plans.items()},
                    "final_key": self._final_key_locked(),
                    "incomplete": self.is_alive(),
                    "auto_continues": self.auto_continues,
                    "incomplete_reported": (self.task_mode == "implementation"
                                            and incomplete_report(self._last_report))}
