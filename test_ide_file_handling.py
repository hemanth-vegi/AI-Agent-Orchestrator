#!/usr/bin/env python3
"""Comprehensive test suite for IDE coding agent project and file handling behavior.

Verifies all five required scenarios:
1. Editing an active open file (targets actual file, includes buffer, verifies destination).
2. Editing an unsaved Untitled document (in-memory chat response, no disk files created).
3. Returning code/explanation without creating files (chat-only explanation mode).
4. Creating a file in the current project workspace (uses active workspace, not stale fallback).
5. Explicit Desktop path (e.g. C:\\Users\\heman\\OneDrive\\Desktop\\example.py takes absolute precedence).
"""
import json
import os
import shutil
import tempfile
from pathlib import Path
import pytest

import target_resolver
import workspace_guard
import orchestrator
import orchestrator_mcp_server
import orchestrator_proxy


@pytest.fixture
def temp_workspace():
    td = Path(tempfile.mkdtemp(prefix="test_orch_ws_")).resolve()
    yield td
    shutil.rmtree(td, ignore_errors=True)


@pytest.fixture
def temp_desktop():
    td = Path(tempfile.mkdtemp(prefix="test_orch_desktop_")).resolve()
    yield td
    shutil.rmtree(td, ignore_errors=True)


def test_scenario_1_editing_open_file(temp_workspace):
    """Scenario 1: If an active editor file is open and user requests edits,

    target that actual editor file directly (including buffer/selection).
    """
    sample_file = temp_workspace / "math_utils.py"
    sample_file.write_text("def multiply(a, b):\n    return a * b\n", encoding="utf-8")

    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    payload = {
        "projectDir": str(temp_workspace),
        "activeFile": {
            "name": "math_utils.py",
            "relativePath": "math_utils.py",
            "fsPath": str(sample_file),
            "content": "def multiply(a, b):\n    return a * b\n\n# Unsaved buffer draft\n",
            "isUntitled": False,
        },
    }

    ctx = target_resolver.resolve_target_context(
        task="Add divide(a, b) function to math_utils.py",
        cfg=cfg,
        payload=payload,
    )

    assert ctx["resolution_source"] == "active_editor"
    assert ctx["effective_target_file"] == sample_file
    assert ctx["effective_working_dir"] == temp_workspace
    assert ctx["requires_file_creation"] is True
    assert ctx["is_untitled"] is False

    # Check composed prompt contains the primary target file directive
    prompt = orchestrator.compose_prompt(
        task="Add divide(a, b)",
        history=[],
        snapshot={"status": "", "diff_stat": "", "diff": ""},
        project=temp_workspace,
        target_file=ctx["effective_target_file"],
        is_untitled=ctx["is_untitled"],
        resolution_source=ctx["resolution_source"],
    )
    assert "[PRIMARY TARGET FILE]" in prompt
    assert str(sample_file) in prompt

    # Destination summary format
    summary = target_resolver.format_destination_summary(ctx, before_exec=True)
    assert "[TARGET DESTINATION]: " + str(sample_file) in summary


def test_scenario_2_editing_unsaved_untitled_document(temp_workspace):
    """Scenario 2: If user opens an Untitled document and requests code,

    populate that document via chat; do NOT create files on disk.
    """
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    payload = {
        "projectDir": str(temp_workspace),
        "activeFile": {
            "name": "Untitled-1",
            "relativePath": "Untitled-1",
            "uri": "untitled:Untitled-1",
            "content": "",
            "isUntitled": True,
        },
    }

    ctx = target_resolver.resolve_target_context(
        task="Write a fast prime factorization algorithm",
        cfg=cfg,
        payload=payload,
    )

    assert ctx["resolution_source"] == "untitled_editor"
    assert ctx["effective_target_file"] is None
    assert ctx["is_untitled"] is True
    assert ctx["requires_file_creation"] is False

    # Composed prompt should forbid file creation on disk
    prompt = orchestrator.compose_prompt(
        task="Write a fast prime factorization algorithm",
        history=[],
        snapshot={"status": "", "diff_stat": "", "diff": ""},
        project=temp_workspace,
        target_file=ctx["effective_target_file"],
        is_untitled=ctx["is_untitled"],
        resolution_source=ctx["resolution_source"],
    )
    assert "[ACTIVE EDITOR: UNTITLED (Unsaved Document)]" in prompt
    assert "CRITICAL DIRECTIVE: Do NOT create or write files to disk" in prompt
    assert "Return the complete, working code directly in your response" in prompt

    summary = target_resolver.format_destination_summary(ctx, before_exec=True)
    assert "Untitled Editor Document (Chat / In-Memory Only)" in summary


