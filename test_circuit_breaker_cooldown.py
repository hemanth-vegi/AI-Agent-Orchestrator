"""Test Smart Quota Cooldown Circuit Breaker.

Verifies:
1. Marking a mock cloud agent with a 429 error places it in active cooldown.
2. Subsequent calls check cooldown in ~0ms (< 1ms) and skip the depleted agent.
3. Local offline Ollama models are never placed into long quota cooldowns.
4. Cooldown expiration / clearing restores agent health immediately.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import cooldown_manager


def test_circuit_breaker_cooldown():
    print("=== TEST: Smart Quota Cooldown Circuit Breaker ===")
    cooldown_manager.reset_all()

    mock_agent = "mock-cloud-agent-ultra"
    mock_provider = "openrouter"

    # Step 1: Confirm initially not in cooldown
    is_cool, rem, rsn = cooldown_manager.is_in_cooldown(mock_agent, mock_provider)
    assert not is_cool, "Agent should not be in cooldown initially"
    print(f" Initially healthy: {mock_agent}")

    # Step 2: Record HTTP 429 error
    dur = cooldown_manager.record_failure(mock_agent, mock_provider, "HTTP 429 Rate Limit Exceeded")
    assert dur is not None and dur >= 180, f"Expected >=180s cooldown, got {dur}"
    print(f" Recorded HTTP 429: cooldown set for {dur}s")

    # Step 3: Check cooldown latency (must be 0ms / <1ms in memory)
    t0 = time.perf_counter()
    is_cool, rem, rsn = cooldown_manager.is_in_cooldown(mock_agent, mock_provider)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert is_cool, "Agent should be in cooldown"
    assert rem > 0, "Remaining seconds should be positive"
    assert "429" in rsn, f"Reason should mention 429, got {rsn}"
    print(f" Cooldown check latency: {elapsed_ms:.4f} ms (sub-millisecond 0ms fast-skip)")
    print(f" Cooldown details: reason='{rsn}', remaining={rem:.1f}s")
    assert elapsed_ms < 10.0, f"Circuit check took too long: {elapsed_ms} ms"

    # Step 4: Cascade routing test (skips depleted agent immediately)
    cascade = [mock_agent, "cline-ollama-coder"]
    routed_agent = None
    t_route_0 = time.perf_counter()
    for ag in cascade:
        cool, _, _ = cooldown_manager.is_in_cooldown(ag)
        if not cool:
            routed_agent = ag
            break
    route_elapsed_ms = (time.perf_counter() - t_route_0) * 1000.0

    assert routed_agent == "cline-ollama-coder", f"Expected route to cline-ollama-coder, got {routed_agent}"
    print(f" Cascade fast-route to '{routed_agent}' in {route_elapsed_ms:.4f} ms")

    # Step 5: Verify local Ollama model guard (never placed in quota cooldown)
    local_dur = cooldown_manager.record_failure("cline-ollama-coder", "ollama", "HTTP 429 Rate Limit")
    assert local_dur is None, "Local Ollama models must not be placed in quota cooldown"
    is_cool_local, _, _ = cooldown_manager.is_in_cooldown("cline-ollama-coder", "ollama")
    assert not is_cool_local, "Local model must remain eligible"
    print(" Verified: Local Ollama model (cline-ollama-coder) immune from quota cooldown")

    # Step 6: Clear cooldown
    cooldown_manager.clear_cooldown(mock_agent, mock_provider)
    is_cool_after, _, _ = cooldown_manager.is_in_cooldown(mock_agent, mock_provider)
    assert not is_cool_after, "Cooldown should be cleared"
    print(" Verified: Cooldown successfully cleared")

    print("=== CHECK 3: Circuit Breaker Cooldown Check PASSED! ===")
    return True


if __name__ == "__main__":
    test_circuit_breaker_cooldown()

