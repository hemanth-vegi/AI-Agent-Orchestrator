#!/usr/bin/env python3
"""Comprehensive offline test suite for Native Local Ollama Coding Agent."""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

import ollama_coding_agent
from ollama_coding_agent import (
    OllamaCodingAgent,
    validate_local_ollama_endpoint,
    validate_safe_path,
    safe_write_file,
    safe_replace_file_content,
    safe_read_file,
    safe_list_directory,
)


@pytest.fixture
def temp_workspace():
    td = Path(tempfile.mkdtemp(prefix="test_ollama_ws_")).resolve()
    yield td
    shutil.rmtree(td, ignore_errors=True)


def test_endpoint_validation():
    """Only local loopback 127.0.0.1:11434 is allowed."""
    assert validate_local_ollama_endpoint("http://127.0.0.1:11434") == "http://127.0.0.1:11434"
    assert validate_local_ollama_endpoint("http://localhost:11434") == "http://localhost:11434"

    with pytest.raises(ValueError, match="Remote Ollama endpoint.*is forbidden"):
        validate_local_ollama_endpoint("http://api.ollama.ai:11434")

    with pytest.raises(ValueError, match="Remote Ollama endpoint.*is forbidden"):
        validate_local_ollama_endpoint("http://192.168.1.50:11434")

    with pytest.raises(ValueError, match="Invalid port"):
        validate_local_ollama_endpoint("http://127.0.0.1:8080")


def test_path_validation_and_containment(temp_workspace):
    """Enforces workspace boundary and blocks sensitive/protected paths."""
    # Valid relative path
    ok, err, resolved = validate_safe_path(temp_workspace, "src/calculator.py")
    assert ok is True
    assert resolved == temp_workspace / "src" / "calculator.py"

    # Path traversal outside workspace
    ok, err, resolved = validate_safe_path(temp_workspace, "../outside.py")
    assert ok is False
    assert err == "SECURITY FAULT: Access denied. Path outside authorized workspace."

    # Path outside workspace (CloudLab/mybot is no longer hardcoded as protected; fails because outside workspace)
    ok, err, resolved = validate_safe_path(temp_workspace, "C:/CloudLab/mybot/secret.py")
    assert ok is False
    assert err == "SECURITY FAULT: Access denied. Path outside authorized workspace."

    # Safe dotfiles allowed
    ok, err, resolved = validate_safe_path(temp_workspace, ".gitignore")
    assert ok is True
    assert resolved == temp_workspace / ".gitignore"

    ok, err, resolved = validate_safe_path(temp_workspace, ".env.example")
    assert ok is True
    assert resolved == temp_workspace / ".env.example"

    # Sensitive configuration file (.env)
    ok, err, resolved = validate_safe_path(temp_workspace, ".env.production")
    assert ok is False
    assert "sensitive configuration" in err.lower()

    # Private key / credential
    ok, err, resolved = validate_safe_path(temp_workspace, "credentials.key")
    assert ok is False
    assert "private credential" in err.lower()

    # Protected credential folder (.ssh)
    ok, err, resolved = validate_safe_path(temp_workspace, ".ssh/id_rsa")
    assert ok is False
    assert "credentials folder" in err.lower()


def test_explicit_external_destination_is_exact_and_symlink_escapes_are_blocked(temp_workspace, tmp_path):
    destination = tmp_path / "review" / "report.txt"
    ok, _, resolved = validate_safe_path(
        temp_workspace,
        str(destination),
        explicit_destination=destination,
    )
    assert ok is True
    assert resolved == destination.resolve(strict=False)

    sibling = destination.with_name("report.txt.backup")
    ok, err, _ = validate_safe_path(
        temp_workspace,
        str(sibling),
        explicit_destination=destination,
    )
    assert ok is False
    assert err == "SECURITY FAULT: Access denied. Path outside authorized workspace."

    outside = tmp_path / "outside"
    outside.mkdir()
    link = temp_workspace / "outside-link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")

    ok, err, _ = validate_safe_path(temp_workspace, "outside-link/ordinary.txt")
    assert ok is False
    assert err == "SECURITY FAULT: Access denied. Path outside authorized workspace."


def test_safe_write_file_and_read_back(temp_workspace):
    """Atomic write creates parent directories, writes content, and verifies read-back hash."""
    target_file = temp_workspace / "sub" / "module" / "greeting.py"
    content = "def greet(name: str) -> str:\n    return f'Hello, {name}!'\n"

    ok, msg, meta = safe_write_file(target_file, content)
    assert ok is True
    assert target_file.exists()
    assert target_file.read_text(encoding="utf-8") == content
    assert meta["read_back"] is True
    assert meta["size"] == len(content)
    assert len(meta["sha256"]) == 64


def test_safe_replace_file_content(temp_workspace):
    """Exact text replacement with read-back verification."""
    target_file = temp_workspace / "config.txt"
    target_file.write_text("DEBUG = False\nPORT = 8000\n", encoding="utf-8")

    ok, msg, meta = safe_replace_file_content(target_file, "PORT = 8000", "PORT = 9000")
    assert ok is True
    assert target_file.read_text(encoding="utf-8") == "DEBUG = False\nPORT = 9000\n"

    # Target not found
    ok_missing, msg_missing, _ = safe_replace_file_content(target_file, "NONEXISTENT", "SOMETHING")
    assert ok_missing is False
    assert "not found" in msg_missing.lower()


