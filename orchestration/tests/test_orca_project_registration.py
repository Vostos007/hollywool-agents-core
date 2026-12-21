"""Read-only Orca registration compatibility; no real API, launches or grants."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess
import pytest
from orchestration.jev import dispatch

@pytest.fixture
def registered(tmp_path, monkeypatch):
    project=tmp_path/"new-project";project.mkdir()
    home=tmp_path/"runtime";home.mkdir()
    project_id="repo:registered"
    projects={"ok":True,"_meta":{"runtimeId":"runtime-one"},"result":{"projects":[{"id":project_id,"sourceRepoIds":["repo-one"]}]}}
    setups={"ok":True,"_meta":{"runtimeId":"runtime-one"},"result":{"setups":[{"projectId":project_id,"repoId":"repo-one","path":str(project),"hostId":"local","setupState":"ready"}]}}
    calls=[]
    def run(argv, **kwargs):
        calls.append((argv,kwargs))
        assert argv[:2]==("orca","project")
        assert kwargs["timeout"]==10
        data=projects if argv[2]=="list" else setups
        return SimpleNamespace(returncode=0,stdout=json.dumps(data),stderr="")
    monkeypatch.setattr(dispatch.subprocess,"run",run)
    monkeypatch.setattr(dispatch,"project_identity",lambda p:str(Path(p).resolve()))
    return project,home,projects,setups,calls

def test_exact_registered_local_project_is_recognized_read_only(registered):
    project,home,_,_,calls=registered
    assert dispatch._registered_reason(project,home) is None
    assert [c[0] for c in calls]==[("orca","project","list","--json"),("orca","project","setups","--host","local","--json")]
    assert not list(home.iterdir())

@pytest.mark.parametrize("change",["runtime","missing_runtime","foreign_host","pending","wrong_path","unknown_project","wrong_repo","duplicate","malformed","not_ok"])
def test_uncertain_registration_stays_denied(registered,change):
    project,home,projects,setups,_=registered
    row=setups["result"]["setups"][0]
    if change=="runtime":setups["_meta"]["runtimeId"]="another-runtime"
    elif change=="missing_runtime":projects.pop("_meta")
    elif change=="foreign_host":row["hostId"]="remote-host"
    elif change=="pending":row["setupState"]="cloning"
    elif change=="wrong_path":row["path"]=str(project.parent/"other"/project.name)
    elif change=="unknown_project":row["projectId"]="unknown"
    elif change=="wrong_repo":row["repoId"]="unrelated"
    elif change=="duplicate":setups["result"]["setups"].append(copy.deepcopy(row))
    elif change=="malformed":setups["result"]["setups"]={}
    elif change=="not_ok":setups["ok"]=False
    assert dispatch._registered_reason(project,home) is not None

@pytest.mark.parametrize("failure",["missing_cli","timeout","invalid_json","nonzero"])
def test_transport_failure_stays_denied(registered,monkeypatch,failure):
    project,home,_,_,_=registered
    def fail(*args,**kwargs):
        if failure=="missing_cli":raise FileNotFoundError("orca")
        if failure=="timeout":raise subprocess.TimeoutExpired("orca",10)
        return SimpleNamespace(returncode=1 if failure=="nonzero" else 0,stdout="invalid",stderr="must not surface secrets")
    monkeypatch.setattr(dispatch.subprocess,"run",fail)
    reason=dispatch._registered_reason(project,home)
    assert reason is not None and "must not surface" not in reason

def test_old_runtime_home_does_not_need_orca_probe(registered):
    _,home,_,_,calls=registered
    assert dispatch._registered_reason(home,home) is None
    assert calls==[]


def test_registered_path_must_be_existing_directory(registered):
    project,home,_,_,calls=registered
    project.rmdir();project.write_text("not a checkout")
    assert dispatch._registered_reason(project,home) is not None
    assert calls==[]
