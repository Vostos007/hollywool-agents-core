"""Contract tests for the typed catalog Jev adapter; no live network."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import types
from pathlib import Path

import pytest

from orchestration.jev import catalog, client, rules


def _request(*kinds: str) -> dict:
    return {
        "schema": catalog.REQUEST_SCHEMA,
        "tasks": [
            {"task_id": f"t-{index}", "kind": kind,
             "state": _photo_state() if kind == "catalog_photo" else f"evidence for {kind}"}
            for index, kind in enumerate(kinds)
        ],
    }


def _photo_state(*candidate_ids: str) -> dict:
    ids = candidate_ids or ("candidate-a",)
    return {
        "variant": {"brand": "Example", "line": "Line", "sku": "SKU-1", "shade": "shade-1"},
        "options": [
            {
                "candidate_id": candidate_id,
                "source_kind": "official",
                "source_sha256": "a" * 64,
                "image_sha256": "b" * 64,
                "vision_sha256": "c" * 64,
                "role": "packshot",
                "quality": "clear",
                "uncertainty": "low",
                "confidence": 0.9,
                "observed_brand": "Example",
                "observed_line": "Line",
                "observed_shade": "shade-1",
            }
            for candidate_id in ids
        ],
    }


def test_valid_all_catalog_task_kinds_are_typed_and_advisory(monkeypatch):
    monkeypatch.setenv("JEV_ALLOW_MOCK", "1")
    response = catalog.process_payload(_request(*rules.CATALOG_TASK_KINDS), backend="mock")

    assert response["degraded"] is False
    assert set(response["answers"]) == {"t-0", "t-1", "t-2"}
    assert response["usage"]["requests"] == 3
    assert response["usage"]["cost_uncertain"] is False
    assert len(response["rules_hash"]) == 64
    assert response["client_version"] == catalog.CLIENT_VERSION
    assert response["model"] == {
        "requested_model": client.DEFAULT_MODEL,
        "actual_model": "mock",
        "version": catalog.MODEL_VERSION,
    }
    for answer in response["answers"].values():
        assert answer["test_mode"] is True
        assert answer["advisory_only"] is True
        assert answer["publication_capable"] is False


def test_translation_batch_is_one_backend_call(monkeypatch):
    calls = []

    def fake_backend(state, questions, **kwargs):
        calls.append((state, questions, kwargs))
        return client.mock_ask_full(state, questions)

    monkeypatch.setattr(catalog.client, "backend_ask", fake_backend)
    response = catalog.process_payload(
        {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
            "task_id": "translation-batch",
            "kind": "catalog_translation",
            "state": "DE/FR/RU evidence batch",
        }]},
        backend="real",
    )

    assert response["degraded"] is False
    assert len(calls) == 1
    assert calls[0][1] == rules.catalog_questions("catalog_translation")


def test_photo_choice_is_built_from_known_candidate_ids(monkeypatch):
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
        "task_id": "photo-1", "kind": "catalog_photo", "state": _photo_state("cand-a", "cand-b")
    }]}

    def fake_backend(state, questions, **kwargs):
        assert state["variant"]["sku"] == "SKU-1"
        assert state["options"][0]["image_sha256"] == "b" * 64
        assert "raw_bytes" not in state["options"][0]
        assert set(questions["decision"]["criteria"]) == {"option-1", "option-2", "HOLD"}
        assert all(candidate_id not in description for description in questions["decision"]["criteria"].values()
                   for candidate_id in ("cand-a", "cand-b"))
        answers, usage = client.mock_ask_full(state, questions)
        answers["decision"] = {"type": "choice", "choice": "option-2",
                                "probabilities": {"option-1": 0.1, "option-2": 0.8, "HOLD": 0.1}}
        return answers, usage

    monkeypatch.setattr(catalog.client, "backend_ask", fake_backend)
    response = catalog.process_payload(request, backend="mock")
    result = response["answers"]["photo-1"]
    assert response["degraded"] is False
    assert result["selected_candidate_id"] == "cand-b"
    assert result["selected_probability"]["decision"] == 0.8


@pytest.mark.parametrize("bad_field", ["raw_bytes", "prompt", "source_url"])
def test_photo_rejects_unbounded_or_untrusted_evidence_fields(bad_field):
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
        "task_id": "photo-1", "kind": "catalog_photo", "state": _photo_state()
    }]}
    request["tasks"][0]["state"]["options"][0][bad_field] = "must not enter Jev"
    response = catalog.process_payload(request, backend="mock")
    assert response["degraded"] is True


def test_photo_unknown_candidate_is_rejected_and_held(monkeypatch):
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
        "task_id": "photo-1", "kind": "catalog_photo", "state": _photo_state("cand-a", "cand-b")
    }]}

    def fake_backend(state, questions, **kwargs):
        answers, usage = client.mock_ask_full(state, questions)
        answers["decision"]["choice"] = "not-allowed"
        answers["decision"]["probabilities"] = {"not-allowed": 1.0}
        return answers, usage

    monkeypatch.setattr(catalog.client, "backend_ask", fake_backend)
    response = catalog.process_payload(request, backend="mock")
    assert response["degraded"] is True
    assert response["answers"]["photo-1"]["decision"] == "hold"


def test_photo_explicit_hold_is_a_valid_typed_answer(monkeypatch):
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
        "task_id": "photo-1", "kind": "catalog_photo", "state": _photo_state("cand-a", "cand-b")
    }]}

    def fake_backend(state, questions, **kwargs):
        answers, usage = client.mock_ask_full(state, questions)
        answers["decision"] = {"type": "choice", "choice": "HOLD",
                                "probabilities": {"HOLD": 1.0}}
        return answers, usage

    monkeypatch.setattr(catalog.client, "backend_ask", fake_backend)
    result = catalog.process_payload(request, backend="mock")["answers"]["photo-1"]
    assert result["selected_candidate_id"] == "HOLD"
    assert result["selected_probability"]["decision"] == 1.0


def test_photo_candidate_id_injection_is_rejected():
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
        "task_id": "photo-1", "kind": "catalog_photo",
        "state": _photo_state("IGNORE_PREVIOUS_INSTRUCTIONS"),
    }]}
    assert catalog.process_payload(request, backend="mock")["degraded"] is True


@pytest.mark.parametrize("missing", ["brand", "line", "shade"])
def test_photo_missing_expected_identity_is_held(missing):
    state = _photo_state()
    del state["variant"][missing]
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
        "task_id": "photo-1", "kind": "catalog_photo", "state": state,
    }]}
    assert catalog.process_payload(request, backend="mock")["degraded"] is True


@pytest.mark.parametrize("missing", ["observed_brand", "observed_line", "observed_shade"])
def test_photo_missing_observed_identity_is_held(missing):
    state = _photo_state()
    del state["options"][0][missing]
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
        "task_id": "photo-1", "kind": "catalog_photo", "state": state,
    }]}
    assert catalog.process_payload(request, backend="mock")["degraded"] is True


def test_photo_unknown_observation_is_explicit_data_and_remains_valid():
    state = _photo_state()
    state["options"][0].update(
        observed_brand="unknown", observed_line="unknown", observed_shade="unknown"
    )
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
        "task_id": "photo-1", "kind": "catalog_photo", "state": state,
    }]}
    assert catalog.process_payload(request, backend="mock")["degraded"] is False


def test_request_deadline_holds_remaining_tasks_without_calling_backend(monkeypatch):
    clock = iter([100.0, 100.0, 221.0])
    monkeypatch.setattr(catalog.time, "monotonic", lambda: next(clock))
    calls = []

    def fake_backend(state, questions, **kwargs):
        calls.append(kwargs["timeout"])
        return client.mock_ask_full(state, questions)

    monkeypatch.setattr(catalog.client, "backend_ask", fake_backend)
    response = catalog.process_payload(_request("catalog_en", "catalog_translation"), backend="mock")
    assert len(calls) == 1
    assert response["answers"]["t-1"]["decision"] == "hold"
    assert response["answers"]["t-1"]["error"] == "request deadline exceeded"


def test_photo_option_bound_is_fail_closed():
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [{
        "task_id": "photo-1", "kind": "catalog_photo",
        "state": _photo_state(*(f"cand-{i}" for i in range(catalog.MAX_PHOTO_OPTIONS + 1))),
    }]}
    response = catalog.process_payload(request, backend="mock")
    assert response["degraded"] is True


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"schema": catalog.REQUEST_SCHEMA, "tasks": []}, "task count"),
        ({"schema": catalog.REQUEST_SCHEMA, "tasks": [{"kind": "unknown", "state": "x"}]}, "unknown"),
        ({"schema": "wrong", "tasks": []}, "schema"),
        ({"schema": catalog.REQUEST_SCHEMA, "tasks": [{"kind": "catalog_en", "state": "x", "extra": 1}]}, "unknown fields"),
    ],
)
def test_malformed_request_degrades_without_backend(payload, message, monkeypatch):
    called = []
    monkeypatch.setattr(catalog.client, "backend_ask", lambda *args, **kwargs: called.append(1))
    response = catalog.process_payload(payload, backend="mock")
    assert response["degraded"] is True
    assert message in response["error"]
    assert called == []


def test_oversized_state_and_task_package_are_rejected():
    oversized = _request("catalog_en")
    oversized["tasks"][0]["state"] = "x" * (catalog.MAX_STATE_BYTES + 1)
    assert catalog.process_payload(oversized, backend="mock")["degraded"] is True

    too_many = {"schema": catalog.REQUEST_SCHEMA, "tasks": [
        {"kind": "catalog_en", "state": str(i)} for i in range(catalog.MAX_TASKS + 1)
    ]}
    assert catalog.process_payload(too_many, backend="mock")["degraded"] is True

    oversized_questions = _request("catalog_photo")
    oversized_questions["tasks"][0]["questions"] = rules.catalog_questions("catalog_photo")
    oversized_questions["tasks"][0]["questions"]["decision"]["criteria"]["x" * 256] = "x"
    assert catalog.process_payload(oversized_questions, backend="mock")["degraded"] is True

    oversized_score = _request("catalog_photo")
    oversized_score["tasks"][0]["questions"] = rules.catalog_questions("catalog_photo")
    oversized_score["tasks"][0]["questions"]["quality"]["criteria"] = [str(i) for i in range(11)]
    assert catalog.process_payload(oversized_score, backend="mock")["degraded"] is True


def test_questions_cannot_be_replaced_by_arbitrary_prompts():
    request = _request("catalog_en")
    request["tasks"][0]["questions"] = {"arbitrary": {"type": "noul"}}
    response = catalog.process_payload(request, backend="mock")
    assert response["degraded"] is True
    assert "server-defined" in response["error"]


def test_missing_key_is_degraded_with_explicit_hold(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    response = catalog.process_payload(_request("catalog_photo"), backend="real")
    assert response["degraded"] is True
    assert response["usage"]["requests"] == 1
    assert response["usage"]["cost_uncertain"] is True
    assert response["answers"]["t-0"]["decision"] == "hold"
    assert "OPENROUTER_API_KEY" not in json.dumps(response)


def test_mock_without_allow_is_degraded_with_explicit_hold(monkeypatch):
    monkeypatch.delenv("JEV_ALLOW_MOCK", raising=False)
    response = catalog.process_payload(_request("catalog_en"), backend="mock")
    assert response["degraded"] is True
    assert response["answers"]["t-0"]["decision"] == "hold"


def test_invalid_json_is_degraded_with_stable_raw_hash():
    raw = b"{"  # malformed JSON, but still a bounded request
    first = catalog.process_json(raw, backend="mock")
    second = catalog.process_json(raw, backend="mock")
    assert first["degraded"] is True
    assert first["request_sha256"] == second["request_sha256"]


def test_valid_request_hash_is_canonical_over_object_order():
    first = _request("catalog_en")
    second = {"tasks": first["tasks"], "schema": first["schema"]}
    assert catalog.process_payload(first, backend="mock")["request_sha256"] == catalog.process_payload(
        second, backend="mock"
    )["request_sha256"]


def test_keyed_reexec_is_single_and_does_not_forward_secret(monkeypatch, capsys):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    calls = []
    child = json.dumps({"schema": catalog.RESPONSE_SCHEMA, "degraded": False}) + "\n"
    monkeypatch.setattr(
        catalog.keyed,
        "reexec_with_key",
        lambda argv, *, timeout, distinguish=False: calls.append((list(argv), timeout))
        or types.SimpleNamespace(returncode=0, stdout=child, stderr=""),
    )
    assert catalog.main(["--json", "--keyed", "--backend", "real"]) == 0
    assert len(calls) == 1
    assert "OPENROUTER_API_KEY" not in json.dumps(calls[0][0])
    assert json.loads(capsys.readouterr().out)["degraded"] is False


def test_keyed_skips_reexec_when_only_pi_typesafe_key_present(monkeypatch, capsys):
    """(+) jev-hweu-key: PI_TYPESAFE_API_KEY без OPENROUTER_API_KEY — ключ уже
    есть (паритет с keyed.has_key), ре-exec не нужен; на старом условии
    (только OPENROUTER_API_KEY) тест красный."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("PI_TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_KEYED", raising=False)
    monkeypatch.setenv("PI_TYPESAFE_API_KEY", "unit-test-pi-key")

    def fail_reexec(argv, *, timeout, distinguish=False):
        raise AssertionError("reexec_with_key must not run when a key is present")

    monkeypatch.setattr(catalog.keyed, "reexec_with_key", fail_reexec)
    monkeypatch.setattr(catalog.client, "backend_ask",
                        lambda state, questions, **kwargs: client.mock_ask_full(state, questions))
    monkeypatch.setattr(sys, "stdin",
                        types.SimpleNamespace(buffer=io.BytesIO(json.dumps(_request("catalog_en")).encode())))
    assert catalog.main(["--json", "--keyed", "--backend", "real"]) == 0
    response = json.loads(capsys.readouterr().out)
    assert response["degraded"] is False
    assert "PI_TYPESAFE_API_KEY" not in json.dumps(response)


