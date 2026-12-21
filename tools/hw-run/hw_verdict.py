#!/usr/bin/env python3
"""Один разбор ответа ревьюера — для hw_accept (строгий путь) и для координатора (обычный).

Вход: текст ответа, ожидаемый SHA (или None), уровень пути (strict=True — строгий).
Выход: словарь {verdict, sha, blocking, notes, reasons}. Принимающий итог (ПРИНЯТО,
«ПРИНЯТО с заметками», в том числе понижение ВОЗВРАТ → заметки) возможен только для ответа,
разобранного ЦЕЛИКОМ (задача #185, круг 5: запретный список не закрывается, грамматика
разрешительная). Всё, что разбор не понимает, принятием не становится:
  * JSON-объект {verdict, sha, reasons[, findings]} — один на весь ответ, без повторных ключей
    на любом уровне (иначе «НЕ ПРИНЯТО»: последнее значение молча побеждало бы) и с ключами
    верхнего уровня только из этого списка (лишний ключ при принимающем итоге — «НЕ ПРИНЯТО»).
    Находка — объект с полями file, line, severity, scenario, class, evidence; заметка только при
    severity ровно «note» (с учётом регистра); иное значение, нестрока или отсутствие поля —
    блокирующая находка;
  * текстовая форма — грамматика принимающего ответа (после обрезки пустых строк по краям):
    строка 1 «ВЕРДИКТ: <слово>» (обрамляющие **, регистр слова ВЕРДИКТ любой; слово — ПРИНЯТО |
    ПРИНЯТО с заметками | ВОЗВРАТ); следующая непустая строка «SHA: <hex>» и больше ничего
    (строчные [0-9a-f], 40 или 64 знака; при заданном ожидаемом SHA — точно он); далее пустые
    строки, пункты «- `путь:строка` · **note** · текст» (также **заметка**; пометка
    **blocking**/«блокирующ*» — та же форма; маркер списка или номер, путь без пробелов) и
    продолжения открытого пункта с отступом от двух пробелов, не начинающиеся с # или маркера
    списка и без яда: blocking (кроме non-blocking), блокирующ (кроме неблокирующ), ```, ~~~,
    «вердикт», «verdict», «sha:» (подстрокой, без учёта регистра). Любая другая строка где угодно —
    проза, заголовок #, вторая строка SHA, ограда, пункт иной формы — делает принимающий итог
    невозможным: слово ВОЗВРАТ → ВОЗВРАТ со списком увиденных находок, принимающее слово →
    «НЕ ПРИНЯТО» с причиной «ответ не по грамматике: строка N», на обоих путях.
    Слово вердикта читается из заголовка «ВЕРДИКТ: …» первой или последней непустой строки
    (нынешний формат Codex и прежний якорь); прежний якорь принимающим не бывает — ответ не по
    грамматике. Заголовки из середины ответа сверяются с ним: разные слова — «НЕ ПРИНЯТО»,
    неизвестное слово любого заголовка — VerdictError; заголовок только в середине — не вердикт
    (SEC-05а). Заголовки и находки закрытых блоков кода (CommonMark) — данные, не вердикт;
    сам блок в ответе — нарушение грамматики.

Правило обычного пути (задача #185): возврат только за блокирующую находку.
ВОЗВРАТ ответа по грамматике, где есть находки и все — заметки, становится «ПРИНЯТО с
заметками»; без находок серьёзность неизвестна — возврат остаётся: лишний возврат дешевле
ложного принятия. Принимающее слово вместе с блокирующей находкой — противоречие: ВОЗВРАТ на
обоих путях. Принимающий итог засчитывается, только если ожидаемый SHA не задан или названный
ответом SHA (поле sha, строка «SHA: …») — та же строка, что ожидаемый. Проверка SHA идёт после
понижения: понижение не даёт принятие на чужом SHA. Строгий путь (деньги, прод, данные
клиентов, секреты, доступы, необратимое; приёмка диффа hw_accept) — проверка полная: ВОЗВРАТ
остаётся ВОЗВРАТ при любой находке. Пустой ответ или текст без вердикта — VerdictError (сбой
модели, а не вердикт); неизвестный вердикт, плохие reasons/findings, разные слова заголовков
и принимающее слово без своего SHA — вердикт «НЕ ПРИНЯТО». «ПРИНЯТО с заметками»
засчитывается как принятие.
"""