def test_scenario_3_explanation_or_query_only(temp_workspace):
    """Scenario 3: If user requests code or explanation without asking for file creation,

    return the code or explanation in chat. Do not create unnecessary files.
    """
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    ctx = target_resolver.resolve_target_context(
        task="Explain the time complexity of Dijkstra algorithm vs Bellman-Ford",
        cfg=cfg,
        payload={"projectDir": str(temp_workspace)},
    )

    assert ctx["resolution_source"] == "chat_only"
    assert ctx["chat_mode"] == "ask"
    assert ctx["effective_target_file"] is None
    assert ctx["requires_file_creation"] is False

    prompt = orchestrator.compose_prompt(
        task="Explain Dijkstra",
        history=[],
        snapshot={"status": "", "diff_stat": "", "diff": ""},
        project=temp_workspace,
        chat_mode=ctx["chat_mode"],
        target_file=ctx["effective_target_file"],
        is_untitled=ctx["is_untitled"],
        resolution_source=ctx["resolution_source"],
    )
    assert "[MODE: READ-ONLY Q&A / CHAT EXPLANATION]" in prompt
    assert "Do NOT modify any files on disk" in prompt

    summary = target_resolver.format_destination_summary(ctx, before_exec=False)
    assert "[OUTPUT MODE]: Chat Response Only (No file write was requested)" in summary


def test_file_verification_requires_readable_content_change(temp_workspace):
    target = temp_workspace / "result.py"
    baseline = target_resolver.snapshot_target_file(target)
    assert baseline["known"] is True
    assert baseline["exists"] is False

    missing = target_resolver.verify_target_file_change(target, baseline)
    assert missing["verified"] is False
    assert missing["status"] == "missing"

    target.write_text("answer = 42\n", encoding="utf-8")
    created = target_resolver.verify_target_file_change(target, baseline)
    assert created["verified"] is True
    assert created["status"] == "created"
    assert created["read_back"] is True
    assert "[FILE CREATED AND READ BACK]" in target_resolver.format_destination_summary(
        {"effective_target_file": target, "requires_file_creation": True},
        before_exec=False,
        verification=created,
    )

    baseline_existing = target_resolver.snapshot_target_file(target)
    unchanged = target_resolver.verify_target_file_change(target, baseline_existing)
    assert unchanged["verified"] is False
    assert unchanged["status"] == "unchanged"

    target.write_text("answer = 43\n", encoding="utf-8")
    modified = target_resolver.verify_target_file_change(target, baseline_existing)
    assert modified["verified"] is True
    assert modified["status"] == "modified"


def test_explicit_destination_resolution_does_not_create_parent(temp_workspace):
    missing_parent = temp_workspace / "not-created-before-approval"
    target = missing_parent / "result.py"
    ctx = target_resolver.resolve_target_context(
        task=f"Create a file at '{target}'",
        cfg={"project_path": str(temp_workspace)},
    )
    assert ctx["effective_target_file"] == target
    assert not missing_parent.exists()


