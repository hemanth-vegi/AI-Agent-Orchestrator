import io
import json
from types import SimpleNamespace

import pytest

import acp_provider_bridge


class _FakeResponse:
    def __init__(self, value):
        self.payload = json.dumps(value).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return self.payload


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("hello", "hello"),
        ([{"type": "text", "text": "hello"}, {"type": "output_text", "text": " world"}], "hello world"),
    ],
)
def test_openai_compatible_response_maps_message_content(monkeypatch, content, expected):
    monkeypatch.setattr(
        acp_provider_bridge,
        "authorize_model_request",
        lambda *_args: SimpleNamespace(eligible=True),
    )
    monkeypatch.setattr(
        acp_provider_bridge.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: _FakeResponse({"choices": [{"message": {"content": content}}]}),
    )

    result = acp_provider_bridge.call_openai_compatible(
        "https://provider.invalid/chat/completions",
        "test-model",
        [{"role": "user", "content": "hello"}],
        "not-a-real-key",
        provider="openrouter",
    )

    assert result.text == expected
    assert result.status_code == 200
    assert result.error_category is None


def test_provider_failure_is_emitted_as_acp_assistant_text(monkeypatch, tmp_path):
    server = acp_provider_bridge.ACPBridgeServer("openrouter", "test-model")
    monkeypatch.setattr(
        acp_provider_bridge,
        "call_provider_messages",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("Provider returned empty content")),
    )
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"prompt": [{"type": "text", "text": "Create a file named result.py"}]},
        },
    ]
    output = io.StringIO()
    monkeypatch.setattr(acp_provider_bridge.sys, "stdin", io.StringIO("\n".join(map(json.dumps, requests)) + "\n"))
    monkeypatch.setattr(acp_provider_bridge.sys, "stdout", output)

    server.run()
    messages = [json.loads(line) for line in output.getvalue().splitlines()]
    updates = [message for message in messages if message.get("method") == "session/update"]
    result = next(message for message in messages if message.get("id") == 3)

    assert updates
    update_text = updates[0]["params"]["update"]["content"]["text"]
    assert "API request failed: Provider returned empty content" in update_text
    assert "ORCHESTRATOR_STATUS: HANDOFF" in update_text
    assert result["result"]["stopReason"] == "end_turn"


def test_lite_route_recovers_one_unlabelled_fence_for_explicit_target(monkeypatch, tmp_path):
    target = tmp_path / "open_source_test.py"
    prompt = (
        f"[PRIMARY TARGET FILE]: {target}\n"
        "ORIGINAL TASK:\nCreate a new file named open_source_test.py with a hello world function.\n"
        "CURRENT INSTRUCTION FOR THIS AGENT:\n"
        "PROJECT STATE:\n"
    )
    observed_messages = []
    monkeypatch.setattr(
        acp_provider_bridge,
        "call_provider_messages",
        lambda _provider, _model, messages, _env, **_kwargs: (
            observed_messages.append(messages)
            or "```python\ndef hello():\n    return 'Hello, world!'\n```"
        ),
    )
    server = acp_provider_bridge.ACPBridgeServer("openrouter", "test-model")
    server.cwd = tmp_path

    result = server.handle_prompt(prompt)

    assert target.read_text(encoding="utf-8") == "def hello():\n    return 'Hello, world!'\n"
    assert "### FILE: hello.py" in observed_messages[0][0]["content"]
    assert "Never use a standalone, unlabelled code fence" in observed_messages[0][0]["content"]
    assert "Modified `open_source_test.py`" in result
    assert "ORCHESTRATOR_STATUS: COMPLETE" in result


