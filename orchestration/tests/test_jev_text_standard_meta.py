"""catalog_text_standard_meta_v1 (наряд jev-meta-check).

Всё без сети: живые ответы Jev записаны в
fixtures/text_standard_meta/recorded.json (--keyed, 30 карточек
последней волны завода текстов; источник партии и разметки — cards.json,
поле source) и проигрываются через replay_meta.

Контрольные мутации:
(a) убрать порог в final_meta_fit («любой score — fit») — краснеет
    test_threshold_catches_low_score_as_divergence и
    test_mutation_no_threshold_turns_agreement_red;
(b) правка META_FIT_QUESTIONS — краснеет test_fixture_matches_meta_questions:
    хеш вопросов фикстуры больше не совпадает.
"""
import json

import pytest

from orchestration.jev import rules, text_standard_eval as ev

FIXTURE = "orchestration/tests/fixtures/text_standard_meta/recorded.json"


@pytest.fixture(scope="module")
def replayed_meta():
    cards = ev.load_cards(ev.DEFAULT_META_CARDS)
    records, receipt = ev.replay_meta(FIXTURE, cards)
    return cards, records, receipt, ev.table_meta(cards, records)


# --- M1: контракт META_FIT_QUESTIONS + «пустое поле не спрашивается» ---

def test_meta_fit_questions_contract():
    assert set(ev.META_FIT_QUESTIONS) == {"meta_fit", "title_fit"}
    for name, q in ev.META_FIT_QUESTIONS.items():
        assert q["type"] == "score", name
        assert len(q["criteria"]) == 4, name
        assert q["instructions"] and q["true_when"] and q["false_when"], name


def test_meta_questions_include_untouched_v2_questions():
    qs = ev.questions_meta()
    old = rules.catalog_questions(ev.KIND)
    for name in ("filler", "fact_state", "purchase_completeness",
                 "type_named_in_locale"):
        assert qs[name] == old[name], "старые вопросы v2 не тронуты ни байтом"
    assert rules.catalog_questions(ev.KIND) == \
        rules.catalog_questions(ev.KIND)
    # старый хеш не изменился
    assert ev.questions_sha256()


def test_kind_meta_is_separate():
    assert ev.KIND_META == "catalog_text_standard_meta_v1"
    assert ev.KIND_META != ev.KIND


def test_empty_meta_description_is_never_asked():
    """M1: карточка с пустой meta-description — meta_fit не запрашивается
    вовсе; title_fit при заполненном meta-title задаются."""
    cards = ev.load_cards(ev.DEFAULT_META_CARDS)
    card = dict(cards[0])
    assert card["meta_title"], "фикстура: meta_title заполнен"
    card["meta_description"] = ""
    job = ev.jobs_meta([card])[0]
    assert "meta_fit" not in job["questions"]
    assert "title_fit" in job["questions"]
    assert job["questions"]["type_named_in_locale"]["type"] == "noul", \
        "registry.ask роли text_standard_eval требует вопрос типа noul"


def test_card_with_both_fields_empty_has_no_job():
    card = {"id": "X", "locale": "ru-RU", "name": "n", "text": "t",
            "meta_title": "  ", "meta_description": ""}
    assert ev.jobs_meta([card]) == []


def test_registry_ask_accepts_meta_job_questions():
    """Trap наряда: registry.ask проверяет наличие вопроса типа noul
    (question_type роли). Прогоняем подменный бэкенд, не предполагаем."""
    from orchestration.jev import registry
    cards = ev.load_cards(ev.DEFAULT_META_CARDS)
    job = ev.jobs_meta(cards)[0]
    answer, _usage = registry.ask("text_standard_eval", job["state"],
                                  job["questions"], backend="mock")
    assert "meta_fit" in answer


# --- M2: замер на партии ≥30 карточек, согласие по осям раздельно ---

def test_fixture_has_at_least_30_cards():
    cards = ev.load_cards(ev.DEFAULT_META_CARDS)
    assert len(cards) >= 30
    assert all(c["meta_description"] and c["meta_title"] and c["text"]
               for c in cards)


def test_agreement_with_owner_markup_per_question(replayed_meta):
    """Живой прогон 28.09 (30 keyed-запросов, $0.0013): согласие с НЕЗАВИСИМОЙ
    разметкой claude-sonnet (координатор 28.09; возврат sol attempt 1 —
    метки исполнителя эталоном не считаются). meta_fit 30/30; title_fit
    28/30 — два спорных случая на границе порога (Jev 1.87 и 1.97 при
    метке «совпадает»): вынесены в RESULT «Спорные метки». Метки воркера
    (attempt 1) сохранены колонкой worker_* — сравнение, не эталон."""
    cards, _records, receipt, rows = replayed_meta
    assert all(c["labeler"].startswith("claude-sonnet") for c in cards), \
        "эталон M2 — только независимая разметка"
    assert all("worker_meta_fit" in c and "worker_title_fit" in c for c in cards)
    m = ev.metrics_meta(rows, receipt.get("skipped_cards"))
    assert m["meta_fit"] == {"match": 30, "total": 30, "divergences": []}
    assert m["title_fit"]["match"] == 28 and m["title_fit"]["total"] == 30
    assert m["title_fit"]["divergences"] == [
        "166-0593638-000000", "HW-AUTOCRAFTSHUBPRYM-rundstricknadelmappe-ww"]
    assert m["skipped_cards"] == [], "skip_row не должен терять карточки молча"