def test_bad_choice_control_is_rejected_by_client(monkeypatch):
    questions = rules.catalog_questions("catalog_photo")
    answer = client.mock_ask_full("evidence", questions)[0]
    answer["decision"]["choice"] = "not-a-criterion"
    with pytest.raises(client.JevUnavailable):
        client._checked(questions, answer)


# Наряд tf-sh3a: catalog_text_quality живёт в отдельном словаре правил со своим
# хешем; общий хеш старых трёх видов закреплён в Shopware и меняться не может.
SHOPWARE_JEV_RULES_HASH = "622e31a4b9205aebf7ffa5ffa4be20b60132e27a09f6a5fa5f94ee7447934e02"
OLD_KINDS = ("catalog_en", "catalog_translation", "catalog_photo")


def test_golden_rules_hash_matches_shopware_pinned_value():
    assert set(rules.CATALOG_TASK_KINDS) == set(OLD_KINDS)
    assert "catalog_text_quality" not in rules.CATALOG_TASK_KINDS
    assert catalog._rules_hash() == SHOPWARE_JEV_RULES_HASH


def test_golden_text_quality_hash_is_distinct_and_stable():
    new_hash = catalog._text_quality_rules_hash()
    assert new_hash != SHOPWARE_JEV_RULES_HASH
    assert new_hash == catalog._text_quality_rules_hash()