# ruff: noqa: RUF001, RUF002 -- слова вердикта кириллицей нарочно.
from __future__ import annotations

import json
import re

ACCEPTED = "ПРИНЯТО"
ACCEPTED_WITH_NOTES = "ПРИНЯТО с заметками"
REJECTED = "НЕ ПРИНЯТО"
RETURNED = "ВОЗВРАТ"

# Слова текстовой формы. «ПРИНЯТО с заметками» есть только у нынешнего вида: прежний якорь
# hw_run знает три слова (ACCEPT|ПРИНЯТО|ВОЗВРАТ).
TEXT_WORDS = {"ACCEPT": ACCEPTED, "ПРИНЯТО": ACCEPTED, "ПРИНЯТО с заметками": ACCEPTED_WITH_NOTES, "ВОЗВРАТ": RETURNED}
ACCEPTING = (ACCEPTED, ACCEPTED_WITH_NOTES)  # без своего SHA не засчитываются
GRAMMAR_WORDS = (ACCEPTED, ACCEPTED_WITH_NOTES, RETURNED)  # слово строки 1 принимающего ответа
JSON_KEYS = ("verdict", "sha", "reasons", "findings")  # ключи верхнего уровня JSON-контракта
GRAMMAR_REASON = "ответ не по грамматике"  # начало причины «НЕ ПРИНЯТО» у ответа вне грамматики

# Заголовок вердикта — слово ВЕРДИКТ в любом регистре и двоеточие; обрамляющие ** и пробелы
# не важны; всё после двоеточия — слово вердикта.
HEAD_RE = re.compile(r"\**\s*вердикт\s*:\s*\**\s*(.*?)\s*\**", re.IGNORECASE)
# Строка «SHA: <hex>» грамматики: слово sha в любом регистре, обрамляющие ** и бэктики, строчные
# hex — 40 (git) или 64 (sha256) знака — и больше ничего.
# Ровно одна из форм: «SHA: h», «SHA: `h`», «**SHA:** h», «**SHA:** `h`», «**SHA: h**» (круг 5, Codex).
GRAMMAR_SHA_RE = re.compile(r"(?:\*\*SHA:\*\* |SHA: )(`?)([0-9a-f]{40}|[0-9a-f]{64})\1"
                            r"|\*\*SHA: ([0-9a-f]{40}|[0-9a-f]{64})\*\*")
# Ограда блока кода (CommonMark): три и больше обратных апострофов, до трёх отступов; info-строка
# без апострофов (строка с апострофом после ограды — не ограда). Открывает блок вне блока; внутри
# блока закрывает его только строка без info-строки и не короче открывающей.
FENCE_RE = re.compile(r"^ {0,3}(`{3,})([^`]*)$")

# Находка текста — пункт: маркер списка (-, *, +, •, тире, номер) с отступом или без либо
# (без отступа) жирное слово серьёзности или заголовок с ним в начале строки.
LIST_MARKER = r"(?:[-*+•—–]|\d{1,3}[.)])\s+"
SEVERITY_WORD = r"(?:блокирующ\w*|заметк\w*|(?:находка\s+)?низк\w*\s+важност\w*|notes?|blocking)(?!\w)"
LIST_ITEM_RE = re.compile(rf"^{LIST_MARKER}")
HEAD_ITEM_RE = re.compile(rf"^(?:\*+\s*{SEVERITY_WORD}|#+\s*{SEVERITY_WORD})", re.IGNORECASE)
# Пункт грамматики — «маркер `путь:строка` · **пометка** · текст» (путь без пробелов, регистр не
# важен). Заметка — пункт с пометкой note/заметка и без яда; пункт с пометкой blocking — та же
# форма, блокирующая. Всякий иной пункт — вне грамматики.
ITEM_RE = re.compile(r"^(?:- |\d{1,3}\. )`[^`\s]+:\d+` · \*\*(?:note|заметка|blocking|блокирующ\w*)\*\* · \S",
                     re.IGNORECASE)  # только «- » и одиночные пробелы ASCII вокруг «·»
