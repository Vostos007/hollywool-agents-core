"""Советчик минус-слов GSC по смыслу (наряд jev-negative-keywords,
пилот 1 из 5 Jev+SEO; разведка jev-seo-map.md 28.09).

Вход — orchestration/tests/fixtures/negative_keywords/queries.json: запросы
GSC с показами/кликами и ручной разметкой. По каждому запросу задаёт два
вопроса (rules.negative_keyword_questions): other_brand (noul) и relevance
(score, 4 уровня). Роль — только советник: выход — отчёт-список предложений
(запрос, ответы Jev, p, предложение, причина); в рекламу и на сайт ничего
не пишется. Точные паттерны (utm, домены-боты, строковые бренды) остаются
кодом до и параллельно с Jev.

Предложение минус-слова: p(other_brand) ≥ rules.OTHER_BRAND_THRESHOLD ИЛИ
score(relevance) ≤ rules.RELEVANCE_BOTTOM. Опасная ошибка — покупательский
или свой-брендовый запрос (owner_negative=false) помечен минус-словом.

Партия: 8–10 запросов, как в jev-seo; один запрос Jev = один запрос GSC с
обоими вопросами сразу (дешевле и детерминированнее, чем два вызова).

Живой прогон: python3 -m orchestration.jev.negative_keywords --keyed \
  --record <путь>; повтор без сети: --replay <recorded.json>.
"""
import argparse
import hashlib
import json
import sys

from . import client, keyed, rules

DEFAULT_QUERIES = "orchestration/tests/fixtures/negative_keywords/queries.json"
BATCH = 10  # партия 8–10 запросов (jev-seo)
PRICE_PER_MTOK = 0.042

# Бренды, которые магазин ведёт (источник: каталог hollywool.eu — бренды, по
# которым сайт ранжируется в GSC-выгрузке OpenSEO 28.09, см. queries.json
# source). Это данные, а не смысл: код видит список сам и передаёт его Jev
# в state («код не спрашивает Jev то, что видит» — jev-seo-map.md, раздел 1).
STORE_BRANDS = sorted({
    "addi", "anchor", "bc garn", "chiaogoo", "clover", "cowgirl blues",
    "dmc", "erika knight", "gütermann", "hey mama wolf", "kremke", "lan",
    "lan grosso", "lykke", "manos del uruguay", "mayflower", "mez",
    "myboshi", "muud", "novita", "prym", "pro lana", "rowan",
    "sandnes garn", "schachenmayr", "seeknit", "stretchfix", "tulip",
    "vlieseline", "west yorkshire spinners", "knitpro", "hollywool",
})


def questions() -> dict:
    return rules.negative_keyword_questions()


