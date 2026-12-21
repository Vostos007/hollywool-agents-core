"""Замер catalog_text_standard_v2 на 10 карточках owner-check-ru (наряд
jev-text-standard).

Вход — orchestration/tests/fixtures/text_standard/cards.json: 10 ru-карточек
с полями-источниками и решениями владельца. По каждой карточке задаёт 4
вопроса вида (по одному на предложение/утверждение/карточку/название),
пишет таблицу «карточка, предмет, вопрос, ответ Jev, p, решение владельца,
совпало». Ключ — только через --keyed (keyed.py), значения не печатает.

Живой прогон: python3 -m orchestration.jev.text_standard_eval --keyed \
  --record <путь> ; повтор без сети: --replay <recorded.json>.
"""
import argparse
import hashlib
import json
import re
import sys

from . import client, keyed, rules

KIND = "catalog_text_standard_v2"
DEFAULT_CARDS = "orchestration/tests/fixtures/text_standard/cards.json"

# Наряд jev-meta-check (пилот 3 из 5): смысловая сверка
# мета-описания и title с текстом карточки. Контракт перенесён формулировкой
# из AgriciDaniel/jev-seo (MIT): score с 4 текстовыми уровнями; вопрос
# задаётся ТОЛЬКО если соответствующее поле вообще заполнено. Намеренно
# определено здесь, а не в rules.py: в этом раунде rules.py принадлежит
# наряду-соседу jev-negative-keywords, файлы нарядов не пересекаются.
META_FIT_QUESTIONS = {
    "meta_fit": {
        "type": "score",
        "criteria": [
            "0 - contradicts: a fact or number in the meta description conflicts "
            "with the product card text",
            "1 - off: the meta description describes a different product, use, "
            "or audience than the card text",
            "2 - vague fit: nothing contradicts and the product matches, but the "
            "meta description is generic or boilerplate and omits the card's "
            "key facts and numbers",
            "3 - exact fit: every fact and number stated in the meta description "
            "matches the card text",
        ],
        "instructions": (
            "The state is a product card text plus its SEO meta description "
            "in one locale. Does the meta description match the card text in "
            "facts and numbers? Answer only about what both texts state; do "
            "not reward style."
        ),
        "true_when": (
            "every fact and number in the meta description agrees with the "
            "card text (score 3 is reserved for an exact match)"
        ),
        "false_when": (
            "a fact or number in the meta description conflicts with the card "
            "text, or the meta description talks about a different product"
        ),
    },
    "title_fit": {
        "type": "score",
        "criteria": [
            "0 - contradicts: the title states a fact or number that conflicts "
            "with the product card text",
            "1 - off: the title names a different product, type, or brand than "
            "the card text",
            "2 - vague fit: no contradiction and the product matches, but the "
            "title omits or blurs key facts of the card text",
            "3 - exact fit: every fact and number in the title matches the "
            "card text",
        ],
        "instructions": (
            "The state is a product card text plus its page title (meta title) "
            "in one locale. Does the title match the card text in facts and "
            "numbers? Answer only about what both texts state; do not reward "
            "style."
        ),
        "true_when": (
            "every fact and number in the title agrees with the card text"
        ),
        "false_when": (
            "a fact or number in the title conflicts with the card text, or "
            "the title names a different product"
        ),
    },
}

# Отдельный вид задачи рядом с KIND (не смешивается со старыми job-ами в
# одном вызове run()); правила ролей и порогов v2 не затронуты.
KIND_META = "catalog_text_standard_meta_v1"
DEFAULT_META_CARDS = "orchestration/tests/fixtures/text_standard_meta/cards.json"
# «В основном совпадает» (score ≥ 2) — проходной уровень; score ≤ 1 —
# расхождение мета/текст, которое подстрочный grep не видит.
META_FIT_MIN = 2
# Цена Jev по наряду: $0,042 за млн токенов. usage.cost эндпоинт решений не
# отдаёт (None) — квитанция считается по input_tokens, помечается est.
PRICE_PER_MTOK = 0.042