NOTE_ITEM_RE = re.compile(r"^(?:- |\d{1,3}\. )`[^`\s]+:\d+` · \*\*(?:note|заметка)\*\* · \S", re.IGNORECASE)
# Продолжение пункта: отступ только из пробелов ASCII (не меньше двух); текст не начинается с
# маркера списка, номера или заголовка (иначе под заметкой прячется новый пункт).
CONT_INDENT_RE = re.compile(r"^ {2,}\S")
CONT_FORBIDDEN_START_RE = re.compile(r"^(?:[-*+•—–#]|\d+[.)])")
# Яд строки (подстрокой, без учёта регистра): слово blocking/блокирующ* — кроме составных
# non-blocking и неблокирующ*, ограда, слово «вердикт»/«verdict», «sha:».
POISON_RE = re.compile(r"blocking|блокирующ|```|~~~|вердикт|verdict|sha:", re.IGNORECASE)
COMPOUND_RE = re.compile(r"non-blocking|неблокирующ", re.IGNORECASE)
# Слово «verdict»/«вердикт» внутри имени файла с расширением (ASCII: путь, подчёркивания, точки;
# расширение — строчные латиница и цифры до 5 знаков) — не второй заголовок: `night_verdict.py`
# в ссылке или тексте заметки ядом не считается. Для blocking/блокирующ*, ограды и «sha:»
# правило прежнее (подстрокой: test_blocking.py — яд, круг 5).
VERDICT_WORD_RE = re.compile(r"вердикт|verdict", re.IGNORECASE)
# Границы токена — любой буквенный знак (\w с Юникодом): «мойverdict.py» и «verdict.pyфайл» —
# не ASCII-имя файла; точка конца предложения после имени («см. night_verdict.py.») допустима.
FILE_TOKEN_RE = re.compile(r"(?<![\w./-])[A-Za-z0-9_./-]*[A-Za-z0-9_-]\.[a-z0-9]{1,5}(?![\w/-]|\.[\w./-])")

# Имена своих модулей, юнитов и функций со словом verdict — тоже не второй заголовок (#890, #915).
# Закрытый список: по виду имени «final-verdict» от имени кода не отличить (три возврата #1100).
# Новое имя добавляется сюда. Действует только в ответе с принимающим заголовком: ВОЗВРАТ из-за
# имени в заметке не понижается.
CODE_NAMES = ("hw-night-verdict", "night_verdict", "hw_verdict", "verdict_screen", "verdict_replay",
              "choose_reviewer_verdict", "claim_verdict", "format_verdict", "parse_verdict", "policy_verdict",
              "read_verdict", "reconcile_verdicts", "record_review_verdict", "screen_verdict", "text_verdict",
              "verdict_evidence_question", "verdict_key", "verdict_of", "verdict_word", "_answer_verdict",
              "_has_verdict", "_json_verdict", "_parse_verdict", "_review_verdicts", "_round_verdict")
# Рядом с именем — только край строки, пробел или знак из перечня: всякий другой знак Юникода (в том
# числе комбинируемый) может быть частью чужого имени.
CODE_NAME_RE = re.compile(r"""(?:^|(?<=[\s`"'«(\[./]))(?:""" + "|".join(CODE_NAMES)
                          + r""")(?=[\s`"'»()\],;:!?./]|$)(?![\w.]{0,9}\.\.)""")


class VerdictError(RuntimeError):
    """Ответ не разбирается в вердикт: сбой модели или чужой текст, а не решение ревьюера."""


class _DuplicateKey(ValueError):
    """Повторный ключ JSON-объекта: json.loads молча взял бы последнее значение."""


def _rejected(sha: str | None, reason: str) -> dict:
    return {"verdict": REJECTED, "sha": sha, "blocking": [], "notes": [], "reasons": [reason]}


def _is_note(finding: dict) -> bool:
    """Находка JSON — заметка только при severity ровно «note» (регистр важен: «NOTE» —
    блокирующая, в отличие от текстового пути, где пометка пункта читается в любом
    регистре); иное значение, нестрока или отсутствие поля — блокирующая, независимо
    от scenario."""
    severity = finding.get("severity")
    return isinstance(severity, str) and severity == "note"  # ровно, без учёта регистра нет


def _split(findings: list) -> tuple[list, list]:
    blocking = [f for f in findings if not _is_note(f)]
    notes = [f for f in findings if _is_note(f)]
    return blocking, notes


def _same_sha(expected: str, given: object) -> bool:
    """Названный ответом SHA — та же строка, что ожидаемый: регистр не важен, префикс (короткий
    git-SHA) и более длинная строка — не совпадение."""
    return isinstance(given, str) and given == expected  # ровно та же строка


