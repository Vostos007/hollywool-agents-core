"""Read-only native Task projection. Enrollment never grants admission."""
import json
try:
    import queue_rank
except ImportError:
    from . import queue_rank

FactsError = queue_rank.FactsError


def _object(raw):
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.lstrip().startswith("{"):
        return {}
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise FactsError("malformed structured native metadata") from exc
    if not isinstance(value, dict):
        raise FactsError("native metadata must be an object")
    return value


def policy(task):
    spec = _object(task.get("spec"))
    result = _object(task.get("result"))
    value = spec.get("queue_policy")
    enrollment = result.get("queue_enrollment")
    if enrollment is not None:
        if not isinstance(enrollment, dict):
            raise FactsError("invalid native enrollment")
        enrolled = enrollment.get("policy")
        if value is not None and value != enrolled:
            raise FactsError("conflicting native policy")
        value = enrolled
    if value is None:
        if enrollment is not None:
            raise FactsError("enrollment policy missing")
        return None
    if (not isinstance(value, dict) or type(value.get("schema")) is not int
            or value["schema"] != 1 or value.get("enabled") is not True
            or type(value.get("max_fast_streak")) is not int
            or value["max_fast_streak"] <= 0):
        raise FactsError("invalid native queue policy")
    return value


def _bound(record, task, actor, incarnation, now, *, fresh=True):
    if (not isinstance(record, dict)
            or record.get("task") != task.get("id")
            or record.get("run") != task.get("run_id")
            or record.get("actor") != actor
            or record.get("incarnation") != incarnation
            or not queue_rank._number(record.get("observed_at"))
            or not 0 <= now - record["observed_at"]
            or (fresh and now - record["observed_at"] > queue_rank.MAX_AGE)
            or not isinstance(record.get("source"), str)
            or not record["source"].strip()):
        raise FactsError("stale or foreign native observation")
    if fresh and record.get("status") != task.get("status"):
        raise FactsError("native status changed")


def produce(tasks, *, task_id, run_id, actor, incarnation, now):
    """Preserve native records. Missing evidence remains UNKNOWN."""
    if not actor or not incarnation or not isinstance(tasks, list):
        raise FactsError("current native owner/incarnation required")
    matches = [t for t in tasks if isinstance(t, dict) and t.get("id") == task_id
               and t.get("run_id") == run_id]
    if len(matches) != 1:
        raise FactsError("unique native Task/Run required")
    target = matches[0]
    adopted = policy(target)
    if adopted is None:
        raise FactsError("native policy not adopted")
    enrollment = _object(target.get("result")).get("queue_enrollment")
    if enrollment is not None:
        _bound(enrollment, target, actor, incarnation, now, fresh=False)
    rows = {}
    for task in tasks:
        if (not isinstance(task, dict) or task.get("run_id") != run_id
                or not isinstance(task.get("id"), str) or task["id"] in rows):
            raise FactsError("invalid native Task list")
        row = {"status": task.get("status"), "risk": None,
               "permission": None, "capacity": None}
        rows[task["id"]] = row
        if queue_rank._closed(task):
            if task.get("status") in {"completed", "accepted"}:
                raise FactsError("native completion classification unknown")
            continue
        observation = _object(task.get("result")).get("queue_observation")
        if observation is None:
            continue
        _bound(observation, task, actor, incarnation, now)
        facts = observation.get("facts")
        if not isinstance(facts, dict):
            raise FactsError("native observation facts missing")
        for key in ("risk", "priority", "deadline", "ready_since", "started",
                    "finish_small", "unblocks_started", "short_useful", "hold",
                    "blocker_resolved"):
            row[key] = facts.get(key)
        # Admission is separate evidence. Neither enrollment nor observations
        # silently grant permission or claim a capacity reservation.
    return {"schema": 1, "run_id": run_id, "observed_at": now,
            "source": "native-task-observations/" + actor + "/" + incarnation,
            "max_fast_streak": adopted["max_fast_streak"],
            "fast_completions": [], "tasks": rows}
