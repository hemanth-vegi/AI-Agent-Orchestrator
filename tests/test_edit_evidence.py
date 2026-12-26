"""What counts as an edit: runtime caches do not, and an answer that only talks about changes does not."""
from __future__ import annotations

import subprocess

import pytest

import orchestrator
import project_tests


@pytest.mark.parametrize("path, expected", [
    ("__pycache__", True), ("__pycache__/", True), ("pkg/__pycache__/a.cpython-311.pyc", True), ("a.pyo", True),
    (r"C:\w\.pytest_cache\v\cache\lastfailed", True), (".ruff_cache/x", True), (".mypy_cache/3.11/a.json", True),
    ("cache.py", False), ("src/pycache/a.py", False), (".github/workflows/ci.yml", False), ("test_cache/a.py", False),
])
def test_runtime_cache_paths(path, expected):
    assert project_tests.is_runtime_cache(path) is expected


@pytest.mark.parametrize("git", [True, False])
def test_caches_are_not_edits_but_the_full_check_still_sees_them(tmp_path, git):
    project = tmp_path / "work"
    project.mkdir()
    (project / "a.py").write_text("x = 1\n")
    if git:
        subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    before, hashes = orchestrator.capture_workspace_state(project), orchestrator.compute_workspace_file_hashes(project)
    for name in ("__pycache__/a.cpython-311.pyc", ".pytest_cache/v/lastfailed", ".mypy_cache/a.json", "b.pyo"):
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text("x")
    after = orchestrator.capture_workspace_state(project)
    clean = orchestrator.without_runtime_caches
    assert orchestrator.detect_workspace_changes(clean(before), clean(after))[0] is False
    assert orchestrator.compute_workspace_file_hashes(project) == hashes
    assert not any(project_tests.is_runtime_cache(f["path"]) for f in orchestrator.extract_changed_files(project))
    # Ask and Plan runs may write nothing at all, so they compare the unfiltered state.
    assert orchestrator.detect_workspace_changes(before, after)[0] is True
    (project / "a.py").write_text("x = 2\n")
    assert orchestrator.detect_workspace_changes(clean(before), clean(orchestrator.capture_workspace_state(project)))[0]


@pytest.mark.parametrize("task, response, expected", [
    ("Fix `test_archiver.py`. Do not modify `archiver.py`.", "Done.", True),
    ("Fix app.py and don't change anything else", "Done.", True),
    ("Can you add a retry to client.py?", "Done.", True),
    ("Review app.py and fix the bug", "Looks good.", True),
    ("Review app.py", "It looks good.", False),
    ("How do I add a file to git?", "Use git add.", False),
    ("Run the tests", "They pass.", False),
    ("Add up the numbers, but do not edit any files", "42", False),
    ("Look at app.py", "### Summary of Changes\n- fixed it", True),
    ("Look at app.py", "I've updated `app.py`.", True),
    ("Look at app.py", "<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE", True),
])
def test_when_missing_edits_are_a_failure(task, response, expected):
    assert orchestrator.claims_missing_edits(task, response) is expected


def test_an_approved_command_may_be_the_work_but_a_false_claim_is_not():
    command, read = ({"decision": "approved_once", "tool_kind": kind} for kind in ("execute", "read"))
    check = orchestrator.claims_missing_edits
    assert check("Create the release branch", "Done.", [command]) is False
    assert check("Create the release branch", "Done.", [read]) is True
    assert check("Create the release branch", "Done.", [{**command, "decision": "denied"}]) is True
    assert check("Fix app.py", "I updated `app.py`.", [command]) is True