def _no_constant(name: str):
    """NaN/Infinity вне грамматики JSON: ответ с ними — ошибка разбора (→ «НЕ ПРИНЯТО»)."""
    raise _DuplicateKey(f"константа {name}")


def _json_pairs(pairs: list) -> dict:
    """object_pairs_hook: повторный ключ на любом уровне — ошибка разбора (→ «НЕ ПРИНЯТО»)."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateKey(str(key)[:40])
        obj[key] = value
    return obj


def _json_verdict(obj: dict, raw: str, sha: str | None, strict: bool) -> dict:
    """Контракт {verdict, sha, reasons[, findings]}: как в прежнем parse_verdict hw_accept,
    плюс находки. Пропущенное поле — VerdictError; неизвестное слово, плохой список, лишний
    ключ при принимающем итоге, чужой SHA у принимающего слова — «НЕ ПРИНЯТО» (не сбой)."""
    if not isinstance(obj, dict):
        raise VerdictError(f"разбор ответа не удался: ответ не объект: {raw[:120]!r}")
    try:
        verdict, reasons, verdict_sha = obj["verdict"], obj["reasons"], obj["sha"]
    except (KeyError, TypeError) as exc:
        raise VerdictError(f"разбор ответа не удался: в ответе нет поля {exc}") from exc
    if verdict not in (ACCEPTED, ACCEPTED_WITH_NOTES, REJECTED, RETURNED):
        return _rejected(sha, f"неизвестный вердикт: {verdict!r}")
    if not isinstance(reasons, list) or not reasons or not all(isinstance(r, str) for r in reasons):
        return _rejected(sha, f"reasons обязателен и должен быть непустым списком строк, получено: {reasons!r}")
    findings = obj.get("findings", [])
    if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
        return _rejected(sha, f"findings должен быть списком объектов, получено: {str(findings)[:200]!r}")
    blocking, notes = _split(findings)
    verdict = _settled(verdict, blocking, findings, strict)
    extra = sorted(set(obj) - set(JSON_KEYS))
    if verdict in ACCEPTING and extra:
        return _rejected(sha, f"лишние ключи объекта: {', '.join(extra)}")
    if verdict in ACCEPTING and sha is not None and not _same_sha(sha, verdict_sha):
        if not isinstance(verdict_sha, str) or not verdict_sha:
            return _rejected(sha, f"принятие без привязки к SHA {sha}: в ответе нет SHA (sha: {verdict_sha!r})")
        return _rejected(sha, f"ПРИНЯТО на чужом SHA {verdict_sha}, а не на head {sha}")
    return {"verdict": verdict, "sha": sha, "blocking": blocking, "notes": notes, "reasons": reasons}


def _settled(verdict: str, blocking: list, findings: list, strict: bool, *, parsed: bool = True) -> str:
    """Итоговое слово по находкам (одна нормализация для JSON и текста): на обычном пути
    ВОЗВРАТ полностью разобранного ответа (parsed), у которого есть находки и все — заметки,
    становится «ПРИНЯТО с заметками»; принимающее слово вместе с блокирующей находкой —
    противоречие, то есть ВОЗВРАТ на обоих путях."""
    if verdict == RETURNED and not strict and parsed and findings and not blocking:
        return ACCEPTED_WITH_NOTES
    if verdict in ACCEPTING and blocking:
        return RETURNED
    return verdict


def _rows(raw: str | None) -> list[tuple[str, bool]]:
    """Непустые строки ответа (как есть, с отступом) с признаком «в закрытом блоке кода» —
    для чтения слова вердикта и находок. Строки после незакрытой открывающей ограды остаются
    текстом (сама ограда — нет): слово вердикта в них всё ещё распознаётся, а принимающим
    такой ответ не делает грамматика (_grammar: ограда — нарушение), не эта разметка."""
    rows = [line for line in raw.splitlines() if line.strip()] if raw else []
    code: set[int] = set()
    block: list[int] = []  # строки открытого блока: кодом становятся только у закрытого
    opened: int | None = None  # длина открывающей ограды; None — вне блока
    for i, line in enumerate(rows):
        fence = FENCE_RE.match(line)
        if opened is None:
            if fence:
                block, opened = [i], len(fence.group(1))
        else:
            block.append(i)
            if fence and not fence.group(2).strip() and len(fence.group(1)) >= opened:
                code.update(block)
                block, opened = [], None
    if opened is not None:
        code.add(block[0])
    return [(line, i in code) for i, line in enumerate(rows)]


def _headers(rows: list[tuple[str, bool]]) -> list[tuple[int, str]]:
    """Заголовки вердикта: (номер строки, слово после двоеточия) для строк вне закрытых блоков
    кода, начинающихся (после ** и пробелов) с «ВЕРДИКТ:»/«Вердикт:» в любом регистре."""
    return [(i, match.group(1)) for i, (line, in_code) in enumerate(rows)
            if not in_code and (match := HEAD_RE.fullmatch(line.strip()))]


def _text_word(rows: list[tuple[str, bool]], headers: list[tuple[int, str]]) -> tuple[str | None, str | None]:
    """(слово вердикта, причина, почему его нет). Слово — заголовок в позиции вердикта (первая
    или последняя непустая строка), с которым согласны все заголовки ответа; неизвестное слово
    любого заголовка — VerdictError; (None, None) — вердикта в тексте нет (заголовок только
    в середине — SEC-05а: произвольный текст ответа вердиктом не становится)."""
    unknown = next((word for _, word in headers if word not in TEXT_WORDS), None)
    if unknown is not None:
        raise VerdictError(f"разбор ответа не удался: неизвестный вердикт: {unknown!r}")
    if not any(i in (0, len(rows) - 1) for i, _ in headers):
        return None, None
    words = {TEXT_WORDS[word] for _, word in headers}
    if len(words) > 1:
        return None, "два разных вердикта в одном ответе: " + ", ".join(word for _, word in headers)
    return words.pop(), None


def text_verdict(raw: str | None) -> str | None:
    """Слово вердикта текстовой формы в любом из двух видов (счёт «до» в реплее), без правила
    пути, без находок и без отказа за грамматику. Неизвестное слово, два разных вердикта в
    одном ответе, заголовок только в середине и текст без вердикта — None."""
    rows = _rows(raw)
    headers = _headers(rows)
    if not headers:
        return None
    try:
        word, _ = _text_word(rows, headers)
    except VerdictError:
        return None
    return word


def valid_message_id(message) -> bool:
    """messageID засчитывается, только если это строка, кодируемая в UTF-8 (без суррогатов):
    hw-review хранит её в доказательствах, и обе стороны читают id одинаково."""
    if not isinstance(message, str):
        return False
    try:
        message.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def opencode_messages(events: list) -> tuple[str, list[str]]:
    """(текст последнего сообщения, тексты ранних) из событий `opencode run --format json`:
    подряд идущие части одного part.messageID склеиваются; часть без id или без текста остаётся
    в текущем сообщении; id, снова появившийся после другого (перемежение), — ("", [весь текст]),
    то есть выбора нет."""
    last_texts, last_message, earlier, everything, closed = [], None, [], [], set()
    interleaved = False
    for event in events:
        if not isinstance(event, dict) or event.get("type") != "text":
            continue
        part = event.get("part") or {}
        text = part.get("text") or event.get("text") or ""
        message = part.get("messageID")
        if not valid_message_id(message):  # иное — как часть без id (#800)
            message = None
        everything.append(text)
        if interleaved:
            continue
        if text.strip() and message is not None and message != last_message:
            if message in closed:  # перемежение A → B → A: выбора нет (ревью #800)
                interleaved = True
                continue
            if last_message is not None:
                closed.add(last_message)
            if last_message is not None or last_texts:
                earlier.append("".join(last_texts))
            last_texts, last_message = [], message
        last_texts.append(text)
    if interleaved:
        return "", ["".join(everything)]
    return "".join(last_texts), earlier


# Ответ ревью OpenCode (opencode2) — общий выбор для hw-run и hw-review (PR #800).
# Ревьюер иногда пишет итог дважды (два полных ответа, второй с
# одной переписанной заметкой); склейка ломает грамматику. Последнее сообщение становится
# ответом, только если КАЖДОЕ раннее непустое сообщение само по себе — полный ответ по
# грамматике (весь текст, итог = слово заголовка) с тем же словом заголовка и тем же SHA.
# Отбрасываются только такие ответы
# целиком; обрывок, рабочая заметка, JSON, перемежение — не полный ответ, и тогда ответ
# остаётся склеенным (квитанции нет), как без этого выбора.
REVIEW_PICK_LIMIT = 64 * 1024  # больше — не разбираем ранние сообщения вовсе


def _full_answer(text: str) -> tuple[str, str] | None:
    """(слово заголовка, SHA) для ПОЛНОГО ответа: весь текст проходит грамматику (_grammar без
    нарушений, SHA назван), а итог разбора равен слову заголовка (ПРИНЯТО с блокирующей
    находкой — не полный ответ ПРИНЯТО); иначе None."""
    lines = text.strip().splitlines()
    if not lines:
        return None
    try:
        text.encode("utf-8")  # суррогат: доказательства hw-review не запишутся — выбора нет (#800)
        bad, sha = _grammar(lines)
        if bad is not None or sha is None:
            return None
        head = HEAD_RE.fullmatch(lines[0].strip())
        word = head.group(1) if head else None
        if word not in TEXT_WORDS or parse_verdict(text, strict=True)["verdict"] != TEXT_WORDS[word]:
            return None
    except (VerdictError, ValueError, RecursionError, IndexError):  # UnicodeEncodeError — ValueError
        return None
    return word, sha


def review_last_message(last: str, earlier: list) -> str | None:
    """Последнее сообщение как ответ ревью или None (оставить весь текст)."""
    if not isinstance(last, str) or not last.strip() or not isinstance(earlier, list):
        return None
    if not all(isinstance(text, str) for text in earlier):
        return None
    # surrogatepass: одиночный суррогат из JSON (\ud800) не роняет подсчёт (ревью #800)
    size = sum(len(text.encode("utf-8", "surrogatepass")) for text in [last, *earlier])
    if size > REVIEW_PICK_LIMIT:  # байты UTF-8, не символы
        return None
    kept = _full_answer(last)
    if kept is None:
        return None
    for text in earlier:
        if text.strip() and _full_answer(text) != kept:
            return None
    return last


def _without_verdict_word(match: re.Match) -> str:
    return VERDICT_WORD_RE.sub("x", match.group())


def _poisoned(text: str, accepting: bool = False) -> bool:
    if accepting:  # по исходному тексту: вычеркнутое non-blocking не должно склеить имя из списка
        text = CODE_NAME_RE.sub(_without_verdict_word, text)
    text = FILE_TOKEN_RE.sub(_without_verdict_word, COMPOUND_RE.sub("", text))
    return POISON_RE.search(text) is not None


def _starts_new(text: str) -> bool:
    """Строка начинается с # (заголовок) или маркера списка/номера — не продолжение пункта."""
    return text.startswith("#") or bool(LIST_ITEM_RE.match(text))