def test_saved_file_report_requires_matching_readback_proof(temp_workspace):
    target = str(temp_workspace / "result.py")
    state = {"target_file": target, "attempts": []}
    unverified = orchestrator_proxy.format_saved_target_file_status(state)
    assert "not verified" in unverified.lower()

    state["attempts"] = [{
        "file_verification": {
            "path": target,
            "verified": True,
            "read_back": True,
            "status": "created",
            "size": 12,
            "sha256": "abcd1234",
        }
    }]
    verified = orchestrator_proxy.format_saved_target_file_status(state)
    assert "Created and read back" in verified
    assert "abcd1234" in verified

    state["attempts"][0]["file_verification"]["path"] = target + ".other"
    mismatched = orchestrator_proxy.format_saved_target_file_status(state)
    assert "not verified" in mismatched.lower()


def test_scenario_4_create_file_in_current_project(temp_workspace):
    """Scenario 4: If user explicitly requests a new file without giving a location,

    use the current project workspace if one is open.
    """
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    payload = {
        "projectDir": str(temp_workspace),
    }

    ctx = target_resolver.resolve_target_context(
        task="Create a new file called payment_gateway.py with Stripe integration",
        cfg=cfg,
        payload=payload,
    )

    assert ctx["resolution_source"] == "current_workspace"
    assert ctx["effective_working_dir"] == temp_workspace
    assert ctx["effective_target_file"] == temp_workspace / "payment_gateway.py"
    assert ctx["effective_target_file"] != Path("C:\\Users\\heman\\AI-Agent-Workspace\\payment_gateway.py")
    assert ctx["requires_file_creation"] is True


def test_scenario_5_explicit_desktop_path(temp_desktop):
    """Scenario 5: If an explicit absolute path or Desktop directory is provided,

    that path must take absolute precedence over the configured default workspace.
    It must never silently replace it with AI-Agent-Workspace.
    """
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    explicit_file = temp_desktop / "orchestrator_test.py"

    # Test with direct explicit file path
    task_prompt = f"Create a script at '{explicit_file}' that prints 30"
    ctx = target_resolver.resolve_target_context(task_prompt, cfg)

    assert ctx["resolution_source"] == "explicit_destination"
    assert ctx["effective_target_file"] == explicit_file
    assert ctx["effective_working_dir"] == temp_desktop
    assert ctx["effective_working_dir"] != Path("C:\\Users\\heman\\AI-Agent-Workspace")

    # Test with prompt that specifies Desktop directory and file separately
    desktop_prompt = (
        "Run a small end-to-end test using my existing automatic-fallback orchestrator.\n"
        "Save location (mandatory): C:\\Users\\heman\\OneDrive\\Desktop\n"
        "Create a file named orchestrator_test.py directly on my Desktop.\n"
        "Requirements: Define add(a, b)"
    )
    ctx2 = target_resolver.resolve_target_context(desktop_prompt, cfg)
    assert ctx2["resolution_source"] == "explicit_destination"
    assert "Desktop" in str(ctx2["effective_working_dir"])
    assert ctx2["effective_target_file"] is not None
    assert ctx2["effective_target_file"].name == "orchestrator_test.py"
    assert str(ctx2["effective_working_dir"]) != "C:\\Users\\heman\\AI-Agent-Workspace"


def test_distinguish_four_concepts(temp_workspace):
    """Rule 7: Distinguishes Active Editor, Current Workspace, Configured Default,

    and Explicit Requested Destination as distinct concepts.
    """
    configured_default = Path("C:\\Users\\heman\\AI-Agent-Workspace").resolve()
    current_workspace = temp_workspace
    active_editor_file = temp_workspace / "active_doc.py"
    active_editor_file.write_text("print('active')\n", encoding="utf-8")
    explicit_destination = Path("C:\\Users\\heman\\OneDrive\\Desktop\\custom.py").resolve()

    cfg = {"project_path": str(configured_default)}
    payload = {
        "projectDir": str(current_workspace),
        "activeFile": {
            "name": "active_doc.py",
            "fsPath": str(active_editor_file),
            "isUntitled": False,
        },
        "explicitDestination": str(explicit_destination),
    }

    # When explicit destination is set, it overrides others
    ctx = target_resolver.resolve_target_context("Do something", cfg, payload)
    assert ctx["configured_default"] == configured_default
    assert ctx["current_workspace"] == current_workspace
    assert ctx["active_editor"]["fsPath"] == str(active_editor_file)
    assert ctx["explicit_path"] == explicit_destination
    assert ctx["effective_target_file"] == explicit_destination
    assert ctx["resolution_source"] == "explicit_destination"