def test_ambiguous_or_chat_prompts_do_not_apply_unlabelled_or_labelled_files(monkeypatch, tmp_path):
    responses = iter([
        "```python\nprint('ambiguous')\n```",
        "```python\nprint('ambiguous')\n```",
        "### FILE: should_not.py\n```python\nprint('chat')\n```",
    ])
    monkeypatch.setattr(
        acp_provider_bridge,
        "call_provider_messages",
        lambda *_args, **_kwargs: next(responses),
    )
    server = acp_provider_bridge.ACPBridgeServer("groq", "test-model")
    server.cwd = tmp_path

    ambiguous = "Create a file named first.py and a file named second.py."
    ambiguous_result = server.handle_prompt(ambiguous)

    assert not (tmp_path / "first.py").exists()
    assert not (tmp_path / "second.py").exists()
    assert "ORCHESTRATOR_STATUS: NEEDS_USER" in ambiguous_result

    server = acp_provider_bridge.ACPBridgeServer("groq", "test-model")
    server.cwd = tmp_path
    chat_result = server.handle_prompt(
        "WORKSPACE SKELETON: create unrelated.py\n"
        "RULES: modify files only when requested\n"
        "ORIGINAL TASK:\nhi\n"
        "CURRENT INSTRUCTION FOR THIS AGENT:\n"
        "PROJECT STATE:\n"
    )

    assert not (tmp_path / "should_not.py").exists()
    assert "ORCHESTRATOR_STATUS: COMPLETE" in chat_result


def test_call_groq_maps_unapproved_model_to_default(monkeypatch):
    observed = {}

    def fake_compat(url, model, messages, api_key, timeout=30, provider=None):
        observed["url"] = url
        observed["model"] = model
        observed["provider"] = provider
        return "groq-response"

    monkeypatch.setattr(acp_provider_bridge, "call_openai_compatible", fake_compat)

    res = acp_provider_bridge.call_groq("qwen/qwen3.8-27b", [{"role": "user", "content": "hi"}], "key123")
    assert res.text == "groq-response"
    assert observed["model"] == "openai/gpt-oss-120b"
    assert observed["provider"] == "groq"
    assert "api.groq.com" in observed["url"]


@pytest.mark.parametrize("blocked_provider", ["requesty", "siliconflow"])
def test_removed_providers_are_blocked_in_bridge(blocked_provider):
    with pytest.raises(RuntimeError, match="unregistered OpenAI-compatible provider"):
        acp_provider_bridge.call_openai_compatible(
            "https://provider.invalid/chat/completions",
            "some-model",
            [{"role": "user", "content": "hi"}],
            "key123",
            provider=blocked_provider,
        )


def test_sanitize_env_value_and_cooldown_fast_skip():
    assert acp_provider_bridge.sanitize_env_value(' "abc-123"\r\n ') == "abc-123"
    assert acp_provider_bridge.sanitize_env_value(" 'xyz-789'\r ") == "xyz-789"
    acp_provider_bridge.clear_provider_cooldowns()
    acp_provider_bridge.set_provider_cooldown("openrouter", 60.0, reason="COOLDOWN", detail="HTTP 429")
    try:
        with pytest.raises(acp_provider_bridge.ProviderCooldownError):
            acp_provider_bridge.call_provider_messages("openrouter", "openrouter/free", [{"role": "user", "content": "hi"}], {"OPENROUTER_API_KEY": "k"})
    finally:
        acp_provider_bridge.clear_provider_cooldowns()


def test_cascade_stage_order_matches_9_tier_spec():
    order = [s["provider"] for s in acp_provider_bridge.CASCADE_STAGES]
    assert order == [
        "gemini",
        "github",
        "groq",
        "cloudflare",
        "nvidia",
        "openrouter",
        "cohere",
        "zai",
        "ollama",
    ]


def test_clean_chat_response_text_strips_markers_and_deduplicates():
    raw = (
        "@@READ: foo.py@@\n"
        "### FILE: app.py\n```python\nprint(1)\n```\n\n"
        "<<<<<<< END\n"
        "### FILE: app.py\n```python\nprint(1)\n```\n"
    )
    cleaned = acp_provider_bridge.clean_chat_response_text(raw)
    assert "@@READ:" not in cleaned
    assert "<<<<<<< END" not in cleaned
    assert cleaned.count("### FILE: app.py") == 1


