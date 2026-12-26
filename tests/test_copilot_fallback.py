"""Copilot as a fallback: only on a confirmed free balance, and never writing to the workspace in review mode."""
from __future__ import annotations

import json
import subprocess
import sys
import types
from pathlib import Path

import pytest

import orchestrator
import project_tests
import provider_policy

live_allowance = provider_policy.copilot_allowance  # conftest.py replaces it during each test

FAKE_AGENT = r'''
import json, os, sys
from pathlib import Path

def send(**msg):
    print(json.dumps({"jsonrpc": "2.0", **msg}), flush=True)

def ask(kind, **raw):
    send(id=900, method="session/request_permission", params={
        "toolCall": {"title": "tool", "kind": kind, "rawInput": raw},
        "options": [{"optionId": "yes", "kind": "allow_once"}, {"optionId": "no", "kind": "reject_once"}]})
    return json.loads(sys.stdin.readline())["result"]["outcome"].get("optionId") == "yes"

for line in sys.stdin:
    msg = json.loads(line)
    if msg["method"] == "session/prompt":
        answers = {"cwd": os.getcwd(), "prompt": msg["params"]["prompt"][0]["text"]}
        answers["shell"] = ask("execute", command="python -m pytest")
        for name, path, text in json.loads(os.environ["FAKE_EDITS"]):
            target = Path(path.replace("{home}", str(Path.home())))
            answers[name] = ask("edit", path=str(target if target.is_absolute() else Path.cwd() / target))
            if answers[name]:
                target.write_bytes(text.encode())
        Path(os.environ["FAKE_LOG"]).write_text(json.dumps(answers))
        send(method="session/update", params={"sessionId": "s", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Edited " + str(Path.cwd() / "a.py")}}})
        send(id=msg["id"], result={"stopReason": "end_turn"})
    else:
        send(id=msg["id"], result={"sessionId": "s"})
'''


def _run(tmp_path, edits, staged=None, project=None):
    project = project or tmp_path / "project"
    project.mkdir(exist_ok=True)
    (project / "a.py").write_bytes(b"x = 1\r\n")
    (project / "b.py").write_text("y = 1\n")
    (project / ".env").write_text("KEY=private\n")
    script, log = tmp_path / "agent.py", tmp_path / "log.json"
    script.write_text(FAKE_AGENT)
    client = orchestrator.ReviewCopyProcess(
        [sys.executable, str(script)], project, timeout=30, auto_approve=True, staged=staged or {},
        env={"FAKE_EDITS": json.dumps(edits), "FAKE_LOG": str(log), "PYTHONUTF8": "1"},
    )
    result = client.run_task(f"Fix {project / 'a.py'}")
    return project, client, result, json.loads(log.read_text())


def test_review_mode_edits_are_staged_and_never_written(tmp_path):
    project, client, result, seen = _run(tmp_path, [["edit", "a.py", "x = 2\r\n"], ["new", "c.py", "z = 1\n"]])
    root = project.resolve()
    assert (project / "a.py").read_bytes() == b"x = 1\r\n"
    assert not (project / "c.py").exists()
    assert client.staged_contents == {str(root / "a.py"): "x = 2\r\n", str(root / "c.py"): "z = 1\n"}
    assert sorted(result["staged_files"]) == sorted(client.staged_contents)
    # The agent only ever saw the copy, and the user only ever sees the real path.
    assert Path(seen["cwd"]) != root and str(root) not in seen["prompt"]
    assert not Path(seen["cwd"]).exists()
    assert result["text"] == f"Edited {root / 'a.py'}"


def test_review_mode_refuses_shell_commands_and_outside_edits(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator.workspace_guard, "get_desktop_roots", lambda: (tmp_path.resolve(),))
    outside = tmp_path / "outside.txt"
    _project, client, _result, seen = _run(tmp_path, [["outside", str(outside), "no"], ["env", ".env", "no"]])
    assert seen["shell"] is seen["outside"] is seen["env"] is False
    assert not outside.exists() and client.staged_contents == {}
    assert client.permission_events[0]["decision"] == "blocked_review_mode"


def test_review_copy_starts_from_edits_that_wait_for_review(tmp_path):
    path = str((tmp_path / "project").resolve() / "b.py")
    _project, client, _result, _seen = _run(tmp_path, [["edit", "a.py", "x = 3\n"]], staged={path: "y = 5\n"})
    assert list(client.staged_contents) == [path.replace("b.py", "a.py")]  # b.py was staged before, not by this agent