def questions_sha256() -> str:
    canonical = json.dumps(questions(), ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def batches(queries: list, size: int = BATCH) -> list:
    """Партии 8–10 запросов — единица работы харнесса."""
    return [queries[i:i + size] for i in range(0, len(queries), size)]


def jobs(queries: list) -> list:
    """[{qid, batch, query, state}] — по запросу на вызов Jev (оба вопроса)."""
    out = []
    for b, batch in enumerate(batches(queries)):
        for query in batch:
            out.append({"qid": query["id"], "batch": b, "query": query["query"],
                        "state": {
                            "query": query["query"],
                            "impressions": query.get("impressions"),
                            "clicks": query.get("clicks"),
                            "own_brand": "hollywool",
                            "store_brands": STORE_BRANDS,
                        }})
    return out


def answer_p(answer: dict) -> float:
    """Вероятность: noul — само число, score — score/10 (шкала 4 уровней)."""
    if answer.get("type") == "noul":
        return float(answer.get("noul", 0.0))
    return float(answer.get("score", 0.0)) / 10.0


def relevance_score(answer: dict) -> int:
    return int(answer.get("score", 0)) if answer.get("type") == "score" else -1


def final_other_brand(p: float) -> bool:
    """Noul other_brand при p ≥ порога = чужой бренд/нерелевантно."""
    return p >= rules.OTHER_BRAND_THRESHOLD


def final_relevance(score: int) -> bool:
    """relevance в нижнем уровне шкалы = заведомо нерелевантно."""
    return score <= rules.RELEVANCE_BOTTOM


def is_minus_word(other_brand_p: float, relevance: int) -> tuple[bool, str]:
    """Решение «минус-слово или нет» + причина."""
    if final_other_brand(other_brand_p):
        return True, f"other_brand p={other_brand_p:.2f} >= {rules.OTHER_BRAND_THRESHOLD}"
    if final_relevance(relevance):
        return True, f"relevance score={relevance} (нижний уровень шкалы)"
    return False, "релевантно каталогу"


def queries_sha256_of(queries: list) -> str:
    """Отпечаток набора запросов (id+текст): replay обязан отказать на
    подмене датасета с теми же вопросами."""
    canonical = json.dumps([(q["id"], q["query"]) for q in queries],
                           ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run(queries: list, backend: str | None, timeout: int = 60) -> tuple[list, dict]:
    """Живой прогон: [records], {cost, requests}. Сбой — skip_row (fallback.apply),
    запрос помечается processed=False, партия продолжается."""
    qs = questions()
    records, total_cost, total_tokens, requests = [], 0.0, 0, 0
    from . import fallback, registry
    for job in jobs(queries):
        try:
            answer, usage = registry.ask(
                "negative_keywords", job["state"], qs,
                backend=backend, timeout=timeout)
        except client.JevUnavailable as exc:
            if fallback.apply("negative_keywords", exc) is not None:
                raise
            records.append({"qid": job["qid"], "query": job["query"],
                            "processed": False, "answer": None, "usage": {}})
            print(f"{job['qid']}  SKIP  {exc}", file=sys.stderr)
            continue
        records.append({"qid": job["qid"], "query": job["query"], "processed": True,
                        "answer": answer,
                        "usage": {"cost": usage.get("cost"),
                                  "input_tokens": usage.get("input_tokens")}})
        usage_cost = usage.get("cost")
        in_tokens = int(usage.get("input_tokens") or 0)
        total_cost += float(usage_cost) if usage_cost is not None \
            else in_tokens * PRICE_PER_MTOK / 1e6
        total_tokens += in_tokens
        requests += 1
        print(f"{job['qid']}  {answer}  ${float(usage.get('cost') or 0.0):.6f}",
              file=sys.stderr)
    return records, {"cost_usd": round(total_cost, 6), "input_tokens": total_tokens,
                     "cost_source": "usage.cost, при None — input_tokens x "
                                    f"${PRICE_PER_MTOK}/Mtok (est)",
                     "requests": requests,
                     "questions_sha256": questions_sha256(),
                     "queries_sha256": queries_sha256_of(queries)}


def derived_receipt(records: list, queries: list) -> dict:
    # cost эндпоинт отдаёт не всегда: считаем по факту, если он есть,
    # иначе оценка input_tokens x PRICE_PER_MTOK — но не оба сразу.
    def row_cost(r: dict) -> tuple[float, int]:
        usage = r.get("usage") or {}
        cost = usage.get("cost")
        tokens = int(usage.get("input_tokens") or 0)
        if cost is not None:
            return float(cost), tokens
        return tokens * PRICE_PER_MTOK / 1e6, tokens

    pairs = [row_cost(r) for r in records]
    tokens = sum(t for _c, t in pairs)
    raw_cost = round(sum(c for c, _t in pairs), 6)
    return {"cost_usd": round(raw_cost, 6),
            "input_tokens": tokens,
            "cost_source": "usage.cost, при None — input_tokens x "
                           f"${PRICE_PER_MTOK}/Mtok (est)",
            "requests": sum(1 for r in records if r.get("processed")),
            "skipped": sum(1 for r in records if not r.get("processed")),
            "questions_sha256": questions_sha256(),
            "queries_sha256": queries_sha256_of(queries)}


def replay(records_path: str, queries: list) -> tuple[list, dict]:
    """Повтор живого прогона без сети: ответы из recorded.json.

    Отказ, если вопросы или сам набор запросов (id+текст) не те, что при
    записи — иначе старые ответы молча склеились бы с новыми метками."""
    with open(records_path, encoding="utf-8") as fh:
        data = json.load(fh)
    receipt = data.get("receipt", {})
    if receipt.get("questions_sha256") != questions_sha256():
        raise SystemExit("recorded.json не соответствует текущим вопросам rules.py — "
                         "фикстура недействительна, нужен новый живой прогон")
    if receipt.get("queries_sha256") != queries_sha256_of(queries):
        raise SystemExit("recorded.json записан по другому набору запросов "
                         "(id/текст) — нужен новый живой прогон")
    return data["records"], derived_receipt(data["records"], queries)


def table(queries: list, records: list) -> list:
    """Строки «запрос, other_brand p, relevance, предложение, причина».

    Ручные метки (owner_negative / owner_other_brand / owner_level)
    НЕобязательны: советник обязан строить отчёт по свежему входу GSC
    (id/query/impressions/clicks) без эталона; совпадения считаются только
    для размеченных строк."""
    by_qid = {r["qid"]: r for r in records}
    owner = {q["id"]: q for q in queries}
    rows = []
    for qid, rec in by_qid.items():
        q = owner.get(qid) or {"id": qid, "query": rec.get("query", ""),
                               "impressions": None, "clicks": None}
        labeled = "owner_negative" in q
        if not rec.get("processed"):
            rows.append({"qid": qid, "query": rec["query"], "processed": False,
                         "other_brand_p": None, "relevance": None,
                         "minus_word": None, "reason": "jev недоступен (skip_row)",
                         "owner_negative": q.get("owner_negative"), "match": None})
            continue
        ob = answer_p(rec["answer"]["other_brand"])
        rel = relevance_score(rec["answer"]["relevance"])
        minus, reason = is_minus_word(ob, rel)
        rows.append({"qid": qid, "query": rec["query"], "processed": True,
                     "other_brand_p": round(ob, 3), "relevance": rel,
                     "minus_word": minus, "reason": reason,
                     "owner_negative": q.get("owner_negative"),
                     "owner_other_brand": q.get("owner_other_brand"),
                     "owner_level": q.get("owner_level"),
                     "match": (minus == q["owner_negative"]) if labeled else None})
    return rows


def metrics(rows: list) -> dict:
    """Agreement по обоим вопросам + опасные ошибки — только по размеченным
    строкам (ручные метки опциональны); по неразмеченным — только отчёт."""
    done = [r for r in rows if r["processed"]]
    labeled = [r for r in done if r.get("owner_negative") is not None]
    out = {
        # каждая ось — против своей метки (owner_other_brand /
        # owner_level), не против составного решения owner_negative
        "other_brand": {
            "match": sum(1 for r in labeled
                         if r.get("owner_other_brand") is not None
                         and final_other_brand(r["other_brand_p"])
                         == r["owner_other_brand"]),
            "total": sum(1 for r in labeled
                         if r.get("owner_other_brand") is not None),
        },
        "relevance": {
            "match": sum(1 for r in labeled
                         if r.get("owner_level") is not None
                         and final_relevance(r["relevance"])
                         == (r["owner_level"] <= rules.RELEVANCE_BOTTOM)),
            "total": sum(1 for r in labeled
                         if r.get("owner_level") is not None),
        },
        "minus_word": {
            "match": sum(1 for r in labeled if r["match"]),
            "total": len(labeled),
        },
        "unlabeled": len(done) - len(labeled),
        "dangerous_errors": [
            {"qid": r["qid"], "query": r["query"],
             "other_brand_p": r["other_brand_p"], "relevance": r["relevance"],
             "reason": r["reason"]}
            for r in labeled if not r["owner_negative"] and r["minus_word"]
        ],
        "unprocessed": [r["qid"] for r in rows if not r["processed"]],
    }
    return out


def load_queries(path: str) -> list:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)["queries"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queries", default=DEFAULT_QUERIES)
    parser.add_argument("--backend", choices=("real", "mock"), default=None)
    parser.add_argument("--keyed", action="store_true",
                        help="нет ключа в окружении — один перезапуск под обёрткой ключа")
    parser.add_argument("--record", help="записать живой прогон в JSON")
    parser.add_argument("--replay", help="повтор без сети из recorded.json")
    parser.add_argument("--json", action="store_true", help="таблица+метрики одним JSON")
    args = parser.parse_args(argv)
    backend = args.backend or ("real" if args.replay else None) \
        or __import__("os").environ.get("JEV_BACKEND", "real")
    queries = load_queries(args.queries)
    if args.replay:
        records, receipt = replay(args.replay, queries)
    else:
        if args.keyed and backend == "real" and not keyed.has_key():
            proc = keyed.reexec_with_key(
                ["-m", "orchestration.jev.negative_keywords",
                 *[a for a in (argv if argv is not None else sys.argv[1:]) if a != "--keyed"]],
                timeout=1200)
            if proc is not None:
                sys.stdout.write(proc.stdout)
                sys.stderr.write(proc.stderr)
                return proc.returncode
        records, receipt = run(queries, backend)
    rows = table(queries, records)
    result = {"receipt": receipt, "metrics": metrics(rows), "rows": rows}
    if args.record:
        payload = {"receipt": receipt, "records": records,
                   "queries_sha256": queries_sha256_of(queries)}
        with open(args.record, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=1))
        return 0
    for r in rows:
        if not r["processed"]:
            print(f"?  {r['qid']}  {r['query']}  {r['reason']}")
            continue
        mark = "MINUS" if r["minus_word"] else "keep "
        ok = "" if r["match"] else ("" if r["match"] is None else "  <-- РАСХОЖДЕНИЕ")
        print(f"{mark}  {r['qid']}  p={r['other_brand_p']:<6} rel={r['relevance']}  "
              f"{r['query']}{ok}")
    m = result["metrics"]
    print(f"agreement minus_word: {m['minus_word']['match']}/{m['minus_word']['total']}; "
          f"опасных ошибок: {len(m['dangerous_errors'])}; "
          f"пропущено: {len(m['unprocessed'])}")
    print(f"${receipt['cost_usd']:.6f} за {receipt['requests']} запросов")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
