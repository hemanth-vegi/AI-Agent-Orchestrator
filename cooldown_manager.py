"""Smart Quota Cooldown facade backed by orchestrator_runtime.CircuitBreakerStore.

All cooldown state is consolidated into state/circuit_breakers.json.
Local Ollama models are never placed in long quota cooldowns.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import orchestrator_runtime

logger = logging.getLogger("cooldown_manager")

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state" / "circuit_breakers.json"

_store = orchestrator_runtime.CircuitBreakerStore(STATE_FILE)


def get_store() -> orchestrator_runtime.CircuitBreakerStore:
    """Return the shared CircuitBreakerStore backed by state/circuit_breakers.json."""
    return _store


def is_local_model(name: str, provider: str = "") -> bool:
    """Check if the agent or provider represents an offline local Ollama model."""
    name_clean = (name or "").strip().lower()
    provider_clean = (provider or "").strip().lower()
    if provider_clean == "ollama":
        return True
    if not provider_clean and name_clean == "ollama":
        return True
    return False


def is_in_cooldown(name: str, provider: str = "") -> Tuple[bool, float, str]:
    """Check if an agent or provider is in active cooldown.

    Returns:
        (is_cooling_down, remaining_seconds, reason)
    """
    if is_local_model(name, provider):
        return False, 0.0, ""

    name_clean = (name or "").strip().lower()
    provider_clean = (provider or "").strip().lower()

    if provider_clean:
        is_cool, rem, reason, _detail = _store.remaining_seconds(provider_clean, name_clean)
        if is_cool:
            return True, rem, str(reason or "quota_cooldown")
        return False, 0.0, ""

    # Compatibility lookup when caller supplies only the agent/model name without provider.
    if not name_clean:
        return False, 0.0, ""
    now = time.time()
    active = _store.get_active(now=now)
    prov_entry = active.get(f"provider:{name_clean}")
    if prov_entry:
        return True, float(prov_entry.get("remaining_seconds", 0.0)), str(prov_entry.get("reason", "quota_cooldown"))
    suffix = f":{name_clean}"
    for key, row in active.items():
        if key.startswith("model:") and key.endswith(suffix):
            return True, float(row.get("remaining_seconds", 0.0)), str(row.get("reason", "quota_cooldown"))
    return False, 0.0, ""


def record_failure(
    name: str,
    provider: str = "",
    status_code_or_text: Any = "",
    retry_after: Optional[float] = None,
    default_cooldown_seconds: int = 180,
) -> Optional[float]:
    """Mark an agent or provider in cooldown if failure matches quota / rate-limit.

    Returns duration in seconds if cooldown was set, else None.
    """
    if is_local_model(name, provider):
        return None

    text_clean = str(status_code_or_text).lower()
    duration: Optional[float] = None
    reason = "Rate Limit Exceeded"

    if (
        "402" in text_clean
        or "insufficient_quota" in text_clean
        or "quota" in text_clean
        or "payment required" in text_clean
        or "credit" in text_clean
    ):
        duration = float(retry_after) if (retry_after and retry_after > 0) else 900.0
        reason = "HTTP 402 Insufficient Quota"
    elif (
        "429" in text_clean
        or "rate_limit" in text_clean
        or "rate limit" in text_clean
        or "too many requests" in text_clean
    ):
        duration = float(retry_after) if (retry_after and retry_after > 0) else float(default_cooldown_seconds)
        reason = "HTTP 429 Rate Limit Exceeded"
    elif "503" in text_clean or "overloaded" in text_clean or "service unavailable" in text_clean:
        duration = float(retry_after) if (retry_after and retry_after > 0) else float(default_cooldown_seconds)
        reason = "HTTP 503 Service Overloaded"

    if duration is None:
        return None

    prov_key = (provider or name or "unknown").strip().lower()
    model_key = (name or "").strip().lower()
    _store.record_failure(
        prov_key,
        model_key,
        str(status_code_or_text),
        duration_override=duration,
        kind_override=reason,
        scope="provider",
        detail=str(status_code_or_text)[:300],
    )
    return duration


def clear_cooldown(name: str, provider: str = "") -> None:
    """Clear cooldown status for an agent or provider."""
    name_clean = (name or "").strip().lower()
    provider_clean = (provider or "").strip().lower()
    if provider_clean:
        _store.clear(provider_clean, name_clean)
    if name_clean:
        with _store._lock:
            data = _store._read_cached()
            breakers = data.setdefault("breakers", {})
            changed = False
            for key in list(breakers.keys()):
                if key == f"provider:{name_clean}" or (key.startswith("model:") and key.endswith(f":{name_clean}")):
                    breakers.pop(key, None)
                    changed = True
            if changed:
                _store._write_cached(data)


def get_all_active_cooldowns() -> Dict[str, Any]:
    """Return dictionary of active cooldowns from CircuitBreakerStore."""
    return _store.get_active()


def reset_all() -> None:
    """Reset all cooldowns (useful for test suites)."""
    _store.reset_all()
