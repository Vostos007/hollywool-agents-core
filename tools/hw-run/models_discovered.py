"""Обзор моделей hw-run: `models --refresh` и `models --probe` (решение владельца 23.11.2026).

`--refresh` спрашивает у программ их каталоги и пишет models_discovered.json. `--probe` шлёт
по одному короткому запросу новым версиям разрешённых семейств в пустом read-only каталоге
под pasta + bwrap. `--agent X` ограничивает пробу связкой агента, а не меняет её права.

Какая версия подключается, решает orchestration/model_registry.py (family_block); здесь только
опрос программ, проба, файл и блок обзора для `hw-run models`. Платное, новое семейство и нового
провайдера проба не касается — их реестр только показывает.

Здесь же пишутся записи подъёмов (promotions.jsonl рядом с обзором, PR-4): запись promote
стоит у КАЖДОЙ версии, которую реестр может поставить умолчанием связки (инвариант 1 PR-4a:
у связки бывает несколько подъёмов подряд, откат новейшей возвращает запасную — и её запись
уже написана), и пишется она ДО записи состояния обзора (журнал раньше состояния: сбой
записи оставляет прежний маршрут, повторный запуск допишет запись и поднимет версию).
Выбор умолчания при запуске версию без записи не поднимает вовсе (family_block/_lifted в
реестре): умолчание — рецепт, пока запись не появится (возврат ревью 4, круг 2, находка 1);
подъём без записи (журнал моложе подъёма: обновление с базового коммита, потерянные записи)
получает запись promote с причиной «adopted» обслуживанием журнала — refresh/проба при
записи обзора, ночная проверка своим началом — иначе ночной проверке нечего оценивать и
откат не сработает;
check_promotions (ночной шаг) сверяет оценку и цену
принятого результата подтянутой версии с прежней по hw_scores (выборка — только своя связка,
владелец 04.12.2026: поднимается только не хуже качеством и не дороже) и пишет confirm
или demote —
confirm только когда по КАЖДОМУ типу задач, где у новой версии есть работа, решение
«не хуже» принято и по качеству, и по цене (цена неизвестна или данных мало — решения
нет, статус остаётся «ждёт проверки», строка в отчёт называет тип; инвариант 2 PR-4a,
возврат ревью 4, круг 2, находка 2), demote — новая хуже качеством или дороже хотя бы в
одном типе; откаченная версия реестром не поднимается; обрезанный или нечитаемый журнал
закрывает подъём вовсе (fail closed) и показывается строкой в выводе; `--clear-demote`
возвращает откаченную версию словом владельца."""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from check_roster_live import (COMMANDS, catalog_ids, model_registry, read_codex_cache_refreshed,
                               run_catalog)
from hw_process import start_ticks
from models_stale import _write_private_json, read_codex_cache

CODEX_CLI_VERSION = re.compile(r"^codex-cli ([0-9]+\.[0-9]+\.[0-9]+)(?=\s|$)", re.MULTILINE)
CLAUDE_CATALOG_MAX_BYTES = 2 * 1024 * 1024

PROBE_PROMPT = "Ответь ровно одним словом: OK. Не используй инструменты и ничего не меняй."
PROBE_TIMEOUT_S = 90.0
PROBE_LIMIT = 16  # запусков за один `--probe`
PROBE_OUTPUT_MAX = 2 * 1024 * 1024
LIST_LIMIT = 12  # сколько id перечислять в строке «найдено, не подключено»
# Что требует решения владельца или пробы, — идёт первым; остальное пересчитывается.
ACTIONABLE = ("paid", "new_provider", "awaiting_probe", "manual_probe", "probe_failed", "older_version")
NO_PROBE = "для программы нет изолированной пробы"
WHY = {
    "awaiting_probe": "ждёт пробы: hw-run models --probe",
    "older_version": "выбрана более новая версия",
    "paid": "платный маршрут: только явное разрешение владельца",
    "new_provider": "новый провайдер: только показывается",
    "known": "реестру известна, рецептов агентов нет",
    "new_family": "новое семейство: только показывается",
}
# Метка повода в строке «новое с прошлого обзора».
SHORT = {"awaiting_probe": "ждёт пробы", "manual_probe": NO_PROBE,
         "probe_failed": "проба не удалась", "paid": "платный маршрут",
         "new_provider": "новый провайдер", "new_family": "новое семейство"}


def _write(target: Path, payload: dict) -> None:
    raw = json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8")
    if len(raw) > model_registry.DISCOVERED_MAX_BYTES:
        raise ValueError("state_too_large")
    _write_private_json(target, raw)
    model_registry.reset_discovered()


# --- записи подъёмов версий (PR-4) -----------------------------------------------------------------


PROMOTE_STATUS_TEXT = {
    "pending": "ждёт проверки",
    "confirmed": "подтверждён",
    "demoted": "откачен",
    "cleared": "возвращён владельцем",
}


def _append_promotion(record: dict, path=None) -> None:
    """Дописать одну запись подъёма: каталог 0700, файл 0600, O_APPEND|O_CREAT|O_NOFOLLOW под
    flock, одна строка — одна запись. Файл перерос лимит — свёртка тем же атомарным письмом,
    что обзор (последняя запись каждой версии остаётся всегда)."""
    target = Path(path or model_registry.promotions_path())
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            os.write(fd, line)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    model_registry.reset_discovered()
    _compact_promotions(target)