def test_mcp_server_target_resolution(temp_workspace, tmp_path, monkeypatch):
    """Verifies that orchestrator_mcp_server correctly invokes target_resolver

    and updates payload_data without hardcoding AI-Agent-Workspace.
    """
    # Offline stand-in: this test is about the target, not about a model's answer.
    stub = tmp_path / "orchestrator_stub.py"
    stub.write_text("print('offline')\n", encoding="utf-8")
    monkeypatch.setattr(orchestrator_mcp_server, "ORCHESTRATOR_PATH", stub)
    active_file = {
        "name": "foo.py",
        "fsPath": str(temp_workspace / "foo.py"),
        "isUntitled": False,
        "content": "x = 1\n",
    }
    res = orchestrator_mcp_server.run_orchestrator_task(
        task="Explain what this file does",
        project_dir=str(temp_workspace),
        chat_mode="ask",
        active_file=active_file,
    )
    # Target workspace in summary should be temp_workspace, not hardcoded AI-Agent-Workspace
    assert str(temp_workspace) in res.get("summary", "")
    assert res.get("targetProject") == str(temp_workspace)


def test_scenario_8_continue_config_files_never_mistaken_for_destinations(temp_workspace):
    """Scenario 8: Confirm that Continue configuration files (.continue) are never

    mistaken for ordinary project destinations or working directories.
    """
    home = Path.home()
    cont_config = home / ".continue" / "config.yaml"
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}

    # Case A: User has .continue/config.yaml open in editor and asks a general question
    payload_open_config = {
        "projectDir": str(temp_workspace),
        "activeFile": {
            "name": "config.yaml",
            "fsPath": str(cont_config),
            "isUntitled": False,
        },
    }
    ctx_a = target_resolver.resolve_target_context(
        task="Explain how model providers are configured",
        cfg=cfg,
        payload=payload_open_config,
    )
    assert ctx_a["resolution_source"] == "chat_only"
    assert str(ctx_a["effective_working_dir"]) != str(home / ".continue")
    assert str(ctx_a["effective_working_dir"]) != str(home)
    assert ctx_a["effective_target_file"] is None

    # Case B: Prompt mentions .continue/config.yaml under an Inspect block
    complex_prompt = (
        "FIX CURRENT MCP CONNECTION AND FAILED DESKTOP TASK\n"
        "Inspect:\n"
        "C:\\Users\\heman\\.continue\\config.yaml\n"
        "All other active Continue configuration files.\n"
        "The actual MCP server configuration.\n"
        "C:\\Users\\heman\\AI-Agent-Orchestrator\\orchestrator_mcp_server.py\n"
        "Create temperature_converter.py directly in:\n"
        "C:\\Users\\heman\\OneDrive\\Desktop\n"
    )
    ctx_b = target_resolver.resolve_target_context(
        task=complex_prompt,
        cfg=cfg,
        payload={"activeFile": {"name": "config.yaml", "fsPath": str(cont_config), "isUntitled": False}},
    )
    assert ctx_b["resolution_source"] == "explicit_destination"
    assert str(ctx_b["effective_working_dir"]) != str(home / ".continue")
    assert str(ctx_b["effective_working_dir"]) != str(home)
    assert "Desktop" in str(ctx_b["effective_working_dir"])
    assert ctx_b["effective_target_file"] is not None
    assert ctx_b["effective_target_file"].name == "temperature_converter.py"