def _grammar(lines: list[str]) -> tuple[int | None, str | None]:
    """(номер с 1 первой строки, нарушающей грамматику принимающего ответа, или None; SHA второй
    непустой строки или None). Строка 1 — заголовок со словом из GRAMMAR_WORDS; следующая
    непустая — «SHA: <hex>» и больше ничего; далее пустые строки, пункты грамматики и
    продолжения открытого пункта (отступ от двух пробелов, без яда, не начало нового)."""
    numbered = list(enumerate(lines, 1))
    content = [(no, text) for no, line in numbered if (text := line.strip())]
    head = HEAD_RE.fullmatch(content[0][1])
    if not head or head.group(1) not in GRAMMAR_WORDS:
        return content[0][0], None
    if len(content) < 2:
        return len(lines) + 1, None
    sha_no, sha_text = content[1]
    if sha_no != content[0][0] + 1:  # SHA — строго следующая строка, без пустых между
        return content[0][0] + 1, None
    sha = GRAMMAR_SHA_RE.fullmatch(lines[sha_no - 1].rstrip("\n"))
    if not sha:
        return sha_no, None
    opened = False
    for no, line in numbered[sha_no:]:
        text = line.strip()
        if not text:
            continue
        if ITEM_RE.match(line.rstrip("\n")):  # пункт только с начала строки
            opened = True
        elif not (opened and CONT_INDENT_RE.match(line) and not CONT_FORBIDDEN_START_RE.match(text)
                  and not _poisoned(text, head.group(1) in ACCEPTING)):
            return no, None
    return None, sha.group(2) or sha.group(3)


