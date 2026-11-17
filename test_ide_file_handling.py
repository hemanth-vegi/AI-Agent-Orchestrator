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


def test_mcp_server_target_resolution(temp_workspace):
    """Verifies that orchestrator_mcp_server correctly invokes target_resolver

    and updates payload_data without hardcoding AI-Agent-Workspace.
    """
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
    assert captured["timeout"] <= 60
    assert "tools" not in body
    assert "tool_choice" not in body
    assert body["messages"][-1] == {"role": "user", "content": "hi"}
    assert "ask for clarification" in body["messages"][0]["content"]


def test_run_short_circuits_chat_only_before_agent_dispatch(tmp_path, monkeypatch, capsys):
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
        lambda: {"project_path": str(tmp_path), "ollama": {"model": "qwen2.5-coder-backup:3b"}},
    )
    calls = []

    def fake_chat(task, cfg, **kwargs):
        calls.append((task, kwargs))
        return "Hello!"

    monkeypatch.setattr(orchestrator, "run_local_chat_only", fake_chat)

    assert orchestrator.run(args) == 0
    assert calls and calls[0][0] == "hi"
    assert "Hello!" in capsys.readouterr().out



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


def test_explicit_workspace_protected_cloudlab_fails_closed(temp_workspace):
    """Explicit project targeting C:\\CloudLab\\mybot must fail closed."""
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    with pytest.raises(ValueError, match="protected repository; access forbidden"):
        target_resolver.resolve_target_context(
            task="Create a hello world script",
            cfg=cfg,
            cli_project_dir="C:\\CloudLab\\mybot",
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


def test_resolve_project_protected_cloudlab_blocked():
    """resolve_project refuses C:\\CloudLab\\mybot."""
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    with pytest.raises(orchestrator.OrchestratorError, match="Refusing to execute in protected repository"):
        orchestrator.resolve_project(cfg, override="C:\\CloudLab\\mybot")


def test_resolve_project_empty_override_does_not_fall_back():
    cfg = {"project_path": "C:\\Users\\heman\\AI-Agent-Workspace"}
    with pytest.raises(orchestrator.OrchestratorError, match="Explicit project directory was specified.*empty or unset"):
        orchestrator.resolve_project(cfg, override="")
