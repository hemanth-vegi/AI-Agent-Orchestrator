"""Regressions from a run that failed after seven minutes: size estimate, time limits, loops and relays. All offline."""
from __future__ import annotations

import io
import json
import subprocess
import urllib.request

import pytest

import acp_provider_bridge as bridge
import ollama_coding_agent
import orchestrator
import provider_streaming as ps
from tests.test_post_edit_tests import BROKEN, GOOD, project, run_orchestrator, tree  # noqa: F401

GROQ = {"type": "cline_cli", "args": ["--provider", "groq", "--model", "openai/gpt-oss-120b"]}
TASK = (
    "Fix pyproject.toml, then run `.\\.venv\\Scripts\\ruff.exe check .` and `.venv/Scripts/python.exe -m pytest`. "
    "The data is in data/codes.db and tools/helper.exe reads it."
)


# ---------------------------------------------------------------- 1. size estimate


@pytest.fixture
def heavy_repo(tmp_path):
    for name, size in ((".venv/Scripts/ruff.exe", 27_000_000), (".venv/Scripts/python.exe", 270_000),
                       ("data/codes.db", 9_000_000), ("tools/helper.exe", 3_000_000)):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            handle.write(b"MZ\0\0")
            handle.truncate(size)
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
    return tmp_path


def test_programs_databases_and_packages_are_not_part_of_the_estimate(heavy_repo):
    assert bridge.named_workspace_files(TASK, heavy_repo) == ["pyproject.toml"]
    state = {"original_task": TASK, "handoff_checkpoint": {"files_read": [str(heavy_repo / "data/codes.db")]}}
    assert orchestrator.exceeds_token_limit(GROQ, state, heavy_repo, {}) == ""
    assert bridge.request_chars("groq", TASK, heavy_repo, {}) < 12_000


def test_files_without_an_extension_are_recognised(tmp_path):
    (tmp_path / "docker").mkdir()
    for name in ("Dockerfile", "docker/Dockerfile", "Makefile"):
        (tmp_path / name).write_text("x\n")
    task = "Add labels to `Dockerfile`, docker/Dockerfile and the Makefile. Dockerfiles matter."
    assert bridge.named_workspace_files(task, tmp_path) == ["Dockerfile", "docker/Dockerfile", "Makefile"]


def test_the_estimate_matches_the_request_that_is_sent(heavy_repo, monkeypatch):
    monkeypatch.setenv("ORCHESTRATOR_STAGED_REVIEW", "1")
    monkeypatch.setattr(bridge.ACPBridgeServer, "send_json", lambda *_a: None)
    sent = []

    def answer(_provider, _model, messages, *_a, **_k):
        sent.append(sum(len(m["content"]) for m in messages))
        return bridge.ProviderCallResult(text="Nothing to change.")

    monkeypatch.setattr(bridge, "call_provider_messages", answer)
    server = bridge.ACPBridgeServer("groq", "m", auto_approve=True)
    server.cwd = heavy_repo
    server.handle_prompt(TASK)
    assert abs(bridge.request_chars("groq", TASK, heavy_repo, {}) - sent[0]) < 500


def test_the_text_sent_to_the_agent_counts(tmp_path):
    state = {"original_task": "Say hello"}
    assert orchestrator.exceeds_token_limit(GROQ, state, tmp_path, {}, "short prompt") == ""
    assert "8000 a minute" in orchestrator.exceeds_token_limit(GROQ, state, tmp_path, {}, "x" * 40_000)


def test_a_binary_file_is_never_sent_as_text(heavy_repo):
    ok, message = ollama_coding_agent.safe_read_file(heavy_repo / ".venv/Scripts/python.exe")
    assert not ok and "Not a text file" in message


# ---------------------------------------------------------------- 2. time limits