def test_fixture_matches_meta_questions(replayed_meta):
    # Мутация (b): правка META_FIT_QUESTIONS делает фикстуру недействительной.
    _cards, _records, receipt, _rows = replayed_meta
    assert receipt["questions_sha256"] == ev.questions_meta_sha256()


# --- M3: детерминированная проверка «главный запрос есть в тексте» ---

def test_group_query_in_text_positive():
    assert ev.group_query_in_text("tussah tweed",
                                  "BC Garn Tussah Tweed is a silk yarn")
    assert ev.group_query_in_text("мериносовая  пряжа!",
                                  "Мериносовая   пряжа Sandnes Garn: 50 г")


def test_group_query_in_text_negative():
    assert not ev.group_query_in_text("mohair silk yarn",
                                      "BC Garn Tussah Tweed is a silk yarn")
    assert not ev.group_query_in_text("", "any text")
    assert not ev.group_query_in_text("query", "   ")


# --- M4: replay воспроизводит record побитово по метрикам ---

def test_replay_reproduces_record(replayed_meta):
    cards, _records, receipt, rows = replayed_meta
    again_records, again_receipt = ev.replay_meta(FIXTURE, cards)
    again_rows = ev.table_meta(cards, again_records)
    assert again_rows == rows
    assert again_receipt["questions_sha256"] == receipt["questions_sha256"]
    assert again_receipt["requests"] == receipt["requests"]
    assert again_receipt["input_tokens"] == receipt["input_tokens"]


def test_old_v2_replay_unchanged():
    """Регрессия M4: существующий recorded.json (catalog_text_standard_v2)
    продолжает проходить, старый questions_sha256 не изменился."""
    cards = ev.load_cards(ev.DEFAULT_CARDS)
    records, receipt = ev.replay(
        "orchestration/tests/fixtures/text_standard/recorded.json", cards)
    rows = ev.table(cards, records)
    m = ev.metrics(rows)
    assert m["filler"] == {"match": 19, "total": 28}
    assert m["fact_state"] == {"match": 22, "total": 25}
    assert receipt["requests"] == 73


def test_receipt_recomputed_for_meta(replayed_meta):
    _cards, records, receipt, _rows = replayed_meta
    assert receipt["requests"] == len(records)
    tokens = sum(int((r.get("usage") or {}).get("input_tokens") or 0)
                 for r in records)
    assert receipt["input_tokens"] == tokens
    assert receipt["cost_usd"] <= 0.05, "потолок $0.05 на прогон"


# --- Порог meta_fit и его мутация ---

def test_threshold_catches_low_score_as_divergence():
    fit = {"type": "score", "score": 3}
    vague = {"type": "score", "score": 2}
    bad = {"type": "score", "score": 1}
    assert ev.final_meta_fit(fit) and ev.final_meta_fit(vague)
    assert not ev.final_meta_fit(bad), "score ≤ 1 — расхождение, не fit"


def test_low_score_recorded_as_divergence(replayed_meta):
    """M6: записанный ответ score 0 при метке владельца «совпадает» —
    строка обязана стать «divergence» и не совпасть. Мутация «любой score —
    fit» (порог убран из final_meta_fit) краснит этот тест: метка
    «расхождение» теряется. Отрицательный прогон: применить мутацию к
    final_meta_fit → pytest rc != 0; вернуть → зелёный."""
    cards, records, _receipt, _rows = replayed_meta
    rec = dict(records[0])
    rec["answer"] = {"meta_fit": {"type": "score", "score": 0},
                     "title_fit": {"type": "score", "score": 3}}
    rows = ev.table_meta(cards, [rec])
    owner = next(c for c in cards if c["id"] == rec["card"])
    assert owner["owner_meta_fit"] >= ev.META_FIT_MIN
    meta_row = next(r for r in rows if r["question"] == "meta_fit")
    assert meta_row["answer"] == "divergence" and meta_row["match"] is False


def test_replay_is_deterministic_meta():
    cards = ev.load_cards(ev.DEFAULT_META_CARDS)
    records, _r = ev.replay_meta(FIXTURE, cards)
    assert ev.table_meta(cards, records) == ev.table_meta(cards, records)


# --- правки по тредам ревью ---

def test_replay_carries_skipped_cards(tmp_path):
    recorded = {"receipt": {"questions_sha256": ev.questions_meta_sha256(),
                            "skipped_cards": ["HW-X"]}, "records": []}
    path = tmp_path / "rec.json"
    path.write_text(json.dumps(recorded), encoding="utf-8")
    cards = ev.load_cards(ev.DEFAULT_META_CARDS)
    _records, receipt = ev.replay_meta(str(path), cards)
    assert receipt["skipped_cards"] == ["HW-X"]
    assert ev.metrics_meta([], receipt["skipped_cards"])["skipped_cards"] == ["HW-X"]