def test_resolve_gemini_model_and_404_retry_persistence(monkeypatch):
    import urllib.error

    acp_provider_bridge._MODEL_DISCOVERY_CACHE.clear()
    acp_provider_bridge._RESOLVED_GEMINI_MODEL_CACHE.clear()
    acp_provider_bridge._FAILED_GEMINI_MODELS.clear()

    post_models = []

    def fake_urlopen(req, timeout=15):
        url = req.full_url
        if "v1beta/models?key=" in url:
            return _FakeResponse({
                "models": [
                    {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemini-3.7-flash", "supportedGenerationMethods": ["generateContent"]},
                    {"name": "models/gemini-2.5-flash-preview-tts", "supportedGenerationMethods": ["generateContent"]},
                ]
            })
        model_slug = url.split("/models/")[1].split(":")[0]
        post_models.append(model_slug)
        if model_slug == "gemini-2.5-flash":
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return _FakeResponse({"candidates": [{"content": {"parts": [{"text": "OK"}]}}]})

    monkeypatch.setattr(acp_provider_bridge.urllib.request, "urlopen", fake_urlopen)

    # Fast flash models are preferred first: gemini-2.5-flash resolves ahead of
    # the newer gemini-3.7-flash discovery entry.
    resolved, verified = acp_provider_bridge.resolve_gemini_model("gemini-2.5-flash", "fake-gemini-key")
    assert verified is True
    assert resolved == "gemini-2.5-flash"

    out = acp_provider_bridge.call_gemini("gemini-2.5-flash", [{"role": "user", "content": "hi"}], "fake-gemini-key")
    assert out.text == "OK"
    assert out.status_code == 200
    assert post_models == ["gemini-2.5-flash", "gemini-3.7-flash"]

    persisted, _ = acp_provider_bridge.resolve_gemini_model("gemini-2.5-flash", "fake-gemini-key")
    assert persisted == "gemini-3.7-flash"


def test_copilot_mcp_config_optional_arg(monkeypatch):
    monkeypatch.delenv("COPILOT_MCP_CONFIG", raising=False)
    assert acp_provider_bridge._copilot_mcp_config_args() == []
    monkeypatch.setenv("COPILOT_MCP_CONFIG", '{"mcpServers":{}}')
    assert acp_provider_bridge._copilot_mcp_config_args() == ["--additional-mcp-config", '{"mcpServers":{}}']


def test_copilot_timeout_caps_are_strict(monkeypatch):
    captured = []

    class _FakeProc:
        returncode = 0
        stdout = "oneshot-ok"
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured.append(kwargs.get("timeout"))
        return _FakeProc()

    monkeypatch.setattr(acp_provider_bridge.subprocess, "run", fake_run)

    out = acp_provider_bridge._call_copilot_oneshot("fake-copilot.exe", "hi", timeout=999)
    assert out == "oneshot-ok"
    assert captured == [acp_provider_bridge._COPILOT_ONESHOT_TIMEOUT_SECONDS] == [30]

    # An ACP prompt that times out must not burn a second full ACP attempt;
    # call_copilot_cli falls straight through to the strict one-shot call.
    def _raise_timeout(_text, timeout):
        raise TimeoutError("Copilot ACP request timed out")

    seen_oneshot = []

    def fake_oneshot(exe, prompt_text, timeout):
        seen_oneshot.append(timeout)
        return "fallback-ok"

    monkeypatch.setattr(acp_provider_bridge._COPILOT_ACP_CLIENT, "prompt", _raise_timeout)
    monkeypatch.setattr(acp_provider_bridge, "_call_copilot_oneshot", fake_oneshot)

    res = acp_provider_bridge.call_copilot_cli("hi", timeout=999)
    assert res == "fallback-ok"
    assert seen_oneshot == [acp_provider_bridge._COPILOT_ONESHOT_TIMEOUT_SECONDS] == [30]


def test_zai_timeout_cap_and_double_400_triggers_cooldown(monkeypatch):
    acp_provider_bridge.clear_provider_cooldowns("zai")
    captured = []

    def fake_compat(url, model, messages, api_key, timeout=30, provider=None):
        captured.append({"model": model, "timeout": timeout})
        return acp_provider_bridge.ProviderCallResult(
            status_code=400,
            error_category="bad_request",
            error_summary=f"Zai HTTP 400: Bad Request on {model}",
            provider="zai",
            model=model,
        )

    monkeypatch.setattr(acp_provider_bridge, "call_openai_compatible", fake_compat)

    res = acp_provider_bridge.call_zai(
        "glm-4.5-flash",
        [{"role": "user", "content": "hi"}],
        "fake-zai-key",
        timeout=60,
    )

    assert not res.ok
    assert res.status_code == 400
    # glm-4.5-flash, then exactly one retry on glm-4-flash, each capped at 30s.
    assert [c["model"] for c in captured] == ["glm-4.5-flash", "glm-4-flash"]
    assert all(c["timeout"] == acp_provider_bridge._ZAI_HTTP_TIMEOUT_SECONDS == 30 for c in captured)

    cooldown = acp_provider_bridge.get_provider_cooldown("zai")
    assert cooldown is not None
    remaining, reason, detail = cooldown
    assert reason == "COOLDOWN"
    assert 0 < remaining <= 60
    assert "HTTP 400" in detail
    acp_provider_bridge.clear_provider_cooldowns("zai")


def test_gemini_candidates_prefer_fast_flash_models(monkeypatch):
    acp_provider_bridge._MODEL_DISCOVERY_CACHE.clear()
    acp_provider_bridge._RESOLVED_GEMINI_MODEL_CACHE.clear()
    acp_provider_bridge._FAILED_GEMINI_MODELS.clear()

    def fake_discover(api_key, timeout=10, force_refresh=False):
        return ["gemini-3.7-flash", "gemini-helium", "gemini-3.8-flash", "gemini-3.5-flash-lite"]

    monkeypatch.setattr(acp_provider_bridge, "_discover_gemini_models", fake_discover)

    candidates, verified = acp_provider_bridge._gemini_model_candidates("gemini-3.5-flash-lite", "fake-key")
    assert verified is True
    assert candidates[0] == "gemini-3.5-flash-lite"
    assert candidates.index("gemini-3.8-flash") < candidates.index("gemini-3.7-flash")

    resolved, _ = acp_provider_bridge.resolve_gemini_model("gemini-3.5-flash-lite", "fake-key")
    assert resolved == "gemini-3.5-flash-lite"


def test_file_named_only_for_context_is_asked_about_once(monkeypatch, tmp_path):
    (tmp_path / "hello.py").write_text("def add(a, b):\n    return 0\n", encoding="utf-8")
    (tmp_path / "hello_test.py").write_text("from hello import add\n", encoding="utf-8")
    edit = (
        "### FILE: hello.py\n```python\n<<<<<<< SEARCH\n    return 0\n=======\n"
        "    return a + b\n>>>>>>> REPLACE\n```"
    )
    calls = []

    def fake_call(_provider, _model, messages, _env, **_kwargs):
        calls.append(messages[-1]["content"])
        return edit if len(calls) == 1 else "hello_test.py needs no changes."

    monkeypatch.setattr(acp_provider_bridge, "call_provider_messages", fake_call)
    server = acp_provider_bridge.ACPBridgeServer("openrouter", "test-model")
    server.cwd = tmp_path

    result = server.handle_prompt("The test in hello_test.py fails. Fix the bug in hello.py so that it passes.")

    assert len(calls) == 2
    assert "[hello_test.py]" in calls[1]
    assert "return a + b" in (tmp_path / "hello.py").read_text(encoding="utf-8")
    assert "ORCHESTRATOR_STATUS: COMPLETE" in result


def test_block_that_lists_file_names_is_not_an_edit():
    listing = "The files are:\n```text\nhello.py\nhello_test.py\n```\n"
    assert acp_provider_bridge.extract_multi_file_blocks(listing) == []
    assert acp_provider_bridge.extract_multi_file_blocks("```python src/a.py\nx = 1\n```") == [("src/a.py", "x = 1\n")]
    assert acp_provider_bridge.extract_multi_file_blocks("```ts:src/a.ts\nlet x;\n```") == [("src/a.ts", "let x;\n")]