def _gemini(monkeypatch, timeout, first_seconds):
    """Call Gemini with a clock where the first model stays silent; return the read timeouts used."""
    clock, used = [1000.0], []
    monkeypatch.setattr(bridge.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bridge, "resolve_gemini_model", lambda *_a: ("gemini-3.5-flash-lite", True))
    monkeypatch.setattr(bridge, "_gemini_model_candidates", lambda *_a, **_k: (["gemini-4-hydrogen"], True))

    def once(model, _messages, _key, limit, _verified):
        used.append(limit)
        clock[0] += min(limit, first_seconds)
        return bridge.ProviderCallResult(error_category="timeout", error_summary="slow", model=model)

    monkeypatch.setattr(bridge, "_call_gemini_once", once)
    bridge.call_gemini("gemini-3.5-flash-lite", "x", "k", timeout=timeout)
    return used


def test_gemini_edit_turns_get_longer_than_questions(monkeypatch):
    assert _gemini(monkeypatch, bridge.ASK_IDLE_SECONDS, 20) == [30, 25]  # the 25 seconds from the failed run
    assert _gemini(monkeypatch, bridge.EDIT_IDLE_SECONDS, 100) == [100, 60]


def test_gemini_fallback_stays_inside_the_turn(monkeypatch):
    monkeypatch.setattr(ps, "seconds_left", lambda: 120.0)
    assert _gemini(monkeypatch, 100, 100) == [100, 20]


@pytest.mark.parametrize("task, read_only, expected", [
    ("Fix a.py", False, bridge.EDIT_IDLE_SECONDS), ("Fix a.py", True, bridge.ASK_IDLE_SECONDS),
    ("What does a.py do?", False, bridge.ASK_IDLE_SECONDS),
])
def test_only_edit_turns_use_the_long_limit(tmp_path, monkeypatch, task, read_only, expected):
    monkeypatch.setattr(bridge.ACPBridgeServer, "send_json", lambda *_a: None)
    limits = []

    def answer(*_a, timeout, **_k):
        limits.append(timeout)
        return bridge.ProviderCallResult(text="Done.")

    monkeypatch.setattr(bridge, "call_provider_messages", answer)
    server = bridge.ACPBridgeServer("gemini", "m", auto_approve=True, read_only=read_only)
    server.cwd = tmp_path
    server.handle_prompt(task)
    assert limits[0] == expected


