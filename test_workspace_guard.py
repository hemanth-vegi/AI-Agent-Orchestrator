from pathlib import Path

import shutil
import tempfile

from workspace_guard import inspect_tool_paths


def test_workspace_relative_paths_are_allowed_and_traversal_outside_is_blocked(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ok, _, observed = inspect_tool_paths({"path": "src/main.py"}, workspace)
    assert ok
    assert observed == [str((workspace / "src" / "main.py").resolve())]
    ok, reason, _ = inspect_tool_paths({"path": "..\\outside.txt"}, workspace)
    assert not ok
    assert "outside" in reason.lower()


def test_external_destination_requires_exact_path_and_only_allows_that_path(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    destination = tmp_path / "review" / "report.txt"
    ok, _, _ = inspect_tool_paths({"path": str(destination)}, workspace, explicit_destination=destination)
    assert ok
    sibling = destination.with_name("other.txt")
    ok, _, _ = inspect_tool_paths({"path": str(sibling)}, workspace, explicit_destination=destination)
    assert not ok


def test_credential_and_private_key_paths_are_blocked(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for target in (".env.local", ".ssh/id_ed25519", "certificate.pem"):
        ok, _, _ = inspect_tool_paths({"path": target}, workspace)
        assert not ok


def test_symlink_escape_and_protected_repository_paths_are_blocked(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = workspace / "outside-link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        import pytest

        pytest.skip(f"Symlink creation is unavailable: {exc}")

    ok, reason, _ = inspect_tool_paths({"path": "outside-link/ordinary.txt"}, workspace)
    assert not ok
    assert reason == "SECURITY FAULT: Access denied. Path outside authorized workspace."

    ok, reason, _ = inspect_tool_paths({"path": r"C:\CloudLab\mybot\secret.txt"}, workspace)
    assert not ok
    assert "protected path" in reason.lower()


def test_invalid_workspace_root_fails_closed(tmp_path):
    missing = tmp_path / "missing-workspace"
    ok, reason, observed = inspect_tool_paths({"path": "file.txt"}, missing)
    assert not ok
    assert "authorized workspace is invalid" in reason.lower()
    assert observed == []

    ok, reason, observed = inspect_tool_paths({"path": "file.txt"}, Path.home())
    assert not ok
    assert "authorized workspace is not an allowed directory" in reason.lower()
    assert observed == []


def test_desktop_paths_allowed_for_read_write_run_while_secrets_stay_blocked(tmp_path, monkeypatch):
    import workspace_guard

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    desktop = tmp_path / "OneDrive" / "Desktop"
    desktop.mkdir(parents=True)
    monkeypatch.setattr(workspace_guard, "get_desktop_roots", lambda: (desktop.resolve(),))

    for key in ("path", "target", "workingdirectory"):
        ok, reason, _ = inspect_tool_paths({key: str(desktop / "desktop_audit.py")}, workspace)
        assert ok, reason

    # Secrets on Desktop must still be blocked
    ok, reason, _ = inspect_tool_paths({"path": str(desktop / ".env")}, workspace)
    assert not ok
    assert "sensitive" in reason.lower()


def test_downloads_paths_allowed_for_read_write_run_while_secrets_stay_blocked(tmp_path, monkeypatch):
    import workspace_guard

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    monkeypatch.setattr(workspace_guard, "get_downloads_roots", lambda: (downloads.resolve(),))

    for key in ("path", "target", "workingdirectory"):
        ok, reason, _ = inspect_tool_paths({key: str(downloads / "downloads_check.py")}, workspace)
        assert ok, reason

    # A subdirectory of Downloads is also allowed for non-destructive writes
    sub = downloads / "reports"
    sub.mkdir()
    ok, reason, _ = inspect_tool_paths({"path": str(sub / "summary.txt")}, workspace)
    assert ok, reason

    # Secrets in Downloads must still be blocked
    ok, reason, _ = inspect_tool_paths({"path": str(downloads / ".env")}, workspace)
    assert not ok
    assert "sensitive" in reason.lower()


def test_windows_and_system_paths_stay_blocked_even_for_downloads(monkeypatch):
    import workspace_guard

    workspace = Path(tempfile.mkdtemp(prefix="test_orch_ws_sys_"))
    try:
        downloads = Path(tempfile.mkdtemp(prefix="test_orch_dl_sys_"))
        monkeypatch.setattr(workspace_guard, "get_downloads_roots", lambda: (downloads.resolve(),))

        ok, reason, _ = inspect_tool_paths({"path": r"C:\Windows\System32\notes.txt"}, workspace)
        assert not ok
        assert "sensitive" in reason.lower()

        ok, reason, _ = inspect_tool_paths({"path": r"C:\Program Files\App\notes.txt"}, workspace)
        assert not ok
        assert "sensitive" in reason.lower()
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
        shutil.rmtree(downloads, ignore_errors=True)