@pytest.fixture
def temp_downloads():
    td = Path(tempfile.mkdtemp(prefix="test_orch_downloads_")).resolve()
    yield td
    shutil.rmtree(td, ignore_errors=True)


def test_scenario_9_natural_language_downloads_destination(temp_downloads, monkeypatch):
    """Scenario 9: A prompt naming Downloads with no workspace open must resolve

    to the exact Downloads directory and inject the resolved path into the prompt.
    """
    monkeypatch.setattr(target_resolver, "get_downloads_dir", lambda: temp_downloads)

    task = "Create a Python file named downloads_check.py in my Downloads folder"
    ctx = target_resolver.resolve_target_context(
        task=task,
        cfg={"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"},
    )

    assert ctx["resolution_source"] == "explicit_destination"
    assert ctx["effective_working_dir"] == temp_downloads
    assert ctx["effective_target_file"] == temp_downloads / "downloads_check.py"
    assert ctx["requires_file_creation"] is True

    prompt = orchestrator.compose_prompt(
        task=task,
        history=[],
        snapshot={"status": "", "diff_stat": "", "diff": ""},
        project=ctx["effective_working_dir"],
        target_file=ctx["effective_target_file"],
        is_untitled=ctx["is_untitled"],
        resolution_source=ctx["resolution_source"],
    )
    assert "[RESOLVED DESTINATION]" in prompt
    assert str(temp_downloads) in prompt
    assert str(temp_downloads / "downloads_check.py") in prompt


def test_scenario_10_save_to_downloads_and_put_on_desktop_phrases(temp_downloads, temp_desktop, monkeypatch):
    """Scenario 10: Natural-language save/put phrases resolve dir + filename."""
    monkeypatch.setattr(target_resolver, "get_downloads_dir", lambda: temp_downloads)
    monkeypatch.setattr(target_resolver, "get_desktop_dir", lambda: temp_desktop)

    ctx = target_resolver.resolve_target_context(
        task="save notes.txt to Downloads",
        cfg={},
    )
    assert ctx["resolution_source"] == "explicit_destination"
    assert ctx["effective_working_dir"] == temp_downloads
    assert ctx["effective_target_file"] == temp_downloads / "notes.txt"

    ctx2 = target_resolver.resolve_target_context(
        task="Put summary.txt on my Desktop",
        cfg={},
    )
    assert ctx2["resolution_source"] == "explicit_destination"
    assert ctx2["effective_working_dir"] == temp_desktop
    assert ctx2["effective_target_file"] == temp_desktop / "summary.txt"


def test_scenario_11_explicit_windows_path_resolved_directly(temp_workspace):
    """Scenario 11: A full ``C:\\`` path passes through resolved directly, never swapped."""
    explicit = temp_workspace / "sub" / "explicit_target.py"
    ctx = target_resolver.resolve_target_context(
        task=f"Create a file named explicit_target.py at '{explicit}'",
        cfg={"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"},
    )
    assert ctx["resolution_source"] == "explicit_destination"
    assert ctx["effective_target_file"] == explicit