def test_a_stream_may_start_late_in_an_edit_turn(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(ps, "_clock", lambda: clock[0])

    class Late(io.BytesIO):
        status = 200

        def readline(self, *args):
            clock[0] = max(clock[0], 95.0)
            return super().readline(*args)

    body = b'data: {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}\n\n'
    monkeypatch.setattr(bridge, "_urlopen_with_timeouts", lambda *_a, **_k: Late(body))
    for read_timeout, category in ((bridge.EDIT_IDLE_SECONDS, None), (bridge.ASK_IDLE_SECONDS, "timeout")):
        clock[0] = 0.0
        _, _, error = bridge._http_post_json(
            "nvidia", "m", urllib.request.Request("https://example.invalid", data=b"{}"),
            read_timeout=read_timeout, reader=ps.read_openai_stream,
        )
        assert (error.error_category if error else None) == category


# ---------------------------------------------------------------- 4. loops

WORKFLOW = "name: ci\non: [push]\njobs:\n" + "".join(
    f"""  {job}:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
          cache: pip
      - run: python -m pip install -r requirements-dev.txt
      - run: {command}
""" for job, command in [("lint", "ruff check ."), ("format", "ruff format --check ."), ("test", "pytest -v"),
                         ("types", "mypy ."), ("audit", "pip-audit"), ("docs", "mkdocs build"), ("pkg", "python -m build")])
DOCKERFILE = "FROM python:3.11-slim AS runtime\n" + "".join(
    f'LABEL org.opencontainers.image.{key}="https://github.com/example/medcode-pipeline"\n'
    for key in ("source", "url", "documentation", "vendor", "title", "version", "revision", "created")
) + "COPY --from=builder /opt/venv /opt/venv\n" * 8
TOML = "[tool.ruff.lint.per-file-ignores]\n" + "".join(f'"tests/test_{i}.py" = ["S101", "S108"]\n' for i in range(60))
TABLE = "<tr>\n" + '  <td class="cell empty" data-value=""></td>\n' * 40 + "</tr>\n"
EDITS = "".join(
    f"<<<<<<< SEARCH\n    conn.execute(f\"DELETE FROM {{t{i}}}\")\n=======\n"
    f"    conn.execute(f\"DELETE FROM {{t{i}}}\")  # noqa: S608\n>>>>>>> REPLACE\n" for i in range(40))
TOOL_CALLS = "".join(
    '<tool_call><function=read_file><parameter=path>scraper/%s.py</parameter></function></tool_call>\n' % name
    for name in ("db", "config", "harvester", "quality", "scrubber", "hcpcs_bulk", "cdc_fy2027")) + "".join(
    f"### FILE: {name}\n@@READ: {name}@@\n" for name in ("Dockerfile", "main.py", "pytest.ini", "README.md", "api/app.py"))


def stream(text, size=7):
    call = ps.CallTelemetry("nvidia", "m", [])
    for i in range(0, len(text), size):
        call.on_delta(text[i:i + size])


@pytest.mark.parametrize("name, body", [
    ("ci.yml", WORKFLOW), ("Dockerfile", DOCKERFILE), ("pyproject.toml", TOML), ("page.html", TABLE), ("db.py", EDITS),
])
def test_repetitive_files_are_not_loops(name, body):
    stream(f"### FILE: {name}\n```\n{body}```\n")


def test_a_whole_multi_file_answer_with_tool_calls_is_not_a_loop():
    files = {"ci.yml": WORKFLOW, "Dockerfile": DOCKERFILE, "pyproject.toml": TOML, "db.py": EDITS}
    stream(TOOL_CALLS + "".join(f"### FILE: {n}\n```\n{b}```\n" for n, b in files.items()) + TOOL_CALLS)


GOOD_EDIT = "### FILE: pyproject.toml\n```toml\n<<<<<<< SEARCH\nselect = [\"E\"]\n=======\n[tool.ruff.lint]\nselect = [\"E\"]\n>>>>>>> REPLACE\n```\n"
# What NVIDIA and OpenRouter wrote after their edits when the failed run was repeated.
NAMES = ["Dockerfile", "main.py", "requirements.txt", "pytest.ini", ".gitignore", "README.md", "docker-compose.yml"]
LISTING_LOOP = "".join(f"### FILE: {n}\n@@READ: {n}@@\n" for n in NAMES)
SENTENCES = ["Let me read the Dockerfile.", "Reading Dockerfile.", "I'll read the Dockerfile now.", "I need the content."]


@pytest.mark.parametrize("loop", [
    [LISTING_LOOP] * 60,
    [f"{SENTENCES[(i * i + i // 3) % 4]}\n\n@@READ: Dockerfile@@\n\n" for i in range(200)],
    ["I will now check the remaining files again.\n"] * 200,
    [f"{SENTENCES[(i * i + i // 3) % 4]}\n`.venv/Scripts/python.exe -m pip install -r requirements-dev.txt --quiet`\n\n"
     for i in range(200)],
], ids=["same list", "same request, other words", "same sentence", "same command, other words"])
def test_real_loops_stop_and_keep_the_edits_before_them(loop):
    with pytest.raises(ps.RepeatedOutputError) as stopped:
        stream(GOOD_EDIT + "".join(loop))
    kept = stopped.value.answer
    assert kept.startswith(GOOD_EDIT) and len(kept) < len(GOOD_EDIT) + 2 * len(LISTING_LOOP)


def test_an_endless_loop_inside_a_code_block_is_stopped():
    with pytest.raises(ps.RepeatedOutputError):
        stream("### FILE: a.py\n```python\n" + "    value = compute(value)  # step\n" * 1000)


def test_edits_before_a_loop_are_applied(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[tool.ruff]\nselect = ["E"]\n')
    monkeypatch.setenv("ORCHESTRATOR_STAGED_REVIEW", "1")
    monkeypatch.setattr(bridge.ACPBridgeServer, "send_json", lambda *_a: None)
    looped = bridge.ProviderCallResult(
        text=GOOD_EDIT, error_category="repeated_output", error_summary="Nvidia request stopped: it kept repeating the same text")
    answers = [looped, bridge.ProviderCallResult(text="All edits are done.")]
    monkeypatch.setattr(bridge, "call_provider_messages", lambda *_a, **_k: answers.pop(0) if len(answers) > 1 else answers[0])
    server = bridge.ACPBridgeServer("nvidia", "m", auto_approve=True)
    server.cwd = tmp_path
    text = server.handle_prompt("Fix pyproject.toml")
    assert "[tool.ruff.lint]" in next(iter(server.staged.values()))
    assert "PROVIDER_ERROR" not in text and server.last_call_meta["error_category"] is None


def test_files_that_were_only_claimed_as_changed_are_named(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[tool.ruff]\nselect = ["E"]\n')
    (tmp_path / "Dockerfile").write_text("FROM python\n")
    monkeypatch.setenv("ORCHESTRATOR_STAGED_REVIEW", "1")
    monkeypatch.setattr(bridge.ACPBridgeServer, "send_json", lambda *_a: None)
    answers = [GOOD_EDIT, "I updated pyproject.toml and Dockerfile."]
    monkeypatch.setattr(bridge, "call_provider_messages", lambda *_a, **_k: bridge.ProviderCallResult(
        text=answers.pop(0) if len(answers) > 1 else answers[0]))
    server = bridge.ACPBridgeServer("gemini", "m", auto_approve=True)
    server.cwd = tmp_path
    text = server.handle_prompt("Fix pyproject.toml and Dockerfile")
    assert "Named in the task but not changed: Dockerfile." in text


def test_a_second_loop_ends_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge.ACPBridgeServer, "send_json", lambda *_a: None)
    looped = bridge.ProviderCallResult(text="@@LIST: .@@\n", error_category="repeated_output", error_summary="loop")
    calls = []
    monkeypatch.setattr(bridge, "call_provider_messages", lambda *_a, **_k: calls.append(1) or looped)
    server = bridge.ACPBridgeServer("nvidia", "m", auto_approve=True)
    server.cwd = tmp_path
    assert "category=repeated_output" in server.handle_prompt("Fix the project") and len(calls) == 2


# ---------------------------------------------------------------- 3 and 5. relays after edits

# Each prompt takes the next step of its script: files to write in its own folder, a message and a result.
AGENT = r'''
import json, sys
from pathlib import Path
script, log = Path(sys.argv[2]), Path(sys.argv[3])
def send(value): print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg: continue
    result = {"sessionId": "s"}
    if msg["method"] == "session/prompt":
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps([log.stem, msg["params"]["prompt"][0]["text"]]) + "\n")
        steps = json.loads(script.read_text())
        script.write_text(json.dumps(steps[1:]))
        for name, text in steps[0].get("write", {}).items(): Path(name).write_bytes(text.encode())
        send({"method": "session/update", "params": {"sessionId": "s", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": steps[0]["say"]}}}})
        result = {"stopReason": "end_turn", **steps[0].get("result", {})}
    send({"id": msg["id"], "result": result})
'''
ROUTES = [("gemini", "gemini-3.5-flash-lite"), ("cloudflare", "@cf/zai-org/glm-4.7-flash"),
          ("openrouter", "openrouter/free"), ("cohere", "north-mini-code-1-0")]
LOCAL = {"name": "local", "label": "Local 3B", "type": "cline_cli", "enabled": True, "zero_cost_only": True,
         "local_only": True, "provider": "ollama", "model": "vega:latest", "command": "node",
         "args": ["cline", "--json", "--provider", "ollama", "--model", "vega:latest"], "timeout_seconds": 20}
NO_SHELL = "Edited calc.py. Could not run ruff because shell commands are unavailable.\n\nORCHESTRATOR_STATUS: HANDOFF"
LOOPED = {"errorCategory": "repeated_output", "errorSummary": "it kept repeating the same text"}


def run_agents(project, *scripts):  # noqa: F811
    return run_orchestrator(project, *scripts, agent_source=AGENT, routes=ROUTES, extra=[LOCAL])


def outcomes(state):
    return [(a["agent"], a["outcome"]) for a in state["attempts"]]


def test_staged_edits_are_the_result_when_only_commands_are_missing(project):  # noqa: F811
    before = tree(project)
    done, state, events, text, prompts, _ = run_agents(
        project, [{"write": {"calc.py": GOOD}, "say": NO_SHELL}], [{"write": {"calc.py": BROKEN}, "say": "Mine"}])
    assert done.returncode == 0 and outcomes(state) == [("mock-1", "complete")], done.stdout + done.stderr
    assert len(prompts) == 1 and not any(e.get("type") == "failover_event" for e in events)
    assert "Tests passed: 1 passed" in text and "has not been run" in text
    assert [e["content"] for e in events if e.get("type") == "stage_file"] == [GOOD]
    assert "No Git workspace changes" not in json.dumps(state) and tree(project) == before


def test_accepted_edits_still_have_to_pass_the_tests(project):  # noqa: F811
    done, state, _, _, prompts, _ = run_agents(
        project, [{"write": {"calc.py": BROKEN}, "say": NO_SHELL}, {"write": {"calc.py": GOOD}, "say": NO_SHELL}])
    assert done.returncode == 0 and "[TESTS MUST PASS]" in prompts[1][1], done.stdout + done.stderr
    assert outcomes(state) == [("mock-1", "handoff"), ("mock-1", "complete")]


def test_a_relay_describes_the_staged_edits_and_keeps_them(project):  # noqa: F811
    done, state, _, _, prompts, _ = run_agents(
        project, [{"write": {"calc.py": GOOD}, "say": "Half", "result": LOOPED}],
        [{"say": "Checked the edits, nothing is missing in calc.py now.\n\nORCHESTRATOR_STATUS: COMPLETE"}])
    assert done.returncode == 0, done.stdout + done.stderr
    assert "1 file(s) staged for review" in state["attempts"][0]["error"]
    assert "No Git workspace changes" not in prompts[1][1] and GOOD.strip() in prompts[1][1]


def test_a_run_with_edits_stops_before_the_local_model(project):  # noqa: F811
    stuck = [{"write": {"calc.py": GOOD}, "say": "Half", "result": LOOPED}]
    done, state, events, text, prompts, _ = run_agents(project, stuck)
    assert done.returncode == 2 and state["status"] == "needs_user", done.stdout + done.stderr
    assert outcomes(state) == [("mock-1", "handoff"), ("local", "skipped_not_suitable")] and len(prompts) == 1
    assert "Not finished" in text and "`calc.py`" in text and "it kept repeating the same text" in text and "Next:" in text
    assert any(e.get("type") == "stage_file" for e in events)


def test_at_most_two_agents_continue_after_edits(project):  # noqa: F811
    stuck = [{"write": {"calc.py": GOOD}, "say": "Half", "result": LOOPED}]
    done, state, _, text, prompts, _ = run_agents(project, stuck, stuck, stuck, stuck)
    assert len(prompts) == 3 and done.returncode == 2 and "Not finished" in text, done.stdout + done.stderr


def test_a_large_task_does_not_go_to_the_local_model(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name in ("a.toml", "b.yml", "c.yml", "d.txt"):
        (tmp_path / name).write_text("x\n")
    (tmp_path / "big.py").write_text("x = 1\n" * 3000)
    for task, reason in (("Fix a.toml, b.yml, c.yml and d.txt", "4 files"), ("Fix big.py", "characters"), ("Fix a.toml", "")):
        found = orchestrator.too_big_for_local({"original_task": task}, tmp_path, {})
        assert (reason in found) if reason else not found
