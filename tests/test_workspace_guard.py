"""Automated unit tests for workspace_guard.py.

Verifies:
1. Authorized workspace-relative file paths are allowed.
2. Directory traversal attacks (..\\, ../../) are blocked.
3. Explicit external destinations require exact path authorization.
4. Credential and private key paths (.env, .ssh, .pem, .key) are blocked.
5. System roots and protected repositories fail closed.
"""
from __future__ import annotations

from pathlib import Path
import pytest

from workspace_guard import (
    OUTSIDE_WORKSPACE_ERROR,
    inspect_tool_paths,
    is_sensitive,
    is_within_workspace,
)


def test_workspace_relative_paths_are_allowed(tmp_path):
    """Verify legitimate paths within the workspace root pass inspection."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    ok, reason, observed = inspect_tool_paths({"path": "src/main.py"}, workspace)
    assert ok
    assert reason is None
    assert observed == [str((workspace / "src" / "main.py").resolve())]


def test_directory_traversal_outside_is_blocked(tmp_path):
    """Verify relative traversal escapes are strictly blocked."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    for escape in ["..\\outside.txt", "../outside.txt", "src/../../outside.txt"]:
        ok, reason, _ = inspect_tool_paths({"path": escape}, workspace)
        assert not ok
        assert "outside" in reason.lower() or reason == OUTSIDE_WORKSPACE_ERROR


def test_external_destination_requires_exact_path(tmp_path):
    """Verify an explicit external destination allows only that exact path and blocks siblings."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    destination = tmp_path / "review" / "report.txt"

    # Exact destination match is permitted
    ok, _, _ = inspect_tool_paths({"path": str(destination)}, workspace, explicit_destination=destination)
    assert ok

    # Sibling path in the same external folder is blocked
    sibling = destination.with_name("other.txt")
    ok, reason, _ = inspect_tool_paths({"path": str(sibling)}, workspace, explicit_destination=destination)
    assert not ok
    assert "outside" in reason.lower() or "not match" in reason.lower()


def test_credential_and_private_key_paths_are_blocked(tmp_path):
    """Verify access to sensitive credentials, tokens, and private keys fails closed."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    sensitive_targets = [
        ".env",
        ".env.local",
        ".env.production",
        ".ssh/id_rsa",
        ".ssh/id_ed25519",
        "certs/server.key",
        "tls/certificate.pem",
        ".aws/credentials",
        ".kube/config",
    ]

    for target in sensitive_targets:
        ok, reason, _ = inspect_tool_paths({"path": target}, workspace)
        assert not ok, f"Sensitive target '{target}' should be blocked"
        assert "sensitive" in reason.lower() or "credential" in reason.lower()


def test_is_sensitive_helper():
    """Verify is_sensitive correctly identifies protected extensions and directory names."""
    assert is_sensitive(Path("secrets/.env"))
    assert is_sensitive(Path("keys/id_ed25519.pem"))
    assert is_sensitive(Path(".ssh/authorized_keys"))
    assert is_sensitive(Path("C:/Windows/System32/drivers/etc/hosts"))


def test_invalid_workspace_root_fails_closed(tmp_path):
    """Verify missing workspace directories or user home as root fail closed."""
    missing = tmp_path / "missing-workspace"
    ok, reason, observed = inspect_tool_paths({"path": "file.txt"}, missing)
    assert not ok
    assert "authorized workspace is invalid" in reason.lower()
    assert observed == []

    ok, reason, observed = inspect_tool_paths({"path": "file.txt"}, Path.home())
    assert not ok
    assert "authorized workspace is not an allowed directory" in reason.lower()
    assert observed == []
