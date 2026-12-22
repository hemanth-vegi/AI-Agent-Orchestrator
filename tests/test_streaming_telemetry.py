"""Streaming parsers and live telemetry. Everything here is offline: HTTP is replaced by canned bodies."""
from __future__ import annotations

import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

import acp_provider_bridge as bridge
import provider_streaming as ps


def sse(*events, done=False):
    lines = [f"data: {json.dumps(e)}\n\n" for e in events] + (["data: [DONE]\n\n"] if done else [])
    return "".join(lines).encode("utf-8")


def chunk(text=None, finish=None, **extra):
    return {"choices": [{"delta": {"content": text} if text else {}, "finish_reason": finish}], **extra}


def gemini(text=None, finish=None, **extra):
    candidate = {"content": {"parts": [{"text": text}]}} if text else {}
    if finish:
        candidate["finishReason"] = finish
    return {"candidates": [candidate], **extra}


class Response(io.BytesIO):
    status = 200


def http_error(code, body):
    return urllib.error.HTTPError("https://provider.invalid", code, "error", {}, io.BytesIO(body.encode()))


@pytest.fixture
def events():
    seen = []
    ps.set_sink(seen.append)
    yield seen
    ps.set_sink(None)


@pytest.fixture
def http(monkeypatch):
    """Queue replies; returns the list of decoded request payloads and URLs."""
    replies, sent = [], []

    def fake(req, **_kwargs):
        sent.append((req.full_url, json.loads(req.data)))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return Response(reply)

    monkeypatch.setattr(bridge, "_urlopen_with_timeouts", fake)
    monkeypatch.setattr(bridge, "_retry_sleep", lambda _s: None)
    monkeypatch.setattr(bridge, "authorize_model_request", lambda *_a, **_k: SimpleNamespace(eligible=True))
    return SimpleNamespace(replies=replies, sent=sent)


def ask(provider="groq", model="m"):
    return bridge.call_openai_compatible(
        "https://provider.invalid/v1", model, [{"role": "user", "content": "x" * 40}], "k", provider=provider,
    )


def usage_events(events):
    return [e for e in events if e["type"] == "token_usage"]


# ---------------------------------------------------------------- parsers


def test_openai_sse_yields_deltas_usage_and_length():
    deltas = []
    body = b": keep-alive\n\n" + sse(
        chunk("def "), chunk("f():"), chunk(finish="length"),
        {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}}, done=True,
    )
    result = ps.read_openai_stream(Response(body), lambda t, v: deltas.append((t, v)))
    assert deltas == [("def ", True), ("f():", True)]
    assert result["choices"][0]["message"]["content"] == "def f():"
    assert result["choices"][0]["finish_reason"] == "length"
    assert result["usage"]["total_tokens"] == 13


