"""Hermetic unit tests for response_grounding: +0 -0 no-op filtering and grounding guard."""
from __future__ import annotations

from pathlib import Path

import pytest

import orchestrator
import response_grounding as rg


def test_diff_line_counts_and_has_real_diff_handle_noop_and_trailing_newline():
    assert rg.diff_line_counts("a\nb\n", "a\nb\n") == (0, 0)
    assert rg.diff_line_counts("a\nb\n", "a\nb") == (0, 0)
    assert rg.diff_line_counts("a\r\nb\r\n", "a\nb\n") == (0, 0)
    assert rg.has_real_diff("a\nb\n", "a\nb") is False
    assert rg.has_real_diff("a\nb\n", "a\nc\n") is True
    assert rg.diff_line_counts("a\nb\n", "a\nc\nd\n") == (2, 1)
    # New file (original is None) always counts as a real diff
    assert rg.has_real_diff(None, "x = 1\n") is True
    assert rg.diff_line_counts(None, "x = 1\ny = 2\n") == (2, 0)


def test_filter_noop_staged_contents_and_file_entries_drop_zero_diff_files(tmp_path: Path):
    (tmp_path / "same.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (tmp_path / "changed.py").write_text("x = 1\n", encoding="utf-8")

    staged = {
        str(tmp_path / "same.py"): "x = 1\r\ny = 2",  # +0 -0 trailing newline/CRLF drift
        str(tmp_path / "changed.py"): "x = 2\n",
        str(tmp_path / "new.py"): "z = 3\n",
        str(tmp_path / "__pycache__" / "changed.cpython-311.pyc"): "bin",
    }
    filtered = rg.filter_noop_staged_contents(tmp_path, staged)
    assert set(filtered.keys()) == {str(tmp_path / "changed.py"), str(tmp_path / "new.py")}

    entries = [
        {"path": str(tmp_path / "same.py"), "status": "modified"},
        {"path": str(tmp_path / "changed.py"), "status": "modified"},
        {"path": str(tmp_path / "new.py"), "status": "added"},
    ]
    kept_entries = rg.filter_noop_file_entries(tmp_path, entries, staged_contents=staged)
    assert [Path(e["path"]).name for e in kept_entries] == ["changed.py", "new.py"]


def test_emit_stage_file_skips_noop_file(tmp_path: Path, monkeypatch, capsys):
    f = tmp_path / "untouched.py"
    f.write_text("a = 1\n", encoding="utf-8")
    monkeypatch.setattr(orchestrator, "UI_MODE", True)

    orchestrator._emit_stage_file(str(f), "a = 1")  # +0 -0
    assert capsys.readouterr().out == ""

    orchestrator._emit_stage_file(str(f), "a = 2\n")  # real diff
    out = capsys.readouterr().out
    assert '"type": "stage_file"' in out and "untouched.py" in out


def test_grounding_catches_phantom_file_edits_and_marks_not_modified(tmp_path: Path):
    prose = (
        "Summary of changes:\n"
        "- `archiver.py`: updated with format_summary()\n"
        "- `cli.py`: added `--json` flag\n"
        "I also updated `test_archiver.py` to cover JSON output."
    )
    telemetry = rg.RunTelemetry(
        real_modified_files=[str(tmp_path / "archiver.py")],
        requested_files=["archiver.py", "cli.py", "test_archiver.py"],
        edit_mode=True,
        project=tmp_path,
    )
    report = rg.reconcile_response(prose, telemetry)
    assert report.modified is True
    assert "cli.py" in report.phantom_files
    assert "test_archiver.py" in report.phantom_files
    assert "archiver.py" not in report.phantom_files
    assert report.missing_requested_files == ["cli.py", "test_archiver.py"]
    assert report.failover_category == rg.PARTIAL_EDITS_MISSING
    lines = report.text.splitlines()
    assert rg.NOT_MODIFIED_TAG not in lines[1]  # archiver.py really changed
    assert rg.NOT_MODIFIED_TAG in lines[2]      # cli.py did not change
    assert rg.NOT_MODIFIED_TAG in lines[3]      # test_archiver.py did not change


def test_grounding_triggers_no_edits_produced_when_nothing_changed(tmp_path: Path):
    telemetry = rg.RunTelemetry(
        real_modified_files=[],
        requested_files=["cli.py"],
        edit_mode=True,
        project=tmp_path,
    )
    report = rg.reconcile_response("I updated `cli.py` with the new flag.", telemetry)
    assert report.failover_category == rg.NO_EDITS_PRODUCED
    assert rg.NOT_MODIFIED_TAG in report.text


def test_grounding_catches_fake_pytest_ruff_and_npm_claims(tmp_path: Path):
    prose = (
        "I updated `archiver.py`.\n"
        "I ran pytest and all 12 tests passed.\n"
        "I also ran ruff check . and mypy passed with no errors.\n"
        "Executed npm install successfully.\n"
        "You can run `pytest -v` to verify locally.\n"
        "Note: ruff has not been run in review mode.\n"
    )
    telemetry = rg.RunTelemetry(
        real_modified_files=[str(tmp_path / "archiver.py")],
        executed_commands=[],
        verifier_results=None,
        edit_mode=True,
        project=tmp_path,
    )
    report = rg.reconcile_response(prose, telemetry)
    assert report.modified is True
    assert len(report.unverified_command_claims) == 3
    lines = report.text.splitlines()
    assert rg.UNVERIFIED_CMD_TAG not in lines[0]
    assert rg.UNVERIFIED_CMD_TAG in lines[1]
    assert rg.UNVERIFIED_CMD_TAG in lines[2]
    assert rg.UNVERIFIED_CMD_TAG in lines[3]
    # Imperative suggestion and explicit negation are NOT falsely flagged
    assert rg.UNVERIFIED_CMD_TAG not in lines[4]
    assert rg.UNVERIFIED_CMD_TAG not in lines[5]


def test_grounding_allows_real_verifier_results_and_flags_contradictions(tmp_path: Path):
    # Real passing verifier allows pytest/test pass claims, still flags unrun ruff
    prose = (
        "Tests passed: 5 passed (`pytest`, 0.4s).\n"
        "I ran pytest and all tests passed.\n"
        "I ran ruff check and it passed.\n"
    )
    passing = rg.RunTelemetry(
        real_modified_files=[str(tmp_path / "archiver.py")],
        executed_commands=["pytest"],
        verifier_results={"status": "passed", "command": "pytest", "summary": "5 passed"},
        edit_mode=True,
        project=tmp_path,
    )
    report_pass = rg.reconcile_response(prose, passing)
    lines = report_pass.text.splitlines()
    assert rg.UNVERIFIED_CMD_TAG not in lines[0]
    assert rg.UNVERIFIED_CMD_TAG not in lines[1]
    assert rg.UNVERIFIED_CMD_TAG in lines[2]  # ruff was never executed

    # Contradiction: verifier failed, prose claims all tests passed
    failing = rg.RunTelemetry(
        real_modified_files=[str(tmp_path / "archiver.py")],
        executed_commands=["pytest"],
        verifier_results={"status": "failed", "command": "pytest", "summary": "2 failed"},
        edit_mode=True,
        project=tmp_path,
    )
    report_fail = rg.reconcile_response("All tests passed!", failing)
    assert "actual verifier status is failed" in report_fail.text


def test_grounding_ignores_fenced_code_blocks(tmp_path: Path):
    prose = (
        "Here is an example:\n"
        "```python\n"
        "# I updated fake.py and all tests passed\n"
        "print('ran pytest')\n"
        "```\n"
    )
    telemetry = rg.RunTelemetry(real_modified_files=[], executed_commands=[], edit_mode=False, project=tmp_path)
    report = rg.reconcile_response(prose, telemetry)
    assert report.modified is False
    assert report.text == prose
    assert not report.phantom_files
    assert not report.unverified_command_claims


def test_grounding_flags_pass_claims_on_timeout_and_already_failing(tmp_path: Path):
    for status in ("timeout", "already_failing"):
        telemetry = rg.RunTelemetry(
            real_modified_files=[str(tmp_path / "archiver.py")],
            executed_commands=["pytest"],
            verifier_results={"status": status, "command": "pytest"},
            edit_mode=True,
            project=tmp_path,
        )
        report = rg.reconcile_response("All tests passed!", telemetry)
        assert report.modified is True
        assert f"actual verifier status is {status}" in report.text


def test_grounding_mixed_clause_negation_and_suggestion_do_not_hide_claims(tmp_path: Path):
    prose = (
        "I updated `app.py`, while `config.py` was left unchanged.\n"
        "I ran pytest and all 5 tests passed; you can run ruff to check style.\n"
    )
    telemetry = rg.RunTelemetry(
        real_modified_files=[],
        executed_commands=[],
        verifier_results=None,
        edit_mode=True,
        project=tmp_path,
    )
    report = rg.reconcile_response(prose, telemetry)
    assert "app.py" in report.phantom_files
    assert "config.py" not in report.phantom_files
    assert report.unverified_command_claims
    lines = report.text.splitlines()
    assert rg.NOT_MODIFIED_TAG in lines[0]
    assert rg.UNVERIFIED_CMD_TAG in lines[1]


def test_lookup_original_preserves_dotfiles(tmp_path: Path):
    dotfile = tmp_path / ".gitignore"
    dotfile.write_text("*.pyc\n", encoding="utf-8")
    assert rg.is_noop_staged_file(
        ".gitignore",
        "*.pyc\r\n",
        project=tmp_path,
        originals={".gitignore": "*.pyc\n"},
    ) is True
    assert rg.is_noop_staged_file(
        ".gitignore",
        "*.pyc\n.env\n",
        project=tmp_path,
        originals={".gitignore": "*.pyc\n"},
    ) is False


def test_emit_stage_file_resolves_relative_path_against_project(tmp_path: Path, monkeypatch, capsys):
    f = tmp_path / "rel.py"
    f.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(orchestrator, "UI_MODE", True)

    orchestrator._emit_stage_file("rel.py", "x = 1", project=tmp_path)
    assert capsys.readouterr().out == ""

    orchestrator._emit_stage_file("rel.py", "x = 2\n", project=tmp_path)
    out = capsys.readouterr().out
    assert '"type": "stage_file"' in out and "rel.py" in out
