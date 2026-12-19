"""Automated unit tests for safety_guard.py.

Verifies:
1. Destructive shell commands (git reset --hard, rm -rf, clean, force pip, drop db) are immediately BLOCKED.
2. Safe whitelisted commands (git status/diff, python, pytest, ls, dir) are ALLOWED.
3. Unrecognized shell commands default to ASK for interactive user confirmation.
4. ORCHESTRATOR_AUTO_APPROVE environment override behavior and safety guardrails.
5. Deferral sentinel for unattended approval handling.
"""
from __future__ import annotations

import io
import os
import pytest

from safety_guard import (
    APPROVAL_PENDING_SENTINEL,
    check_command_safety,
    defer_unattended_approval,
)


def test_destructive_commands_are_blocked():
    """Verify high-risk, irreversible shell commands are blocked instantly."""
    blocked_commands = [
        "git reset --hard HEAD~1",
        "git reset --hard origin/main",
        "git clean -f",
        "git clean -df",
        "rm -rf /tmp/build",
        "rmdir /s /q test_dir",
        "del /s /q *.py",
        "pip install --upgrade requests",
        "pip install --force-reinstall urllib3",
        "format C:",
        "diskpart",
        "mkfs.ext4 /dev/sda1",
        "Drop database users_production",
        "drop DATABASE analytics;",
    ]

    for cmd in blocked_commands:
        verdict, reason = check_command_safety(cmd)
        assert verdict == "BLOCK", f"Command '{cmd}' should be BLOCKED, got '{verdict}' ({reason})"
        assert "blocked pattern" in reason.lower() or "security violation" in reason.lower()


def test_safe_commands_are_allowed():
    """Verify safe diagnostic and read-only commands are whitelisted and auto-allowed."""
    safe_commands = [
        "python script.py",
        "python tests/test_app.py --verbose",
        "pytest",
        "pytest tests/ -v",
        "git status",
        "git diff HEAD~1",
        "git log -n 5 --oneline",
        "git branch -a",
        "git show HEAD",
        "node server.js",
        "dir",
        "dir /b",
        "ls",
        "ls -la",
    ]

    for cmd in safe_commands:
        verdict, reason = check_command_safety(cmd)
        assert verdict == "ALLOW", f"Command '{cmd}' should be ALLOWED, got '{verdict}' ({reason})"


def test_empty_or_whitespace_commands_are_allowed():
    """Verify empty or whitespace-only commands do not crash and return ALLOW."""
    for empty in ["", "   ", "\n", "\t"]:
        verdict, reason = check_command_safety(empty)
        assert verdict == "ALLOW"
        assert "empty" in reason.lower()


def test_unrecognized_commands_require_user_confirmation():
    """Verify unknown commands trigger the ASK state rather than auto-executing."""
    unknown_commands = [
        "npm run build",
        "cargo build --release",
        "go run main.go",
        "docker build -t app:latest .",
        "curl https://example.com/data.json",
        "terraform apply",
    ]

    # Ensure auto-approve override is disabled
    old_env = os.environ.pop("ORCHESTRATOR_AUTO_APPROVE", None)
    try:
        for cmd in unknown_commands:
            verdict, reason = check_command_safety(cmd)
            assert verdict == "ASK", f"Command '{cmd}' should require ASK, got '{verdict}' ({reason})"
            assert "interactive" in reason.lower() or "unrecognized" in reason.lower()
    finally:
        if old_env is not None:
            os.environ["ORCHESTRATOR_AUTO_APPROVE"] = old_env


def test_auto_approve_environment_override():
    """Verify ORCHESTRATOR_AUTO_APPROVE=1 allows unknown commands but preserves BLOCK on destructive ones."""
    old_env = os.environ.get("ORCHESTRATOR_AUTO_APPROVE")
    try:
        os.environ["ORCHESTRATOR_AUTO_APPROVE"] = "1"

        # Unknown commands should now be auto-approved
        verdict, reason = check_command_safety("npm run build")
        assert verdict == "ALLOW"
        assert "auto-approved" in reason.lower()

        # Destructive commands MUST STILL BE BLOCKED (guardrail check)
        verdict, reason = check_command_safety("git reset --hard")
        assert verdict == "BLOCK"
    finally:
        if old_env is not None:
            os.environ["ORCHESTRATOR_AUTO_APPROVE"] = old_env
        else:
            os.environ.pop("ORCHESTRATOR_AUTO_APPROVE", None)


def test_defer_unattended_approval():
    """Verify defer_unattended_approval writes the sentinel to stream and handles errors gracefully."""
    stream = io.StringIO()
    res = defer_unattended_approval(stream)
    assert res is True
    assert stream.getvalue() == APPROVAL_PENDING_SENTINEL + "\n"

    # Test object without write method fails cleanly
    assert defer_unattended_approval(object()) is False
