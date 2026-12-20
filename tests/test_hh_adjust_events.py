"""The dispatcher line carries only validated stored values."""
from tools.hh import roles as _hh_roles_mod, routing as _hh_routing_mod
_HH_OWNER = _hh_roles_mod.DEFAULT_OWNER_ID
_HH_APPROVER = _hh_roles_mod.DEFAULT_APPROVER_ID
_HH_SITE = _hh_routing_mod.SITE_INTAKE_CHANNEL
_HH_INTAKE = next(c for c in _hh_routing_mod.load_routes(_hh_routing_mod.ROUTES_FILE)['intake']['channels'] if c != _HH_SITE)

import shlex

import pytest

from tools.hh import adjust

APPROVER = _HH_OWNER


def test_dispatcher_command_round_trips_reason_and_bound_identifiers():
    data = {"customer": "12345678-1234-1234-1234-123456789abc", "points": -548,
            "reason": "till-spend-missing"}
    op_id = "87654321-4321-4321-4321-cba987654321"
    line = adjust.dispatch_line(data, op_id=op_id, approver=APPROVER, cap=1000)
    assert shlex.split(line) == ["adjust", "--customer", data["customer"], "--points", "-548",
                                 "--reason", "списание на кассе не отразилось в бонусах",
                                 "--op-id", op_id, "--approver", APPROVER]


@pytest.mark.parametrize("override", [
    {"points": 0}, {"points": 1001}, {"points": True},
    {"customer": "not-a-uuid"}, {"reason": "bad\nreason"}, {"reason": "Возврат заказа"},
])
def test_dispatcher_command_refuses_invalid_stored_payload(override):
    data = {"customer": "12345678-1234-1234-1234-123456789abc", "points": -548,
            "reason": "error-fix"} | override
    assert adjust.dispatch_line(data, op_id="87654321-4321-4321-4321-cba987654321",
                                approver=APPROVER, cap=1000) is None