def _items(rows: list[tuple[str, bool]]) -> list[list[str]]:
    """Пункты находок с продолжениями (строки без общих отступов): пункт открывает строка с
    маркером списка (с отступом или без) либо без отступа с жирным словом серьёзности или
    заголовком с ним в начале; строка с отступом при открытом пункте — его продолжение, без
    открытого пункта — новый пункт (серьёзность неизвестна); строка без отступа закрывает
    пункт. Строки закрытых блоков кода — не пункт и не продолжение."""
    items: list[list[str]] = []
    current: list[str] | None = None
    for line, in_code in rows:
        if in_code:
            continue
        text = line.strip()
        indented = line[0].isspace()
        starts = LIST_ITEM_RE.match(text) or (not indented and HEAD_ITEM_RE.match(text))
        if starts or (indented and current is None):
            current = [text]
            items.append(current)
        elif indented:
            current.append(text)
        else:
            current = None
    return items


def _severity(item: list[str], accepting: bool = False) -> str:
    """Заметка — пункт, первая строка которого в грамматике заметки и ни в одной строке которого
    нет яда; всякий другой пункт — блокирующая находка (нераспознанное принятием не становится)."""
    if NOTE_ITEM_RE.match(item[0]) and not any(_poisoned(line, accepting) for line in item):
        return "note"
    return "blocking"


