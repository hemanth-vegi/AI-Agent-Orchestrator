"""Keep every test offline and away from the live state, logs and provider cooldowns."""
from __future__ import annotations

import os
import socket

import pytest

import acp_provider_bridge
import cooldown_manager
import orchestrator
import orchestrator_proxy
import orchestrator_runtime
import provider_policy
import provider_streaming

OLLAMA_PORT = 11434


@pytest.fixture(autouse=True)
def isolated_live_state(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp("orchestrator-state")
    store = orchestrator_runtime.CircuitBreakerStore(root / "circuit_breakers.json")
    monkeypatch.setattr(cooldown_manager, "_store", store)
    monkeypatch.setattr(acp_provider_bridge, "_CIRCUIT_STORE", store)
    monkeypatch.setattr(orchestrator_proxy, "_CIRCUIT_STORE", store)
    monkeypatch.setattr(orchestrator, "STATE_DIR", root)
    monkeypatch.setattr(orchestrator, "LOG_DIR", root / "logs")
    # The live lookup asks GitHub through `gh`. A test that needs a balance sets its own.
    monkeypatch.setattr(provider_policy, "copilot_allowance", lambda *_args, **_kwargs: {})
    acp_provider_bridge._STREAM_LADDER_START.clear()
    acp_provider_bridge._NVIDIA_UNAVAILABLE.clear()
    acp_provider_bridge._PINNED_MODELS.clear()
    acp_provider_bridge._GROQ_RECENT.clear()
    yield
    provider_streaming.set_sink(None)


@pytest.fixture(autouse=True)
def no_provider_traffic(monkeypatch):
    """Refuse connections beyond this computer, and to local Ollama, unless ORCH_LIVE_TESTS=1."""
    if os.environ.get("ORCH_LIVE_TESTS") == "1":
        return
    real_connect = socket.socket.connect

    def connect(self, address):
        if isinstance(address, tuple) and (
            address[0] not in {"127.0.0.1", "::1", "localhost"} or address[1] == OLLAMA_PORT
        ):
            raise ConnectionRefusedError(f"tests are offline: blocked connection to {address[0]}:{address[1]}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
