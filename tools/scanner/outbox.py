"""Durable attention outbox: stage machine and receipt reconciliation.

Pure logic, no I/O. Persistence is the caller's duty (state.save after each
mutation); the scanner writes event+attention durably before its checkpoint.
Stages follow SCANNER-NEXT-PLAN §1: pending(detected) / enqueued / input_accepted
/ consumed / first_real_action / resolved.
"""
STAGES = ('detected', 'enqueued', 'input_accepted', 'consumed', 'first_real_action', 'resolved')
STAGE_INDEX = {name: idx for idx, name in enumerate(STAGES)}


def new_entry(question_id, effect_id, kind, handle, now, existing_observation=False):
    return {'question_id': question_id, 'effect_id': effect_id, 'kind': kind, 'handle': handle,
            'stage': 'detected', 'attempts': 0, 'effects': 1, 'existing_observation': bool(existing_observation),
            'timestamps': {'detected_at': now}, 'owner': None, 'generation': None}


def update_effect(entry, effect_id, now):
    """Same question, new substantive fact: pending refreshes to the new effect.

    The old effect's timestamps move to history; the new effect starts with a
    fresh detected_at and EMPTY later stages (resolved_at of E1 must never be
    readable as a timestamp of E2). Delivery starts over: attempt counter resets
    and delivery markers are cleared.
    """
    history = list(entry.get('history') or [])
    history.append({'effect_id': entry['effect_id'], 'stage': entry['stage'],
                    'timestamps': dict(entry.get('timestamps') or {})})
    return {**entry, 'effect_id': effect_id, 'stage': 'detected', 'attempts': 0,
            'effects': int(entry.get('effects') or 1) + 1,
            'timestamps': {'detected_at': now}, 'history': history,
            'delivery': None, 'delivery_reason': None, 'launch_failures': 0,
            'transport_retries': 0}  # fresh delivery budget for the new effect (B2)


def advance(entry, stage, now):
    """Forward-only stage transition. Equal or earlier stage is a no-op
    (out-of-order receipts are idempotent and never overwrite timestamps)."""
    if stage not in STAGE_INDEX:
        raise ValueError('unknown_stage')
    current = STAGE_INDEX[entry['stage']]
    target = STAGE_INDEX[stage]
    if target <= current:
        return entry, False
    timestamps = {**entry['timestamps'], stage + '_at': now}
    return {**entry, 'stage': stage, 'timestamps': timestamps}, True


def bind_owner(entry, owner, generation):
    return {**entry, 'owner': owner, 'generation': generation}


def redeliver(entry, now=None):
    """Crash after send / lost receipt: the SAME effect and the SAME logical task
    attempt are retried; only the transport retry counter grows. A late receipt
    of the current logical attempt must still be accepted (P1.6)."""
    return {**entry, 'transport_retries': int(entry.get('transport_retries') or 0) + 1}


def mark_unknown(entry, now, reason='unknown_outcome'):
    """Unknown delivery outcome is its own state (never resolved, never a new
    effect); reconciliation later retries the same effect within attempt caps."""
    timestamps = {**entry['timestamps'], 'delivery_unknown_at': now}
    return {**entry, 'delivery': 'unknown', 'delivery_reason': reason, 'timestamps': timestamps}


def record_review(entry, phase, now):
    """review_invoked != review_running: distinct markers, never a stage change."""
    if phase not in ('invoked', 'running'):
        raise ValueError('unknown_review_phase')
    key = 'review_' + phase + '_at'
    timestamps = entry['timestamps']
    if key in timestamps:
        return entry
    return {**entry, 'timestamps': {**timestamps, key: now}}


def mark_launch_failed(entry, now):
    """launch_failed is a marker, not a stage: consumed/resolved stay untouched."""
    timestamps = {**entry['timestamps'], 'launch_failed_at': now}
    return {**entry, 'timestamps': timestamps, 'launch_failures': int(entry.get('launch_failures') or 0) + 1}


def apply_receipt(entry, receipt):
    """A receipt closes a question only when effect, owner, generation and attempt
    all match the current pending entry; anything older is stale and ignored."""
    for field in ('effect_id', 'owner', 'generation', 'attempt', 'stage'):
        if field not in receipt:
            return entry, {'accepted': False, 'reason': 'receipt_missing_' + field}
    if receipt['effect_id'] != entry['effect_id']:
        return entry, {'accepted': False, 'reason': 'stale_receipt_other_effect'}
    if entry.get('owner') is None or receipt['owner'] != entry['owner']:
        return entry, {'accepted': False, 'reason': 'stale_receipt_other_owner'}
    if receipt.get('generation') != entry.get('generation'):
        return entry, {'accepted': False, 'reason': 'stale_receipt_other_generation'}
    if receipt['attempt'] != entry.get('attempts'):
        return entry, {'accepted': False, 'reason': 'stale_receipt_other_attempt'}
    updated, changed = advance(entry, receipt['stage'], receipt.get('observed_at'))
    return updated, {'accepted': True, 'changed': changed}