def _compact_promotions(target: Path) -> None:
    """Свёртка переполненного файла записей: последняя запись каждой версии остаётся всегда,
    остальное — хвост до лимитов записей и байт, тем же атомарным письмом, что обзор. Читает
    файл целиком без рабочего лимита читателя (возврат ревью 2: с тем же лимитом свёртка
    видела пустой файл и не сворачивала никогда). Сбой — не ошибка шага: файл остаётся
    как был, запись уже дописана."""
    try:
        if os.stat(target).st_size <= model_registry.PROMOTIONS_MAX_BYTES:
            return
        rows = model_registry.read_promotions_full(target)
        if not rows:
            return
        last: dict = {}
        for row in rows:
            last[(row["family"], row["runtime"], row.get("provider"), row["to"])] = row
        pinned = {id(row) for row in last.values()}
        tail = {id(row) for row in rows[-model_registry.PROMOTIONS_MAX_RECORDS:]}
        ordered = [row for row in rows if id(row) in pinned or id(row) in tail]
        while len(ordered) > 1:
            raw = b"".join((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8") for row in ordered)
            if (len(ordered) <= model_registry.PROMOTIONS_MAX_RECORDS
                    and len(raw) <= model_registry.PROMOTIONS_MAX_BYTES):
                break
            droppable = next((i for i, row in enumerate(ordered) if id(row) not in pinned), None)
            if droppable is None:
                break
            ordered = ordered[:droppable] + ordered[droppable + 1:]
        raw = b"".join((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8") for row in ordered)
        _write_private_json(target, raw)
        model_registry.reset_discovered()
    except (OSError, ValueError):
        return


def _effectives(data=None, *, state=None) -> dict:
    """Ключ умолчания каждой связки ростера сейчас (обзор как есть; без обзора — models.yaml).
    state — уже собранный обзор вместо чтения с диска (запись подъёмов до записи обзора).
    {(семейство, программа, провайдер): ключ | None (рецепт не читается)}."""
    data = model_registry._read_data() if data is None else data
    out: dict = {}
    for _, block in _targets():
        key = (block["family"], block["cli"], block.get("provider"))
        if key in out:
            continue
        try:
            out[key] = model_registry.family_block(block, data, state=state)["default_model"]
        except model_registry.RegistryError:
            out[key] = None
    return out


def _bundle_block(key) -> dict | None:
    """Блок ростера связки (семейство, программа, провайдер): первый блок связки из ростера,
    по нему реестр считает умолчание и кандидатов подъёма."""
    for _, block in _targets():
        if (block["family"], block["cli"], block.get("provider")) == key:
            return block
    return None


def _lift_chain(key, data, state, *, now: float) -> list[str]:
    """Линейка подъёма связки: [умолчания кандидатов от новой к старой, умолчание рецепта].
    Кандидат — версия, которую реестр МОЖЕТ поставить умолчанием этой связки (id умолчания
    прошёл пробу, не откачена, явная запись models.yaml не против, карта уровней сошлась).
    Пусто или один рецепт — подъёма нет. Отказ реестра или обзора — пусто: как у family_block,
    обзор не мешает умолчанию models.yaml."""
    block = _bundle_block(key)
    if block is None or block.get("speed"):
        return []
    family, cli = block["family"], block["cli"]
    try:
        base_block = model_registry._recipe(block, data)
        chain = [item["default_model"] for item in model_registry._lift_candidates(
            base_block, family, cli, data, state, now)]
    except (KeyError, TypeError, ValueError, IndexError, AttributeError,
            model_registry.RegistryError):
        return []
    return [*chain, base_block["default_model"]]


def _record_promotions(before: dict, data=None, *, now=None, state=None) -> list[str]:
    """Записать подъёмы, которые могут действовать после этой записи обзора/проб: одна запись
    promote на КАЖДУЮ версию, которую реестр может поставить умолчанием связки (инвариант 1
    PR-4a: у связки бывает несколько подъёмов подряд — откат более новой возвращает
    предпоследнюю, и запись обязана стоять у каждой, не только у действующей; иначе ночная
    проверка не видит версию, которая реально работает). Версия с записью (ждёт проверки,
    подтверждена, снята) второй раз не записывается. Действующая версия получает «от» —
    умолчание до этой записи, кем бы оно ни было (кого она заменила; инвариант 2, находка 2
    круга 3: каталог мог убрать действующую и вернуть более новую — базой обязана стать
    реально заменённая версия, а не рецепт: иначе ночная проверка сравнивает подъём не с тем,
    кого он смахнул, и не может его откатить). Запасная — умолчание ниже неё или рецепт
    (семантика последовательности из worker.md: откат новейшей возвращает запасную, и та
    сравнивается с тем, что ниже неё, до рецепта включительно).
    Подъём, ставший эффективным до этой записи, невозможен: запуск не поднимает версию
    без записи (реестр, инвариант 1 круг 2). state — обзор, из которого считаются новые
    умолчания: запись идёт ДО записи обзора (журнал раньше состояния, возврат ревью 2) —
    сбой записи оставляет прежний маршрут, а повторный запуск допишет и поднимет.
    Возвращает строки отчёта."""
    now = time.time() if now is None else now
    data = model_registry._read_data() if data is None else data
    if model_registry.promotions_broken():
        return []  # журналу не верят: подъём закрыт (fail closed), записи не ведём до починки
    if state is None:
        state, _ = model_registry.discovered(now=now)
    if state is None:
        return []
    view = model_registry.promotions_view()
    blocks: dict = {}
    for _, block in _targets():
        blocks.setdefault((block["family"], block["cli"], block.get("provider")), block)
    lines: list[str] = []
    for key, _ in sorted(blocks.items(), key=lambda item: str(item[0])):
        family, cli, provider = key
        chain = _lift_chain(key, data, state, now=now)
        if len(chain) < 2:
            continue  # подъёма нет: умолчание — рецепт
        base_id, previous = chain[-1], before.get(key)
        for i, to in enumerate(chain[:-1]):
            existing = view.get(key, {}).get(to)
            status = model_registry.promotion_status(existing)
            has_record = status is not None
            if i == 0:
                # действующая версия: «от» — умолчание до этой записи, кем бы оно ни было
                # (находка 2, круг 3 и круг 4: при возвращении уже записанной версии из каталога
                # база обновляется на реально заменённую версию, но решение владельца clear не
                # перезаписывается новым promote)
                from_id = previous if previous is not None else base_id
                if status == "cleared" or (
                    has_record and (previous is None or previous == to or existing.get("from") == from_id)
                ):
                    continue  # clear владельца неприкосновенен; уже записана с этой базой — дубля нет
            else:
                if has_record:
                    continue  # запасная уже записана — дубля нет
                # запасная: умолчание ниже неё или рецепт
                below = set(chain[i + 1:])  # всё, что ниже этой версии, рецепт включён
                from_id = base_id if previous is None or previous not in below else previous
            reason, note = "probe_ok", ("проба ok" if i == 0 else "запас после отката")
            _append_promotion(model_registry.promotion_record(
                model_registry.PROMOTE, family, cli, from_id, to, reason,
                provider=provider, now=now))
            lines.append(f"подъём: {family}/{cli} {from_id} → {to} ({note}, проверка ночью)")
    return lines


def _bundle_agents(key) -> set[str]:
    """Агенты ростера этой связки (семейство, программа, провайдер): выборки качества и
    цены для проверки подъёма берутся только по ним (блокер владельца на автооткат,
    возвраты 1-2: одинаковые ключи моделей в двух маршрутах — чужие результаты другого
    исполнителя не дают выборку и не решают судьбу подъёма там, где он не проверялся;
    агент хранится в записях оценок отдельно от ключа модели)."""
    family, cli, provider = key
    agents: set[str] = set()
    for entry in _roster():
        block = entry.get("hw_run") if isinstance(entry, dict) else None
        if (isinstance(block, dict)
                and (block.get("family"), block.get("cli"), block.get("provider")) == key
                and isinstance(entry.get("id"), str)):
            agents.add(entry["id"])
    return agents


def _version_price(prices: dict, agents: set, model: str, task_type: str) -> float | None:
    """Цена принятого результата версии в типе задач (PR-3): среднее известных цен ключей
    (агент, модель, уровень, тип) этой модели и типа среди агентов связки. Ни одного — None:
    цена неизвестна, по ней решения нет (никогда не 0)."""
    values = [price for (agent, mdl, _effort, tt), price in prices.items()
              if mdl == model and tt == task_type and agent in agents and price is not None]
    return sum(values) / len(values) if values else None


def _backfill_fallback_record(key, to: str, *, now=None) -> str | None:
    """Запись promote для версии, которая станет действующей сразу после ЭТОГО отката
    (инвариант 1 PR-4a, «журнал раньше состояния» и внутри журнала): запись пишется ДО
    записи demote, поэтому запасная версия не бывает действующей без записи. Обычный путь
    пишет записи всем кандидатам при записи обзора/проб; здесь закрывается край, когда
    запись запасной потеряна (журнал правили руками, обновление с базового коммита).
    Возвращает строку отчёта или None (запись не нужна: ниже — рецепт, запись уже есть,
    откат не действующей версии). Исключение наверх: без записи откат не пишется —
    умолчание не меняется без записи."""
    now = time.time() if now is None else now
    data = model_registry._read_data()
    state, _ = model_registry.discovered(now=now)
    if state is None:
        return None
    chain = _lift_chain(key, data, state, now=now)
    if len(chain) < 2 or chain[0] != to or chain[1] == chain[-1]:
        return None  # откат не действующей версии или ниже — рецепт: запись не нужна
    view = model_registry.promotions_view()
    family, cli, provider = key
    fallback = chain[1]
    if model_registry.promotion_status(view.get(key, {}).get(fallback)) is not None:
        return None  # запись уже есть (обычный путь)
    from_id = chain[2] if len(chain) > 2 else chain[-1]  # ниже запасной: следующий кандидат или рецепт
    _append_promotion(model_registry.promotion_record(
        model_registry.PROMOTE, family, cli, from_id, fallback, "probe_ok",
        provider=provider, now=now))
    return f"подъём: {family}/{cli} {from_id} → {fallback} (запись восстановлена перед откатом, проверка ночью)"


def _adopt_unrecorded_lifts(*, now=None) -> list[str]:
    """Подъём без записи (журнал моложе подъёма или правили руками — записи потеряны):
    дописать запись promote «adopted», строкой в отчёт. Инвариант 1 PR-4a: без записи
    версия умолчанием не становится — запуск едет на том, что записано (реестр, возврат
    ревью 4, круг 2), эта запись открывает подъём и даёт ночной проверке материал: иначе
    она молчит «ждущих проверки нет», а откатить версию нечем. «От» записи — умолчание,
    реально действовавшее прямо перед этим подъёмом (последнее действующее состояние или
    журнал, инвариант 2, находка 2 круга 3): версии без записи не служат, так что это
    верхняя записанная версия или рецепт models.yaml, а не рецепт вслепую. Дубля нет:
    запись уже есть — пропуск.
    Вызывается началом check_promotions до разбора ждущих записей."""
    now = time.time() if now is None else now
    if model_registry.promotions_broken():
        return []  # журналу не верят: подъём закрыт (fail closed), записи не ведём до починки
    data = model_registry._read_data()
    state, _ = model_registry.discovered(now=now)
    if state is None:
        return []
    view = model_registry.promotions_view()
    before = _effectives()  # умолчания до этих записей: кого подъём реально заменяет
    blocks: dict = {}
    for _, block in _targets():
        blocks.setdefault((block["family"], block["cli"], block.get("provider")), block)
    lines: list[str] = []
    for key, _ in sorted(blocks.items(), key=lambda item: str(item[0])):
        family, cli, provider = key
        chain = _lift_chain(key, data, state, now=now)
        if len(chain) < 2:
            continue  # подъёма нет
        to = chain[0]  # кандидат в умолчание; запасная допишется при откате действующей
        if model_registry.promotion_status(view.get(key, {}).get(to)) is not None:
            continue
        from_id = before.get(key)
        if from_id is None or from_id == to:
            from_id = chain[-1]  # умолчание неизвестно (реестр не читается) — рецепт
        _append_promotion(model_registry.promotion_record(
            model_registry.PROMOTE, family, cli, from_id, to, "adopted",
            provider=provider, now=now))
        lines.append(f"подъём: {family}/{cli} {from_id} → {to} "
                     "(запись восстановлена, проверка ночью)")
    return lines


def check_promotions(*, now=None) -> list[str]:
    """Проверка откатов подъёмов (ночной шаг; ничего не запускает). Каждая ждущая проверки
    версия сравнивается с прежней по каждому типу задач (hw_scores.key_score по модели и
    типу — выборка только своей связки: чужие маршруты с теми же ключами моделей решения
    не дают). Правила (владелец 04.12.2026: поднимается только не хуже качеством и не дороже
    на принятый результат; инвариант 2 PR-4a, возврат ревью 4, круг 2, находка 2):
    - решение нужно по КАЖДОМУ типу задач, где у новой версии есть работа: типы без работы
      не решают;
    - качество: оценка новой ниже прежней больше scoring.promote_margin хотя бы в одном
      сравниваемом типе — demote;
    - цена: обе цены известны (hw_scores.attempts_per_accepted, PR-3) и попыток на принятый
      у новой больше на больше scoring.rework_margin — demote;
    - confirm пишется только когда по каждому типу с работой решение «не хуже» принято
      и по качеству, и по цене: мало данных у новой, нет базы у прежней или цена неизвестна
      хотя бы в одном таком типе — решения нет, статус остаётся «ждёт проверки», строка
      в отчёт называет тип (цена, известная в одном типе, не подтверждает версию целиком);
    - demote по любому типу, где новая хуже (качество или цена), остаётся как есть.
    """
    import hw_scores

    now = time.time() if now is None else now
    if _promotions_broken():
        return ["проверка подъёмов: записи не читаются — проверить нельзя"]
    view = model_registry.promotions_view()
    pending = [(key, to, record) for key, versions in view.items()
               for to, record in versions.items()
               if model_registry.promotion_status(record) == "pending"]
    adopted = _adopt_unrecorded_lifts(now=now)
    if not pending:
        return [*adopted, "проверка подъёмов: ждущих проверки подъёмов нет"]
    scoring = hw_scores.load_scoring(warn=lambda *args, **kwargs: None)
    records, _ = hw_scores.calc_records()
    margin = float(scoring["promote_margin"])
    rework = float(scoring.get("rework_margin", hw_scores.DEFAULT_SCORING["rework_margin"]))
    prices, _ = hw_scores.attempts_per_accepted(
        records, scoring["half_life_days"], scoring["min_samples"], now)
    lines: list[str] = list(adopted)
    for key, to, record in sorted(pending, key=lambda item: (str(item[0]), item[1])):
        family, cli, provider = key
        from_id = record["from"]
        agents = _bundle_agents(key)
        own = [r for r in records if r.get("agent") in agents]  # только свой маршрут
        passed: list[str] = []      # качество не хуже (сравнение состоялось)
        thin: list[str] = []         # решения нет: мало данных у новой версии
        no_base: list[str] = []      # решения нет: у прежней нет базы для сравнения
        unpriced: list[str] = []     # решения нет: цена принятого результата неизвестна
        price_passed: list[str] = []
        worse: tuple[str, str] | None = None  # качество: (тип, причина)
        price_worse: tuple[str, str] | None = None  # цена: (тип, причина)
        for task_type in hw_scores.TASK_TYPES:
            if worse is not None or price_worse is not None:
                break  # решение уже есть — остальные типы не меняют его
            new = hw_scores.key_score(
                [r for r in own if r.get("model") == to and r.get("task_type") == task_type],
                scoring["half_life_days"], scoring["min_samples"], now)
            old = hw_scores.key_score(
                [r for r in own if r.get("model") == from_id and r.get("task_type") == task_type],
                scoring["half_life_days"], scoring["min_samples"], now)
            new_price = _version_price(prices, agents, to, task_type)
            old_price = _version_price(prices, agents, from_id, task_type)
            if new[1] == 0:
                continue  # работы у новой версии в этом типе нет — тип не решает
            if new[0] is None:
                thin.append(task_type)  # работа есть, данных для оценки мало
            elif old[0] is None:
                no_base.append(task_type)  # сравнить не с чем
            elif new[0] < old[0] - margin:
                worse = (task_type, f"score_{task_type}_{new[0]:.2f}_vs_{old[0]:.2f}")
            else:
                passed.append(task_type)
            if new_price is None or old_price is None:
                unpriced.append(task_type)  # цена неизвестна — решения по цене нет
            elif new_price - old_price > rework:
                price_worse = (task_type, f"price_{task_type}_{new_price:.1f}_vs_{old_price:.1f}")
            else:
                price_passed.append(task_type)
        # провайдер в метке — у связок одного семейства и программы записи неразличимы без него
        label = f"{family}/{cli}" + (f"@{provider}" if provider else "") + f" {from_id} → {to}"
        if worse is not None or price_worse is not None:
            found = worse or price_worse
            why = ("оценка ниже прежней" if worse is not None
                   else "цена принятого результата хуже прежней")
            # инвариант 1 (PR-4a): версия, которая станет действующей после этого отката,
            # получает запись promote ДО записи demote — действующей без записи не бывает
            backfill = _backfill_fallback_record(key, to, now=now)
            if backfill is not None:
                lines.append(backfill)
            _append_promotion(model_registry.promotion_record(
                model_registry.DEMOTE, family, cli, from_id, to, found[1],
                provider=provider, task_type=found[0], now=now))
            lines.append(f"проверка подъёмов: {label} — откат: {why} ({found[1]}), "
                         f"версия {to} больше не поднимается")
        elif passed and not thin and not no_base and not unpriced:
            # инвариант 2: каждый тип с работой решил «не хуже» и по качеству, и по цене
            reason = "score_ok_" + "_".join(passed) + ("_price_ok" if price_passed else "")
            _append_promotion(model_registry.promotion_record(
                model_registry.CONFIRM, family, cli, from_id, to, reason,
                provider=provider, now=now))
            lines.append(f"проверка подъёмов: {label} — подтверждён ({reason})")
        else:
            parts = []
            if thin:
                parts.append("мало данных у новой версии (" + ", ".join(thin) + ")")
            if no_base:
                parts.append("у прежней версии нет базы для сравнения (" + ", ".join(no_base) + ")")
            if unpriced:
                parts.append("цена принятого результата: данных мало (" + ", ".join(unpriced) + ")")
            why = "; ".join(parts) or "мало данных у новой версии"
            lines.append(f"проверка подъёмов: {label} — решения нет: {why}")
    return lines


def clear_promotion(family: str, runtime: str, to: str) -> list[str]:
    """Снять откат версии словом владельца (`hw-run models --clear-demote СЕМЕЙСТВО ПРОГРАММА
    МОДЕЛЬ`): запись clear — версия снова поднимается, ночная проверка её больше не трогает.
    Отката с такой связкой и версией нет — ValueError (без повтора значений)."""
    view = model_registry.promotions_view()
    demoted = [(key, record) for key, versions in view.items()
               if key[0] == family and key[1] == runtime
               for to_id, record in versions.items()
               if to_id == to and model_registry.promotion_status(record) == "demoted"]
    if not demoted:
        raise ValueError("откаченной версии с такой связкой нет")
    lines = []
    for key, record in demoted:
        _append_promotion(model_registry.promotion_record(
            model_registry.CLEAR, family, runtime, record["from"], to, "owner_cleared",
            provider=key[2]))
        lines.append(f"откат снят: {family}/{runtime} {record['from']} → {to} — "
                     "версия снова поднимается, проверка её больше не трогает")
    return lines


def _collect_codex() -> tuple[frozenset[str] | None, str | None]:
    output, failure = run_catalog(["codex", "--version"])
    if failure:
        return None, failure
    found = CODEX_CLI_VERSION.findall(output)
    version = found[0] if len(found) == 1 else None
    cache = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")) / "models_cache.json"
    ids, metadata = read_codex_cache_refreshed(read_codex_cache, cache, version)
    if ids is None:
        return None, metadata.get("reason") or "cache_unavailable"
    return frozenset(ids), None


def _collect_claude() -> tuple[frozenset[str] | None, str | None]:
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")) / "cache" / "model-catalog"
    try:
        candidates = [
            p for p in root.iterdir()
            if p.name.endswith(".json") and not p.name.endswith(".badges.json") and not p.is_symlink()
        ]
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None, "catalog_missing"
    for path in candidates:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > CLAUDE_CATALOG_MAX_BYTES:
                continue
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                data = json.loads(stream.read(CLAUDE_CATALOG_MAX_BYTES + 1))
        except (OSError, ValueError, RecursionError):
            continue
        models = (((data.get("catalog") or {}).get("config") or {}).get("models") or [])
        ids = frozenset(
            m["id"] for m in models
            if isinstance(m, dict) and isinstance(m.get("id"), str)
            and model_registry.CATALOG_ID.fullmatch(m["id"])
        )
        if ids:
            return ids, None
    return None, "catalog_missing"


def _replaced_note(target: Path, now: float) -> str | None:
    """Почему прежний файл обзора не годится (refresh перепишет его начисто): старый формат
    (v1) или неверный файл. Нет файла или читается — None: обычная ночная перезапись."""
    if not target.exists():
        return None
    review, note = model_registry._load_review(target, now)
    return None if review is not None else note


def refresh(path=None, *, now=None) -> list[str]:
    """Опросить все 6 программ (pi, opencode2, cursor-agent, agy, codex, claude) и записать
    обзор; негодный прежний файл (старый формат v1, битый) переписывается начисто — строкой
    в отчёт. Ставший эффективным после записи подъём версии — одной записью в
    promotions.jsonl (тоже строкой в отчёт)."""
    now = time.time() if now is None else now
    target = Path(path or model_registry.discovered_path())
    replaced = _replaced_note(target, now)
    previous = model_registry.read_discovered(target, now=now, max_age_s=None)
    before = _effectives()  # умолчания связок до записи: с чем сравнить после
    catalogs, errors = {}, {}
    for cli, argv in COMMANDS.items():
        output, failure = run_catalog(argv)
        catalogs[cli] = frozenset(catalog_ids(cli, output)) if failure is None else None
        errors[cli] = failure
    catalogs["codex"], errors["codex"] = _collect_codex()
    catalogs["claude"], errors["claude"] = _collect_claude()
    payload = model_registry.build_review(previous, catalogs, errors, now=now)
    # журнал раньше состояния (возврат ревью 2): записи подъёмов пишутся до записи обзора —
    # сбой записи оставляет прежний маршрут, повторный запуск допишет записи и поднимет версии
    promotion_lines = _record_promotions(
        before, now=now, state=model_registry.validate_review(payload, now=now))
    _write(target, payload)
    ordered = (*COMMANDS, "codex", "claude")
    read = [f"{cli} {len(catalogs[cli])} id" for cli in ordered if catalogs[cli] is not None]
    failed = [f"{cli} ({errors[cli]})" for cli in ordered if catalogs[cli] is None]
    lines = [f"обзор: записан; каталоги: {', '.join(read) or 'ни один не прочитан'}"
             + (f"; не прочитаны: {', '.join(failed)}" if failed else "")]
    if replaced is not None:
        lines.append(f"обзор: прежний файл не годился ({replaced}) — переписан начисто, "
                     "его пробы не наследуются")
    return [*lines, *promotion_lines]


def probe(agent_id=None, *, path=None, now=None) -> list[str]:
    """Пробы новых версий подтверждённых семейств; при отсутствии или устаревании обзора
    сначала обновляет каталоги.

    bounded read-only пробы для программ из model_registry.CONFINED_PROBE_RUNTIMES.
    С agent_id дополнительно проверяются допуск модели и квота именованного маршрута."""
    import hw_run  # тот же каталог; импорт при вызове, чтобы чтение обзора не тянуло ядро

    clock = time.time if now is None else (lambda: now)
    target = Path(path or model_registry.discovered_path())
    lines: list[str] = []
    state, note = model_registry.discovered(now=clock())
    before = _effectives()  # умолчания связок до проб: с чем сравнить после записи
    if state is None:
        lines.extend(refresh(path=target, now=clock()))
        state, note = model_registry.discovered(now=clock())
    if state is None:
        return [*lines, f"проба: обзора нет ({note}) — сначала hw-run models --refresh"]
    data = model_registry._read_data()
    payload, launches, tried, changed = state.payload, 0, set(), False
    terminated = False
    for agent, block in _targets(agent_id):
        while launches < PROBE_LIMIT and not terminated:
            if hw_run._CLI_TERMINATED:
                # после флага завершения новых проб нет (находка 3 круга 3): SIGTERM раннеру
                # замечается до запуска следующей пробы, а не после её таймаута
                terminated = True
                break
            review = model_registry.validate_review(payload, now=clock())
            pending = [item for item in model_registry.pending_probes(block, review, data, now=clock())
                       if (item["cli"], item["id"]) not in tried]
            if not pending:
                break  # новых версий нет, все пробованы за сутки или самая новая уже прошла
            candidate = _default_first(pending)[0]
            tried.add((candidate["cli"], candidate["id"]))
            try:
                plan = (hw_run.probe_plan(agent, candidate) if agent else
                        model_registry.probe_plan(candidate["block"], effort=candidate.get("effort")))
            except hw_run.HwRunError as exc:
                lines.append(f"проба: {candidate['cli']} {candidate['id']} — не запущена: {exc}")
                continue
            launches += 1
            verdict = _launch(hw_run, plan)
            if verdict.get("reason") == "manual_probe":
                lines.append(f"проба: {candidate['cli']} {candidate['id']} — {NO_PROBE}")
                continue
            if verdict.get("reason") == "confinement_refused":
                lines.append(f"проба: {candidate['cli']} {candidate['id']} — не запущена: confinement_refused")
                continue
            if verdict.get("reason") == "terminated":
                # прервана завершением: итога пробы нет — запись о версии не пишем (провал —
                # это про версию, а тут ответа не было) и новых проб не запускаем
                terminated = True
                lines.append(f"проба: {candidate['cli']} {candidate['id']} — "
                             "прервана (завершение по сигналу)")
                break
            ok = verdict["status"] == "ok"
            reason = verdict.get("reason") if not ok and model_registry.safe_note(verdict.get("reason")) else None
            payload = model_registry.set_probe(payload, candidate["cli"], candidate["id"],
                                               model_registry.PROBE_OK if ok else "failed",
                                               None if ok else reason or "unclassified", now=clock())
            changed = True
            lines.append(f"проба: {candidate['cli']} {candidate['id']} — "
                         + ("ok" if ok else f"не удалась ({reason or 'unclassified'})"))
            if ok and candidate["id"] == _default_id(candidate["block"]):
                break  # успех id по умолчанию этой версии — дальше по этой линейке не идём
    if terminated:
        lines.append("проба: прервана — новые пробы не запускаются")
    if changed:
        # журнал раньше состояния (возврат ревью 2): записи подъёмов пишутся до записи проб —
        # сбой записи оставляет прежний маршрут, повторный запуск допишет записи и поднимет версии
        lines.extend(_record_promotions(
            before, now=clock(), state=model_registry.validate_review(payload, now=clock())))
        _write(target, payload)
    if not lines:
        lines.append("проба: нечего пробовать — нет новых версий разрешённых семейств")
    return lines


def _roster() -> list[dict]:
    """Записи ростера hw-run: агенты и их блоки hw_run."""
    import hw_run

    return hw_run._load_roster(Path(os.environ.get("HW_RUN_ROSTER", hw_run.DEFAULT_ROSTER)))["models"]


def _targets(agent_id=None) -> list[tuple[str | None, dict]]:
    """Кого пробовать: [(агент | None, блок hw_run)] — без повторов (семейство, программа,
    провайдер). Автоматической пробе хватает связки семейства: блок — ровно она. Ручная берёт
    блок агента из ростера целиком для проверки его допуска и квоты."""
    import hw_run

    if agent_id:
        entries = [(agent_id, hw_run.roster_entry(agent_id))]
    else:
        entries = [(None, entry) for entry in _roster()]
    targets, seen = [], set()
    for agent, entry in entries:
        block = entry.get("hw_run") if isinstance(entry, dict) else None
        if not isinstance(block, dict) or "family" not in block or block.get("cli") not in hw_run.HW_RUN_CLIS:
            continue
        key = (block["family"], block["cli"], block.get("provider"))
        if key not in seen:
            seen.add(key)
            targets.append((agent, block if agent else dict(zip(("family", "cli", "provider"), key))))
    return targets


def _default_id(block: dict) -> str | None:
    """id запуска по умолчанию рецепта версии или None (у pi без provider он не определён)."""
    try:
        return model_registry.default_catalog_id(block)
    except (KeyError, TypeError, ValueError):
        return None


def _default_first(pending: list[dict]) -> list[dict]:
    """Очередь проб с id по умолчанию версии впереди — устойчиво к прежнему порядку."""
    return sorted(pending, key=lambda item: item["id"] != _default_id(item["block"]))


def _same_link(row: dict, block: dict) -> bool:
    """Найденная модель — той же связки, что блок агента: семейство и программа, у pi ещё
    провайдер в id."""
    if row.get("family") != block.get("family") or row["runtime"] != block.get("cli"):
        return False
    return row["runtime"] != "pi" or "/" not in row["id"] or row["id"].partition("/")[0] == block.get("provider")


def probe_argv(plan: dict, prompt: str, *, workspace: Path | None = None) -> list[str] | None:
    """Bounded read-only argv пробы в пустом временном каталоге для всех 6 CLIs, без флагов обхода."""
    cli, model = plan["cli"], plan["resolved_model_id"]
    if cli not in model_registry.CONFINED_PROBE_RUNTIMES:
        return None
    token = plan.get("native_effort_token")
    text = "\n" + prompt if prompt.startswith(("@", "-")) else prompt
    if cli == "pi":
        return ["pi", "--mode", "json", "--no-session", "--no-tools", "--no-extensions", "--no-mcp",
                "--no-skills", "--no-context-files", "--no-prompt-templates", "--no-themes",
                "--provider", plan["provider"], "--model", model,
                *(["--thinking", token] if token else []), text]
    if cli == "codex":
        return ["codex", "exec", "-s", "read-only", "-c", 'approval_policy="never"',
                "--skip-git-repo-check", "--ignore-user-config", "-c", "mcp_servers={}",
                "--disable", "hooks", "--disable", "plugins", "--disable", "apps",
                "--disable", "multi_agent", "--disable", "multi_agent_v2",
                "-m", model, *(["-c", f"model_reasoning_effort={token}"] if token else []),
                *(["-C", str(workspace)] if workspace else []), "--json", text]
    if cli == "claude":
        return ["claude", "-p", "--output-format", "json", "--no-session-persistence",
                "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands",
                "--tools", "", "--permission-mode", "plan", "--model", model,
                *(["--effort", token] if token else []), text]
    if cli == "agy":
        return ["agy", "--mode", "plan", "--disable-slash-commands", "--output-format", "json",
                "--print", "--model", model, text]
    if cli == "cursor-agent":
        return ["cursor-agent", "-p", "--output-format", "stream-json", "--mode", "ask",
                *(["--workspace", str(workspace)] if workspace else []), "--model", model, text]
    if cli == "opencode2":
        target = f"{model}#{token}" if token else model
        return ["opencode2", "run", "--standalone", "--format", "json", "--agent", "plan",
                "-m", target, text]
    return None


def _launch(hw_run, plan: dict) -> dict:
    """Read-only probe; native state survives only for proof readback in this invocation."""
    with tempfile.TemporaryDirectory(prefix="hw-run-probe-") as folder:
        root = Path(folder).resolve()
        cwd, home = root / "work", root / "home"
        cwd.mkdir(mode=0o700)
        home.mkdir(mode=0o700)
        argv = probe_argv(plan, PROBE_PROMPT, workspace=cwd)
        if argv is None:
            return {"status": "failed", "reason": "manual_probe"}
        extra = ({"OPENCODE_CONFIG_CONTENT": '{"permission":"deny","autoupdate":false}'}
                 if plan["cli"] == "opencode2" else {})
        try:
            tools = hw_run.require_sandbox()
            wrap = hw_run.bwrap_prefix(tools, plan["cli"], cwd, root, extra, probe_home=home) if tools else []
        except (hw_run.HwRunError, OSError):
            wrap = []
        if not wrap:
            return {"status": "failed", "reason": "confinement_refused"}
        env = hw_run.launch_env(wrap, extra, cwd)
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                proc = subprocess.Popen([*wrap, *argv], stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                        cwd=cwd, env=env, start_new_session=True)
            except OSError as exc:
                return {"status": "failed",
                        "reason": "not_found" if isinstance(exc, FileNotFoundError) else "launch_error"}
            pid_start = start_ticks(proc.pid)
            # Ожидание срезами (находка 3, круга 3, как run_catalog в кругу 2): SIGTERM раннеру
            # (hw_run._CLI_TERMINATED) во время зависшей пробы замечается срезом, группа
            # запуска убивается сразу — не через PROBE_TIMEOUT_S + 15, и цикл проб новых
            # запусков уже не делает. Ожидание по таймауту — как прежде, с той же уборкой группы.
            kill_reason: str | None = None
            try:
                deadline = time.monotonic() + PROBE_TIMEOUT_S + 15
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise subprocess.TimeoutExpired(argv[0], PROBE_TIMEOUT_S)
                    try:
                        proc.wait(timeout=min(left, hw_run.POLL_S))
                        break
                    except subprocess.TimeoutExpired:
                        pass
                    if hw_run._CLI_TERMINATED:
                        kill_reason = "terminated"
                        break
            except subprocess.TimeoutExpired:
                kill_reason = "timeout"
            except BaseException:
                hw_run._kill_group(proc, pid_start)
                raise
            if kill_reason is not None:
                hw_run._kill_group(proc, pid_start)
            out.seek(0)
            stdout = out.read(PROBE_OUTPUT_MAX + 1)
            stderr = err.read(PROBE_OUTPUT_MAX)
        if len(stdout) > PROBE_OUTPUT_MAX:
            return {"status": "failed", "reason": "output_too_large"}
        verdict = hw_run.classify(plan["cli"], proc.returncode, stdout.decode("utf-8", "replace"),
                                  stderr.decode("utf-8", "replace"), kill_reason,
                                  provider=plan.get("provider") or "cursor")
        for key in ("last_message_answer", "earlier_messages"):  # выбор ответа ревью — не для пробы
            verdict.pop(key, None)
        if verdict["status"] == "ok":
            if (verdict.get("answer") or "").strip() != "OK":
                return {"status": "failed", "reason": "unexpected_answer"}
            verdict, proofs = hw_run.verify_runtime(plan, verdict, extra, cwd, wrap, probe_home=home)
            if verdict["status"] == "ok" and proofs.get("read_only_verified") is not True:
                return {"status": "failed", "reason": "read_only_unverified"}
        return verdict


def catalog_drift(state, used: dict | None = None, *, now: float | None = None) -> dict[str, list[str]]:
    """Объявленные в рецептах id, пропавшие из свежепрочитанных каталогов программ."""
    now = time.time() if now is None else now
    drift: dict[str, list[str]] = {}
    for cli, rec in state.payload["runtimes"].items():
        if rec.get("error") is not None:
            continue
        cat = state.catalog(cli, now)
        if cat is None:
            continue
        missing = sorted(set((used or {}).get(cli, ())) - cat)
        if missing:
            drift[cli] = missing
    return drift


def block(state, note, used=None, log=(), *, agent_id=None) -> tuple[dict, list[str]]:
    """Блок обзора для `hw-run models`: (машинный словарь для --json, строки для текста)."""
    import hw_run

    if state is None:
        return {"state": "off", "note": note, "promotions": []}, [
            f"обзор моделей: {note} — только models.yaml (hw-run models --refresh)", *log]
    now = time.time()
    runtimes, parts = {}, []
    for cli, record in state.payload["runtimes"].items():
        runtimes[cli] = {"count": len(record["ids"]), "checked_at": record["checked_at"],
                         "error": record["error"], "added": list(record["added"])}
        if not state.fresh(cli, now):
            parts.append(f"{cli} не прочитан ({record['error'] or 'устарел'})")
        elif record["error"]:
            parts.append(f"{cli} {len(record['ids'])} id (от {record['checked_at'][:10]}, сбой: {record['error']})")
        else:
            parts.append(f"{cli} {len(record['ids'])} id")
    view = {"state": "ok", "note": None, "checked_at": state.checked_at,
            "previous_checked_at": state.previous_checked_at, "runtimes": runtimes}
    lines = [f"обзор моделей: {state.checked_at[:10]}; каталоги: {', '.join(parts) or 'нет'}"]
    promotions = _promotion_rows()
    view["promotions"] = promotions
    if _promotions_broken():
        view["promotions_note"] = "unreadable"
        lines.append("подъёмы версий: записи не читаются — откатов не видно, подъём закрыт (fail closed)")
    if promotions:
        shown = []
        for row in promotions:
            text = PROMOTE_STATUS_TEXT[row["status"]]
            suffix = f": {row['reason']}" if row["reason"] else ""
            shown.append(f"{row['family']}/{row['runtime']} {row['from']} → {row['to']} ({text}{suffix})")
        lines.append("подъёмы версий: " + "; ".join(shown))
    rows = model_registry.unconnected(state, used=used or {}, now=now)
    if agent_id:
        try:
            own = hw_run.roster_entry(agent_id).get("hw_run") or {}
        except hw_run.HwRunError:
            own = {}
        view["unconnected"] = rows = [row for row in rows if _same_link(row, own)]
        return view, [*lines, *_unconnected_lines(state, rows, set()), *log]
    added = [{"runtime": cli, "id": mid} for cli, record in runtimes.items() for mid in record["added"]]
    reasons = {(row["runtime"], row["id"]): row["why"] for row in rows}
    for row in added:
        row["why"] = reasons.get((row["runtime"], row["id"]), "connected")
    drift = catalog_drift(state, used, now=now)
    view.update(new=added, unconnected=rows, drift=drift)
    if added:
        lines.append(f"новое с прошлого обзора ({state.previous_checked_at[:10]}): " + "; ".join(
            f"{cli}: " + ", ".join(row["id"] + (f" ({SHORT[row['why']]})" if SHORT.get(row["why"]) else "")
                                   for row in added if row["runtime"] == cli)
            for cli in dict.fromkeys(row["runtime"] for row in added)))
    if drift:
        lines.append("расхождение с models.yaml (нет в каталоге): " + "; ".join(
            f"{cli}: {', '.join(ids[:LIST_LIMIT])}" for cli, ids in sorted(drift.items())))
    lines += _unconnected_lines(state, rows, {(row["runtime"], row["id"]) for row in added})
    return view, [*lines, *log]


def _promotions_broken() -> bool:
    """Журнал записей подъёмов есть, а доверять ему нельзя (обрезан, не читается, валидных
    записей нет): подъём закрыт (fail closed) и это видно в выводе моделей и ночном отчёте,
    а не молча. Тот же приговор, что у реестра (model_registry.promotions_broken)."""
    return model_registry.promotions_broken()


def _promotion_rows() -> list[dict]:
    """Текущие записи подъёмов для `hw-run models`: последняя запись каждой версии каждой
    связки — статус (ждёт проверки / подтверждён / откачен / возвращён) и причина."""
    rows = []
    view = model_registry.promotions_view()
    for key in sorted(view, key=str):
        family, cli, provider = key
        for to, record in sorted(view[key].items()):
            rows.append({"family": family, "runtime": cli, "provider": provider,
                         "from": record["from"], "to": to,
                         "status": model_registry.promotion_status(record),
                         "reason": record.get("reason"), "ts": record["ts"]})
    return rows


def _unconnected_lines(state, rows: list[dict], fresh: set) -> list[str]:
    """«Найдено, не подключено»: что требует решения владельца или пробы, — каждое id с причиной.
    Новое семейство —
    только появившееся с прошлого обзора; остальное (в каталогах программ сотни чужих моделей) —
    количеством."""
    order = {why: n for n, why in enumerate(ACTIONABLE)}
    shown, known, other = [], 0, 0
    for row in sorted(rows, key=lambda r: (order.get(r["why"], len(order)), r["runtime"], r["id"])):
        key = (row["runtime"], row["id"])
        if row["why"] == "known":
            known += 1
        elif row["why"] == "new_family" and key not in fresh:
            other += 1
        elif row["why"] == "probe_failed":
            shown.append(f"{row['runtime']} {row['id']} (проба не удалась: "
                         f"{state.probe(row['runtime'], row['id'])['reason']})")
        elif row["why"] == "manual_probe":
            shown.append(f"{row['runtime']} {row['id']} ({NO_PROBE})")
        else:
            shown.append(f"{row['runtime']} {row['id']} ({WHY[row['why']]})")
    if not (shown or known or other):
        return []
    counts = (f"ещё {len(shown) - LIST_LIMIT}" if len(shown) > LIST_LIMIT else "",
              f"новых семейств: {other}" if other else "",
              f"известных реестру вне рецептов агентов: {known}" if known else "")
    return ["найдено, не подключено: " + "; ".join([*shown[:LIST_LIMIT], *(part for part in counts if part)])]
