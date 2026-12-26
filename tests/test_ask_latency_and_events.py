"""Ask turns start quickly, still notice file changes, and number their attempts correctly."""
from __future__ import annotations

import argparse
import json

import pytest

import orchestrator
import provider_policy

ANSWER = "This project collects medical codes and serves them through an API.\nORCHESTRATOR_STATUS: COMPLETE"


def cloud_agent(name, provider, model):
    args = ["cline", "--json", "--provider", provider, "--model", model, "--auto-approve", "false"]
    return {"name": name, "type": "cline_cli", "command": "node", "args": args}


def run_ask(monkeypatch, tmp_path, texts, on_run=lambda project: None, chat_mode="ask", agents=None):
    """Run a turn against a fake agent that gives one of ``texts`` per attempt; return the saved state."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.py").write_text("x = 1\n", encoding="utf-8")
    queue = list(texts)

    class FakeACP:
        def __init__(self, *_args, **_kwargs):
            self.permission_events, self.text_chunks = [], ["x"]

        def run_task(self, _prompt):
            self.on_process_started()
            on_run(project)
            return {
                "text": queue.pop(0), "stop_reason": "end_turn", "model_request_sent": True,
                "agent_request_completed": True, "agent_response_received": True,
            }

    agents = agents or [cloud_agent("one", "gemini", "gemini-3.5-flash-lite"), cloud_agent("two", "groq", "llama-3.3-70b-versatile")]
    monkeypatch.setattr(orchestrator, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(orchestrator, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(orchestrator, "ACPProcess", FakeACP)
    monkeypatch.setattr(orchestrator, "GLOBAL_AUTO_APPROVE", False)
    monkeypatch.setenv("ORCHESTRATOR_AUTO_APPROVE", "0")
    monkeypatch.setattr(orchestrator, "read_config", lambda: {"project_path": str(project), "agents": agents})
    args = argparse.Namespace(
        task="Explain how the parser works", chat_mode=chat_mode, execution_mode="interactive", project=str(project),
        project_dir=str(project), auto_approve=False, confirm=True, resume=False, check=False, self_test=False,
    )
    assert orchestrator.run(args) == 0
    return json.loads((tmp_path / "state" / "latest.json").read_text(encoding="utf-8"))


def numbered(state):
    return [(e["event_type"], e["attempt_number"]) for e in state["events"] if e["agent_name"]]


def test_single_attempt_is_number_one_in_every_event(monkeypatch, tmp_path):
    state = run_ask(monkeypatch, tmp_path, [ANSWER])
    assert len(state["attempts"]) == 1
    assert numbered(state) == [
        ("agent_attempt_starting", 1), ("agent_process_started", 1),
        ("agent_attempt_completed", 1), ("run_completed", 1),
    ]


def test_second_attempt_is_number_two_after_a_handoff(monkeypatch, tmp_path):
    state = run_ask(monkeypatch, tmp_path, ["I cannot continue.\nORCHESTRATOR_STATUS: HANDOFF", ANSWER])
    assert numbered(state) == [
        ("agent_attempt_starting", 1), ("agent_process_started", 1), ("agent_handoff_started", 1),
        ("agent_attempt_starting", 2), ("agent_process_started", 2),
        ("agent_attempt_completed", 2), ("run_completed", 2),
    ]


def test_ask_turn_never_hashes_the_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "capture_workspace_state", lambda *_a: pytest.fail("hashed every file"))
    state = run_ask(monkeypatch, tmp_path, [ANSWER])
    assert state["attempts"][0]["post_task_git_snapshot"]["valid"] == "true"


def test_ask_turn_still_notices_a_changed_file(monkeypatch, tmp_path):
    seen = []
    real = orchestrator.detect_workspace_changes
    monkeypatch.setattr(orchestrator, "detect_workspace_changes", lambda *a: seen.append(real(*a)) or seen[-1])
    run_ask(monkeypatch, tmp_path, [ANSWER], lambda project: (project / "new.txt").write_text("surprise"))
    assert seen[0][0] is True and seen[0][2] is False


def test_metadata_scan_sees_edits_and_skips_git_and_own_state(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "STATE_DIR", tmp_path / "state")
    for folder in ("state", ".git", "src"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "a.py").write_text("x = 1\n", encoding="utf-8")
    before = orchestrator.capture_workspace_metadata(tmp_path)
    assert before["valid"] and list(before["file_catalog"]) == ["src/a.py"]
    assert not orchestrator.detect_workspace_changes(before, orchestrator.capture_workspace_metadata(tmp_path))[0]
    (tmp_path / "src" / "a.py").write_text("x = 100\n", encoding="utf-8")
    assert orchestrator.detect_workspace_changes(before, orchestrator.capture_workspace_metadata(tmp_path))[0]
    missing = orchestrator.capture_workspace_metadata(tmp_path / "missing")
    assert not missing["valid"]


def test_ask_prompt_sends_overview_questions_to_the_readme(tmp_path):
    (tmp_path / "README.md").write_text("hello", encoding="utf-8")
    ask = orchestrator.compose_prompt("can you explain what is this", [], {}, tmp_path, chat_mode="ask")
    assert "@@READ@@ README.md" in ask and "ask for clarification" not in ask
    assert len(ask) / 4 < 1500
    agent = orchestrator.compose_prompt("can you explain what is this", [], {}, tmp_path)
    assert "@@READ@@ README.md" not in agent


@pytest.mark.parametrize(("saved", "only", "ages"), [
    (51, "", [86400]),              # a day-old positive balance is enough for the lineup
    (0, "", [86400, None]),         # a used-up balance is checked again
    (51, "copilot", [None]),        # nothing checks later when Copilot is the only agent
    (51, "cline-gemini-flash", []),
])
def test_copilot_balance_is_not_looked_up_before_other_agents(monkeypatch, saved, only, ages):
    asked = []

    def allowance(_state_dir, max_age=None):
        asked.append(max_age)
        return {"included_allowance_verified": True, "remaining_included_requests": saved, "allowance_resets": "x"}

    monkeypatch.setattr(provider_policy, "copilot_allowance", allowance)
    orchestrator.add_copilot_allowance([{"name": "copilot", "type": "acp", "enabled": True}], only)
    assert asked == ages