def test_edits_made_before_a_timeout_are_kept(tmp_path, monkeypatch):
    def edit_then_time_out(self, _prompt):
        (self.cwd / "a.py").write_bytes(b"x = 9\n")
        raise orchestrator.ACPTimeoutError("too slow")

    monkeypatch.setattr(orchestrator.ACPProcess, "run_task", edit_then_time_out)
    (tmp_path / "a.py").write_text("x = 1\n")
    client = orchestrator.ReviewCopyProcess(["agent"], tmp_path, staged={})
    with pytest.raises(orchestrator.ACPTimeoutError):
        client.run_task("go")
    assert client.staged_contents == {str(tmp_path.resolve() / "a.py"): "x = 9\n"}
    assert (tmp_path / "a.py").read_text() == "x = 1\n"


def test_a_workspace_too_large_to_copy_is_refused(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("x = 1\n")
    monkeypatch.setattr(project_tests, "MAX_COPY_FILES", 0)
    with pytest.raises(orchestrator.OrchestratorError, match="could not be copied"):
        orchestrator.ReviewCopyProcess(["agent"], tmp_path, staged={}).run_task("go")


def _account(remaining=51, overage=False):
    quota = {"overage_permitted": overage, "unlimited": False}
    return {
        "quota_reset_date": "2027-01-01",
        "quota_snapshots": {
            "chat": {**quota, "remaining": remaining, "entitlement": 200},
            "completions": {**quota, "remaining": 2000, "entitlement": 2000},
            "premium_interactions": {**quota, "remaining": 0, "entitlement": 0},
        },
    }


@pytest.mark.parametrize(("account", "eligible"), [
    (_account(), True),
    (_account(remaining=0), False),
    (_account(overage=True), False),  # GitHub would bill for use beyond the allowance
    ({"message": "Not Found"}, False),
])
def test_copilot_needs_a_free_balance_without_paid_overage(tmp_path, monkeypatch, account, eligible):
    calls = []

    def fake_gh(argv, **_kwargs):
        calls.append(argv)
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(account))

    monkeypatch.setattr(provider_policy.shutil, "which", lambda _name: "gh")
    monkeypatch.setattr(provider_policy.subprocess, "run", fake_gh)
    monkeypatch.setattr(provider_policy, "copilot_allowance", live_allowance)
    monkeypatch.setattr(orchestrator, "STATE_DIR", tmp_path)
    for _ in range(2):
        agents = [{"name": "copilot", "type": "acp", "enabled": True}, {"name": "kiro", "enabled": False}]
        orchestrator.add_copilot_allowance(agents)
        assert orchestrator.is_zero_cost_agent(agents[0])[0] is eligible
    assert len(calls) == 1  # the second lookup used the saved balance


def test_copilot_stays_blocked_when_the_balance_cannot_be_read(tmp_path, monkeypatch):
    def broken(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("gh", 8)

    monkeypatch.setattr(provider_policy.shutil, "which", lambda _name: "gh")
    monkeypatch.setattr(provider_policy.subprocess, "run", broken)
    assert live_allowance(tmp_path) == {}
    monkeypatch.setattr(provider_policy.shutil, "which", lambda _name: None)
    assert live_allowance(tmp_path) == {}


def test_copilot_acp_camelcase_usage_is_extracted():
    import orchestrator_runtime
    import provider_streaming

    usage = {"inputTokens": 1200, "outputTokens": 80, "totalTokens": 1280, "thoughtTokens": 20}
    assert orchestrator._extract_token_usage(usage) == (1200, 80, 1280)
    assert orchestrator._extract_token_usage({}, [{"kind": "usage", **usage}]) == (1200, 80, 1280)
    assert provider_streaming.normalize_usage(usage) == (1200, 80, 1280)
    assert orchestrator_runtime._token_count({"provider_usage_metadata": [{"kind": "usage", **usage}]}) == 1280


@pytest.mark.parametrize("allowance", [
    {},
    {"included_allowance_verified": True, "remaining_included_requests": 0, "allowance_resets": "2027-01-01"},
])
def test_bridge_blocks_copilot_without_verified_free_balance(monkeypatch, allowance):
    import acp_provider_bridge

    called = []
    monkeypatch.setattr(provider_policy, "copilot_allowance", lambda *_args, **_kwargs: allowance)
    monkeypatch.setattr(acp_provider_bridge, "call_copilot_cli", lambda *_args, **_kwargs: called.append(1) or "no")

    with pytest.raises(RuntimeError, match="Zero-cost policy blocked GitHub Copilot"):
        acp_provider_bridge.call_provider_messages(
            "github", "copilot-cli", [{"role": "user", "content": "hi"}], {}, timeout=5
        )
    assert called == []
