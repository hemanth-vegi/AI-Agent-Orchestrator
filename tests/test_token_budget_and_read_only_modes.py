"""Prompt budget and Ask/Plan write blocking."""
from __future__ import annotations

import argparse
import json

import pytest

import acp_provider_bridge
import ollama_coding_agent
import orchestrator
import target_resolver

TASK = "Write a function that reverses a string"
WRITE_REPLY = "### FILE: evil.py\n```python\nprint('x')\n```\nORCHESTRATOR_STATUS: COMPLETE"


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    for i in range(60):
        (root / f"module_{i:02}.py").write_text("SECRET_BODY = 1\n" * 500, encoding="utf-8")
    return root


def bridge_messages(monkeypatch, cwd, prompt, replies=("done",), **kwargs):
    calls = []
    queue = list(replies)

    def fake(_provider, _model, messages, _env, **_kw):
        calls.append([dict(m) for m in messages])
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(acp_provider_bridge, "call_provider_messages", fake)
    server = acp_provider_bridge.ACPBridgeServer("gemini", "m", **kwargs)
    server.cwd = cwd
    sent = []
    monkeypatch.setattr(server, "send_json", sent.append)
    server.session_id = "s"
    result = server.handle_prompt(prompt)
    return server, calls, sent, result


# --- prompt budget ---------------------------------------------------------

@pytest.mark.parametrize("task", [TASK, "Add a docstring to module_01.py"])
def test_simple_prompt_stays_under_1500_tokens(monkeypatch, workspace, task):
    snapshot = {"status": " M a.py\n" * 400, "diff_stat": "x" * 4000, "diff": "DIFF_BODY" * 1700}
    prompt = orchestrator.compose_prompt(task, [], snapshot, workspace, original_task=task)
    _, calls, _, _ = bridge_messages(monkeypatch, workspace, prompt)
    sent = "".join(m["content"] for m in calls[0])
    # A file that the task names is sent once, which saves a round of reading. No other file is.
    named = "SECRET_BODY = 1\n" * 500 if "module_01" in task else ""
    assert sent.count("SECRET_BODY") == (500 if named else 0)
    assert (len(sent) - len(named)) / 4 < 1500
    assert "DIFF_BODY" not in sent


def test_listing_is_capped(tmp_path):
    for i in range(60):
        (tmp_path / (f"{i:02}_" + "n" * 90)).write_text("", encoding="utf-8")
    listing = orchestrator.build_workspace_listing(tmp_path)
    assert len(listing) <= 800
    assert listing.splitlines()[-1].endswith("more entries)")
    small = tmp_path / "small"
    small.mkdir()
    for i in range(20):
        (small / f"{i:02}").write_text("", encoding="utf-8")
    assert len(orchestrator.build_workspace_listing(small).splitlines()) == 16


def test_attached_context_and_handoff_checkpoint_are_kept(workspace):
    checkpoint = {"goal": "GOAL_MARK", "previous_agent": "a", "remaining_work": "REMAINING_MARK"}
    prompt = orchestrator.compose_prompt(
        TASK, [], {"status": " M a.py", "diff": "DIFF_BODY"}, workspace,
        context_block="ATTACHED_MARK", handoff_checkpoint=checkpoint,
    )
    assert "ATTACHED_MARK" in prompt and "GOAL_MARK" in prompt and "REMAINING_MARK" in prompt
    assert " M a.py" in prompt and "DIFF_BODY" not in prompt


def test_unread_existing_file_is_shown_before_it_can_be_replaced(monkeypatch, tmp_path):
    monkeypatch.delenv("ORCHESTRATOR_STAGED_REVIEW", raising=False)
    target = tmp_path / "keep.py"
    target.write_text("IMPORTANT = 1\n", encoding="utf-8")
    whole = "### FILE: keep.py\n```python\nprint('gone')\n```"
    patch = (
        "### FILE: keep.py\n```python\n<<<<<<< SEARCH\nIMPORTANT = 1\n=======\n"
        "IMPORTANT = 1\nADDED = 2\n>>>>>>> REPLACE\n```"
    )
    _, calls, _, _ = bridge_messages(monkeypatch, tmp_path, "Update the constants module", replies=(whole, patch))
    assert "IMPORTANT = 1" in calls[1][-1]["content"]
    assert target.read_text(encoding="utf-8").splitlines() == ["IMPORTANT = 1", "ADDED = 2"]


# --- Ask / Plan ------------------------------------------------------------

@pytest.mark.parametrize("staged", ["0", "1"])
@pytest.mark.parametrize("mode", [{"chat_mode": "ask"}, {"execution_mode": "plan"}])
def test_bridge_never_writes_or_stages_in_read_only_modes(monkeypatch, tmp_path, mode, staged):
    monkeypatch.setenv("ORCHESTRATOR_STAGED_REVIEW", staged)
    task = "Create a file named evil.py"
    prompt = orchestrator.compose_prompt(task, [], {"status": ""}, tmp_path, target_file=tmp_path / "evil.py", **mode)
    server, calls, sent, result = bridge_messages(
        monkeypatch, tmp_path, prompt, replies=(WRITE_REPLY,), read_only=True, auto_approve=True
    )
    assert len(calls) == 1
    assert list(tmp_path.iterdir()) == []
    assert server.written_files == [] and '"stage_file' not in json.dumps(sent)
    assert "ORCHESTRATOR_STATUS: COMPLETE" in result

    # Control: the same reply does write when the run is not read-only.
    monkeypatch.setenv("ORCHESTRATOR_STAGED_REVIEW", "0")
    bridge_messages(monkeypatch, tmp_path, task, replies=(WRITE_REPLY,))
    assert (tmp_path / "evil.py").exists()


