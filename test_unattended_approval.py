import builtins
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import MethodType

import orchestrator
import orchestrator_mcp_server
import safety_guard


def _permission_client() -> tuple[orchestrator.ACPProcess, list[dict]]:
    client = orchestrator.ACPProcess.__new__(orchestrator.ACPProcess)
    client.user_denied = False
    client.safety_blocked = False
    client.approval_pending = False
    client.pending_permission_command = ""
    client.permission_events = []
    client.cwd = Path.cwd()
    client.explicit_destination = None
    sent: list[dict] = []
    client.send = MethodType(lambda _self, payload: sent.append(payload), client)
    return client, sent


def test_unattended_approval_uses_a_distinct_pending_signal():
    class Sink:
        def __init__(self):
            self.value = ""

        def write(self, value: str) -> None:
            self.value += value

        def flush(self) -> None:
            pass

    sink = Sink()
    assert safety_guard.defer_unattended_approval(sink)
    assert sink.value == safety_guard.APPROVAL_PENDING_SENTINEL + "\n"


def test_pending_tool_approval_is_not_recorded_as_user_denial(monkeypatch):
    monkeypatch.setattr(orchestrator, "UI_MODE", True)
    monkeypatch.setattr(builtins, "input", lambda: safety_guard.APPROVAL_PENDING_SENTINEL)
    client, sent = _permission_client()

    client._permission({
        "jsonrpc": "2.0",
        "id": 7,
        "method": "session/request_permission",
        "params": {
            "options": [
                {"kind": "allow_once", "optionId": "allow"},
                {"kind": "reject_once", "optionId": "reject"},
            ],
            "toolCall": {
                "title": "Run command",
                "rawInput": {"command": "git status"},
            },
        },
    })

    assert client.approval_pending is True
    assert client.user_denied is False
    assert client.pending_permission_command == "git status"
    assert sent[0]["result"]["outcome"]["outcome"] == "cancelled"


def test_safe_command_still_requires_one_time_approval_in_autopilot(monkeypatch):
    prompts: list[str] = []
    monkeypatch.setattr(orchestrator, "UI_MODE", True)
    monkeypatch.setattr(orchestrator, "AUTOPILOT_MODE", True)
    monkeypatch.setattr(builtins, "input", lambda: prompts.append("asked") or "n")

    assert orchestrator.intercept_tool_command("git status") is False
    assert prompts == ["asked"]


def test_mcp_defaults_to_manual_and_unattended_wrappers_defer(monkeypatch):
    import inspect

    assert inspect.signature(orchestrator_mcp_server.run_orchestrator_task).parameters[
        "permissions"
    ].default == "manual"
    for name in ("orchestrator_mcp_server.py", "orchestrator_proxy.py"):
        source = (Path(__file__).parent / name).read_text(encoding="utf-8")
        assert "defer_unattended_approval" in source
        assert 'proc.stdin.write("y\\n")' not in source


def test_mcp_task_waits_for_start_approval_without_launching_agents(monkeypatch, tmp_path):
    app = tmp_path / "app"
    project = tmp_path / "project"
    app.mkdir()
    project.mkdir()
    source_root = Path(__file__).parent
    for name in ("orchestrator.py", "provider_policy.py", "safety_guard.py", "target_resolver.py", "workspace_guard.py", "provider_streaming.py", "project_tests.py", "repo_context.py", "response_grounding.py", "specialist_pipeline.py"):
        (app / name).write_bytes((source_root / name).read_bytes())
    safety = {
        "paid_fallback": False,
        "auto_approve_tools": False,
        "persist_tool_approvals": False,
        "continue_after_user_denial": False,
        "project_mutation_requires_confirmation": True,
    }
    (app / "config.json").write_text(
        json.dumps({"project_path": str(project), "agents": [], "safety": safety}),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator_mcp_server, "APP_DIR", app)
    monkeypatch.setattr(orchestrator_mcp_server, "ORCHESTRATOR_PATH", app / "orchestrator.py")
    monkeypatch.setattr(orchestrator_mcp_server, "CONFIG_PATH", app / "config.json")
    monkeypatch.setattr(orchestrator_mcp_server, "STATE_DIR", app / "state")
    monkeypatch.setattr(orchestrator_mcp_server, "LOG_DIR", app / "logs")

    result = orchestrator_mcp_server.run_orchestrator_task(
        task="Wait for approval before making any changes.",
        project_dir=str(project),
    )

    saved = json.loads((app / "state" / "latest.json").read_text(encoding="utf-8"))
    assert saved["status"] == "needs_user"
    assert saved["pending_approval"]["stage"] == "task_start"
    assert saved["attempts"] == []
    assert "Approval required" in result["summary"]
    assert "No agent was launched" in result["summary"]


def test_missing_task_start_confirmation_stops_before_agent_launch():
    with tempfile.TemporaryDirectory(prefix="orchestrator-pending-start-") as directory:
        root = Path(directory)
        app = root / "app"
        project = root / "project"
        app.mkdir()
        project.mkdir()
        source_root = Path(__file__).parent
        for name in ("orchestrator.py", "provider_policy.py", "safety_guard.py", "target_resolver.py", "workspace_guard.py", "provider_streaming.py", "project_tests.py", "repo_context.py", "response_grounding.py", "specialist_pipeline.py"):
            (app / name).write_bytes((source_root / name).read_bytes())
        safety = {
            "paid_fallback": False,
            "auto_approve_tools": False,
            "persist_tool_approvals": False,
            "continue_after_user_denial": False,
            "project_mutation_requires_confirmation": True,
        }
        (app / "config.json").write_text(
            json.dumps({"project_path": str(project), "agents": [], "safety": safety}),
            encoding="utf-8",
        )

        result = subprocess.run(
            [sys.executable, str(app / "orchestrator.py"), "--task", "safe test", "--project", str(project), "--ui-mode"],
            input=safety_guard.APPROVAL_PENDING_SENTINEL + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )

        assert result.returncode == 2
        state_path = app / "state" / "latest.json"
        assert state_path.exists(), f"No pending state was saved. stdout={result.stdout!r} stderr={result.stderr!r}"
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        assert saved["status"] == "needs_user"
        assert saved["pending_approval"]["stage"] == "task_start"
        assert saved["attempts"] == []
        assert "No agent was launched" in saved["pending_approval"]["detail"]
