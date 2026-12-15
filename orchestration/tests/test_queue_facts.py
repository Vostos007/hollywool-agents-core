"""Native per-Task adoption cannot be bypassed by dropping a CLI option."""
import json
from argparse import Namespace
from copy import deepcopy
import pytest

NOW=1000
OWNER="term_owner"
INC="inc_current"

def native_task():
    return {"id":"task_a","run_id":"run_a","status":"blocked","deps":"[]",
            "spec":json.dumps({"goal":"preserve original goal","queue_policy":{
                "schema":1,"enabled":True,"max_fast_streak":2}}),"result":None}

def observation(task):
    return {"task":task["id"],"run":task["run_id"],"status":task["status"],
            "actor":OWNER,"incarnation":INC,"observed_at":NOW,
            "source":"verified-task-scope-and-owner-readback",
            "facts":{"risk":"ordinary","priority":"P2","deadline":None,
                "ready_since":900,"started":True,"finish_small":False,
                "unblocks_started":[],"short_useful":False,"hold":False,
                "blocker_resolved":True}}

def produce(task):
    from orchestration import queue_facts
    return queue_facts.produce([task], task_id="task_a",run_id="run_a",
                               actor=OWNER,incarnation=INC,now=NOW)

def test_policy_alone_does_not_authorize_or_claim_capacity():
    t=native_task()
    f=produce(t)
    assert f["tasks"]["task_a"]["permission"] is None
    assert f["tasks"]["task_a"]["capacity"] is None
    assert f["tasks"]["task_a"]["risk"] is None

def test_native_observation_projects_scope_but_not_permission():
    t=native_task(); t["result"]=json.dumps({"queue_observation":observation(t),"existing_result":"keep me"})
    before=deepcopy(t)
    f=produce(t)
    assert f["tasks"]["task_a"]["priority"]=="P2"
    assert f["tasks"]["task_a"]["permission"] is None
    assert t==before

@pytest.mark.parametrize("field,value",[
    ("actor","old_owner"),("incarnation","old_inc"),("task","foreign"),
    ("run","foreign"),("status","ready"),("observed_at",939),("observed_at",1001)])
def test_stale_or_foreign_observation_fails_closed(field,value):
    from orchestration import queue_facts
    t=native_task(); o=observation(t);o[field]=value
    t["result"]=json.dumps({"queue_observation":o})
    with pytest.raises(queue_facts.FactsError):produce(t)

def test_cancellation_tombstone_is_never_replaced_by_observation():
    t=native_task();t["status"]="failed";t["result"]="cancelled"
    before=deepcopy(t);f=produce(t)
    assert f["tasks"]["task_a"]["permission"] is None
    assert t==before


def test_result_enrollment_preserves_original_result_and_scope():
    t = native_task()
    policy = json.loads(t["spec"])["queue_policy"]
    t["spec"] = "Existing original goal remains unchanged"
    enrollment = observation(t)
    enrollment["policy"] = policy
    t["result"] = json.dumps({"existing_result": "Keep the actual proof",
                             "queue_enrollment": enrollment})
    before = deepcopy(t)
    assert produce(t)["tasks"]["task_a"]["permission"] is None
    assert t == before

@pytest.mark.parametrize("field,value", [
    ("actor", "foreign"), ("incarnation", "old"), ("task", "other"),
    ("run", "other"), ("observed_at", 1001)])
def test_result_enrollment_cannot_borrow_owner(field, value):
    from orchestration import queue_facts
    t = native_task()
    enrollment = observation(t)
    enrollment["policy"] = json.loads(t["spec"])["queue_policy"]
    enrollment[field] = value
    t["spec"] = "original goal"
    t["result"] = json.dumps({"queue_enrollment": enrollment})
    with pytest.raises(queue_facts.FactsError):
        produce(t)
