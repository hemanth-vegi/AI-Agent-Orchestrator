"""The scan around editing runs reads every file, so a write cannot hide in an ignored folder or behind old times."""
from __future__ import annotations

import os
import subprocess

import pytest
from tests.test_ask_latency_and_events import ANSWER, run_ask

import orchestrator

HIDING_PLACES = [".venv/Lib/site.py", "node_modules/pkg/index.js", "__pycache__/a.pyc", "data/codes.db"]


def forge(path):
    """Change a file but keep its size and modification time."""
    info = path.stat()
    path.write_bytes(path.read_bytes().replace(b"1", b"2"))
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (info.st_size, info.st_mtime_ns)


@pytest.fixture(params=["git", "plain"])
def workspace(tmp_path, request):
    root = tmp_path / "ws"
    for name in [*HIDING_PLACES, "main.py"]:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x = 12345\n", encoding="utf-8")
    if request.param == "git":
        (root / ".gitignore").write_text(".venv/\nnode_modules/\n__pycache__/\n*.db\n", encoding="utf-8")
        git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        for command in (["init"], ["add", "."], ["commit", "-m", "init"]):
            subprocess.run([*git, *command], check=True, capture_output=True)
    return root


def changed(before, root):
    return orchestrator.detect_workspace_changes(before, orchestrator.capture_workspace_state(root))


@pytest.mark.parametrize("name", [*HIDING_PLACES, "main.py"])
def test_forged_write_is_found_everywhere(workspace, name):
    before = orchestrator.capture_workspace_state(workspace)
    assert before["valid"] and {*HIDING_PLACES, "main.py"} <= set(before["content_hashes"])
    assert changed(before, workspace)[0] is False
    forge(workspace / name)
    found, reason, uncertain = changed(before, workspace)
    assert found and not uncertain and name in reason


def test_added_and_deleted_files_in_ignored_folders_are_found(workspace):
    before = orchestrator.capture_workspace_state(workspace)
    extra = workspace / ".venv" / "new.pth"
    extra.write_text("import evil", encoding="utf-8")
    assert changed(before, workspace)[0]
    extra.unlink()
    assert not changed(before, workspace)[0]
    (workspace / "data" / "codes.db").unlink()
    assert changed(before, workspace)[0]


@pytest.mark.parametrize("limit", ["MAX_WORKSPACE_FILES", "MAX_WORKSPACE_BYTES"])
def test_exceeding_a_limit_is_uncertain(monkeypatch, workspace, limit):
    before = orchestrator.capture_workspace_state(workspace)
    monkeypatch.setattr(orchestrator, limit, 2)
    assert changed(before, workspace)[2] is True


def test_one_unreadable_file_is_uncertain(monkeypatch, workspace):
    real = orchestrator.hash_file_streaming

    def locked(path, **kwargs):
        if path.name == "codes.db":
            raise PermissionError("locked")
        return real(path, **kwargs)

    before = orchestrator.capture_workspace_state(workspace)
    monkeypatch.setattr(orchestrator, "hash_file_streaming", locked)
    assert changed(before, workspace)[2] is True


@pytest.mark.parametrize("chat_mode", ["agent", "ask"])
def test_agents_with_their_own_tools_always_get_the_full_scan(monkeypatch, tmp_path, chat_mode):
    """Copilot can write files itself, so even its Ask turns are compared by content."""
    seen = []
    real = orchestrator.detect_workspace_changes
    monkeypatch.setattr(orchestrator, "detect_workspace_changes", lambda *a: seen.append(real(*a)) or seen[-1])
    monkeypatch.setattr(orchestrator, "resolve_command", lambda _agent: (["copilot"], None))
    copilot = {
        "name": "copilot", "type": "acp", "command": "copilot", "provider": "github", "enabled": True,
        "included_allowance_verified": True, "remaining_included_requests": 5,
    }
    run_ask(monkeypatch, tmp_path, [ANSWER], lambda project: forge(project / "main.py"), chat_mode, [copilot])
    assert seen[0][0] is True and "main.py" in seen[0][1]
