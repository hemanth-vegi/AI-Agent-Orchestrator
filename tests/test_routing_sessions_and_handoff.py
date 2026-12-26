"""Model IDs, prompt limits, cancellation, carried-over progress and the final error. All offline."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import acp_provider_bridge as bridge
import ollama_coding_agent
import orchestrator
import orchestrator_proxy
import provider_policy as policy
import provider_streaming as ps
import workspace_guard

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- model IDs


@pytest.mark.parametrize("provider,given,expected", [
    ("openrouter", "openrouter/openrouter/free", "openrouter/free"),
    ("openrouter", "openrouter/free", "openrouter/free"),
    ("openrouter", "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free", "nvidia/nemotron-3-ultra-550b-a55b:free"),
    ("nvidia", "nvidia/nvidia/nemotron-x", "nvidia/nemotron-x"),
    ("nvidia", "nvidia/nemotron-x", "nvidia/nemotron-x"),
    ("groq", "groq/openai/gpt-oss-120b", "openai/gpt-oss-120b"),
    ("groq", "groq/compound", "groq/compound"),
    ("gemini", "gemini/gemini-3.5-flash-lite", "gemini-3.5-flash-lite"),
    ("cloudflare", "cloudflare/@cf/zai-org/glm-4.7-flash", "@cf/zai-org/glm-4.7-flash"),
    ("ollama", "vega:latest", "vega:latest"),
    ("", "openrouter/free", "openrouter/free"),
])
def test_model_id_has_no_extra_provider_prefix(provider, given, expected):
    assert policy.normalize_model_id(provider, given) == expected


def test_route_label_names_the_provider_once():
    assert policy.route_label("openrouter", "openrouter/free") == "openrouter/free"
    assert policy.route_label("openrouter", "nvidia/x:free") == "openrouter/nvidia/x:free"
    assert policy.route_label("groq", "openai/gpt-oss-120b") == "groq/openai/gpt-oss-120b"


def test_doubled_prefix_is_removed_before_dispatch(monkeypatch):
    sent = []
    monkeypatch.setattr(bridge, "call_openrouter", lambda model, *_a, **_k: sent.append(model) or "ok")
    bridge.call_provider_messages(
        "openrouter", "openrouter/openrouter/free", [{"role": "user", "content": "x"}], {"OPENROUTER_API_KEY": "k"}
    )
    assert sent == ["openrouter/free"]
    route = policy.parse_canonical_cline_route({
        "type": "cline_cli", "args": ["--provider", "openrouter", "--model", "openrouter/openrouter/free"],
    })
    assert route.valid and route.model == "openrouter/free"
    assert "openrouter/openrouter/free" not in route.cleaned_args


def test_stages_match_enabled_agents_and_are_approved():
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
    configured = {orchestrator.get_agent_route_identity(a)[:2] for a in cfg["agents"] if a.get("enabled")}
    for stage in bridge.CASCADE_STAGES:
        if stage["provider"] == "github":
            continue
        assert policy.authorize_model_request(stage["provider"], stage["default_model"]).eligible
        if stage["stage"] in {1, 3, 4, 5, 6, 7, 9}:
            assert (stage["provider"], stage["default_model"]) in configured
        if stage["stage"] == 8:
            assert (stage["provider"], stage["default_model"]) not in configured


def test_nvidia_404_moves_to_an_approved_model_and_is_remembered(monkeypatch):
    asked = []

    def fake(_url, model, *_a, **_k):
        asked.append(model)
        if model == "nvidia/nemotron-3-ultra-550b-a55b":
            return bridge.ProviderCallResult(status_code=404, error_category="model_not_found", error_summary="404")
        return bridge.ProviderCallResult(text="ok", status_code=200, finish_reason="stop", model=model)

    monkeypatch.setattr(bridge, "call_openai_compatible", fake)
    for _ in range(2):
        assert bridge.call_nvidia("nvidia/nemotron-3-ultra-550b-a55b", "hi", "k").ok
    assert asked == ["nvidia/nemotron-3-ultra-550b-a55b", bridge._NVIDIA_MODELS[0], bridge._NVIDIA_MODELS[0]]
    assert set(bridge._NVIDIA_MODELS) <= policy.APPROVED_FREE_MODELS["nvidia"]


# ---------------------------------------------------------------- limits and cancellation


def test_keep_alive_lines_cannot_hold_a_stream_open(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(ps, "_clock", lambda: now[0])

    class KeepAlive(io.BytesIO):
        status = 200

        def readline(self, *_a):
            now[0] += 5
            return b": OPENROUTER PROCESSING\n"

    monkeypatch.setattr(bridge, "_urlopen_with_timeouts", lambda *_a, **_k: KeepAlive())
    res = bridge.call_openai_compatible("https://x.invalid", "openrouter/free", "hi", "k", provider="openrouter")
    assert res.error_category == "timeout"
    assert now[0] <= ps.MAX_STREAM_SECONDS + 5


def test_inner_limit_cannot_extend_the_outer_one(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(ps, "_clock", lambda: now[0])
    with ps.stream_limits(10):
        with ps.stream_limits(90):
            now[0] = 11
            with pytest.raises(ps.StreamDeadlineError):
                ps.check_stream_limits()
    ps.check_stream_limits()


def make_bridge(tmp_path, monkeypatch):
    server = bridge.ACPBridgeServer("openrouter", "openrouter/free", auto_approve=True)
    server.cwd, server.session_id, server.sent = tmp_path, "s", []
    monkeypatch.setattr(server, "send_json", server.sent.append)
    return server


def reply(text="", **kw):
    return bridge.ProviderCallResult(text=text, status_code=200, finish_reason="stop", **kw)


def test_timeout_after_a_read_is_reported_without_another_try(tmp_path, monkeypatch):
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    server = make_bridge(tmp_path, monkeypatch)
    timeout = bridge.ProviderCallResult(error_category="timeout", error_summary="slow")
    replies = [reply("@@READ: main.py@@"), timeout, AssertionError("a second try")]
    monkeypatch.setattr(bridge, "call_provider_messages", lambda *_a, **_k: replies.pop(0))
    text = server.handle_prompt("Fix main.py")
    assert "category=timeout" in text and len(replies) == 1
    reads = [m["params"]["update"] for m in server.sent if m["params"]["update"]["sessionUpdate"] == ps.FILE_READ_UPDATE_KIND]
    assert {Path(r["path"]).name for r in reads} == {"main.py"}


def test_cancelled_turn_makes_no_further_request(tmp_path, monkeypatch):
    server = make_bridge(tmp_path, monkeypatch)
    server.inbox = ps.AcpInbox([])
    calls = []

    def fake(*_a, **_k):
        calls.append(1)
        server.inbox.cancelled.set()
        return reply("@@LIST: .@@")

    monkeypatch.setattr(bridge, "call_provider_messages", fake)
    assert "category=cancelled" in server.handle_prompt("Fix it")
    assert len(calls) == 1


def test_inbox_sees_cancel_while_a_prompt_runs_and_new_prompt_clears_it():
    gate = threading.Event()

    def stream():
        yield json.dumps({"id": 1, "method": "session/prompt"})
        yield json.dumps({"method": "session/cancel"})
        gate.wait(5)
        yield json.dumps({"id": 2, "method": "session/prompt"})

    inbox = ps.AcpInbox(stream())
    lines = iter(inbox)
    assert json.loads(next(lines))["id"] == 1
    assert inbox.cancelled.wait(5)
    gate.set()
    assert json.loads(next(lines))["id"] == 2
    assert not inbox.cancelled.is_set()
    assert list(lines) == []


HUNG_AGENT = '''
import json, sys
def out(m): print(json.dumps(m), flush=True)
def update(sid, **u): out({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": u}})
def text(t): return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": t}}
for line in sys.stdin:
    m = json.loads(line); k = m["method"]
    if k == "initialize": out({"id": m["id"], "result": {}})
    elif k == "session/new": out({"id": m["id"], "result": {"sessionId": "mine"}})
    elif k == "session/prompt":
        update("mine", **text("Read the harvester."))
        update("mine", sessionUpdate="orchestrator_file_read", path=sys.argv[1])
        update("other", **text("LEAKED"))
    elif k == "session/cancel":
        update("mine", **text(" Late note."))
        out({"id": 99, "method": "session/request_permission", "params": {}})
'''


def test_hung_prompt_is_cancelled_drained_and_closed(tmp_path):
    script = tmp_path / "agent.py"
    script.write_text(HUNG_AGENT, encoding="utf-8")
    client = orchestrator.ACPProcess(
        [sys.executable, str(script), str(tmp_path / "harvester.py")], tmp_path, timeout=2, auto_approve=True
    )
    started = time.monotonic()
    with pytest.raises(orchestrator.ACPTimeoutError, match="session/prompt after 2s"):
        client.run_task("go")
    assert time.monotonic() - started < 15
    assert "".join(client.text_chunks) == "Read the harvester. Late note."
    assert [Path(p).name for p in client.files_read] == ["harvester.py"]
    assert client.permission_events == []
    assert client.proc.poll() is not None


def test_copilot_session_is_dropped_after_a_failed_turn(monkeypatch):
    client = bridge._PersistentCopilotACPClient()
    sent, closed = [], []
    monkeypatch.setattr(bridge, "_find_copilot_exe", lambda: "copilot")
    monkeypatch.setattr(client, "_ensure_session", lambda *_a, **_k: "sid")
    monkeypatch.setattr(client, "_send", sent.append)
    monkeypatch.setattr(client, "close", lambda: closed.append(1))
    client.lines.put("stale line")
    with pytest.raises(TimeoutError):
        client.prompt("hi", timeout=0)
    assert client.lines.empty()
    assert [m["method"] for m in sent] == ["session/prompt", "session/cancel"] and closed


# ---------------------------------------------------------------- handoff and final error


def test_checkpoint_carries_read_and_staged_files(tmp_path):
    read, staged = tmp_path / "harvester.py", tmp_path / "main.py"
    read.write_text("def harvest(): ...\n", encoding="utf-8-sig")
    staged.write_text("old\n", encoding="utf-8")
    first = orchestrator.build_handoff_checkpoint(
        goal="g", previous_agent="a", previous_outcome="failed", last_failure_reason="timeout",
        files_read=[str(read)], staged_files=[str(staged)],
    )
    second = orchestrator.build_handoff_checkpoint(
        goal="g", previous_agent="b", previous_outcome="failed", last_failure_reason="404", prior_checkpoint=first,
    )
    assert second["files_read"] == [str(read)]
    assert str(read) in orchestrator.format_handoff_checkpoint_for_prompt(second)
    context = orchestrator.build_carried_file_context(second, {str(staged): "new\n"}, "gemini")
    assert "def harvest()" in context and "\ufeff" not in context
    assert "new\n" in context and "old\n" not in context
    assert orchestrator.build_carried_file_context(second, {}, "ollama") == ""


def test_final_error_is_the_last_failure_not_an_earlier_one(monkeypatch, capsys):
    monkeypatch.setattr(orchestrator, "UI_MODE", True)
    state = {
        "attempts": [
            {"agent": "gemini", "outcome": "provider_failure", "provider": "gemini", "model_id": "g",
             "error_category": "timeout", "error_summary": "Gemini request timed out after 30s"},
            {"agent": "coder", "label": "Qwen Coder", "outcome": "failed", "provider": "ollama",
             "model_id": "qwen2.5-coder-backup:3b", "error_category": "empty_response",
             "error": "EMPTY_RESPONSE: no usable answer"},
        ],
        "handoff_checkpoint": {"files_read": ["C:\\p\\scraper\\harvester.py"]},
    }
    failure = orchestrator.record_terminal_failure(state)
    printed = capsys.readouterr().out
    assert failure["category"] == "EMPTY_RESPONSE" and failure["agent"] == "coder"
    assert "category=EMPTY_RESPONSE" in printed and "ollama/qwen2.5-coder-backup:3b" in printed
    assert "harvester.py" in printed and "Gemini" not in printed


def test_early_provider_error_is_not_printed_as_chat_text(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(orchestrator, "UI_MODE", True)
    client = orchestrator.ACPProcess(["x"], tmp_path)
    for text in ("[PROVIDER_ERROR category=timeout status=0] Gemini request timed out", "normal answer"):
        client._handle_line(json.dumps({"method": "session/update", "params": {"update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}}))
    assert capsys.readouterr().out == "normal answer"
    assert len(client.text_chunks) == 2


def test_proxy_does_not_present_an_old_error_as_the_answer():
    banner = "[PROVIDER_ERROR category=timeout status=0] Gemini request timed out\n\nORCHESTRATOR_STATUS: HANDOFF"
    assert orchestrator_proxy._attempt_answer({"response": banner}) == ""
    assert orchestrator_proxy._attempt_answer({"response": "Real answer"}) == "Real answer"


PRINTED_CALL = '{"name": "read_file", "arguments": {"path": "main.py"}}'


@pytest.mark.parametrize("text,empty", [
    ("", True), ("ORCHESTRATOR_STATUS: HANDOFF", True), (PRINTED_CALL, True),
    (f"```json\n{PRINTED_CALL}\n```\nORCHESTRATOR_STATUS: COMPLETE", True),
    ('{"name": "demo", "version": 1}', False), ("The function is fine.", False),
])
def test_what_counts_as_an_empty_answer(text, empty):
    assert ps.is_empty_agent_text(text) is empty


def run_local_agent(tmp_path, monkeypatch, replies, task="Add a docstring to main.py"):
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    agent = ollama_coding_agent.OllamaCodingAgent(auto_approve=True)
    seen = []

    def chat(messages, tools=None):
        seen.append(list(messages))
        return {"message": {"role": "assistant", "content": replies.pop(0)}}

    monkeypatch.setattr(agent, "call_ollama_chat", chat)
    lines = [
        {"id": 1, "method": "session/new", "params": {"cwd": str(tmp_path)}},
        {"id": 2, "method": "session/prompt", "params": {"prompt": [{"type": "text", "text": task}]}},
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(map(json.dumps, lines))))
    sent = []
    monkeypatch.setattr(agent, "send_json", sent.append)
    agent.run_acp_server()
    text = "".join(
        m["params"]["update"].get("content", {}).get("text", "") for m in sent if m.get("method") == "session/update"
    )
    return text, sent, seen


def test_local_agent_runs_a_tool_call_printed_as_text(tmp_path, monkeypatch):
    _text, sent, seen = run_local_agent(tmp_path, monkeypatch, [PRINTED_CALL, "Nothing to do."])
    assert seen[1][-1] == {"role": "tool", "content": "x = 1\n"}
    updates = [m["params"]["update"] for m in sent if m.get("method") == "session/update"]
    assert any(u["sessionUpdate"] == ps.FILE_READ_UPDATE_KIND for u in updates)


def test_local_agent_reports_an_empty_response(tmp_path, monkeypatch):
    text, sent, _seen = run_local_agent(tmp_path, monkeypatch, [""])
    assert "EMPTY_RESPONSE" in text and text.rstrip().endswith("ORCHESTRATOR_STATUS: HANDOFF")
    assert sent[-1]["result"]["errorCategory"] == "empty_response"


def test_local_agent_does_not_claim_completion_without_an_edit(tmp_path, monkeypatch):
    text, _sent, _seen = run_local_agent(
        tmp_path, monkeypatch, ["I would add a docstring.\n\nORCHESTRATOR_STATUS: COMPLETE"]
    )
    assert orchestrator.classify_agent_response(text, "end_turn")[0] == "handoff"


def test_last_local_backup_reports_an_empty_response(tmp_path, monkeypatch):
    class Reply(io.BytesIO):
        pass

    monkeypatch.setattr(
        orchestrator.urllib.request, "urlopen",
        lambda *_a, **_k: Reply(json.dumps({"message": {"content": PRINTED_CALL}}).encode()),
    )
    result = orchestrator.run_ollama_fallback(
        "Fix main.py", {"attempts": [], "handoff_checkpoint": None}, {"project_path": str(tmp_path)}
    )
    assert result["error_category"] == "empty_response" and result["error"].startswith("EMPTY_RESPONSE")
    assert result["provider"] == "ollama" and result["model_id"] == "qwen2.5-coder-backup:3b"


def test_read_marker_without_its_closing_marks_still_reads_the_file(tmp_path, monkeypatch):
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    server = make_bridge(tmp_path, monkeypatch)
    seen = []
    replies = [reply("@@LIST: .\n@@READ: main.py\r\n"), reply("Nothing needs to change.")]

    def fake(_provider, _model, messages, *_a, **_k):
        seen.append(messages[-1]["content"])
        return replies.pop(0)

    monkeypatch.setattr(bridge, "call_provider_messages", fake)
    server.handle_prompt("What does main.py do?")
    assert "[TOOL: read_file 'main.py']:\nx = 1" in seen[1]
    assert bridge.clean_chat_response_text("@@LIST: .\n@@READ: main.py\nDone") == "Done"
    assert ps.is_empty_agent_text("@@LIST: .\n@@READ: main.py")


@pytest.mark.parametrize("answer", [
    "I will do it.",
    "### FILE: main.py\n```python\nx = 2\n",
    "### FILE: main.py\n```python\n<<<<<<< SEARCH\nx = 1\n=======\nx = 2\n",
])
def test_bridge_hands_off_when_no_file_was_changed(tmp_path, monkeypatch, answer):
    (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
    server = make_bridge(tmp_path, monkeypatch)
    monkeypatch.setattr(bridge, "call_provider_messages", lambda *_a, **_k: reply(answer + "\nORCHESTRATOR_STATUS: COMPLETE"))
    line = {"id": 1, "method": "session/prompt", "params": {"prompt": [{"type": "text", "text": "Fix the bug in main.py"}]}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(line)))
    server.run()
    text = bridge_text(server)
    assert orchestrator.classify_agent_response(text, "end_turn")[0] == "handoff"
    assert (tmp_path / "main.py").read_text(encoding="utf-8") == "x = 1\n"


def test_final_error_names_a_last_agent_that_only_handed_off(monkeypatch):
    monkeypatch.setattr(orchestrator, "UI_MODE", True)
    failure = orchestrator.record_terminal_failure({"attempts": [
        {"agent": "gemini", "outcome": "provider_failure", "error_category": "timeout", "error_summary": "timed out"},
        {"agent": "vega", "outcome": "handoff", "provider": "ollama", "model_id": "vega:latest"},
    ]})
    assert failure["agent"] == "vega" and "without finishing" in failure["reason"]


@pytest.mark.parametrize("field,finishes", [("content", True), ("reasoning", False)])
def test_an_answer_being_written_may_pass_the_stream_limit(monkeypatch, field, finishes):
    now, sent = [0.0], [0]
    monkeypatch.setattr(ps, "_clock", lambda: now[0])

    class Slow(io.BytesIO):
        status = 200

        def readline(self, *_a):
            now[0] += 10
            sent[0] += 1
            if sent[0] > 15:
                return b"data: [DONE]\n" if sent[0] == 16 else b""
            return f"data: {json.dumps({'choices': [{'delta': {field: 'word '}}]})}\n".encode()

    monkeypatch.setattr(bridge, "_urlopen_with_timeouts", lambda *_a, **_k: Slow())
    res = bridge.call_openai_compatible("https://x.invalid", bridge._NVIDIA_MODELS[0], "hi", "k", provider="nvidia")
    assert (res.error_category is None) is finishes
    if finishes:
        assert res.text.count("word") == 15


def test_local_agent_environment_lets_it_read_the_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "secret")
    env = orchestrator.local_agent_env()
    assert "GROQ_API_KEY" not in env
    code = "import sys, workspace_guard as g; from pathlib import Path; print(g.is_allowed_workspace_root(Path(sys.argv[1])))"
    result = subprocess.run([sys.executable, "-c", code, str(ROOT)], env=env, capture_output=True, text=True, timeout=30)
    assert result.stdout.strip() == str(workspace_guard.is_allowed_workspace_root(ROOT)) == "True", result.stderr


def test_read_marker_written_like_a_tag_keeps_a_clean_path():
    text = "<tool_call>\n<function=@@READ: scraper/harvester.py>\n</function>"
    assert ps.INSPECT_MARKER_RE.findall(text) == [("READ", "scraper/harvester.py")]
    assert ps.INSPECT_MARKER_RE.findall("@@LIST: a b/@@ @@READ: c.py") == [("LIST", "a b/"), ("READ", "c.py")]


def test_plain_handoff_is_not_shown_as_an_http_error():
    assert "HTTP" not in orchestrator._format_concise_provider_reason(200, "handoff", None)


# ---------------------------------------------------------------- tool-call tags and working fallbacks

LEAKED = "I'll start by inspecting the files.<tool_call>\n\n</arg_value></tool_call>"


def test_tool_markup_is_stripped_but_quoted_code_is_kept():
    assert ps.strip_tool_markup(LEAKED) == "I'll start by inspecting the files."
    assert ps.strip_tool_markup("Lost.<tool_call>read\n\nNext part.") == "Lost.\n\nNext part."
    quoted = "Remove `<tool_call>` here:\n```xml\n<tool_call>x</tool_call>\n```\nif a < b"
    assert ps.strip_tool_markup(quoted) == quoted
    assert ps.has_tool_markup(LEAKED) and ps.has_tool_markup("</arg_value>")
    assert not ps.has_tool_markup(quoted) and not ps.has_tool_markup("Done.</arg_value>")
    assert ps.is_empty_agent_text("<tool_call>\n</tool_call>")


def bridge_text(server):
    updates = [m["params"]["update"] for m in server.sent if m.get("method") == "session/update"]
    return "".join(u["content"]["text"] for u in updates if "content" in u)


def test_malformed_tool_call_is_retried_and_then_answered(tmp_path, monkeypatch):
    server = make_bridge(tmp_path, monkeypatch)
    seen, replies = [], [reply(LEAKED), reply("It prints a number.")]

    def fake(_p, _m, messages, *_a, **_k):
        seen.append(messages[-1]["content"])
        return replies.pop(0)

    monkeypatch.setattr(bridge, "call_provider_messages", fake)
    server.handle_prompt("What does main.py do?")
    assert "malformed" in seen[1]
    assert "<" not in bridge_text(server) and "It prints a number." in bridge_text(server)


def test_repeated_malformed_tool_calls_hand_off(tmp_path, monkeypatch):
    server = make_bridge(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(bridge, "call_provider_messages", lambda *_a, **_k: calls.append(1) or reply(LEAKED))
    text = server.handle_prompt("What does main.py do?")
    assert len(calls) == 3
    assert server.last_call_meta["error_category"] == "malformed_tool_call"
    assert orchestrator.classify_agent_response(bridge_text(server), "end_turn")[0] != "complete"
    assert text.endswith("ORCHESTRATOR_STATUS: HANDOFF") and "<tool_call>" not in bridge_text(server)


@pytest.mark.parametrize("call", [
    "<tool_call>read_file\n<arg_key>path</arg_key>\n<arg_value>main.py</arg_value>\n</tool_call>",
    '<tool_call>{"name": "read_file", "arguments": {"path": "main.py"}}</tool_call>',
])
def test_well_formed_tagged_tool_calls_are_run(call):
    assert bridge.extract_tool_requests(call) == [{"tool": "read_file", "path": "main.py"}]


def test_working_fallback_is_used_for_the_rest_of_the_turn(monkeypatch):
    asked, dead, down = [], "nvidia/nemotron-3-ultra-550b-a55b:free", []

    def fake(_url, model, *_a, **_k):
        asked.append(model)
        if model == dead or down:
            return bridge.ProviderCallResult(
                status_code=404, error_category="model_not_found", error_summary="404", model=model
            )
        return bridge.ProviderCallResult(text="ok", status_code=200, finish_reason="stop", model=model)

    monkeypatch.setattr(bridge, "call_openai_compatible", fake)
    ask = lambda: bridge.call_provider_messages(  # noqa: E731
        "openrouter", dead, [{"role": "user", "content": "x"}], {"OPENROUTER_API_KEY": "k"}
    )
    for _ in range(3):
        assert ask().ok
    assert asked == [dead, "openrouter/free", "openrouter/free", "openrouter/free"]
    assert bridge.active_model("openrouter", dead) == "openrouter/free"
    down.append(1)
    assert not ask().ok
    assert bridge.active_model("openrouter", dead) == dead


# ---------------------------------------------------------------- small edits, staged state, limits, drafts


def patch(path, *pairs):
    blocks = "\n".join(f"<<<<<<< SEARCH\n{a}\n=======\n{b}\n>>>>>>> REPLACE" for a, b in pairs)
    return f"### FILE: {path}\n```python\n{blocks}\n```"


def scripted_bridge(tmp_path, monkeypatch, *replies):
    """A staged-review bridge that answers with ``replies`` and records what the model was sent."""
    monkeypatch.setenv("ORCHESTRATOR_STAGED_REVIEW", "1")
    server, queue, server.calls = make_bridge(tmp_path, monkeypatch), list(replies), []

    def fake(_p, _m, messages, *_a, **_k):
        server.calls.append([dict(m) for m in messages])
        return queue.pop(0)

    monkeypatch.setattr(bridge, "call_provider_messages", fake)
    return server


TWO_LINES = "alpha = 1\nbeta = 2\n"


def test_edits_build_on_staged_content_and_step_two_sees_it(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text(TWO_LINES * 5, encoding="utf-8")
    (tmp_path / "b.py").write_text("gamma = 3\n", encoding="utf-8")
    server = scripted_bridge(
        tmp_path, monkeypatch,
        reply(patch("a.py", ("alpha = 1", "alpha = 10")) + "\n@@READ: a.py@@"),
        reply(patch("a.py", ("alpha = 10\nbeta = 2", "alpha = 10\nbeta = 20")) + "\n" + patch("b.py", ("gamma = 3", "gamma = 30"))),
    )
    text = server.handle_prompt("Fix a.py and b.py")
    follow_up = server.calls[1][-1]["content"]
    assert "alpha = 10" in follow_up and "Do not send them again" in follow_up
    assert "older copy removed" in server.calls[1][1]["content"]
    staged = server.staged[str(tmp_path / "a.py")].replace("\r\n", "\n")
    assert staged.startswith("alpha = 10\nbeta = 20\n")
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == TWO_LINES * 5
    assert text.endswith("COMPLETE") and "Python syntax check passed" in text


def test_reading_back_a_finished_edit_ends_the_task(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text(TWO_LINES, encoding="utf-8")
    server = scripted_bridge(tmp_path, monkeypatch, reply(patch("a.py", ("alpha = 1", "alpha = 10")) + "\n@@READ: a.py@@"))
    assert server.handle_prompt("Fix a.py").endswith("COMPLETE") and len(server.calls) == 1


def test_named_files_are_sent_once(tmp_path, monkeypatch):
    body = "value = 1  # something unique in here, longer than forty characters\n"
    (tmp_path / "a.py").write_text(body, encoding="utf-8")
    server = scripted_bridge(tmp_path, monkeypatch, reply("@@READ: a.py@@\n@@READ: a.py@@"), reply(patch("a.py", ("value = 1", "value = 2"))))
    server.handle_prompt("Fix a.py")
    assert sum(m["content"].count("something unique") for m in server.calls[1]) == 1


@pytest.mark.parametrize("bad", [
    patch("a.py", ("missing = 1", "missing = 2")),
    "### FILE: a.py\n```diff\n@@ -1 +1 @@\n-alpha = 1\n+alpha = 10\n```",
])
def test_an_edit_that_does_not_apply_is_sent_back_and_never_reported_as_staged(tmp_path, monkeypatch, bad):
    (tmp_path / "a.py").write_text(TWO_LINES, encoding="utf-8")
    server = scripted_bridge(tmp_path, monkeypatch, reply(bad), reply(bad), reply(bad))
    text = server.handle_prompt("Fix a.py")
    assert "NOT changed" in server.calls[1][-1]["content"] and server.staged == {}
    assert text.endswith("HANDOFF") and "stage_file" not in json.dumps(server.sent)


def test_staged_python_is_really_checked(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text(TWO_LINES, encoding="utf-8")
    server = scripted_bridge(
        tmp_path, monkeypatch, reply(patch("a.py", ("alpha = 1", "alpha = (1"))), reply(patch("a.py", ("alpha = 1", "alpha = (1)"))),
    )
    assert server.handle_prompt("Fix a.py").endswith("COMPLETE")
    told = server.calls[1][-1]["content"]
    assert "breaks the file" in told and "1: alpha = (1" in told
    assert server.staged[str(tmp_path / "a.py")].startswith("alpha = (1)")
    assert "was never closed" not in json.dumps([m for m in server.sent if "stage_file" in json.dumps(m)])


def test_an_edit_that_leaves_a_variable_undefined_is_not_kept():
    """Seen from Cloudflare: "records = [...]" became "records.append(...)" and the file still compiled."""
    old = "import os\nLIMIT = 3\n\ndef f(rows):\n    records = [rows]\n    return [os.path.join(x) for x in records][:LIMIT]\n"
    assert bridge.python_problem(old, old) == ""
    assert "'records' is used at line 5" in bridge.python_problem(old.replace("records = [rows]", "records.append(rows)"), old)
    fine = old + "\nclass A:\n    y = 1\n    def g(self):\n        global Z\n        Z = [q for q in (1, 2)]\n        return super().g(), Z, __class__\n"
    assert bridge.python_problem(fine, old) == ""
    # A problem that was there before the edit is not blamed on the edit.
    assert bridge.python_problem("def f():\n    return ghost + 1\n", "def f():\n    return ghost\n") == ""


def test_search_and_replace_in_separate_fences_are_found():
    text = (
        "### FILE: a.py\n```python\n<<<<<<< SEARCH\na = 1\n```\n\n<<<<<<< REPLACE\na = 2\n```\n\n"
        "### FILE: b.py\n```python\n<<<<<<< SEARCH\nb = 1\n```\n\n<<<<<<< REPLACE\nb = 2\n```\n"
    )
    found = dict(bridge.extract_search_blocks(text))
    assert bridge.patch_text("a = 1\n", found["a.py"]) == "a = 2\n" and bridge.patch_text("b = 1\n", found["b.py"]) == "b = 2\n"


def test_staged_edits_keep_windows_line_ends_and_bom(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_bytes(b"\xef\xbb\xbfalpha = 1\r\nbeta = 2\r\n")
    server = scripted_bridge(tmp_path, monkeypatch, reply(patch("a.py", ("beta = 2", "beta = 20"))))
    server.handle_prompt("Fix a.py")
    assert server.staged[str(tmp_path / "a.py")] == "\ufeffalpha = 1\r\nbeta = 20\r\n"


def test_next_agent_starts_from_the_staged_overlay(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text(TWO_LINES, encoding="utf-8")
    overlay = tmp_path / "overlay.json"
    overlay.write_text(json.dumps({str(tmp_path / "a.py"): "alpha = 10\nbeta = 2\n"}), encoding="utf-8")
    monkeypatch.setenv("ORCHESTRATOR_STAGED_OVERLAY", str(overlay))
    server = scripted_bridge(tmp_path, monkeypatch, reply(patch("a.py", ("beta = 2", "beta = 20"))))
    server.handle_prompt("Fix a.py")
    assert server.staged[str(tmp_path / "a.py")] == "alpha = 10\nbeta = 20\n"


def test_permission_question_gets_an_answer(tmp_path, monkeypatch):
    server = scripted_bridge(
        tmp_path, monkeypatch, reply("I need permission to read the file `a.py` in order to apply the fixes."), reply(patch("a.py", ("x", "y")))
    )
    server.handle_prompt("Fix the bug")
    assert "already have permission" in server.calls[1][-1]["content"]


def test_a_copied_function_is_stopped_early_once(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text(TWO_LINES, encoding="utf-8")
    oversized = bridge.ProviderCallResult(error_category="oversized_edit", error_summary="one SEARCH block passed 80 lines")
    server = scripted_bridge(tmp_path, monkeypatch, oversized, reply(patch("a.py", ("alpha = 1", "alpha = 10"))))
    assert server.handle_prompt("Fix a.py").endswith("COMPLETE")
    assert "only the lines that change" in server.calls[1][-1]["content"]

    call = ps.CallTelemetry("groq", "m", [])
    long_block = "<<<<<<< SEARCH\n" + "line\n" * 90
    call.on_delta(long_block)  # allowed when the guard is off
    with ps.small_edits_only():
        call = ps.CallTelemetry("groq", "m", [])
        call.on_delta("<<<<<<< SEARCH\nline\n=======\n" + "line\n" * 90)
        with pytest.raises(ps.OversizedEditError):
            call.on_delta(long_block)


def test_groq_request_over_the_minute_limit_is_not_sent(monkeypatch):
    monkeypatch.setattr(bridge, "_call_groq", lambda *_a: reply("ok", usage={"prompt_tokens": 5000, "completion_tokens": 155}))
    big, small = [{"role": "user", "content": "x" * 30000}], [{"role": "user", "content": "x" * 9000}]
    assert bridge.call_groq("m", big, "k").error_category == "request_too_large"
    assert bridge.call_groq("m", small, "k").ok
    assert "5155 were just used" in bridge.call_groq("m", small, "k").error_summary


def test_task_that_cannot_fit_skips_groq_only(tmp_path):
    (tmp_path / "big.py").write_text("x = 1\n" * 5000, encoding="utf-8")
    groq = {"type": "cline_cli", "args": ["--provider", "groq", "--model", "openai/gpt-oss-120b"]}
    gemini = {"type": "cline_cli", "args": ["--provider", "gemini", "--model", "gemini-3.5-flash-lite"]}
    state = {"original_task": "Fix big.py"}
    assert "8000 a minute" in orchestrator.exceeds_token_limit(groq, state, tmp_path, {})
    assert orchestrator.exceeds_token_limit(gemini, state, tmp_path, {}) == ""
    assert orchestrator.exceeds_token_limit(groq, {"original_task": "Say hello"}, tmp_path, {}) == ""


@pytest.mark.parametrize("failures,hours_ago,first", [
    (4, 1, "cline-gemini-flash"), (5, 1, "cline-free-router"), (46, 5, "cline-free-router"), (46, 7, "cline-gemini-flash"),
])
def test_a_route_that_keeps_failing_is_tried_after_the_others_for_a_while(monkeypatch, failures, hours_ago, first):
    last = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
    monkeypatch.setattr(orchestrator.orchestrator_runtime, "performance_summary", lambda _d: {"routes": [
        {"route": "gemini / gemini-3.5-flash-lite", "consecutive_failures": failures, "last_attempt_at": last, "success_rate": 0.1},
    ]})
    agents = [
        {"name": "cline-free-router", "type": "cline_cli", "args": ["--provider", "openrouter", "--model", "openrouter/free"]},
        {"name": "cline-gemini-flash", "type": "cline_cli", "args": ["--provider", "gemini", "--model", "gemini-3.5-flash-lite"]},
        {"name": "cline-ollama-vega", "type": "cline_cli", "args": ["--provider", "ollama", "--model", "vega:latest"]},
    ]
    names = [a["name"] for a in orchestrator.sort_agents_for_intent(agents, "code_generation")]
    assert names[0] == first and names[-1] == "cline-ollama-vega"


def test_a_finished_step_becomes_a_draft(tmp_path):
    client = orchestrator.ACPProcess([sys.executable], tmp_path)
    client.text_chunks.append("I will look first.")
    client._forward_telemetry({"type": "answer_reset"})
    client.text_chunks.append("Done.")
    assert client.drafts == ["I will look first."] and client.text_chunks == ["Done."]


@pytest.mark.parametrize("provider,model,key", [
    ("openrouter", "openrouter/free", "reasoning"),
    ("nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b", "reasoning_budget"),
    ("cloudflare", "@cf/zai-org/glm-4.7-flash", "chat_template_kwargs"),
])
def test_thinking_is_limited_and_output_has_room(provider, model, key):
    options = bridge._request_options(provider, model)
    assert key in options and options["max_tokens"] >= 8192


def test_edits_with_text_around_the_fences_are_found():
    """Seen from Cloudflare: a sentence between the header and the fence, and one fence per edit."""
    fence = "```python\n<<<<<<< SEARCH\n{}\n=======\n{}\n>>>>>>> REPLACE\n```\n"
    text = (
        "### FILE: a.py\n\nFirst, the parsing:\n\n" + fence.format("a = 1", "a = 2") + "\nThen the totals:\n\n"
        + fence.format("b = 1", "b = 2") + "\n### FILE: pkg/b.py\n\n" + fence.format("c = 1", "c = 2")
    )
    found = bridge.extract_search_blocks(text)
    assert [path for path, _ in found] == ["a.py", "pkg/b.py"]
    assert found[0][1].count("<<<<<<< SEARCH") == 2
    assert "First" not in found[0][1] and bridge.patch_text("a = 1\nb = 1\n", found[0][1]) == "a = 2\nb = 2\n"


def test_an_endless_repeating_answer_is_stopped():
    call = ps.CallTelemetry("nvidia", "m", [])
    for i in range(300):
        call.on_delta(f"row {i}: a normal table with different values in it\n")
    with pytest.raises(ps.RepeatedOutputError):
        for _ in range(100):
            call.on_delta("@@LIST: api@@\n@@LIST: scraper@@\n@@LIST: tests@@\n@@LIST: .github/workflows@@\n")


def test_a_long_part_can_be_named_by_its_first_and_last_lines():
    old = "def a():\n    x = 1\n    y = 2\n    return x + y\n\ndef b():\n    return 1\n"
    edit = "<<<<<<< SEARCH\ndef a():\n...\n    return x + y\n=======\ndef a():\n    return 3\n>>>>>>> REPLACE"
    assert bridge.patch_text(old, edit) == "def a():\n    return 3\n\ndef b():\n    return 1\n"
    with pytest.raises(ValueError, match="found 2 times"):
        bridge.patch_text(old + "\n    return x + y\n", edit)
    with pytest.raises(ValueError, match="all its new lines"):
        bridge.patch_text(old, edit.replace("    return 3", "    ...\n    return 3"))
    stub = "def a():\n    ...\n    # end\n"
    assert bridge.patch_text(stub, "<<<<<<< SEARCH\n    ...\n    # end\n=======\n    pass\n>>>>>>> REPLACE") == "def a():\n    pass\n"


def test_a_long_answer_is_parsed_quickly():
    code = "\n".join(f"        value_{i} = compute(row[{i}]) if len(row) > {i} else ''" for i in range(400))
    text = f"### FILE: a.py\n```python\n<<<<<<< SEARCH\n{code}\n=======\n{code}\n>>>>>>> REPLACE\n```\n" * 5
    started = time.monotonic()
    assert len(bridge.extract_search_blocks(text)) == 1
    bridge.extract_search_blocks(text.replace("=======", "```\n\n<<<<<<< REPLACE").replace(">>>>>>> REPLACE\n", ""))
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("staged", ["0", "1"])
def test_a_fragment_does_not_replace_a_whole_file(tmp_path, monkeypatch, staged):
    """Seen from OpenRouter: one function under the file header, with no SEARCH/REPLACE."""
    monkeypatch.setenv("ORCHESTRATOR_STAGED_REVIEW", staged)
    whole = "".join(f"value_{i} = {i}\n" for i in range(90))
    (tmp_path / "a.py").write_text(whole, encoding="utf-8")
    edits = bridge.extract_and_apply_edits("### FILE: a.py\n```python\ndef f():\n    return 1\n```", tmp_path)
    assert [e["status"] for e in edits] == ["error"] and "only a part" in edits[0]["error"]
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == whole