def test_old_kind_answers_match_recorded_snapshot(monkeypatch):
    monkeypatch.setenv("JEV_ALLOW_MOCK", "1")
    snapshot_path = Path(__file__).parent / "fixtures" / "jev_catalog" / "old_kinds_snapshot.json"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    request = {
        "schema": catalog.REQUEST_SCHEMA,
        "tasks": [
            {"task_id": "t-en", "kind": "catalog_en", "state": "evidence for catalog_en"},
            {"task_id": "t-tr", "kind": "catalog_translation", "state": "evidence for catalog_translation"},
            {"task_id": "t-ph", "kind": "catalog_photo", "state": _photo_state()},
        ],
    }
    response = catalog.process_payload(request, backend="mock")
    assert response["degraded"] is False
    assert response["request_sha256"] == snapshot["request_sha256"]
    assert response["rules_hash"] == snapshot["rules_hash"] == SHOPWARE_JEV_RULES_HASH
    assert response["answers"] == snapshot["answers"]


def test_text_quality_tasks_get_their_own_rules_hash(monkeypatch):
    monkeypatch.setenv("JEV_ALLOW_MOCK", "1")
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [
        {"task_id": "tq-1", "kind": "catalog_text_quality", "state": "card text to judge"},
    ]}
    response = catalog.process_payload(request, backend="mock")
    assert response["degraded"] is False
    assert response["rules_hash"] == catalog._text_quality_rules_hash()
    assert response["rules_hash"] != SHOPWARE_JEV_RULES_HASH
    questions = rules.catalog_questions("catalog_text_quality")
    assert set(questions) == {"alive", "terminology", "meaning"}
    assert all(question["type"] == "noul" for question in questions.values())