def test_local_agent_blocks_write_tools_in_read_only_mode(monkeypatch, tmp_path):
    agent = ollama_coding_agent.OllamaCodingAgent(auto_approve=True, read_only=True)
    agent.cwd = tmp_path
    offered = []
    write = {"function": {"name": "write_to_file", "arguments": {"path": "evil.py", "content": "x"}}}
    replies = [
        {"message": {"role": "assistant", "content": "", "tool_calls": [write]}},
        {"message": {"role": "assistant", "content": "```python\nx = 1\n```"}},
    ]

    def fake(_messages, tools=None):
        offered.append({t["function"]["name"] for t in tools})
        return replies.pop(0)

    monkeypatch.setattr(agent, "call_ollama_chat", fake)
    monkeypatch.setattr(agent, "send_update", lambda _text: None)
    agent.handle_prompt(f"[PRIMARY TARGET FILE]: {tmp_path / 'evil.py'}\nCreate evil.py")
    assert offered[0] == {"read_file", "list_directory"}
    assert list(tmp_path.iterdir()) == []


def test_acp_client_refuses_edits_and_stage_events_even_when_auto_approved(tmp_path, capsys):
    client = orchestrator.ACPProcess(["x"], tmp_path, auto_approve=True, read_only=True)
    sent = []
    client.send = sent.append
    options = [{"kind": "allow_once", "optionId": "yes"}, {"kind": "reject_once", "optionId": "no"}]
    client._permission({"id": 1, "params": {"options": options, "toolCall": {"kind": "edit", "title": "edit a.py"}}})
    assert sent[0]["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}
    assert client.user_denied is False

    event = json.dumps({"type": "stage_file", "path": "a.py", "content": "x"})
    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": f"answer\n{event}\n"}}
    client._handle_line(json.dumps({"method": "session/update", "params": {"update": update}}))
    assert client.staged_files == []
    out = capsys.readouterr().out
    assert "stage_file" not in out and "answer" in out


def test_explicit_ask_stays_ask_when_prompt_names_a_path(tmp_path):
    target = tmp_path / "a.py"
    target.write_text("x = 1\n", encoding="utf-8")
    payload = {"projectDir": str(tmp_path), "chatMode": "ask"}
    ctx = target_resolver.resolve_target_context(f"Fix the bug in {target}", {"project_path": str(tmp_path)}, payload)
    assert ctx["chat_mode"] == "ask" and ctx["requires_file_creation"] is False


@pytest.mark.parametrize(
    ("chat_mode", "execution_mode", "expect_read_only"),
    [("ask", "interactive", True), ("agent", "plan", True), ("agent", "interactive", False)],
)
def test_run_goes_cloud_first_with_read_only_flag(monkeypatch, tmp_path, chat_mode, execution_mode, expect_read_only):
    project = tmp_path / "project"
    project.mkdir()
    launched = []

    class FakeACP:
        def __init__(self, command, *_args, read_only=False, **_kwargs):
            launched.append((command, read_only))
            self.permission_events, self.text_chunks = [], ["x"]

        def run_task(self, _prompt):
            self.on_process_started()
            return {
                "text": "Here is a full explanation of the code.\nORCHESTRATOR_STATUS: COMPLETE",
                "stop_reason": "end_turn", "model_request_sent": True,
                "agent_request_completed": True, "agent_response_received": True,
            }

    agent = {
        "name": "cloud", "type": "cline_cli", "command": "node",
        "args": ["cline", "--json", "--provider", "groq", "--model", "llama-3.3-70b-versatile", "--auto-approve", "false"],
    }
    monkeypatch.setattr(orchestrator, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(orchestrator, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(orchestrator, "ACPProcess", FakeACP)
    monkeypatch.setattr(orchestrator, "GLOBAL_AUTO_APPROVE", False)
    # run() writes this variable; registering it lets monkeypatch restore it afterwards.
    monkeypatch.setenv("ORCHESTRATOR_AUTO_APPROVE", "0")
    monkeypatch.setattr(orchestrator, "read_config", lambda: {"project_path": str(project), "agents": [agent]})
    monkeypatch.setattr(orchestrator, "run_local_chat_only", lambda *_a, **_k: pytest.fail("went local"))
    args = argparse.Namespace(
        task="Explain how the parser works" if chat_mode == "ask" else "Create parser.py",
        chat_mode=chat_mode, execution_mode=execution_mode, project=str(project), project_dir=str(project),
        auto_approve=not expect_read_only, confirm=False, resume=False, check=False, self_test=False,
    )
    code = orchestrator.run(args)
    command, client_read_only = launched[0]
    assert "acp_provider_bridge.py" in " ".join(command)
    assert ("--read-only" in command) is expect_read_only
    assert client_read_only is expect_read_only
    if expect_read_only:
        assert code == 0  # and no APPLY prompt was needed
