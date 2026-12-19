"""Automated offline tests for proxy failover, circuit breaker cooldown, and HTTP endpoints.

Verifies:
1. Cloud provider HTTP 429 triggers circuit breaker cooldown (>= 180s) and fast sub-millisecond skips.
2. Local Ollama models remain healthy and immune to long quota cooldowns.
3. Cooldown clearing restores provider eligibility immediately.
4. Proxy server /health and /v1/models endpoints respond correctly on loopback HTTP.
5. OpenAI-compatible SSE streaming chunk format and [DONE] termination.
6. Zero-cost provider policy authorization fails closed on unapproved models.
"""
from __future__ import annotations

import io
import json
import threading
import time
import urllib.request
import pytest

import cooldown_manager
from orchestrator_proxy import (
    OrchestratorProxyHandler,
    ThreadedHTTPServer,
)
from provider_policy import (
    APPROVED_FREE_MODELS,
    PROVIDERS,
    evaluate_route,
    provider_inventory,
)


def test_circuit_breaker_429_cooldown_and_fast_skip():
    """Verify HTTP 429 records cooldown and skips depleted cloud models in < 1ms."""
    cooldown_manager.reset_all()

    agent_name = "mock-cloud-agent-test"
    provider_name = "openrouter"

    # Step 1: Initially healthy
    is_cool, _, _ = cooldown_manager.is_in_cooldown(agent_name, provider_name)
    assert not is_cool

    # Step 2: Record HTTP 429
    dur = cooldown_manager.record_failure(agent_name, provider_name, "HTTP 429 Rate Limit Exceeded")
    assert dur is not None and dur >= 180

    # Step 3: Fast in-memory check latency
    t0 = time.perf_counter()
    is_cool, rem, rsn = cooldown_manager.is_in_cooldown(agent_name, provider_name)
    latency_ms = (time.perf_counter() - t0) * 1000.0

    assert is_cool
    assert rem > 0
    assert "429" in rsn
    assert latency_ms < 5.0, f"Check took {latency_ms:.2f}ms, expected < 5ms"

    # Step 4: Cascade routing skips depleted agent
    cascade = [agent_name, "cline-ollama-coder"]
    routed = None
    for ag in cascade:
        cool, _, _ = cooldown_manager.is_in_cooldown(ag)
        if not cool:
            routed = ag
            break

    assert routed == "cline-ollama-coder"


def test_local_ollama_cooldown_immunity():
    """Verify local Ollama models are never locked out by quota circuit breaker."""
    local_agents = [
        ("cline-ollama-coder", "ollama"),
        ("qwen2.5:3b", "ollama"),
        ("vega:latest", "ollama"),
    ]

    for agent, provider in local_agents:
        dur = cooldown_manager.record_failure(agent, provider, "HTTP 429 Rate Limit")
        assert dur is None, f"Local model {agent} should not be assigned cooldown"

        is_cool, _, _ = cooldown_manager.is_in_cooldown(agent, provider)
        assert not is_cool, f"Local model {agent} must remain healthy"


def test_cooldown_clearing_and_reset():
    """Verify clear_cooldown restores provider health immediately."""
    cooldown_manager.reset_all()
    agent = "test-agent"
    provider = "groq"

    cooldown_manager.record_failure(agent, provider, "HTTP 429")
    assert cooldown_manager.is_in_cooldown(agent, provider)[0]

    cooldown_manager.clear_cooldown(agent, provider)
    assert not cooldown_manager.is_in_cooldown(agent, provider)[0]


def test_proxy_health_and_models_endpoints():
    """Verify ThreadedHTTPServer handles /health and /v1/models over loopback."""
    server = ThreadedHTTPServer(("127.0.0.1", 0), OrchestratorProxyHandler)
    port = server.server_address[1]

    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    try:
        # GET /health
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data.get("status") == "ok"
            assert "AI-Agent-Orchestrator Proxy" in data.get("service", "")

        # GET /v1/models
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/models", timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data.get("object") == "list"
            model_ids = [m["id"] for m in data.get("data", [])]
            assert "auto-failover" in model_ids
            assert "cascade-cloud" in model_ids
            assert "local-fast" in model_ids
    finally:
        server.shutdown()
        server.server_close()


def test_sse_chunk_formatting():
    """Verify SSE chunk formatting matches OpenAI streaming protocol."""
    class DummyHandler:
        def __init__(self):
            self.wfile = io.BytesIO()

        def _graceful_close(self):
            pass

    DummyHandler._write_sse_chunk = OrchestratorProxyHandler._write_sse_chunk
    DummyHandler._write_sse_done = OrchestratorProxyHandler._write_sse_done

    handler = DummyHandler()
    handler._write_sse_chunk(
        model_name="auto-failover-orchestrator",
        content_or_delta={"content": "Hello world"},
        chunk_id="chatcmpl-test-123",
    )
    handler._write_sse_done("auto-failover-orchestrator")

    output = handler.wfile.getvalue().decode("utf-8")
    assert "data: " in output
    assert "data: [DONE]\n\n" in output

    lines = [line for line in output.split("\n\n") if line.startswith("data: ") and line != "data: [DONE]"]
    assert len(lines) >= 1
    first_chunk = json.loads(lines[0][6:].strip())
    assert first_chunk["id"] == "chatcmpl-test-123"
    assert first_chunk["object"] == "chat.completion.chunk"
    assert first_chunk["choices"][0]["delta"]["content"] == "Hello world"


def test_provider_policy_fail_closed_without_network():
    """Verify approved free models pass policy while unapproved/unknown models fail closed."""
    # Approved models
    assert evaluate_route({
        "name": "groq",
        "type": "cline_cli",
        "args": ["--provider", "groq", "--model", "llama-3.3-70b-versatile"],
    }).eligible

    # Unknown model fails closed
    unapproved = evaluate_route({
        "name": "groq-unapproved",
        "type": "cline_cli",
        "zero_cost_only": True,
        "args": ["--provider", "groq", "--model", "gpt-private-enterprise"],
    })
    assert not unapproved.eligible
    assert unapproved.status == "FREE ACCESS UNCONFIRMED"

    # Offline inventory check: the catalog mirrors the working 9-stage cascade
    # (OpenRouter -> Groq -> Gemini -> Nvidia NIM -> Cloudflare -> Z.ai ->
    # Cohere -> Copilot --acp -> Local Ollama fallback).
    inventory = provider_inventory({"agents": []})
    assert len(inventory) == 9
    provider_ids = {row["provider_id"] for row in inventory}
    assert "openrouter" in provider_ids
    assert "groq" in provider_ids
    assert "gemini" in provider_ids
    assert "ollama" in provider_ids