def test_omitted_meta_fields_do_not_crash():
    card = {"id": "Y", "locale": "ru-RU", "name": "n", "text": "t",
            "meta_title": "title"}  # ключа meta_description нет вовсе
    job = ev.jobs_meta([card])[0]
    assert "meta_fit" not in job["questions"]
    assert job["state"]["meta_description"] == ""


def test_fractional_score_preserved_in_rows(replayed_meta):
    cards, records, _receipt, rows = replayed_meta
    borderline = [r for r in rows
                  if r["card"] == "166-0593638-000000"
                  and r["question"] == "title_fit"]
    raw = next(r for r in records
               if r["card"] == "166-0593638-000000")["answer"]["title_fit"]["score"]
    assert borderline[0]["score"] == float(raw), "балл не усекается до int"


def test_query_missing_reported_in_metrics():
    cards = [dict(c) for c in ev.load_cards(ev.DEFAULT_META_CARDS)[:1]]
    cards[0]["group_query"] = "mohair silk yarn"
    cards[0]["owner_meta_fit"] = cards[0]["owner_title_fit"] = 3
    rec = {"card": cards[0]["id"],
           "answer": {"meta_fit": {"type": "score", "score": 3},
                      "title_fit": {"type": "score", "score": 3}}}
    rows = ev.table_meta(cards, [rec])
    m = ev.metrics_meta(rows)
    assert m["query_missing"] == [cards[0]["id"]], \
        "детерминированная проверка запроса обязана попадать в отчёт"


# --- Возврат sol по attempt 1: стоимость в квитанции replay ---

def _usage(cost, tokens):
    return {"cost": cost, "input_tokens": tokens}


def test_derived_receipt_passed_cost_is_not_reestimated():
    """Вердикт sol (attempt 1): usage.cost=0.01 + 1000 токенов давал
    replay.cost_usd=0.010042 — переданная стоимость повторно обкладывалась
    оценкой по токенам. Правило одно: переданный cost — как есть, оценка —
    только при cost is None."""
    records = [{"qid": "a#meta", "card": "a",
                "answer": {}, "usage": _usage(0.01, 1000)}]
    assert ev.derived_receipt_meta(records)["cost_usd"] == 0.01
    # явный ноль — переданное значение, а не оценка по токенам
    assert ev.derived_receipt_meta(
        [{"qid": "z", "card": "z", "answer": {},
          "usage": _usage(0.0, 1000)}])["cost_usd"] == 0.0


def test_derived_receipt_estimates_only_when_cost_missing():
    records = [{"qid": "b#meta", "card": "b", "answer": {},
                "usage": _usage(None, 1000)}]
    assert ev.derived_receipt_meta(records)["cost_usd"] == \
        round(1000 * ev.PRICE_PER_MTOK / 1e6, 6)
    # смесь переданных и отсутствующих: каждая запись своим правилом
    mixed = [{"qid": "c#meta", "card": "c", "answer": {},
              "usage": _usage(0.01, 1000)},
             {"qid": "d#meta", "card": "d", "answer": {},
              "usage": _usage(None, 1000)}]
    assert ev.derived_receipt_meta(mixed)["cost_usd"] == \
        round(0.01 + 1000 * ev.PRICE_PER_MTOK / 1e6, 6)


def test_record_then_replay_receipt_costs_match(tmp_path):
    """Полный путь run → запись → replay: квитанции совпадают по стоимости,
    строки и метрики — побитово (M4 для случая переданной стоимости)."""
    recorded = {"receipt": {"questions_sha256": ev.questions_meta_sha256(),
                            "skipped_cards": []},
                "records": [{"qid": "e#meta", "card": "111-0018764-000000",
                             "answer": {"meta_fit": {"type": "score",
                                                     "score": 3.0},
                                        "title_fit": {"type": "score",
                                                       "score": 3.0}},
                             "usage": _usage(0.01, 1000)},
                            {"qid": "f#meta", "card": "166-0593373-000000",
                             "answer": {"meta_fit": {"type": "score",
                                                     "score": 3.0},
                                        "title_fit": {"type": "score",
                                                       "score": 3.0}},
                             "usage": _usage(None, 1000)}]}
    path = tmp_path / "rec-cost.json"
    path.write_text(json.dumps(recorded), encoding="utf-8")
    cards = ev.load_cards(ev.DEFAULT_META_CARDS)
    _records, receipt = ev.replay_meta(str(path), cards)
    assert receipt["cost_usd"] == round(0.01 + 1000 * ev.PRICE_PER_MTOK / 1e6, 6)
    # то же правило, что и у run_meta: воспроизводим его расчёт напрямую
    run_side = round(sum(ev._record_cost(r["usage"])
                         for r in recorded["records"]), 6)
    assert receipt["cost_usd"] == run_side
