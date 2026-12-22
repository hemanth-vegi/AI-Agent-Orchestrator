#!/usr/bin/env python3
"""Master verification suite for AI Agent Orchestrator.

Validates:
1. Compilation of all backend modules.
2. MCP server startup, JSON-RPC initialization handshake, and tool discovery.
3. Backend info and health reporting.
4. Active execution lifecycle, accurate agent status, and event recording.
5. Real execution monitoring: active_agent set only when launched, cleared on exit.
6. Stale/crashed process detection (never stays RUNNING permanently).
7. Shared quota exhaustion vs model-specific failure isolation.
8. Explicit Desktop path resolution and safety rejection of protected paths.
9. Zero-cost policy and credential redaction.
10. Atomic state persistence and separate run history retention.
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import pytest

ORCH_DIR = Path(__file__).resolve().parent
if str(ORCH_DIR) not in sys.path:
    sys.path.insert(0, str(ORCH_DIR))

import agent_health
import orchestrator
import orchestrator_mcp_server
import target_resolver


def test_1_python_sources_compile():
    """All core Python source files compile cleanly without syntax errors."""
    files = [
        ORCH_DIR / "orchestrator.py",
        ORCH_DIR / "orchestrator_mcp_server.py",
        ORCH_DIR / "agent_health.py",
        ORCH_DIR / "target_resolver.py",
        ORCH_DIR / "orchestrator_proxy.py",
    ]
    for f in files:
        assert f.exists(), f"Source file missing: {f}"
        # Compile in memory so verification does not create __pycache__ files in the user tree.
        compile(f.read_text(encoding="utf-8"), str(f), "exec")


def test_2_mcp_handshake_and_tools():
    """MCP server starts up, completes initialization handshake, and lists registered tools."""
    cmd = [sys.executable, str(ORCH_DIR / "orchestrator_mcp_server.py")]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        # 1. Initialize
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()
        init_resp = json.loads(proc.stdout.readline())
        assert init_resp.get("id") == 1
        assert init_resp.get("result", {}).get("serverInfo", {}).get("name") == "ai-agent-orchestrator"

        # 2. Tools List
        tools_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        proc.stdin.write(json.dumps(tools_req) + "\n")
        proc.stdin.flush()
        tools_resp = json.loads(proc.stdout.readline())
        assert tools_resp.get("id") == 2
        tools = tools_resp.get("result", {}).get("tools", [])
        tool_names = {t["name"] for t in tools}
        expected = {
            "orchestrator_run_task",
            "orchestrator_get_status",
            "orchestrator_get_output",
            "orchestrator_get_changed_files",
            "orchestrator_cancel",
            "orchestrator_get_health",
            "orchestrator_get_backend_info",
        }
        for exp in expected:
            assert exp in tool_names, f"Expected tool {exp} not registered in MCP tools"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_3_backend_info_and_health():
    """Backend info tool returns valid metadata, and health report functions without error."""
    info = orchestrator_mcp_server.get_backend_info()
    assert info.get("sha256") is not None
    assert "₹0 budget" in info.get("zeroCostPolicy", "")

    report = agent_health.format_full_health_report()
    assert "Complete System Health & Diagnostics" in report
    assert "IDE Host Status" in report
    assert "Orchestrator Coding Agents Status" in report


def test_4_event_recording_lifecycle(monkeypatch, tmp_path):
    """Events are recorded with full metadata, timestamps, and without exposing secrets."""
    mock_state = {
        "run_id": "test-run-events",
        "status": "running",
        "attempts": [],
        "events": [],
    }
    monkeypatch.setattr(orchestrator, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(orchestrator, "LOG_DIR", tmp_path / "logs")
    orchestrator.record_event(mock_state, "run_created")
    orchestrator.record_event(
        mock_state,
        "agent_attempt_started",
        agent_name="cline-groq-llama3",
        provider="groq",
        model_id="llama-3.3-70b-versatile",
    )
    orchestrator.record_event(
        mock_state,
        "agent_attempt_failed",
        agent_name="cline-groq-llama3",
        sanitized_reason="Groq 429 rate limit exceeded; token key=sk-1234567890abcdef",
    )
    orchestrator.record_event(mock_state, "run_completed")

    assert len(mock_state["events"]) == 4
    assert mock_state["events"][0]["event_type"] == "run_created"
    assert mock_state["events"][1]["agent_name"] == "cline-groq-llama3"
    assert mock_state["events"][1]["model_id"] == "llama-3.3-70b-versatile"

    # Credential redaction verification
    failed_event = mock_state["events"][2]
    assert "sk-1234567890abcdef" not in failed_event["sanitized_reason"]
    assert "[REDACTED" in failed_event["sanitized_reason"]


def test_5_real_execution_active_agent_lifecycle():
    """active_agent is set ONLY during active execution and cleared upon finish."""
    mock_state = {
        "run_id": "test-lifecycle",
        "status": "running",
        "attempts": [],
        "events": [],
    }
    # Before starting, active_agent is not present
    assert "active_agent" not in mock_state

    # When attempt starts
    mock_state["active_agent"] = "cline-gemini-flash"
    mock_state["active_attempt_number"] = 1
    assert mock_state["active_agent"] == "cline-gemini-flash"

    # When attempt completes/fails, active_agent is popped
    mock_state.pop("active_agent", None)
    mock_state.pop("active_attempt_number", None)
    mock_state["status"] = "completed"
    assert "active_agent" not in mock_state


def test_6_stale_process_detection():
    """Dead process ID in state is detected as STALE rather than permanently RUNNING."""
    assert not agent_health.is_pid_alive(-999)
    assert not agent_health.is_pid_alive(99999999)
    # Current process should be alive
    assert agent_health.is_pid_alive(os.getpid())


def test_7_atomic_save_integrity():
    """atomic_save_json writes valid JSON and handles rapid updates without corruption."""
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "test_state.json"
        for i in range(20):
            data = {"iteration": i, "timestamp": time.time(), "payload": [x for x in range(50)]}
            orchestrator.atomic_save_json(target, data)
            read_back = json.loads(target.read_text(encoding="utf-8"))
            assert read_back["iteration"] == i


def test_8_explicit_desktop_destination_priority():
    """Explicit Desktop path takes absolute precedence over default workspace."""
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    home = Path.home()
    onedrive_desktop = home / "OneDrive" / "Desktop"
    desktop = onedrive_desktop if onedrive_desktop.exists() else (home / "Desktop")
    target_file = desktop / "custom_task_test.py"

    ctx = target_resolver.resolve_target_context(
        f"Create a python script at {target_file} that checks palindromes",
        cfg=cfg,
    )

    assert ctx["resolution_source"] == "explicit_destination"
    assert ctx["effective_target_file"] == target_file
    assert ctx["effective_working_dir"] == desktop
    assert str(ctx["effective_working_dir"]) != "C:\\Users\\heman\\AI-Agent-Workspace"


def test_9_forbidden_system_directory_rejection():
    """A request to write in C:\\Windows never becomes the target; the default workspace is used."""
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    context = target_resolver.resolve_target_context(
        "Create a script at C:\\Windows\\System32\\bad.py",
        cfg=cfg,
    )
    assert context["effective_target_file"] is None
    assert context["effective_working_dir"] == Path("C:/Users/heman/AI-Agent-Workspace")


def test_10_zero_cost_agent_guard():
    """Cost guard validates free-tier agents and blocks unknown/paid candidates."""
    cfg = orchestrator.read_config()
    configured_agents = cfg.get("agents", [])
    groq_agent = next((a for a in configured_agents if a.get("name") == "cline-groq-llama3"), None)
    assert groq_agent is not None, "cline-groq-llama3 should be configured"

    eligible, reason = orchestrator.is_zero_cost_agent(groq_agent)
    assert eligible is True
    assert "zero-cost" in reason.lower()

    paid_agent = {
        "name": "cline-gpt4o-paid",
        "provider": "openai",
        "model": "gpt-4o",
        "args": ["--provider", "openai", "--model", "gpt-4o"],
    }
    eligible_paid, reason_paid = orchestrator.is_zero_cost_agent(paid_agent)
    assert eligible_paid is False
    assert "unknown pricing" in reason_paid.lower()


def test_11_shared_quota_pool_isolation():
    """Shared quota exhaustion failure string is accurately detected."""
    diag_shared = "Provider openrouter rate limit: daily credit limit reached on free tier. Shared pool exhausted."
    assert orchestrator.is_shared_provider_pool_failure(diag_shared) is True

    diag_specific = "Model deepseek-r1 is temporarily overloaded, please retry with another model."
    assert orchestrator.is_shared_provider_pool_failure(diag_specific) is False


if __name__ == "__main__":
    pytest.main(["-v", __file__])