def questions() -> dict:
    return rules.catalog_questions(KIND)


def questions_sha256() -> str:
    canonical = json.dumps(questions(), ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _facts(fields: dict) -> str:
    return "; ".join(f"{k}: {v}" for k, v in fields.items())


def jobs(cards: list) -> list:
    """[{qid, card, item, question, state}] — один запрос Jev на элемент."""
    out = []
    for card in cards:
        facts = _facts(card["fields"])
        for i, sentence in enumerate(card["sentences"]):
            out.append({"qid": f"{card['id']}#filler{i}", "card": card["id"],
                        "item": sentence, "question": "filler",
                        "state": {"sentence": sentence, "known_facts": facts}})
        for i, claim in enumerate(card["claims"]):
            source = {claim["source"]: card["fields"][claim["source"]]} \
                if claim["source"] else {}
            out.append({"qid": f"{card['id']}#claim{i}", "card": card["id"],
                        "item": claim["text"], "question": "fact_state",
                        "state": {"claim": claim["text"], "source_fields": source}})
        out.append({"qid": f"{card['id']}#complete", "card": card["id"],
                    "item": "", "question": "purchase_completeness",
                    "state": {"title": card["title"], "text": " ".join(card["sentences"])}})
        out.append({"qid": f"{card['id']}#type", "card": card["id"],
                    "item": card["title"], "question": "type_named_in_locale",
                    "state": {"title": card["title"], "locale": "ru-RU"}})
    return out


def answer_p(answer: dict) -> float:
    """Вероятность ответа: noul — само число, choice — p выбранного."""
    if answer.get("type") == "noul":
        return float(answer.get("noul", 0.0))
    probs = answer.get("probabilities") or {}
    return float(probs.get(answer.get("choice"), 0.0))


def final_fact_state(claim: dict, answer: dict) -> str:
    """Итог факта (правила стандарта, раздел 2.1):
    — нет поля-источника → unverified, никогда не confirmed
      («не нашёл ошибки» ≠ «подтвердил»);
    — «confirmed» принимается только при p(confirmed) ≥
      rules.FACT_CONFIRM_THRESHOLD, иначе unverified
      (главная опасность — ложное подтверждение)."""
    if not claim.get("source"):
        return "unverified"
    choice = answer.get("choice")
    if choice == "confirmed" and answer_p(answer) < rules.FACT_CONFIRM_THRESHOLD:
        return "unverified"
    return choice


def final_filler(answer_p_value: float) -> bool:
    return answer_p_value >= rules.FILLER_THRESHOLD


def final_complete(answer_p_value: float) -> bool:
    """true_when у purchase_completeness = «всё ясно» → ≥ порога — да."""
    return answer_p_value >= rules.COMPLETE_THRESHOLD


def final_type(answer_p_value: float) -> bool:
    """true_when у type_named_in_locale = «тип назван» → ≥ порога — да."""
    return answer_p_value >= rules.TYPE_THRESHOLD


def run(cards: list, backend: str | None, timeout: int = 60) -> tuple[list, dict]:
    """Живой прогон: [(job, answer, usage)], {cost, requests}."""
    qs = questions()
    records, total_cost, total_tokens, requests = [], 0.0, 0, 0
    for job in jobs(cards):
        from . import fallback, registry
        try:
            answer, usage = registry.ask(
                "text_standard_eval", job["state"],
                {job["question"]: qs[job["question"]]},
                backend=backend, timeout=timeout)
        except client.JevUnavailable as exc:
            if fallback.apply("text_standard_eval", exc) is not None:
                raise
            continue
        records.append({"qid": job["qid"], "answer": answer,
                        "usage": {"cost": usage.get("cost"),
                                  "input_tokens": usage.get("input_tokens")}})
        usage_cost = usage.get("cost")
        in_tokens = int(usage.get("input_tokens") or 0)
        # usage.cost — полная сумма (как для потолка в client.ask_full); оценка
        # по токенам используется только когда cost не отдан (None).
        total_cost += float(usage_cost) if usage_cost is not None \
            else in_tokens * PRICE_PER_MTOK / 1e6
        total_tokens += in_tokens
        requests += 1
        print(f"{job['qid']}  {answer}  ${float(usage.get('cost') or 0.0):.6f}",
              file=sys.stderr)
    return records, {"cost_usd": round(total_cost, 6), "input_tokens": total_tokens,
                     "cost_source": "usage.cost" if total_tokens == 0 else
                     f"usage.cost, при None — input_tokens x ${PRICE_PER_MTOK}/Mtok (est)",
                     "requests": requests,
                     "questions_sha256": questions_sha256()}


def derived_receipt(records: list) -> dict:
    """Квитанция из записанного usage: cost эндпоинт не отдаёт — оценка
    input_tokens × PRICE_PER_MTOK; отдельное поле хранит сырую запись."""
    tokens = sum(int((r.get("usage") or {}).get("input_tokens") or 0) for r in records)
    raw_cost = sum(float((r.get("usage") or {}).get("cost") or 0.0) for r in records)
    return {"cost_usd": round(raw_cost + tokens * PRICE_PER_MTOK / 1e6, 6),
            "input_tokens": tokens,
            "cost_source": f"usage.cost + input_tokens x ${PRICE_PER_MTOK}/Mtok (est)",
            "requests": len(records),
            "questions_sha256": questions_sha256()}


def replay(records_path: str, cards: list) -> tuple[list, dict]:
    """Повтор живого прогона без сети: подложный ответы из recorded.json."""
    with open(records_path, encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("receipt", {}).get("questions_sha256") != questions_sha256():
        raise SystemExit("recorded.json не соответствует текущим вопросам rules.py — "
                         "фикстура недействительна, нужен новый живой прогон")
    # Квитанция пересчитывается из записанного usage, а не берётся из файла:
    # записанный прогон мог быть сделан до ужесточения расчёта стоимости.
    return data["records"], derived_receipt(data["records"])


def table(cards: list, records: list) -> list:
    """Строки «карточка, предмет, вопрос, ответ Jev, p, владелец, совпало»."""
    by_qid = {r["qid"]: r for r in records}
    rows = []
    for card in cards:
        for i, sentence in enumerate(card["sentences"]):
            rec = by_qid[f"{card['id']}#filler{i}"]
            p = answer_p(rec["answer"]["filler"])
            got = final_filler(p)
            rows.append({"card": card["id"], "item": sentence, "question": "filler",
                         "answer": "filler" if got else "not_filler", "p": round(p, 3),
                         "owner": "filler" if card["owner_filler"][i] else "not_filler",
                         "match": got == card["owner_filler"][i]})
        for i, claim in enumerate(card["claims"]):
            rec = by_qid[f"{card['id']}#claim{i}"]
            got = final_fact_state(claim, rec["answer"]["fact_state"])
            rows.append({"card": card["id"], "item": claim["text"], "question": "fact_state",
                         "answer": got, "p": round(answer_p(rec["answer"]["fact_state"]), 3),
                         "owner": claim["owner"], "match": got == claim["owner"]})
        rec = by_qid[f"{card['id']}#complete"]
        p = answer_p(rec["answer"]["purchase_completeness"])
        got = final_complete(p)
        rows.append({"card": card["id"], "item": "(карточка)",
                     "question": "purchase_completeness", "answer": got, "p": round(p, 3),
                     "owner": card["owner_complete"], "match": got == card["owner_complete"]})
        rec = by_qid[f"{card['id']}#type"]
        p = answer_p(rec["answer"]["type_named_in_locale"])
        got = final_type(p)
        rows.append({"card": card["id"], "item": card["title"],
                     "question": "type_named_in_locale", "answer": got, "p": round(p, 3),
                     "owner": card["owner_type_named"], "match": got == card["owner_type_named"]})
    return rows


def metrics(rows: list) -> dict:
    """Доля совпадений по каждому вопросу + отдельные опасные ошибки."""
    out = {}
    for q in ("filler", "fact_state", "purchase_completeness", "type_named_in_locale"):
        sub = [r for r in rows if r["question"] == q]
        out[q] = {"match": sum(r["match"] for r in sub), "total": len(sub)}
    out["false_confirmed"] = [
        r for r in rows
        if r["question"] == "fact_state" and r["answer"] == "confirmed"
        and r["owner"] != "confirmed"]
    out["false_filler_short_fact"] = [
        r for r in rows
        if r["question"] == "filler" and r["answer"] == "filler"
        and r["owner"] == "not_filler"]
    return out


def load_cards(path: str) -> list:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)["cards"]


# ------------------------------------------------------------------ наряд
# jev-meta-check: вид catalog_text_standard_meta_v1. Только новые ветки;
# поведение существующих функций для v2 не меняется.


def questions_meta() -> dict:
    """Словарь вопросов нового вида: 4 старых вопроса v2 (ни байта не меняются,
    нужен noul-вопрос роли для registry.ask и проверка названия типа) плюс
    локальные META_FIT_QUESTIONS."""
    qs = rules.catalog_questions(KIND)
    qs.update(json.loads(json.dumps(META_FIT_QUESTIONS)))
    return qs


def questions_meta_sha256() -> str:
    canonical = json.dumps(questions_meta(), ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _norm_text(value: str) -> str:
    """Нижний регистр, все пробельные последовательности в один пробел,
    пунктуация в пробел: устойчивое сравнение подстроки без сети."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]+", " ", (value or "").lower(),
                                      flags=re.UNICODE)).strip()


def group_query_in_text(query: str, text: str) -> bool:
    """Детерминированная проверка «главный запрос есть в тексте»: точное или
    нормализованное вхождение подстроки. НЕ Jev; meta_fit/title_fit ловят
    только смысловое расхождение, которое эта функция не видит."""
    if not (query or "").strip() or not (text or "").strip():
        return False
    if query in text:
        return True
    return _norm_text(query) in _norm_text(text)


def jobs_meta(cards: list) -> list:
    """Один запрос Jev на карточку нового вида: meta_fit (если meta-description
    заполнена), title_fit (если meta-title заполнен) и type_named_in_locale
    (noul, имя карточки) одним вызовом. Пустое поле — вопрос не задаётся
    вовсе; карточка без обоих полей не даёт job-а."""
    out = []
    for card in cards:
        meta = (card.get("meta_description") or "").strip()
        title = (card.get("meta_title") or "").strip()
        if not meta and not title:
            continue
        state = {"title": title or "", "text": card["text"],
                 "meta_description": meta or "",
                 "group_query": card.get("group_query") or "",
                 "name": card["name"], "locale": card["locale"]}
        out.append({"qid": f"{card['id']}#meta", "card": card["id"],
                    "item": "(meta)", "state": state,
                    "questions": {
                        **({"meta_fit": META_FIT_QUESTIONS["meta_fit"]} if meta else {}),
                        **({"title_fit": META_FIT_QUESTIONS["title_fit"]} if title else {}),
                        "type_named_in_locale":
                            rules.catalog_questions(KIND)["type_named_in_locale"],
                    }})
    return out


def run_meta(cards: list, backend: str | None, timeout: int = 60) -> tuple[list, dict]:
    """Живой прогон нового вида. Сбой Jev на карточке: fallback.apply
    (skip_row) → карточка пропускается, партия продолжается; пропущенные
    попадают в receipt.skipped_cards. Поведение run() для v2 не тронуто."""
    from . import fallback, registry
    records, total_cost, total_tokens, requests = [], 0.0, 0, 0
    skipped = []
    for job in jobs_meta(cards):
        try:
            answer, usage = registry.ask(
                "text_standard_eval", job["state"], job["questions"],
                backend=backend, timeout=timeout)
        except client.JevUnavailable as exc:
            if fallback.apply("text_standard_eval", exc) is not None:
                raise
            skipped.append(job["card"])
            continue
        records.append({"qid": job["qid"], "card": job["card"],
                        "answer": answer,
                        "usage": {"cost": usage.get("cost"),
                                  "input_tokens": usage.get("input_tokens")}})
        in_tokens = int(usage.get("input_tokens") or 0)
        total_cost += _record_cost(usage)
        total_tokens += in_tokens
        requests += 1
        print(f"{job['qid']}  {answer}  ${float(usage.get('cost') or 0.0):.6f}",
              file=sys.stderr)
    return records, {"cost_usd": round(total_cost, 6), "input_tokens": total_tokens,
                     "requests": requests, "skipped_cards": skipped,
                     "kind": KIND_META,
                     "questions_sha256": questions_meta_sha256()}


def fit_score(answer: dict) -> float:
    """Балл score-ответа (0–3); Jev отдаёт непрерывный балл — не усекать."""
    return float(answer.get("score", -1))


def final_meta_fit(answer: dict) -> bool:
    """Совпадение = score ≥ META_FIT_MIN; порог убирать нельзя — мутация
    «любой score проходит» ловится тестом согласия с разметкой."""
    return fit_score(answer) >= META_FIT_MIN


def replay_meta(records_path: str, cards: list) -> tuple[list, dict]:
    """Повтор нового вида без сети; хеш вопросов обязан совпасть."""
    with open(records_path, encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("receipt", {}).get("questions_sha256") != questions_meta_sha256():
        raise SystemExit("recorded.json не соответствует текущим вопросам "
                         "META_FIT_QUESTIONS — фикстура недействительна")
    return data["records"], derived_receipt_meta(
        data["records"], data.get("receipt", {}).get("skipped_cards"))


def _record_cost(usage: dict) -> float:
    """Стоимость одного ответа — то же правило в run_meta и в квитанции
    replay: переданный usage.cost приоритетен, оценка input_tokens ×
    PRICE_PER_MTOK — только когда cost не отдан (None). Вердикт sol по
    attempt 1: раньше derived_receipt_meta складывала переданную стоимость
    с оценкой по токенам (0.01 → 0.010042) — двойной счёт."""
    cost = usage.get("cost")
    if cost is not None:
        return float(cost)
    return int(usage.get("input_tokens") or 0) * PRICE_PER_MTOK / 1e6


def derived_receipt_meta(records: list, skipped_cards: list | None = None) -> dict:
    tokens = sum(int((r.get("usage") or {}).get("input_tokens") or 0) for r in records)
    return {"cost_usd": round(sum(_record_cost(r.get("usage") or {})
                                   for r in records), 6),
            "input_tokens": tokens, "requests": len(records),
            "skipped_cards": list(skipped_cards or []), "kind": KIND_META,
            "questions_sha256": questions_meta_sha256()}


def table_meta(cards: list, records: list) -> list:
    """Строки «карточка, вопрос, балл, решение владельца, совпало» нового
    вида: по одной строке на meta_fit и title_fit, раздельно."""
    by_card = {r["card"]: r for r in records}
    rows = []
    for card in cards:
        rec = by_card.get(card["id"])
        if rec is None:
            continue
        for question, owner_key in (("meta_fit", "owner_meta_fit"),
                                    ("title_fit", "owner_title_fit")):
            answer = rec["answer"].get(question)
            if answer is None:
                continue  # поле пусто — вопрос не задавался
            score = fit_score(answer)
            owner = card.get(owner_key)
            worker = card.get("worker_" + question)
            query = card.get("group_query") or ""
            rows.append({"card": card["id"], "question": question,
                         "score": score, "p": score,
                         "answer": "fit" if final_meta_fit(answer) else "divergence",
                         "owner": owner, "worker": worker,
                         "query_in_text": group_query_in_text(query, card["text"])
                         if query else None,
                         "match": None if owner is None
                         else final_meta_fit(answer) == (float(owner) >= META_FIT_MIN)})
    return rows


def metrics_meta(rows: list, skipped_cards: list | None = None) -> dict:
    out = {}
    for q in ("meta_fit", "title_fit"):
        sub = [r for r in rows if r["question"] == q]
        out[q] = {"match": sum(1 for r in sub if r["match"]),
                  "total": len(sub),
                  "divergences": [r["card"] for r in sub
                                  if r["answer"] == "divergence"]}
    out["skipped_cards"] = list(skipped_cards or [])
    out["query_missing"] = sorted({r["card"] for r in rows
                                   if r["query_in_text"] is False})
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cards", default=None,
                        help="партия карточек (по умолчанию — фикстура вида)")
    parser.add_argument("--kind", choices=("v2", "meta"), default="v2",
                        help="вид задачи: v2 (catalog_text_standard_v2) или "
                             "meta (catalog_text_standard_meta_v1, наряд "
                             "jev-meta-check)")
    parser.add_argument("--backend", choices=("real", "mock"), default=None)
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    parser.add_argument("--record", help="записать живой прогон в JSON")
    parser.add_argument("--replay", help="повтор без сети из recorded.json")
    parser.add_argument("--json", action="store_true", help="таблица+метрики одним JSON")
    args = parser.parse_args(argv)
    if args.cards is None:
        args.cards = DEFAULT_CARDS if args.kind == "v2" else DEFAULT_META_CARDS
    backend = args.backend or ("real" if args.replay else None) \
        or __import__("os").environ.get("JEV_BACKEND", "real")
    cards = load_cards(args.cards)
    meta = args.kind == "meta"
    if args.replay:
        records, receipt = replay_meta(args.replay, cards) if meta \
            else replay(args.replay, cards)
    else:
        if args.keyed and backend == "real" and not keyed.has_key():
            proc = keyed.reexec_with_key(
                ["-m", "orchestration.jev.text_standard_eval",
                 *[a for a in (argv if argv is not None else sys.argv[1:]) if a != "--keyed"]],
                timeout=1200)
            if proc is not None:
                sys.stdout.write(proc.stdout)
                sys.stderr.write(proc.stderr)
                return proc.returncode
        records, receipt = run_meta(cards, backend) if meta \
            else run(cards, backend)
    rows = table_meta(cards, records) if meta else table(cards, records)
    result_metrics = metrics_meta(rows, receipt.get("skipped_cards")) if meta \
        else metrics(rows)
    result = {"receipt": receipt, "metrics": result_metrics, "rows": rows}
    if args.record:
        payload = {"receipt": receipt, "records": records}
        with open(args.record, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    for r in rows:
        mark = "OK " if r["match"] else "X  "
        print(f"{mark} {r['question']:24} p={r['p']:<6} jev={r['answer']} "
              f"owner={r['owner']}  {r['card']}")
    m = result["metrics"]
    for q, v in m.items():
        if isinstance(v, dict):
            print(f"{q}: {v['match']}/{v['total']}")
    if meta:
        if m["skipped_cards"]:
            print(f"пропущены (fallback skip_row): {', '.join(m['skipped_cards'])}")
        print(f"расхождения meta_fit: {m['meta_fit']['divergences'] or 'нет'}; "
              f"title_fit: {m['title_fit']['divergences'] or 'нет'}")
        if m["query_missing"]:
            print(f"главного запроса нет в тексте: {', '.join(m['query_missing'])}")
    else:
        print(f"ложных confirmed: {len(m['false_confirmed'])}; "
              f"ложных filler на фактах: {len(m['false_filler_short_fact'])}")
    print(f"${receipt['cost_usd']:.6f} за {receipt['requests']} запросов")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
