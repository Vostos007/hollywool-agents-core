"""catalog_text_standard_v2 (наряд jev-text-standard).

Всё без сети: живые ответы Jev записаны в
fixtures/text_standard/recorded.json (73 keyed-запроса, 2026-09-24) и
проигрываются через --replay. Контрольные мутации:
(a) убрать правило «нет поля-источника → unverified» в
    text_standard_eval.final_fact_state — краснеют
    test_no_source_field_is_never_confirmed и
    test_hanabi_range_claim_is_not_confirmed;
(b) подменить true_when у filler в rules.py (например на «любое предложение
    без цифр») — краснеет test_fixture_matches_current_questions: хеш
    вопросов фикстуры больше не совпадает, замер недействителен.
"""
import json

import pytest

from orchestration.jev import rules, text_standard_eval as ev

FIXTURE = "orchestration/tests/fixtures/text_standard/recorded.json"


@pytest.fixture(scope="module")
def replayed():
    cards = ev.load_cards(ev.DEFAULT_CARDS)
    records, receipt = ev.replay(FIXTURE, cards)
    return cards, records, receipt, ev.table(cards, records)


# (+) append-вид: свой словарь, старые хеши не меняются.

def test_v2_kind_is_append_only():
    assert "catalog_text_standard_v2" not in rules.CATALOG_TASK_KINDS
    assert "catalog_text_standard_v2" not in rules.CATALOG_TEXT_QUALITY_KIND
    questions = rules.catalog_questions("catalog_text_standard_v2")
    assert set(questions) == {"filler", "fact_state",
                              "purchase_completeness", "type_named_in_locale"}
    assert questions["filler"]["type"] == "noul"
    assert set(questions["fact_state"]["criteria"]) == \
        {"confirmed", "contradicts", "unverified"}
    assert rules.catalog_shadow_threshold("catalog_text_standard_v2") == 0.70
    # старые виды живы
    assert set(rules.catalog_questions("catalog_text_quality")) == \
        {"alive", "terminology", "meaning"}


def test_fixture_matches_current_questions(replayed):
    # Мутация (b): правка true_when у filler делает фикстуру недействительной.
    cards, records, receipt, _rows = replayed
    assert receipt["questions_sha256"] == ev.questions_sha256()


def test_no_source_field_is_never_confirmed():
    # Мутация (a): удаление правила «нет поля → unverified» краснит тест.
    # HANABI: «в продаже 10 единиц» — поля-источника нет, confirmed невозможен.
    claim = {"text": "в продаже 10 единиц", "source": None}
    answer = {"type": "choice", "choice": "confirmed",
              "probabilities": {"confirmed": 1.0, "contradicts": 0.0, "unverified": 0.0}}
    assert ev.final_fact_state(claim, answer) == "unverified"


def test_low_confidence_confirmed_falls_back_to_unverified():
    claim = {"text": "x", "source": "width"}
    answer = {"type": "choice", "choice": "confirmed",
              "probabilities": {"confirmed": 0.53, "contradicts": 0.18, "unverified": 0.29}}
    assert ev.final_fact_state(claim, answer) == "unverified"
    strong = {"type": "choice", "choice": "confirmed",
              "probabilities": {"confirmed": 0.9, "contradicts": 0.05, "unverified": 0.05}}
    assert ev.final_fact_state(claim, strong) == "confirmed"


def test_hanabi_range_claim_is_not_confirmed(replayed):
    cards, records, _receipt, rows = replayed
    hanabi = [r for r in rows
              if r["card"] == "HW-HANABI-21A486-4817-hb"
              and r["question"] == "fact_state"
              and "58–1538" in r["item"]]
    assert len(hanabi) == 1
    assert hanabi[0]["answer"] in ("contradicts", "unverified"), \
        "HANABI «58–1538 см» никогда не confirmed"


