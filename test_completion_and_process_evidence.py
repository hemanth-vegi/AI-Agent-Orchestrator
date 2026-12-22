import io
import subprocess
import threading
from pathlib import Path

import pytest

import acp_provider_bridge
import orchestrator


@pytest.mark.parametrize("response", [
    "ORCHESTRATOR_STATUS: COMPLETE",
])
def test_ambiguous_or_empty_completion_is_needs_user(response):
    outcome, _ = orchestrator.classify_agent_response(response, "end_turn")
    assert outcome == "needs_user"


@pytest.mark.parametrize(("response", "expected"), [
    ("Done.\nORCHESTRATOR_STATUS: COMPLETE\nORCHESTRATOR_STATUS: HANDOFF", "handoff"),
    ("Done.\nORCHESTRATOR_STATUS: COMPLETE extra", "complete"),
])
def test_last_status_marker_wins_and_trailing_words_are_ignored(response, expected):
    outcome, _ = orchestrator.classify_agent_response(response, "end_turn")
    assert outcome == expected


def test_substantive_single_completion_line_is_classified_as_complete():
    outcome, reason = orchestrator.classify_agent_response("Changed the requested code and checked it.\nORCHESTRATOR_STATUS: COMPLETE", "end_turn")
    assert outcome == "complete"
    assert reason is None


def test_bridge_permission_requires_selected_allow_option():
    assert acp_provider_bridge.permission_response_is_approved(
        {"id": 9, "result": {"outcome": {"outcome": "selected", "optionId": "allow"}}}, 9
    )
    for ambiguous in (
        {"id": 9, "result": {"outcome": {"outcome": "selected", "optionId": "deny"}}},
        {"id": 9, "result": {"outcome": {"optionId": "allow"}}},
        {"id": 8, "result": {"outcome": {"outcome": "selected", "optionId": "allow"}}},
        {},
    ):
        assert not acp_provider_bridge.permission_response_is_approved(ambiguous, 9)


def test_full_editor_buffer_requires_explicit_ui_consent_and_handoff_reasks():
    payload = {"activeFile": {"type": "active-editor-buffer"}, "activeEditorBufferIncluded": True}
    assert orchestrator.active_editor_buffer_consent(payload, True)
    assert not orchestrator.active_editor_buffer_consent(payload, False)
    assert not orchestrator.active_editor_buffer_consent({"activeFile": {"type": "active-editor-buffer"}}, True)
    assert orchestrator.should_confirm_editor_buffer_handoff(True, True, ["first-agent"], "backup-agent")
    assert not orchestrator.should_confirm_editor_buffer_handoff(True, True, ["first-agent"], "first-agent")
    assert not orchestrator.should_confirm_editor_buffer_handoff(False, True, ["first-agent"], "backup-agent")


def test_process_started_only_after_successful_popen(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "UI_MODE", True)
    client = orchestrator.ACPProcess(["fake"], tmp_path)
    callback_calls = []
    client.on_process_started = lambda: callback_calls.append(True)

    def failed_popen(*_args, **_kwargs):
        raise OSError("launch failed")

    monkeypatch.setattr(orchestrator.subprocess, "Popen", failed_popen)
    with pytest.raises(OSError):
        client.start()
    assert client.process_started is False
    assert callback_calls == []

    class FakeProcess:
        stdin = io.StringIO()
        stdout = io.StringIO()
        stderr = io.StringIO()

    class FakeThread:
        def __init__(self, *_args, **_kwargs): pass
        def start(self): pass

    monkeypatch.setattr(orchestrator.subprocess, "Popen", lambda *_args, **_kwargs: FakeProcess())
    monkeypatch.setattr(threading, "Thread", FakeThread)
    client.start()
    assert client.process_started is True
    assert callback_calls == [True]