def _text_findings(rows: list[tuple[str, bool]], accepting: bool) -> list[dict]:
    """Находки текста — все пункты вне закрытых блоков кода:
    {severity: blocking|note, text: первая строка пункта}."""
    return [{"severity": _severity(item, accepting), "text": item[0]} for item in _items(rows)]


def _text_form(raw: str, sha: str | None, strict: bool) -> dict | None:
    """Текстовая форма; None, если вердикта в тексте нет (заголовка нет вовсе или он только
    в середине ответа). Принимающее слово требует грамматики всего ответа (иначе «НЕ ПРИНЯТО»
    с номером строки); итоговое слово ВОЗВРАТ (в том числе принимающее слово с блокирующей
    находкой в грамматике) — ВОЗВРАТ со списком увиденных находок; при заданном ожидаемом
    SHA принимающий итог обязан назвать его."""
    rows = _rows(raw)
    headers = _headers(rows)
    if not headers:
        return None
    word, problem = _text_word(rows, headers)
    if problem:
        return _rejected(sha, problem)
    if word is None:
        return None
    findings = _text_findings(rows, word in ACCEPTING)
    blocking = [f for f in findings if f["severity"] == "blocking"]
    notes = [f for f in findings if f["severity"] == "note"]
    bad, given = _grammar(raw.splitlines())
    if word in ACCEPTING and bad is not None:
        return _rejected(sha, f"{GRAMMAR_REASON}: строка {bad}")
    verdict = _settled(word, blocking, findings, strict, parsed=bad is None)
    result = {"verdict": verdict, "sha": sha, "blocking": blocking, "notes": notes, "reasons": []}
    if verdict == RETURNED:
        return result
    if sha is not None and not _same_sha(sha, given):  # принимающий итог — только по грамматике, SHA назван
        return _rejected(sha, f"ПРИНЯТО на чужом SHA {given}, а не на head {sha}")
    return result


def parse_verdict(raw: str, sha: str | None = None, *, strict: bool = False) -> dict:
    """Разобрать ответ ревьюера: strict=False — обычный путь, strict=True — строгий.

    Весь raw.strip() должен быть одним JSON-объектом контракта (без повторных ключей); либо в
    тексте есть заголовок «ВЕРДИКТ: …»/«Вердикт: …» в позиции вердикта (первая или последняя
    непустая строка), иначе VerdictError. Принимающий итог текста — только по грамматике всего
    ответа. JSON-объект внутри текста ошибки не становится вердиктом.
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        raise VerdictError("разбор ответа не удался: пустой ответ")
    try:
        obj = json.loads(text, object_pairs_hook=_json_pairs, parse_constant=_no_constant)
    except _DuplicateKey as exc:
        return _rejected(sha, f"JSON с повторным ключом: {exc}")
    except ValueError as exc:
        verdict = _text_form(text, sha, strict)
        if verdict is not None:
            return verdict
        raise VerdictError(f"разбор ответа не удался: {text[:120]!r}: {exc}") from exc
    return _json_verdict(obj, text, sha, strict)


if __name__ == "__main__":  # ручная проверка: echo '<ответ>' | hw_verdict.py
    import sys

    try:
        print(json.dumps(parse_verdict(sys.stdin.read()), ensure_ascii=False, indent=1))
    except VerdictError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2)