def test_safe_read_and_list(temp_workspace):
    """File reading and directory listing with safety limits."""
    f = temp_workspace / "notes.txt"
    f.write_text("hello world", encoding="utf-8")

    ok, content = safe_read_file(f)
    assert ok is True
    assert content == "hello world"

    ok, listing = safe_list_directory(temp_workspace)
    assert ok is True
    assert "notes.txt" in listing


def test_permission_approval_and_denial(temp_workspace, monkeypatch):
    """User approval executes action; user denial halts and fails closed."""
    agent = OllamaCodingAgent(model="qwen2.5-coder-backup:3b")
    agent.cwd = temp_workspace
    agent.session_id = "test_sess_1"

    # 1. Simulate user granting permission
    approval_resp = json.dumps({
        "jsonrpc": "2.0",
        "id": 101,
        "result": {"outcome": {"outcome": "selected", "optionId": "allow"}},
    }) + "\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(approval_resp))
    monkeypatch.setattr("sys.stdout", io.StringIO())

    approved = agent.request_permission("create_file: test.py", {"path": "test.py"})
    assert approved is True

    # 2. Simulate user denying permission
    denial_resp = json.dumps({
        "jsonrpc": "2.0",
        "id": 102,
        "result": {"outcome": {"outcome": "selected", "optionId": "deny"}},
    }) + "\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(denial_resp))

    denied = agent.request_permission("create_file: secret.py", {"path": "secret.py"})
    assert denied is False


def test_agent_tool_loop_with_mocked_ollama(temp_workspace, monkeypatch):
    """Autonomous agent tool loop calls Ollama, executes approved tools, and completes."""
    agent = OllamaCodingAgent(model="qwen2.5-coder-backup:3b")
    agent.cwd = temp_workspace
    agent.session_id = "test_sess_tool_loop"

    # Mock tool call from model
    mock_ollama_response = {
        "message": {
            "role": "assistant",
            "content": "I will create a helper module.",
            "tool_calls": [
                {
                    "function": {
                        "name": "write_to_file",
                        "arguments": {
                            "path": "helper.py",
                            "content": "def add(a, b):\n    return a + b\n",
                        },
                    }
                }
            ],
        }
    }
    mock_ollama_final = {
        "message": {
            "role": "assistant",
            "content": "The helper module is created.\n\nORCHESTRATOR_STATUS: COMPLETE",
            "tool_calls": [],
        }
    }

    call_count = 0

    def mock_call_ollama(messages, tools=None):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return mock_ollama_response
        return mock_ollama_final

    monkeypatch.setattr(agent, "call_ollama_chat", mock_call_ollama)
    monkeypatch.setattr(agent, "request_permission", lambda title, raw: True)
    monkeypatch.setattr("sys.stdout", io.StringIO())

    task = "Create a helper module at helper.py"
    result = agent.handle_prompt(task)

    assert "ORCHESTRATOR_STATUS: COMPLETE" in result
    helper_file = temp_workspace / "helper.py"
    assert helper_file.exists()
    assert "def add(a, b):" in helper_file.read_text(encoding="utf-8")


def test_agent_tool_loop_denial_fails_closed(temp_workspace, monkeypatch):
    """When user denies permission during tool loop, agent immediately fails closed."""
    agent = OllamaCodingAgent(model="qwen2.5-coder-backup:3b")
    agent.cwd = temp_workspace
    agent.session_id = "test_sess_denial"

    mock_ollama_response = {
        "message": {
            "role": "assistant",
            "content": "I will create a dangerous file.",
            "tool_calls": [
                {
                    "function": {
                        "name": "write_to_file",
                        "arguments": {
                            "path": "dangerous.py",
                            "content": "import os; os.system('bad')",
                        },
                    }
                }
            ],
        }
    }

    monkeypatch.setattr(agent, "call_ollama_chat", lambda msgs, tools=None: mock_ollama_response)
    monkeypatch.setattr(agent, "request_permission", lambda title, raw: False)
    monkeypatch.setattr("sys.stdout", io.StringIO())

    task = "Create dangerous.py"
    result = agent.handle_prompt(task)

    assert "PERMISSION DENIED" in result
    assert "ORCHESTRATOR_STATUS: NEEDS_USER" in result
    assert agent.user_denied is True
    assert not (temp_workspace / "dangerous.py").exists()


def test_acp_handshake_and_session_new(temp_workspace):
    """ACP server responds with valid capabilities, models, and provider in session/new."""
    agent = OllamaCodingAgent(model="qwen2.5-coder-backup:3b")

    out = io.StringIO()
    agent.send_json = lambda d: out.write(json.dumps(d) + "\n")

    # Simulate initialize
    init_msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    sess_msg = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(temp_workspace)}})

    # Directly feed through a test runner
    lines = [init_msg, sess_msg]
    import sys
    with patch("sys.stdin", io.StringIO("\n".join(lines) + "\n")):
        try:
            agent.run_acp_server()
        except Exception:
            pass

    responses = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
    assert len(responses) >= 2

    # Verify initialize response
    init_resp = responses[0]
    assert init_resp["id"] == 1
    assert init_resp["result"]["agentCapabilities"]["loadSession"] is False

    # Verify session/new response contains models and provider for ACP strict verification
    sess_resp = responses[1]
    assert sess_resp["id"] == 2
    res = sess_resp["result"]
    assert "sessionId" in res
    assert res["models"]["currentModelId"] == "qwen2.5-coder-backup:3b"
    assert res["models"]["availableModels"][0]["modelId"] == "qwen2.5-coder-backup:3b"
    assert res["provider"] == "ollama"
    assert res["currentProviderId"] == "ollama"