def test_stale_safety_guard_state_auto_cleared_for_new_prompt(tmp_path, monkeypatch):
    """A new user prompt must auto-clear a stale STOPPED_BY_SAFETY_GUARD state."""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state_file = state_dir / "latest.json"
    state_file.write_text(
        json.dumps(
            {
                "status": "stopped_by_safety_guard",
                "error": "SECURITY FAULT: blocked command",
                "active_agent": "cline",
                "active_agent_label": "Cline",
                "attempts": [{"agent": "cline"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(orchestrator, "STATE_DIR", state_dir)

    orchestrator.clear_safety_guard_state_if_needed()

    cleared = json.loads(state_file.read_text(encoding="utf-8"))
    assert cleared["status"] == "idle"
    assert "error" not in cleared
    assert "active_agent" not in cleared
    assert "active_agent_label" not in cleared
    assert cleared["attempts"] == [{"agent": "cline"}]

    # A state that is not stopped_by_safety_guard must be left untouched
    state_file.write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    orchestrator.clear_safety_guard_state_if_needed()
    assert json.loads(state_file.read_text(encoding="utf-8"))["status"] == "completed"


def test_proxy_clears_stale_safety_guard_state(tmp_path):
    """The proxy must clear stale STOPPED_BY_SAFETY_GUARD state per new prompt."""
    state_file = tmp_path / "latest.json"
    state_file.write_text(
        json.dumps(
            {"status": "stopped_by_safety_guard", "error": "blocked", "active_agent": "cline"}
        ),
        encoding="utf-8",
    )

    assert orchestrator_proxy.clear_stale_safety_guard_state(state_file) is True
    cleared = json.loads(state_file.read_text(encoding="utf-8"))
    assert cleared["status"] == "idle"
    assert "error" not in cleared
    assert "active_agent" not in cleared

    # Missing state file: no-op
    assert orchestrator_proxy.clear_stale_safety_guard_state(tmp_path / "missing.json") is False

    # Other statuses are untouched
    state_file.write_text(json.dumps({"status": "completed"}), encoding="utf-8")
    assert orchestrator_proxy.clear_stale_safety_guard_state(state_file) is False
    assert json.loads(state_file.read_text(encoding="utf-8"))["status"] == "completed"


if __name__ == "__main__":
    pytest.main(["-v", __file__])


def test_orchestrator_status_marker_does_not_override_explicit_file_creation(tmp_path):
    task = (
        "Create exactly one new file named CLOUDFLARE_SMOKE_TEST.txt in the project root. "
        "Its exact contents must be two lines. After creation, respond with "
        "ORCHESTRATOR_STATUS: COMPLETE. Do not put a period after COMPLETE."
    )

    assert target_resolver.is_explanation_or_query_only(task) is False

    ctx = target_resolver.resolve_target_context(
        task=task,
        cfg={"project_path": str(tmp_path)},
        payload={},
        cli_project_dir=str(tmp_path),
        cli_chat_mode="agent",
    )
    assert ctx["chat_mode"] == "agent"
    assert ctx["requires_file_creation"] is True
    assert ctx["effective_working_dir"].resolve() == tmp_path.resolve()


def test_status_and_health_queries_remain_chat_only():
    assert target_resolver.is_explanation_or_query_only("status") is True
    assert target_resolver.is_explanation_or_query_only("status of the workspace") is True
    assert target_resolver.is_explanation_or_query_only("health") is True


def test_greetings_route_to_tool_free_chat_but_explicit_actions_still_execute(temp_workspace):
    cfg = {"project_path": str(temp_workspace)}
    for prompt in ("hi", "hello!", "Hey there", "explain this"):
        assert target_resolver.is_explanation_or_query_only(prompt) is True
        ctx = target_resolver.resolve_target_context(
            task=prompt,
            cfg=cfg,
            payload={"projectDir": str(temp_workspace)},
        )
        assert ctx["chat_mode"] == "ask"
        assert ctx["requires_file_creation"] is False

    assert target_resolver.is_explanation_or_query_only("hi, fix this bug") is False
    assert target_resolver.is_explanation_or_query_only("create a file named hello.py") is False


def test_chat_only_request_uses_local_ollama_without_tools(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self):
            return b'{"message":{"content":"Hello!"}}'

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(orchestrator.urllib.request, "urlopen", fake_urlopen)
    cfg = {
        "ollama": {
            "model": "qwen2.5-coder-backup:3b",
            "api_url": "http://127.0.0.1:11434/api/chat",
        }
    }

    assert orchestrator.run_local_chat_only("hi", cfg) == "Hello!"
    body = json.loads(captured["request"].data.decode("utf-8"))
    assert captured["request"].get_method() == "POST"
    assert captured["timeout"] == 180
    assert "tools" not in body
    assert "tool_choice" not in body
    assert body["messages"][-1] == {"role": "user", "content": "hi"}
    assert "ask for clarification" in body["messages"][0]["content"]


def test_ask_run_uses_agent_chain_not_local_chat(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(orchestrator, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(orchestrator, "LOG_DIR", tmp_path / "logs")
    args = orchestrator.argparse.Namespace(
        task="hi",
        task_file=None,
        auto_approve=False,
        ui_mode=False,
        chat_mode="agent",
        execution_mode="interactive",
        optimize_tier="standard",
        permissions="manual",
        preferred_agent="",
        context_files=None,
        agent="",
        evaluate_provider=None,
        self_test=False,
        resume=False,
        check=False,
        project=str(tmp_path),
        project_dir=str(tmp_path),
        confirm=False,
    )
    monkeypatch.setattr(
        orchestrator,
        "read_config",
        lambda: {"project_path": str(tmp_path), "agents": [], "ollama": {"model": "qwen2.5-coder-backup:3b"}},
    )
    calls = []

    def fake_chat(task, cfg, **kwargs):
        calls.append((task, kwargs))
        return "Hello!"

    monkeypatch.setattr(orchestrator, "run_local_chat_only", fake_chat)

    # No eligible agent is configured, so the run stops at routing instead of silently going local.
    assert orchestrator.run(args) == 2
    assert calls == []
    assert "zero-cost route allowlist" in capsys.readouterr().out



def test_explicit_workspace_empty_or_unset_fails_closed(temp_workspace):
    """Explicit project dir with empty or unset string must fail closed, never fall back to main workspace."""
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    with pytest.raises(ValueError, match="Explicit project directory was specified.*empty or unset"):
        target_resolver.resolve_target_context(
            task="Create a hello world script",
            cfg=cfg,
            cli_project_dir="",
        )

    with pytest.raises(ValueError, match="Explicit project directory was specified.*empty or unset"):
        target_resolver.resolve_target_context(
            task="Create a hello world script",
            cfg=cfg,
            payload={"projectDir": "   "},
        )


def test_explicit_workspace_nonexistent_fails_closed(temp_workspace):
    """Explicit project dir that does not exist must fail closed, never fall back to main workspace."""
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    non_existent = temp_workspace / "definitely_does_not_exist_12345"
    with pytest.raises(ValueError, match="Explicit project directory does not exist"):
        target_resolver.resolve_target_context(
            task="Create a hello world script",
            cfg=cfg,
            cli_project_dir=str(non_existent),
        )


def test_explicit_workspace_protected_cloudlab_fails_closed(temp_workspace, monkeypatch):
    """Explicit project targeting C:\\CloudLab\\mybot is now permitted, while protected repos fail closed."""
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    # C:\CloudLab\mybot is now permitted
    ctx = target_resolver.resolve_target_context(
        task="Create a hello world script",
        cfg=cfg,
        cli_project_dir="C:\\CloudLab\\mybot",
    )
    assert ctx["effective_working_dir"] == Path(r"C:\CloudLab\mybot")

    # Protected repo mechanism fails closed when a repository is configured as protected
    monkeypatch.setattr(workspace_guard, "PROTECTED_REPOSITORIES", ("C:\\ProtectedTestRepo",))
    with pytest.raises(ValueError, match="protected repository; access forbidden"):
        target_resolver.resolve_target_context(
            task="Create a hello world script",
            cfg=cfg,
            cli_project_dir="C:\\ProtectedTestRepo",
        )


def test_explicit_workspace_blacklisted_system_fails_closed(temp_workspace):
    """Explicit project targeting a blacklisted directory or Windows system root must fail closed."""
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    # Test user root (blacklisted)
    with pytest.raises(ValueError, match="forbidden system or configuration directory"):
        target_resolver.resolve_target_context(
            task="Create a hello world script",
            cfg=cfg,
            cli_project_dir=str(Path.home()),
        )

    # Test Windows system root
    with pytest.raises(ValueError, match="Refusing to execute in Windows system or root drive"):
        target_resolver.resolve_target_context(
            task="Create a hello world script",
            cfg=cfg,
            cli_project_dir="C:\\Windows",
        )


def test_resolve_project_protected_cloudlab_blocked(monkeypatch):
    """resolve_project allows C:\\CloudLab\\mybot now, while refusing configured protected repositories."""
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    res = orchestrator.resolve_project(cfg, override="C:\\CloudLab\\mybot")
    assert str(res).lower() == r"c:\cloudlab\mybot"

    # Monkeypatch to test protected repo refusal
    monkeypatch.setattr(workspace_guard, "PROTECTED_REPOSITORIES", ("C:\\ProtectedTestRepo",))
    with pytest.raises(orchestrator.OrchestratorError, match="Refusing to execute in protected repository"):
        orchestrator.resolve_project(cfg, override="C:\\ProtectedTestRepo")


def test_resolve_project_empty_override_does_not_fall_back():
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    with pytest.raises(orchestrator.OrchestratorError, match="Explicit project directory was specified.*empty or unset"):
        orchestrator.resolve_project(cfg, override="")


def test_external_active_editor_file_allowed(tmp_path):
    """Point 1: Active editor files outside the workspace (e.g. OneDrive or standalone files)

    must be permitted for editing rather than falsely blocked with SECURITY FAULT.
    """
    ws = tmp_path / "workspace"
    ws.mkdir()
    onedrive_dir = tmp_path / "OneDrive"
    onedrive_dir.mkdir()
    target_file = onedrive_dir / "server_health.py"
    target_file.write_text("print('monitoring')\n", encoding="utf-8")

    cfg = {"project_path": str(ws)}
    payload = {
        "projectDir": str(ws),
        "activeFile": {
            "name": "server_health.py",
            "fsPath": str(target_file),
            "isUntitled": False,
        },
    }

    ctx = target_resolver.resolve_target_context(
        task="Add exception handling to server_health.py",
        cfg=cfg,
        payload=payload,
    )

    assert ctx["resolution_source"] == "active_editor"
    assert ctx["effective_target_file"] == target_file.resolve()
    assert ctx["effective_working_dir"] == onedrive_dir.resolve()


def test_extract_changed_files_suppressed_for_untitled_and_chat_only(temp_workspace, tmp_path, monkeypatch):
    """AC-1 Regression: When in untitled_editor or chat_only mode,

    extract_changed_files must return empty list and never scan the workspace repository for false ADDED files.
    """
    # The live latest.json must not decide the result.
    monkeypatch.setattr(orchestrator, "STATE_DIR", tmp_path)
    # Create git repo in temp_workspace with an untracked file
    import subprocess
    subprocess.run(["git", "init"], cwd=str(temp_workspace), capture_output=True)
    unrelated_file = temp_workspace / "unrelated.py"
    unrelated_file.write_text("print('unrelated')", encoding="utf-8")

    # When untitled_editor target context is passed, changed files must be empty
    ctx_untitled = {"resolution_source": "untitled_editor", "chat_mode": "edit"}
    changed_untitled = orchestrator.extract_changed_files(temp_workspace, target_ctx=ctx_untitled)
    assert changed_untitled == []

    # When chat_only target context is passed, changed files must be empty
    ctx_chat = {"resolution_source": "chat_only", "chat_mode": "ask"}
    changed_chat = orchestrator.extract_changed_files(temp_workspace, target_ctx=ctx_chat)
    assert changed_chat == []

    # When normal edit context without untitled is passed, it correctly scans git status
    ctx_normal = {"resolution_source": "project_root", "chat_mode": "edit"}
    changed_normal = orchestrator.extract_changed_files(temp_workspace, target_ctx=ctx_normal)
    assert len(changed_normal) == 1
    assert changed_normal[0]["status"] == "added"