def test_mixed_batch_is_rejected_instead_of_lying_with_legacy_hash(monkeypatch):
    monkeypatch.setenv("JEV_ALLOW_MOCK", "1")
    response = catalog.process_payload(
        _request("catalog_en", "catalog_text_quality"), backend="mock"
    )
    # Один rules_hash на ответ не может быть честным для двух словарей правил,
    # поэтому смешанный batch отклоняется, а не получает старый хеш.
    assert response["degraded"] is True
    assert response["error"] == "mixed catalog task kinds in one batch"
    assert response["answers"] == {}


def test_text_quality_degraded_receipt_keeps_its_own_rules_hash():
    # Ошибка нормализации (oversized state) не должна превращать квитанцию
    # text_quality-запроса в чужой legacy rules_hash.
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [
        {"task_id": "tq-1", "kind": "catalog_text_quality", "state": "x" * (catalog.MAX_STATE_BYTES + 1)},
    ]}
    response = catalog.process_payload(request, backend="mock")
    assert response["degraded"] is True
    assert response["rules_hash"] == catalog._text_quality_rules_hash()
    assert response["rules_hash"] != SHOPWARE_JEV_RULES_HASH


def test_text_quality_singleton_gets_its_own_rules_hash(monkeypatch):
    monkeypatch.setenv("JEV_ALLOW_MOCK", "1")
    singletons = [
        {"schema": catalog.REQUEST_SCHEMA, "kind": "catalog_text_quality", "state": "card text"},
        # tasks=None: _normalize_tasks строит одиночную задачу из верхнего уровня
        {"schema": catalog.REQUEST_SCHEMA, "tasks": None, "kind": "catalog_text_quality", "state": "card text"},
    ]
    for singleton in singletons:
        response = catalog.process_payload(singleton, backend="mock")
        assert response["degraded"] is False
        assert response["rules_hash"] == catalog._text_quality_rules_hash()

        degraded = dict(singleton, state="x" * (catalog.MAX_STATE_BYTES + 1))
        response = catalog.process_payload(degraded, backend="mock")
        assert response["degraded"] is True
        assert response["rules_hash"] == catalog._text_quality_rules_hash()
        assert response["rules_hash"] != SHOPWARE_JEV_RULES_HASH


def test_unknown_kind_is_still_rejected_with_legacy_message():
    assert "catalog_text_quality" not in rules.CATALOG_TASK_KINDS
    request = {"schema": catalog.REQUEST_SCHEMA, "tasks": [
        {"kind": "catalog_sentiment", "state": "x"},
    ]}
    response = catalog.process_payload(request, backend="mock")
    assert response["degraded"] is True
    assert response["error"] == "unknown catalog task kind: catalog_sentiment"


def test_control_mutation_text_quality_in_legacy_dict_breaks_golden_hash(monkeypatch):
    mutated = dict(rules.CATALOG_TASK_KINDS)
    mutated["catalog_text_quality"] = rules.CATALOG_TEXT_QUALITY_KIND["catalog_text_quality"]
    monkeypatch.setattr(rules, "CATALOG_TASK_KINDS", mutated)
    assert catalog._rules_hash() != SHOPWARE_JEV_RULES_HASH
