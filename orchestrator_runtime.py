"""Offline task intelligence, persistent circuit breakers and privacy-safe metrics."""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

DEFAULT_CIRCUIT_BREAKERS_PATH = Path(__file__).resolve().parent / "state" / "circuit_breakers.json"


TASK_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("security_review", ("security review", "vulnerability", "vulnerabilities", "threat model", "secret scan")),
    ("code_review", ("review", "inspect", "audit", "find issues")),
    ("testing", ("test", "pytest", "unit test", "integration test", "coverage")),
    ("debugging", ("debug", "bug", "exception", "traceback", "crash", "broken", "fix")),
    ("performance", ("performance", "optimize", "optimise", "slow", "profil")),
    ("documentation", ("documentation", "readme", "docstring", "explain", "guide")),
    ("refactoring", ("refactor", "cleanup", "simplify", "restructure")),
    ("architecture", ("architecture", "design", "system", "scaffold", "framework", "multi-file")),
    ("research", ("research", "compare", "investigate", "look up")),
)


def classify_task(task: str) -> dict[str, Any]:
    text = str(task or "").strip().lower()
    category = next((name for name, terms in TASK_PATTERNS if any(term in text for term in terms)), "code_generation")
    words = len(re.findall(r"\w+", text))
    multi_step = len(re.findall(r"\b(and|then|also|after|before|while)\b", text))
    complexity_score = min(100, (words // 8) + multi_step * 8 + (24 if category in {"architecture", "security_review", "performance"} else 0))
    complexity = "high" if complexity_score >= 60 else "medium" if complexity_score >= 25 else "low"
    return {"category": category, "complexity": complexity, "complexity_score": complexity_score}


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else default.copy()
    except (OSError, json.JSONDecodeError):
        return default.copy()


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.stem + "-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(5):
            try:
                os.replace(temp_name, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def failure_kind(message: str) -> str:
    text = str(message or "").lower()
    if any(
        s in text
        for s in (
            "shared_quota",
            "free-models-per-day",
            "shared quota",
            "daily quota",
            "monthly quota",
            "account quota",
            "usage limit exceeded",
            "usage limit reached",
            "3036",
        )
    ):
        return "shared_quota"
    if any(
        s in text
        for s in (
            "quota_exhausted",
            "402",
            "insufficient_quota",
            "insufficient quota",
            "payment required",
            "credit",
        )
    ):
        return "quota_exhausted"
    if any(
        s in text
        for s in (
            "auth_error",
            "invalid_key",
            "401",
            "403",
            "unauthorized",
            "invalid api key",
            "api_key_invalid",
            "invalid_api_key",
            "authentication",
        )
    ):
        return "authentication"
    if any(s in text for s in ("model_not_found", "404", "not a valid model id", "model not found")):
        return "model_not_found"
    if any(s in text for s in ("rate_limit", "429", "rate limit", "rate-limit", "too many requests")):
        return "rate_limit"
    if any(
        s in text
        for s in (
            "transient_server_error",
            "timeout",
            "timed out",
            "connection reset",
            "temporarily unavailable",
            "502",
            "503",
            "504",
            "service unavailable",
            "bad gateway",
            "overloaded",
        )
    ):
        return "temporary_unavailable"
    return "failure"


class CircuitBreakerStore:
    """Persistent cooldowns keyed by provider/model or provider quota group."""

    _DEFAULT_COOLDOWNS: dict[str, int] = {
        "authentication": 3600,
        "shared_quota": 3600,
        "quota_exhausted": 900,
        "rate_limit": 90,
        "temporary_unavailable": 60,
        "model_not_found": 60,
        "failure": 30,
    }

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._cache_mtime_ns: int | None = None
        self._cache_loaded: bool = False
        self._cache_data: dict[str, Any] = {"schema_version": 1, "breakers": {}}

    @staticmethod
    def _keys(provider: str, model: str, quota_group: str | None = None) -> tuple[str, ...]:
        provider_key = (provider or "").strip().lower() or "unknown"
        model_key = (model or "").strip().casefold()
        keys = [f"provider:{provider_key}"]
        if model_key and model_key != "*":
            keys.append(f"model:{provider_key}:{model_key}")
        if quota_group:
            keys.append(f"group:{quota_group}")
        return tuple(keys)

    def _read_cached(self) -> dict[str, Any]:
        with self._lock:
            try:
                current_mtime = self.path.stat().st_mtime_ns if self.path.exists() else None
            except OSError:
                current_mtime = None
            if self._cache_loaded and current_mtime == self._cache_mtime_ns:
                return self._cache_data
            if current_mtime is None:
                data: dict[str, Any] = {"schema_version": 1, "breakers": {}}
            else:
                data = _read_json(self.path, {"schema_version": 1, "breakers": {}})
                if not isinstance(data.get("breakers"), dict):
                    data["breakers"] = {}
            self._cache_data = data
            self._cache_mtime_ns = current_mtime
            self._cache_loaded = True
            return self._cache_data

    def _write_cached(self, data: dict[str, Any]) -> None:
        with self._lock:
            _write_json(self.path, data)
            self._cache_data = data
            try:
                self._cache_mtime_ns = self.path.stat().st_mtime_ns
            except OSError:
                self._cache_mtime_ns = None
            self._cache_loaded = True

    def remaining_seconds(
        self,
        provider: str,
        model: str = "",
        quota_group: str | None = None,
        *,
        now: float | None = None,
    ) -> tuple[bool, float, str | None, str]:
        prov_clean = (provider or "").strip().lower()
        if prov_clean == "ollama":
            return False, 0.0, None, ""
        with self._lock:
            data = self._read_cached()
            breakers = data.get("breakers", {})
            if not isinstance(breakers, dict) or not breakers:
                return False, 0.0, None, ""
            current = time.time() if now is None else now
            keys = list(self._keys(prov_clean, model, quota_group))
            for key in keys:
                row = breakers.get(key)
                if not isinstance(row, dict):
                    continue
                try:
                    until = float(row.get("open_until", 0))
                except (TypeError, ValueError):
                    until = 0.0
                if until > current:
                    return (
                        True,
                        max(0.0, until - current),
                        str(row.get("reason", "cooldown")),
                        str(row.get("detail", "")),
                    )
            return False, 0.0, None, ""

    def is_open(self, provider: str, model: str, quota_group: str | None = None, *, now: float | None = None) -> tuple[bool, str | None]:
        is_cool, _rem, reason, _detail = self.remaining_seconds(provider, model, quota_group, now=now)
        return is_cool, reason

    def record_failure(
        self,
        provider: str,
        model: str,
        message: str,
        quota_group: str | None = None,
        *,
        now: float | None = None,
        duration_override: float | None = None,
        kind_override: str | None = None,
        scope: str | None = None,
        detail: str | None = None,
    ) -> dict[str, Any]:
        prov_clean = (provider or "").strip().lower() or "unknown"
        if prov_clean == "ollama":
            return {"kind": "local_exempt", "cooldown_seconds": 0, "shared": False}
        model_clean = (model or "").strip().casefold()
        current = time.time() if now is None else now
        detected_kind = failure_kind(message)
        kind = str(kind_override or detected_kind)
        group_failure = detected_kind == "shared_quota" or kind == "shared_quota" or scope == "group"
        has_model = bool(model_clean and model_clean != "*")

        if scope == "provider":
            keys_list = [f"provider:{prov_clean}"]
            if has_model:
                keys_list.append(f"model:{prov_clean}:{model_clean}")
            keys = tuple(keys_list)
        elif scope == "group" and quota_group:
            keys_list = [f"group:{quota_group}"]
            if has_model:
                keys_list.append(f"model:{prov_clean}:{model_clean}")
            keys = tuple(keys_list)
        elif group_failure and quota_group:
            keys_list = [f"group:{quota_group}"]
            if has_model:
                keys_list.append(f"model:{prov_clean}:{model_clean}")
            keys = tuple(keys_list)
        elif detected_kind == "authentication" or kind == "authentication":
            keys_list = [f"provider:{prov_clean}"]
            if has_model:
                keys_list.append(f"model:{prov_clean}:{model_clean}")
            keys = tuple(keys_list)
        elif has_model:
            keys = (f"model:{prov_clean}:{model_clean}",)
        else:
            keys = (f"provider:{prov_clean}",)

        base_cooldown = self._DEFAULT_COOLDOWNS.get(detected_kind, 30)
        detail_text = str(detail if detail is not None else message)[:300]
        with self._lock:
            data = self._read_cached()
            breakers = data.setdefault("breakers", {})
            effective_duration = float(base_cooldown)
            for key in keys:
                old = breakers.get(key, {})
                streak = int(old.get("consecutive_failures", 0)) + 1 if isinstance(old, dict) else 1
                if duration_override is not None and duration_override > 0:
                    duration = float(duration_override)
                else:
                    duration = float(min(3600, base_cooldown * (2 ** min(max(0, streak - 1), 5))))
                effective_duration = duration
                breakers[key] = {
                    "open_until": current + duration,
                    "reason": kind,
                    "consecutive_failures": streak,
                    "last_failure_at": current,
                    "detail": detail_text,
                    "provider": prov_clean,
                    "model": model or "",
                }
            self._write_cached(data)
        return {"kind": kind, "cooldown_seconds": effective_duration, "shared": group_failure}

    def record_success(self, provider: str, model: str, quota_group: str | None = None) -> None:
        self.clear(provider, model, quota_group=quota_group)

    def clear(self, provider: str | None = None, model: str = "", quota_group: str | None = None) -> None:
        with self._lock:
            if provider is None:
                self._write_cached({"schema_version": 1, "breakers": {}})
                return
            prov_clean = (provider or "").strip().lower()
            model_clean = (model or "").strip().casefold()
            data = self._read_cached()
            breakers = data.setdefault("breakers", {})
            changed = False
            if not model_clean or model_clean == "*":
                target_keys = [f"provider:{prov_clean}"]
                if quota_group:
                    target_keys.append(f"group:{quota_group}")
                prefix = f"model:{prov_clean}:"
                for k in list(breakers.keys()):
                    if k in target_keys or k.startswith(prefix):
                        breakers.pop(k, None)
                        changed = True
            else:
                for key in self._keys(prov_clean, model, quota_group):
                    if key in breakers:
                        breakers.pop(key, None)
                        changed = True
            if changed:
                self._write_cached(data)

    def get_active(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        with self._lock:
            data = self._read_cached()
            breakers = data.get("breakers", {})
            if not isinstance(breakers, dict):
                return {}
            current = time.time() if now is None else now
            active: dict[str, dict[str, Any]] = {}
            expired_keys: list[str] = []
            for k, row in breakers.items():
                if not isinstance(row, dict):
                    expired_keys.append(k)
                    continue
                try:
                    until = float(row.get("open_until", 0))
                except (TypeError, ValueError):
                    until = 0.0
                if until > current:
                    active[k] = {**row, "remaining_seconds": max(0.0, until - current)}
                else:
                    expired_keys.append(k)
            if expired_keys:
                for k in expired_keys:
                    breakers.pop(k, None)
                self._write_cached(data)
            return active

    def reset_all(self) -> None:
        with self._lock:
            self._cache_data = {"schema_version": 1, "breakers": {}}
            self._cache_mtime_ns = None
            self._cache_loaded = True
            if self.path.exists():
                try:
                    self.path.unlink()
                except OSError:
                    pass


def get_circuit_breaker_store(path: Path | None = None) -> CircuitBreakerStore:
    return CircuitBreakerStore(path or DEFAULT_CIRCUIT_BREAKERS_PATH)


def _token_count(attempt: Mapping[str, Any]) -> int | None:
    """Return exact tokens only when explicitly reported by the execution adapter."""
    candidates = [attempt.get("provider_usage_metadata"), attempt.get("metering"), attempt.get("usage")]
    for value in candidates:
        if isinstance(value, Mapping):
            for key in ("total_tokens", "totalTokenCount", "total_tokens_used", "totalTokens"):
                token = value.get(key)
                if isinstance(token, int) and token >= 0:
                    return token
        if isinstance(value, list):
            for row in value:
                if isinstance(row, Mapping):
                    found = _token_count({"usage": row})
                    if found is not None:
                        return found
    return None


def record_finished_attempts(state_dir: Path, state: Mapping[str, Any]) -> None:
    """Update measured route statistics without persisting task or response text."""
    attempts = state.get("attempts", [])
    if not isinstance(attempts, list):
        return
    if not any(isinstance(attempt, Mapping) and attempt.get("finished_at") for attempt in attempts):
        return  # called on every state save, and the history file is large
    path = state_dir / "route_performance.json"
    data = _read_json(path, {"schema_version": 1, "attempts": []})
    rows = data.setdefault("attempts", [])
    seen = {str(row.get("event_key")) for row in rows if isinstance(row, Mapping)}
    profile = state.get("task_profile", {}) if isinstance(state.get("task_profile"), Mapping) else {}
    changed = False
    for index, attempt in enumerate(attempts, 1):
        if not isinstance(attempt, Mapping) or not attempt.get("finished_at"):
            continue
        key = ":".join((str(state.get("run_id", "unknown")), str(index), str(attempt.get("agent", "unknown")), str(attempt.get("started_at", ""))))
        if key in seen:
            continue
        try:
            started = datetime.fromisoformat(str(attempt.get("started_at", "")).replace("Z", "+00:00"))
            finished = datetime.fromisoformat(str(attempt.get("finished_at", "")).replace("Z", "+00:00"))
            latency = max(0.0, (finished - started).total_seconds())
        except (TypeError, ValueError):
            latency = None
        rows.append({
            "event_key": key,
            "provider": str(attempt.get("provider", "unknown")),
            "model": str(attempt.get("model_id", "unknown")),
            "agent": str(attempt.get("agent", "unknown")),
            "category": str(profile.get("category", "unknown")),
            "complexity": str(profile.get("complexity", "unknown")),
            "outcome": str(attempt.get("outcome", "unknown")),
            "latency_seconds": round(latency, 3) if latency is not None else None,
            "exact_tokens": _token_count(attempt),
            "estimated_tokens": max(
                0,
                (int(state.get("context_chars_estimate", 0)) + len(str(attempt.get("response", "")))) // 4,
            ),
            "retry_index": index - 1,
            "fallback_attempt": index > 1,
            "tool_event_observed": bool(attempt.get("tool_use_observed")),
            "file_editing_verified": bool(attempt.get("file_editing_verified")),
            "verification_status": "VERIFIED" if attempt.get("file_editing_verified") else "NOT TESTED",
            "finished_at": str(attempt.get("finished_at")),
        })
        seen.add(key)
        changed = True
    if changed:
        data["attempts"] = rows[-10_000:]
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        _write_json(path, data)


def performance_summary(state_dir: Path) -> dict[str, Any]:
    data = _read_json(state_dir / "route_performance.json", {"attempts": []})
    rows = [row for row in data.get("attempts", []) if isinstance(row, Mapping)]
    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[f"{row.get('provider', 'unknown')} / {row.get('model', 'unknown')}"].append(row)
    routes = []
    for route, values in sorted(grouped.items()):
        completed = [row for row in values if row.get("outcome") == "complete"]
        tried = [row for row in values if not str(row.get("outcome") or "").startswith("skipped")]
        failing = next((n for n, row in enumerate(reversed(tried)) if row.get("outcome") == "complete"), len(tried))
        times = [row["latency_seconds"] for row in values if isinstance(row.get("latency_seconds"), (int, float))]
        exact = [row["exact_tokens"] for row in values if isinstance(row.get("exact_tokens"), int)]
        estimated = [row["estimated_tokens"] for row in values if isinstance(row.get("estimated_tokens"), int)]
        routes.append({
            "route": route,
            "attempts": len(values),
            "successes": len(completed),
            "consecutive_failures": failing,
            "last_attempt_at": str(tried[-1].get("finished_at") or "") if tried else "",
            "success_rate": round(len(completed) / len(values), 3),
            "mean_latency_seconds": round(sum(times) / len(times), 3) if times else None,
            "exact_tokens_reported": sum(exact) if exact else None,
            "estimated_tokens": sum(estimated) if estimated else None,
            "fallback_attempts": sum(bool(row.get("fallback_attempt")) for row in values),
            "tool_events": sum(bool(row.get("tool_event_observed")) for row in values),
            "verified_file_edits": sum(bool(row.get("file_editing_verified")) for row in values),
        })
    return {"attempt_count": len(rows), "routes": routes, "source": "saved ACP/local execution evidence; prompts and responses excluded"}
