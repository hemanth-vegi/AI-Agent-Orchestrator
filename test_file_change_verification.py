"""End-to-end file approval checks against disposable temporary projects only."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


SOURCE = Path(__file__).resolve().parent

MOCK_ACP = r'''
import json
import pathlib
import sys

target = pathlib.Path(sys.argv[1])
mode = sys.argv[2]

def send(message):
    print(json.dumps(message), flush=True)

def respond(request_id, result):
    send({"jsonrpc": "2.0", "id": request_id, "result": result})

for raw in sys.stdin:
    try:
        message = json.loads(raw)
    except json.JSONDecodeError:
        continue
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        respond(request_id, {
            "protocolVersion": 1,
            "agentInfo": {"name": "offline-file-mock", "version": "1.0"},
            "agentCapabilities": {},
        })
    elif method == "initialized":
        pass
    elif method in {"session/new", "session/set_config_option"}:
        respond(request_id, {"sessionId": "temporary-session"} if method == "session/new" else {})
    elif method == "session/prompt":
        if mode == "write":
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": "temporary-session", "update": {
                    "sessionUpdate": "tool_call",
                    "title": "Write temporary test file",
                    "status": "running",
                }},
            })
            send({
                "jsonrpc": "2.0",
                "id": "permission-request",
                "method": "session/request_permission",
                "params": {
                    "sessionId": "temporary-session",
                    "toolCall": {
                        "title": "Write one temporary file",
                        "kind": "write",
                        "rawInput": {"path": str(target)},
                    },
                    "options": [
                        {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
                        {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                    ],
                },
            })
            permission = None
            for response_line in sys.stdin:
                try:
                    candidate = json.loads(response_line)
                except json.JSONDecodeError:
                    continue
                if candidate.get("id") == "permission-request":
                    permission = candidate.get("result", {}).get("outcome", {})
                    break
            approved = permission and permission.get("optionId") == "allow-once"
            if approved:
                target.write_text("temporary approved content\n", encoding="utf-8")
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {"sessionId": "temporary-session", "update": {
                        "sessionUpdate": "tool_call_update",
                        "title": "Write one temporary file",
                        "status": "completed",
                    }},
                })
                text = "TEMPORARY_WRITE_COMPLETE\nORCHESTRATOR_STATUS: COMPLETE"
            else:
                text = "TEMPORARY_WRITE_DENIED\nORCHESTRATOR_STATUS: NEEDS_USER"
        else:
            text = "CLAIMED_COMPLETE_WITHOUT_WRITING\nORCHESTRATOR_STATUS: COMPLETE"

        send({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": "temporary-session", "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": text},
            }},
        })
        respond(request_id, {"stopReason": "end_turn"})
'''


def _run_case(root: Path, case_name: str, mode: str, *, approve: bool,
              existing_file: bool = False,
              user_input: str | None = None) -> tuple[dict, str, Path]:
    app = root / case_name / "app"
    project = root / case_name / "project"
    app.mkdir(parents=True)
    project.mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet"], cwd=project, check=True, timeout=15)

    for name in (
        "orchestrator.py",
        "target_resolver.py",
        "safety_guard.py",
        "provider_policy.py",
        "workspace_guard.py",
        "orchestrator_runtime.py",
        "provider_streaming.py",
        "project_tests.py",
        "repo_context.py",
        "response_grounding.py",
        "specialist_pipeline.py",
    ):
        shutil.copy2(SOURCE / name, app / name)
    mock = app / "mock_acp.py"
    mock.write_text(MOCK_ACP, encoding="utf-8", newline="\n")

    target = project / "result.txt"
    if existing_file:
        target.write_text("original content\n", encoding="utf-8")
    task = "Update the file named result.txt" if existing_file else "Create a new file named result.txt"
    config = {
        "project_path": str(project),
        "agents": [{
            "name": "offline-acp-mock",
            "label": "Temporary ACP mock",
            "type": "acp",
            "enabled": True,
            "zero_cost_only": True,
            # The executable below is an offline ACP fixture. Its route identity
            # uses the already-approved free alias so production policy exercises
            # the exact model gate without making any provider request.
            "provider": "openrouter",
            "model": "openrouter/free",
            "command": sys.executable,
            "args": [str(mock), str(target), mode],
            "timeout_seconds": 20,
        }],
        "ollama": {
            "model": "unused",
            "api_url": "http://127.0.0.1:1/api/chat",
            "timeout_seconds": 1,
        },
        "safety": {
            "paid_fallback": False,
            "auto_approve_tools": False,
            "persist_tool_approvals": False,
            "continue_after_user_denial": False,
            "project_mutation_requires_confirmation": True,
        },
    }
    (app / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    if user_input is None:
        user_input = "APPLY\n1\n" if approve else "APPLY\n\n"
    result = subprocess.run(
        [sys.executable, str(app / "orchestrator.py"), "--project", str(project), "--task", task],
        cwd=app,
        input=user_input,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    state_path = app / "state" / "latest.json"
    if not state_path.is_file():
        raise AssertionError(f"{case_name} did not write state: {result.stdout}\n{result.stderr}")
    return json.loads(state_path.read_text(encoding="utf-8")), result.stdout + result.stderr, target


def test_temporary_file_write_requires_one_time_approval_and_is_read_back():
    with tempfile.TemporaryDirectory(prefix="orch-file-approval-") as temp:
        root = Path(temp)
        state, output, target = _run_case(root, "approved", "write", approve=True)
        assert state["status"] == "completed"
        assert target.read_text(encoding="utf-8") == "temporary approved content\n"
        attempt = state["attempts"][-1]
        assert attempt["agent_process_started"] is True
        assert attempt["model_request_sent"] is True
        assert attempt["agent_request_completed"] is True
        assert attempt["agent_response_received"] is True
        assert attempt["permission_events"][0]["decision"] == "approved_once"
        assert attempt["tool_protocol_completion_reported"] is True
        assert attempt["file_verification"]["verified"] is True
        assert attempt["file_verification"]["status"] == "created"
        assert "[FILE CREATED AND READ BACK]" in output


def test_temporary_file_write_denial_stops_without_fallback_or_write():
    with tempfile.TemporaryDirectory(prefix="orch-file-denial-") as temp:
        root = Path(temp)
        state, output, target = _run_case(root, "denied", "write", approve=False)
        assert state["status"] == "stopped_by_user_denial", output
        assert target.exists() is False
        assert len(state["attempts"]) == 1
        assert state["attempts"][0]["permission_events"][0]["decision"] == "user_denied"


def test_missing_permission_input_pauses_without_fallback_or_write():
    with tempfile.TemporaryDirectory(prefix="orch-file-no-approval-ui-") as temp:
        root = Path(temp)
        state, output, target = _run_case(
            root,
            "no-approval-surface",
            "write",
            approve=False,
            user_input="APPLY\n",
        )
        assert state["status"] == "needs_user", output
        assert state["pending_approval"]["no_action_executed"] is True
        assert target.exists() is False
        assert len(state["attempts"]) == 1
        assert state["attempts"][0]["permission_events"][0]["decision"] == "pending_no_approval_surface"


def test_completion_claim_without_content_change_is_not_verified():
    with tempfile.TemporaryDirectory(prefix="orch-file-no-change-") as temp:
        root = Path(temp)
        state, output, target = _run_case(
            root, "unchanged", "claim", approve=False, existing_file=True
        )
        assert state["status"] == "needs_user"
        assert target.read_text(encoding="utf-8") == "original content\n"
        verification = state["attempts"][-1]["file_verification"]
        assert verification["verified"] is False
        assert verification["status"] == "unchanged"
        assert "[FILE NOT VERIFIED]" in output
        assert "[FILE CREATED AND READ BACK]" not in output
