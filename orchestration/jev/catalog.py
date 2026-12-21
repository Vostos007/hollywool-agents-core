"""Typed advisory Jev adapter for catalog evidence.

The public boundary accepts only the three catalog task kinds defined in
``rules.py``. It never forwards caller-supplied prompts and never claims that
an answer is ready for publication or activation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from typing import Any

from . import client, keyed, rules

REQUEST_SCHEMA = "jev-decision-request.v1"
RESPONSE_SCHEMA = "jev-decision-response.v1"
MODEL_VERSION = "catalog-advisory-v1"
CLIENT_VERSION = "jev-catalog-client-v1"
MAX_INPUT_BYTES = 512 * 1024
MAX_STATE_BYTES = 32 * 1024
MAX_TASKS = 16
MAX_QUESTIONS = 16
MAX_BODY_CHARS = 4096
MAX_CRITERION_CHARS = 255
MAX_SCORE_CRITERIA = 10
MAX_PHOTO_OPTIONS = 8
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
CANDIDATE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
PHOTO_SOURCE_KINDS = {"official", "fallback", "supplier", "swatch"}
PHOTO_VISION_TEXT_FIELDS = {
    "observed_brand", "observed_line", "observed_shade", "role", "quality", "uncertainty"
}
PHOTO_REQUIRED_VISION_FIELDS = {
    "observed_brand", "observed_line", "observed_shade",
    "role", "quality", "uncertainty", "confidence",
}
PHOTO_VARIANT_FIELDS = {"brand", "line", "shade", "sku", "identity"}
MAX_REQUEST_SECONDS = 120.0


class CatalogRequestError(ValueError):
    """The request is outside the bounded public catalog contract."""


def _request_hash(payload: Any) -> str:
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _rules_hash() -> str:
    canonical = json.dumps(
        rules.CATALOG_TASK_KINDS, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _text_quality_rules_hash() -> str:
    # Отдельный хеш для catalog_text_quality; старый хеш закреплён в Shopware
    # и не должен меняться. Never add catalog_text_quality to CATALOG_TASK_KINDS.
    canonical = json.dumps(
        rules.CATALOG_TEXT_QUALITY_KIND, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _peek_kinds(payload: Any) -> set[str]:
    # Виды задач до валидации: rules_hash ответа обязан соответствать
    # запрошенному словарю правил даже для деградировавших запросов.
    # Поддерживаются и batch (payload["tasks"]), и одиночная форма
    # верхнего уровня {schema, kind, state}.
    try:
        if isinstance(payload, dict) and payload.get("tasks") is None and isinstance(payload.get("kind"), str):
            return {payload["kind"]}
        return {raw["kind"] for raw in payload["tasks"] if isinstance(raw, dict) and isinstance(raw.get("kind"), str)}
    except (TypeError, KeyError, IndexError):
        return set()


def _check_text(value: Any, label: str, limit: int = MAX_BODY_CHARS) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CatalogRequestError(f"{label} must be a non-empty string")
    if len(value) > limit:
        raise CatalogRequestError(f"{label} exceeds {limit} characters")
    return value


def _check_question_map(kind: str, supplied: Any) -> dict[str, dict[str, Any]]:
    expected = rules.catalog_questions(kind)
    if kind == "catalog_photo" and supplied is not None:
        raise CatalogRequestError("photo questions are server-defined from candidate options")
    if supplied is None:
        return expected
    if supplied != expected:
        raise CatalogRequestError("questions are server-defined for catalog task kind")
    return expected


def _photo_state_and_questions(state: Any) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, str]]:
    if not isinstance(state, dict) or set(state) != {"variant", "options"}:
        raise CatalogRequestError("catalog_photo state needs variant and options")
    variant = state.get("variant")
    if not isinstance(variant, dict) or not {"brand", "line", "shade"} <= set(variant):
        raise CatalogRequestError("catalog_photo variant needs brand, line, and shade")
    if not ({"sku", "identity"} & set(variant)) or not set(variant) <= PHOTO_VARIANT_FIELDS:
        raise CatalogRequestError("catalog_photo variant needs sku or identity")
    variant = {key: _check_text(value, f"catalog_photo variant.{key}", 255)
               for key, value in variant.items()}
    options = state.get("options")
    if not isinstance(options, list) or not 1 <= len(options) <= MAX_PHOTO_OPTIONS:
        raise CatalogRequestError("catalog_photo options count is outside the bounded range")
    criteria: dict[str, str] = {}
    normalized_options: list[dict[str, Any]] = []
    candidate_labels: dict[str, str] = {}
    seen_candidate_ids: set[str] = set()
    for index, option in enumerate(options, start=1):
        required = {"candidate_id", "source_kind", "source_sha256", "image_sha256", "vision_sha256"}
        if not isinstance(option, dict) or not required <= set(option):
            raise CatalogRequestError("photo option needs source, image, and vision evidence hashes")
        candidate_id = _check_text(option.get("candidate_id"), "photo candidate_id", 255)
        if (candidate_id == "HOLD" or candidate_id in seen_candidate_ids
                or not CANDIDATE_ID_RE.fullmatch(candidate_id)
                or re.search(r"(?:ignore|instruction|system|prompt|assistant|user)", candidate_id, re.I)):
            raise CatalogRequestError("photo candidate_id must be unique and not HOLD")
        seen_candidate_ids.add(candidate_id)
        if option.get("source_kind") not in PHOTO_SOURCE_KINDS:
            raise CatalogRequestError("photo source_kind is not allowlisted")
        for key in ("source_sha256", "image_sha256", "vision_sha256"):
            if not isinstance(option[key], str) or not SHA256_RE.fullmatch(option[key]):
                raise CatalogRequestError("photo evidence hashes must be SHA-256 hex values")
        if not PHOTO_REQUIRED_VISION_FIELDS <= set(option):
            raise CatalogRequestError("photo option needs required vision findings")
        if not set(option) & PHOTO_VISION_TEXT_FIELDS:
            raise CatalogRequestError("photo option needs allowlisted vision findings")
        unknown = set(option) - required - PHOTO_VISION_TEXT_FIELDS - {"confidence"}
        if unknown:
            raise CatalogRequestError("photo option has unknown evidence fields")
        normalized_option = {key: option[key] for key in required}
        for key in PHOTO_VISION_TEXT_FIELDS:
            if key in option:
                normalized_option[key] = _check_text(option[key], f"photo {key}", 255)
        confidence = option["confidence"]
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise CatalogRequestError("photo confidence must be numeric")
        confidence = float(confidence)
        if not 0.0 <= confidence <= 1.0:
            raise CatalogRequestError("photo confidence must be between 0 and 1")
        normalized_option["confidence"] = confidence
        label = f"option-{index}"
        candidate_labels[label] = candidate_id
        criteria[label] = f"allowlisted candidate option {index}"
        normalized_options.append(normalized_option)
    criteria["HOLD"] = "evidence is insufficient, unreadable, or conflicting"
    questions = rules.catalog_questions("catalog_photo")
    questions["decision"]["criteria"] = criteria
    normalized = {"variant": variant, "options": normalized_options}
    if len(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_STATE_BYTES:
        raise CatalogRequestError(f"catalog_photo state exceeds {MAX_STATE_BYTES} bytes")
    return normalized, questions, candidate_labels


def _validate_question_shape(questions: dict[str, dict[str, Any]]) -> None:
    if not 1 <= len(questions) <= MAX_QUESTIONS:
        raise CatalogRequestError("question count is outside the bounded range")
    for name, question in questions.items():
        _check_text(name, "question name", 128)
        if not isinstance(question, dict):
            raise CatalogRequestError(f"question {name} must be an object")
        kind = question.get("type")
        if kind not in {"noul", "choice", "score"}:
            raise CatalogRequestError(f"question {name} has an unknown type")
        for field in ("instructions", "true_when", "false_when"):
            if field in question:
                _check_text(question[field], f"question {name}.{field}")
        if kind == "choice":
            criteria = question.get("criteria")
            if not isinstance(criteria, dict) or not criteria:
                raise CatalogRequestError(f"question {name} needs criteria")
            for criterion, description in criteria.items():
                _check_text(criterion, f"question {name} criterion", MAX_CRITERION_CHARS)
                _check_text(description, f"question {name} criterion description")
        if kind == "score":
            criteria = question.get("criteria")
            if not isinstance(criteria, list) or not 1 <= len(criteria) <= MAX_SCORE_CRITERIA:
                raise CatalogRequestError(f"question {name} score criteria must have 1..10 entries")
            for criterion in criteria:
                _check_text(criterion, f"question {name} score criterion", MAX_CRITERION_CHARS)


def _normalize_tasks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        raise CatalogRequestError("request must be a JSON object")
    if payload.get("schema") != REQUEST_SCHEMA:
        raise CatalogRequestError(f"schema must be {REQUEST_SCHEMA}")
    if set(payload) - {"schema", "tasks", "id", "task_id", "kind", "state", "questions"}:
        raise CatalogRequestError("request has unknown fields")
    raw_tasks = payload.get("tasks")
    if raw_tasks is None:
        if "kind" not in payload or "state" not in payload:
            raise CatalogRequestError("request needs tasks or one kind/state task")
        raw_tasks = [{key: payload[key] for key in ("id", "task_id", "kind", "state", "questions") if key in payload}]
    if not isinstance(raw_tasks, list) or not 1 <= len(raw_tasks) <= MAX_TASKS:
        raise CatalogRequestError("task count is outside the bounded range")
    tasks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_tasks):
        if not isinstance(raw, dict):
            raise CatalogRequestError(f"task {index} must be an object")
        unknown = set(raw) - {"id", "task_id", "kind", "state", "questions"}
        if unknown:
            raise CatalogRequestError(f"task {index} has unknown fields")
        task_id = raw.get("task_id", raw.get("id", f"task-{index}"))
        task_id = _check_text(task_id, f"task {index} id", 128)
        if task_id in seen:
            raise CatalogRequestError(f"duplicate task id: {task_id}")
        seen.add(task_id)
        kind = raw.get("kind")
        if kind not in rules.CATALOG_TASK_KINDS and kind not in rules.CATALOG_TEXT_QUALITY_KIND:
            raise CatalogRequestError(f"unknown catalog task kind: {kind}")
        supplied_questions = raw.get("questions")
        if kind == "catalog_photo":
            state, questions, candidate_labels = _photo_state_and_questions(raw.get("state"))
            _check_question_map(kind, supplied_questions)
        else:
            state = _check_text(raw.get("state"), f"task {task_id} state", MAX_STATE_BYTES)
            if len(state.encode("utf-8")) > MAX_STATE_BYTES:
                raise CatalogRequestError(f"task {task_id} state exceeds {MAX_STATE_BYTES} bytes")
            questions = _check_question_map(kind, supplied_questions)
            candidate_labels = {}
        _validate_question_shape(questions)
        tasks.append({"task_id": task_id, "kind": kind, "state": state,
                      "questions": questions, "candidate_labels": candidate_labels})
    return tasks


def _empty_usage(backend: str) -> dict[str, Any]:
    return {
        "backend": backend,
        "requests": 0,
        "input_tokens": 0,
        "cost_usd": 0.0,
        "cost_uncertain": backend == "real",
        "cap_enforced": "subscription_no_spend" if backend == "subscription" else "post_http",
    }


def _add_usage(total: dict[str, Any], usage: dict[str, Any]) -> None:
    try:
        total["input_tokens"] += int(usage.get("input_tokens") or 0)
    except (TypeError, ValueError):
        total["input_tokens"] = None
    try:
        total["cost_usd"] += float(usage.get("cost") or usage.get("cost_usd") or 0.0)
    except (TypeError, ValueError):
        total["cost_usd"] = None


def _public_error(exc: Exception) -> str:
    message = str(exc)
    for marker in ("OPENROUTER_API_KEY", "JEV_KEY_CMD", "JEV_ALLOW_MOCK"):
        message = message.replace(marker, "credential configuration")
    return message


def _task_answer(kind: str, answers: dict[str, Any], candidate_labels: dict[str, str]) -> dict[str, Any]:
    selected_probability: dict[str, float] = {}
    for name, answer in answers.items():
        if isinstance(answer, dict) and answer.get("type") == "choice":
            choice = answer.get("choice")
            probabilities = answer.get("probabilities") or {}
            selected_probability[name] = float(probabilities[choice])
    decision = answers.get("decision") if isinstance(answers, dict) else None
    selected_label = decision.get("choice") if kind == "catalog_photo" and isinstance(decision, dict) else None
    selected_candidate_id = candidate_labels.get(selected_label, selected_label) if selected_label else None
    return {
        "kind": kind,
        "answers": answers,
        "selected_probability": selected_probability,
        "selected_candidate_id": selected_candidate_id,
        "shadow_threshold": rules.catalog_shadow_threshold(kind),
        "decision_mode": "shadow_advisory",
        "advisory_only": True,
        "publication_capable": False,
    }


def _hold_answer(kind: str, reason: str, *, test_mode: bool) -> dict[str, Any]:
    return {
        "kind": kind,
        "answers": {},
        "selected_probability": {},
        "shadow_threshold": rules.catalog_shadow_threshold(kind),
        "decision_mode": "shadow_advisory",
        "advisory_only": True,
        "publication_capable": False,
        "test_mode": test_mode,
        "decision": "hold",
        "error": reason,
    }


def process_payload(payload: Any, *, backend: str | None = None, pre_error: str | None = None) -> dict[str, Any]:
    backend = backend or os.environ.get("JEV_BACKEND", "real")
    subscription = backend == "subscription"
    deadline = time.monotonic() + (90.0 if subscription else MAX_REQUEST_SECONDS)
    request_hash = _request_hash(payload)
    peeked = _peek_kinds(payload)
    mixed = bool(peeked & rules.CATALOG_TASK_KINDS.keys()) and bool(peeked & rules.CATALOG_TEXT_QUALITY_KIND.keys())
    text_quality_only = bool(peeked) and peeked <= rules.CATALOG_TEXT_QUALITY_KIND.keys()
    response: dict[str, Any] = {
        "schema": RESPONSE_SCHEMA,
        "degraded": False,
        "answers": {},
        "usage": _empty_usage(backend),
        "request_sha256": request_hash,
        "rules_hash": _text_quality_rules_hash() if text_quality_only else _rules_hash(),
        "client_version": "jev-catalog-client-sub-v1" if subscription else CLIENT_VERSION,
        "model": {
            "requested_model": "catalog_judge" if subscription else client.DEFAULT_MODEL,
            "actual_model": None,
            "version": client.SUBSCRIPTION_VERSION if subscription else MODEL_VERSION,
        },
        "test_mode": backend == "mock",
        "publication_capable": False,
        "decision_mode": "shadow_advisory",
    }
    if backend not in {"real", "mock", "subscription"}:
        response["degraded"] = True
        response["error"] = "backend must be real, mock or subscription"
        return response
    if mixed:
        # Один rules_hash на ответ не может быть честным для двух словарей
        # правил; отклоняем вместо выдачи старого хеша новому виду.
        response["degraded"] = True
        response["error"] = "mixed catalog task kinds in one batch"
        return response
    try:
        tasks = _normalize_tasks(payload)
    except (CatalogRequestError, TypeError, AttributeError) as exc:
        response["degraded"] = True
        response["error"] = str(exc)
        return response
    if pre_error:
        response["degraded"] = True
        response["error"] = pre_error
        response["answers"] = {
            task["task_id"]: _hold_answer(task["kind"], pre_error, test_mode=backend == "mock")
            for task in tasks
        }
        return response
    errors: list[str] = []
    for task in tasks:
        task_id = task["task_id"]
        remaining = min(90.0 if subscription else 20.0, deadline - time.monotonic())
        if remaining <= 0:
            response["degraded"] = True
            response["answers"][task_id] = _hold_answer(
                task["kind"], "request deadline exceeded", test_mode=backend == "mock"
            )
            continue
        if not subscription:
            response["usage"]["requests"] += 1
        try:
            from . import registry
            answers, usage = registry.ask(
                "catalog", task["state"], task["questions"], backend=backend,
                model=client.DEFAULT_MODEL, timeout=remaining
            )
            answers = client._checked(task["questions"], answers)
            _add_usage(response["usage"], usage)
            if subscription:
                response["usage"]["requests"] += usage.get("requests", 0)
            actual_model = usage.get("actual_model")
            if isinstance(actual_model, str):
                response["model"]["actual_model"] = actual_model
            response["answers"][task_id] = _task_answer(
                task["kind"], answers, task["candidate_labels"]
            )
            response["answers"][task_id]["test_mode"] = backend == "mock"
        except client.JevUnavailable as exc:
            from . import fallback
            if subscription:
                usage = getattr(exc, "usage", {})
                actual_model = usage.get("actual_model")
                if isinstance(actual_model, str):
                    response["model"]["actual_model"] = actual_model
                response["usage"]["requests"] += usage.get("requests", 0)
                _add_usage(response["usage"], usage)
            safe_error = _public_error(exc)
            errors.append(f"{task_id}: {safe_error}")
            response["answers"][task_id] = fallback.apply(
                "catalog", exc, task=task, backend=backend)
    if errors:
        response["degraded"] = True
        response["error"] = "; ".join(errors)
    return response


def process_json(raw: bytes, *, backend: str | None = None, pre_error: str | None = None) -> dict[str, Any]:
    if len(raw) > MAX_INPUT_BYTES:
        payload: Any = {"raw_size": len(raw)}
        response = process_payload(payload, backend=backend, pre_error=f"request exceeds {MAX_INPUT_BYTES} bytes")
        response["request_sha256"] = hashlib.sha256(raw).hexdigest()
        return response
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        digest = hashlib.sha256(raw).hexdigest()
        response = process_payload({}, backend=backend, pre_error=f"invalid JSON request: {type(exc).__name__}")
        response["request_sha256"] = digest
        return response
    return process_payload(payload, backend=backend, pre_error=pre_error)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit the typed JSON response")
    parser.add_argument("--backend", choices=("real", "mock", "subscription"), default=None)
    parser.add_argument("--keyed", action="store_true", help="one key-wrapper re-exec")
    args = parser.parse_args(argv)
    backend = args.backend or os.environ.get("JEV_BACKEND", "real")
    wrapper_error = None
    if args.keyed and backend == "real" and not keyed.has_key() and os.environ.get("JEV_KEYED") != "1":
        child_argv = ["-m", "orchestration.jev.catalog", "--json", "--backend", backend]
        # 90 c: замер на HW work — весь путь обёртки (вход hw-secrets/Infisical
        # ~0.9 c + вызов модели) укладывается в 1.82 c, т.е. запас ~50x. Наблюдение
        # на hweu (вход 14-20+ c) 90 c не исчерпывает по доступным замерам; если
        # лимит всё же будет исчерпан, distinguish=True назовёт причину "timeout"
        # вместо безликого "unavailable".
        proc = keyed.reexec_with_key(child_argv, timeout=90, distinguish=True)
        if proc is not None and proc.returncode == 0 and proc.stdout.strip():
            sys.stdout.write(proc.stdout)
            return 0
        wrapper_error = (
            f"key wrapper {proc.reason}" if isinstance(proc, keyed.KeyWrapperFailure)
            else f"key wrapper rc {proc.returncode}" if proc is not None
            else "key wrapper unavailable"
        )
    raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    response = process_json(raw, backend=backend, pre_error=wrapper_error)
    print(json.dumps(response, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
