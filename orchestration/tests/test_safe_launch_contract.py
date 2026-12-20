"""Permission-preserving launch contract (orchestration/launch_menu.py); no real clients."""
import importlib.util
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[2]

def load_menu():
    spec = importlib.util.spec_from_file_location("launch_menu_safe_test", ROOT / "orchestration/launch_menu.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

@pytest.mark.parametrize("command", [
    "codex --dangerously-bypass-approvals-and-sandbox --model x",
    "codex --dangerously-bypass-hook-trust --model x",
    "claude --dangerously-skip-permissions --model sonnet",
    "IS_SANDBOX=1 claude --model sonnet",
    "cursor-agent --trust --model x", "cursor-agent --yolo --model x",
    "opencode --auto -m x", "opencode2 --auto", "zcode --mode yolo",
    "bash -c true", "codex --model x; true",
])
def test_no_bypass_or_unverified_wrapper(command):
    assert load_menu().launch_policy_issues(command)

@pytest.mark.parametrize("command", [
    "codex --model gpt-6.1-sol", "claude --model sonnet",
    "pi --provider zai-coding-cn --model glm-5.3-flash",
    "opencode -m zai-coding-plan/glm-5.3", "opencode2",
    "agy --model gemini-3.8-flash-high", "cursor-agent --model grok-4.7-high --mode ask",
])
def test_supported_normal_argv(command):
    assert load_menu().launch_policy_issues(command) == ()

def test_all_available_roster_launches_do_not_add_bypass():
    menu = load_menu()
    for row in menu.launch_models():
        if row.get("available") is False or not row.get("launch"):
            continue
        assert menu.launch_policy_issues(row["launch"]) == (), row["id"]


def test_launch_menu_is_the_roster_view():
    menu = load_menu()
    entries = {row["id"] for row in menu.launch_models() if row.get("launch")}
    assert entries and set(menu.LAUNCH) == entries
    assert menu.launch_client("A=1 codex --model x") == "codex"