def test_gemini_sse_yields_deltas_usage_and_max_tokens():
    deltas = []
    body = sse(
        gemini("Hel", usageMetadata={"promptTokenCount": 5}),
        gemini("lo", "MAX_TOKENS", usageMetadata={"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7}),
    ).replace(b"\n", b"\r\n")
    result = ps.read_gemini_stream(Response(body), lambda t, v: deltas.append(t))
    assert deltas == ["Hel", "lo"]
    assert result["candidates"][0]["finishReason"] == "MAX_TOKENS"
    assert ps.normalize_usage(result["usageMetadata"]) == (5, 2, 7)
    assert bridge._is_token_depleted("length") and bridge._is_token_depleted("MAX_TOKENS")


def test_ollama_ndjson_yields_deltas_counts_and_done_reason():
    lines = [
        {"message": {"role": "assistant", "content": "a"}, "done": False},
        {"message": {"content": "b"}, "done": False},
        {"message": {"content": ""}, "done": True, "done_reason": "length", "prompt_eval_count": 3, "eval_count": 2},
    ]
    result = ps.read_ollama_stream(Response("\n".join(map(json.dumps, lines)).encode()))
    assert result["message"]["content"] == "ab"
    assert result["done_reason"] == "length"
    assert ps.normalize_usage(result) == (3, 2, 5)


@pytest.mark.parametrize("reader,body", [
    (ps.read_openai_stream, sse(chunk("partial"))),
    (ps.read_gemini_stream, sse(gemini("partial"))),
    (ps.read_ollama_stream, b'{"message": {"content": "partial"}, "done": false}\n'),
])
def test_a_stream_cut_short_is_an_error_not_a_complete_answer(reader, body):
    with pytest.raises(ps.StreamInterruptedError):
        reader(Response(body))


# ---------------------------------------------------------------- requests


def test_length_finish_and_exact_usage_reach_the_caller(http, events):
    http.replies.append(sse(chunk("abc", "length", usage={"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 8}), done=True))
    result = ask()
    assert (result.text, result.finish_reason, result.error_category) == ("abc", "length", None)
    assert http.sent[0][1]["stream"] is True
    assert http.sent[0][1]["stream_options"] == {"include_usage": True}


def test_gemini_uses_the_streaming_endpoint(http, events):
    http.replies.append(sse(gemini("hi", "STOP", usageMetadata={"promptTokenCount": 4, "candidatesTokenCount": 1, "totalTokenCount": 5})))
    result = bridge._call_gemini_once("gemini-2.5-flash", [{"role": "user", "content": "hey"}], "k", 5, True)
    result = result[0] if isinstance(result, tuple) else result
    assert result.text == "hi"
    assert ":streamGenerateContent?alt=sse" in http.sent[0][0]
    assert usage_events(events)[-1]["total_tokens"] == 5


def test_rejected_stream_flags_step_down_without_a_cooldown(http, events):
    http.replies += [
        http_error(400, '{"error": {"message": "Unknown field: stream_options"}}'),
        http_error(400, '{"error": {"message": "stream is not supported"}}'),
        json.dumps({"choices": [{"message": {"content": "plain"}, "finish_reason": "stop"}]}).encode(),
    ]
    assert ask().text == "plain"
    assert [("stream" in p, "stream_options" in p) for _u, p in http.sent] == [(True, True), (True, False), (False, False)]
    assert bridge.get_provider_cooldown("groq", "m") is None
    assert "".join(e["delta"] for e in events if e["type"] == "text_delta") == "plain"


def test_unrelated_400_is_not_resent(http, events):
    http.replies.append(http_error(400, '{"error": {"message": "context length exceeded"}}'))
    assert ask().error_category
    assert len(http.sent) == 1


@pytest.mark.parametrize("code", [401, 402, 403, 404, 429])
def test_refusals_fail_over_at_once(http, events, code):
    http.replies.append(http_error(code, "{}"))
    assert ask().status_code == code
    assert len(http.sent) == 1


@pytest.mark.parametrize("code", [502, 503, 504])
def test_gateway_errors_are_retried(http, events, code):
    http.replies += [http_error(code, "{}"), sse(chunk("ok", "stop"), done=True)]
    assert ask().text == "ok"


def test_error_inside_a_stream_records_the_cooldown(http, events):
    http.replies.append(sse({"error": {"code": 429, "message": "rate limit exceeded"}}))
    assert ask().status_code == 429
    assert bridge.get_provider_cooldown("groq", "m") is not None


def test_nothing_is_resent_once_text_was_shown(http, events):
    http.replies.append(sse(chunk("half"), {"error": {"code": 503, "message": "overloaded"}}))
    assert ask().error_category
    assert len(http.sent) == 1


# ---------------------------------------------------------------- telemetry


def test_token_usage_goes_preflight_streaming_final_exact(http, events):
    http.replies.append(sse(
        chunk("y" * 40), chunk("z" * 300),
        chunk(finish="stop", usage={"prompt_tokens": 21, "completion_tokens": 90, "total_tokens": 111}), done=True,
    ))
    ask()
    usage = usage_events(events)
    assert [u["phase"] for u in usage] == ["preflight", "streaming", "streaming", "final"]
    assert [(u["input_tokens"], u["output_tokens"], u["estimated"]) for u in usage] == [
        (10, 0, True), (10, 10, True), (10, 85, True), (21, 90, False),
    ]
    assert usage[-1]["session_total_tokens"] == ps.session_total() == 111
    assert set(usage[0]) == {
        "type", "provider", "model", "input_tokens", "output_tokens", "total_tokens",
        "session_total_tokens", "estimated", "phase",
    }


def test_final_falls_back_to_an_estimate_and_the_session_adds_up(http, events):
    http.replies += [sse(chunk("y" * 40, "stop"), done=True)] * 2
    ask(), ask()
    finals = [u for u in usage_events(events) if u["phase"] == "final"]
    assert [(u["total_tokens"], u["session_total_tokens"], u["estimated"]) for u in finals] == [(20, 20, True), (20, 40, True)]


def test_streaming_events_are_throttled_by_time_and_tokens(events, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(ps, "_clock", lambda: now[0])
    call = ps.CallTelemetry("groq", "m", [])
    for _ in range(100):  # one second of single-token deltas
        now[0] += 0.01
        call.on_delta("abcd")
    streaming = [u for u in usage_events(events) if u["phase"] == "streaming"]
    assert 2 <= len(streaming) <= 4
    deltas = [e for e in events if e["type"] == "text_delta"]
    assert len(deltas) <= 11
    call.finish()
    assert "".join(e["delta"] for e in events if e["type"] == "text_delta") == "abcd" * 100


def test_steps_run_then_finish_across_a_failover(http, events):
    http.replies += [http_error(429, "{}"), sse(chunk("ok", "stop"), done=True)]
    first = ps.Step("think", "Thinking", "groq/a")
    assert ask(model="a").error_category
    first.finish("error", "rate limited")
    second = ps.Step("think", "Thinking", "openrouter/b")
    assert ask("openrouter", "b").text == "ok"
    second.finish()
    second.finish("error")  # a finished step stays finished

    steps = [e for e in events if e["type"] == "agent_step"]
    assert [(s["kind"], s["status"]) for s in steps] == [
        ("think", "running"), ("think", "error"), ("think", "running"),
        ("failover", "running"), ("failover", "done"), ("think", "done"),
    ]
    assert steps[0]["id"] == steps[1]["id"] != steps[2]["id"] == steps[-1]["id"]
    assert set(steps[0]) == {"type", "id", "kind", "label", "detail", "status", "elapsed_ms"}
    refused = [u for u in usage_events(events) if u["phase"] == "final"][0]
    assert refused["total_tokens"] == 0