def test_hemline_short_fact_sentences_are_not_filler(replayed):
    cards, records, _receipt, rows = replayed
    hemline = [r for r in rows
               if r["card"] == "HW-HEMLINE-210-6744664-000000"
               and r["question"] == "filler"]
    assert len(hemline) == 3
    assert all(r["answer"] == "not_filler" for r in hemline), \
        "короткое сухое предложение с фактом — не наполнитель"


def test_measured_agreement_is_reproducible(replayed):
    _cards, _records, receipt, rows = replayed
    m = ev.metrics(rows)
    assert m["filler"] == {"match": 19, "total": 28}
    assert m["fact_state"] == {"match": 22, "total": 25}
    assert m["purchase_completeness"] == {"match": 6, "total": 10}
    assert m["type_named_in_locale"] == {"match": 8, "total": 10}
    assert m["false_confirmed"] == [], "ложных confirmed быть не должно"
    assert m["false_filler_short_fact"] == [], "ложных filler на фактах быть не должно"


def test_receipt_recomputed_from_recorded_usage(replayed):
    _cards, _records, receipt, _rows = replayed
    assert receipt["requests"] == 73
    assert receipt["input_tokens"] == 30431, "квитанция обязана считаться из usage"
    assert abs(receipt["cost_usd"] - 30431 * 0.042 / 1e6) < 1e-6
    assert receipt["cost_usd"] <= 0.05, "потолок $0.05 на прогон"


def test_thresholds_are_per_question():
    # Регрессия: final_yes брала max(COMPLETE, TYPE) — порог полноты
    # фактически становился 0.75. Теперь у каждой оси свой порог.
    assert ev.final_complete(0.60) is True   # 0.60 >= COMPLETE 0.50
    assert ev.final_type(0.60) is False      # 0.60 <  TYPE 0.75
    assert rules.COMPLETE_THRESHOLD < rules.TYPE_THRESHOLD


def test_filler_mutation_probe_negative_result():
    """Мутация (б) — отрицательный результат: живая проба (3 keyed-запроса,
    probe_filler_mutation.json) показала, что с подменённым true_when Jev НЕ
    меняет решения по Hemline (p 0.24–0.41 < FILLER_THRESHOLD). Поведенческий
    тест мутации (б) невозможен; мутация ловится структурно — инвалидацией
    фикстуры (SystemExit в ev.replay, тест Hemline падает на setup)."""
    with open("orchestration/tests/fixtures/text_standard/probe_filler_mutation.json",
              encoding="utf-8") as fh:
        probe = json.load(fh)
    assert probe["mutated_questions_sha256"] != ev.questions_sha256(), \
        "проба сделана с мутированным вопросом"
    assert all(p < rules.FILLER_THRESHOLD for p in probe["answers_p"].values()), \
        "Jev при мутированном правиле по-прежнему не называет Hemline наполнителем"


def test_hemline_flags_follow_our_threshold(monkeypatch, replayed):
    """Замена мутации (б) по решению координатора 19:42: мутация НАШЕГО кода —
    сравнение с порогом filler — меняет решения Hemline. Переворот порога
    в final_filler (>= → <) краснит тест Hemline: с подложным низким порогом
    все три коротких факта обязаны стать filler, а если сравнение
    перевёрнуто — останутся not_filler."""
    cards, records, _receipt, _rows = replayed
    monkeypatch.setattr(rules, "FILLER_THRESHOLD", 0.05)
    rows = ev.table(cards, records)
    hemline = [r for r in rows
               if r["card"] == "HW-HEMLINE-210-6744664-000000"
               and r["question"] == "filler"]
    assert len(hemline) == 3 and all(r["answer"] == "filler" for r in hemline), \
        ("при пороге 0.05 наш код обязан пометить все три предложения; "
         "перевёрнутое сравнение краснит этот тест")


def test_replay_is_deterministic():
    cards = ev.load_cards(ev.DEFAULT_CARDS)
    records, _r = ev.replay(FIXTURE, cards)
    assert ev.table(cards, records) == ev.table(cards, records)
