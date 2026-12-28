#!/usr/bin/env python3
"""Unified ACP Provider Bridge for AI Agent Orchestrator.

Provides a full, standard ACP (Agent Client Protocol) stdio interface
for Google Gemini, Cohere, Groq, OpenRouter, Cloudflare, and Ollama.
Eliminates broken npm/Cline credit dependencies and connects directly
to the user's verified zero-cost API credentials.
Provides an autonomous multi-turn tool execution loop (up to 8 turns)
supporting file reads, directory inspection, safe atomic writes, surgical
diff patching, and self-healing Python syntax verification.
"""
from __future__ import annotations

import argparse
import builtins
import atexit
from dataclasses import dataclass, field, replace
import email.utils
import hashlib
import http.client
import json
import os
import queue
import random
import re
import shutil
import socket
import subprocess
import symtable
import sys
import tempfile
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

BRIDGE_DIR = Path(__file__).resolve().parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

import orchestrator_runtime
import provider_policy
import provider_streaming
from provider_policy import APPROVED_FREE_MODELS, PROVIDERS, TOKENS_PER_MINUTE, authorize_model_request, normalize_model_id, route_label

try:
    from diff_engine import apply_patch, apply_edit_block, patch_text
except ImportError:
    apply_patch = None  # type: ignore
    apply_edit_block = None  # type: ignore
    patch_text = None  # type: ignore

try:
    import validator
except ImportError:
    validator = None  # type: ignore

import repo_context
import response_grounding

try:
    from ollama_coding_agent import (
        is_binary_file,
        validate_safe_path,
        safe_read_file,
        safe_list_directory,
        safe_write_file,
        safe_replace_file_content,
    )
except ImportError:
    def is_binary_file(path: Path) -> bool:  # type: ignore
        return b"\0" in path.read_bytes()[:8192]

    def validate_safe_path(cwd: Path, rel_path: str, explicit_destination: Optional[Path] = None) -> Tuple[bool, str, Optional[Path]]:  # type: ignore
        if not rel_path or not str(rel_path).strip():
            return False, "Target path is empty", None
        clean_path = str(rel_path).strip().strip("\"'")
        try:
            cand = Path(clean_path).expanduser()
            if not cand.is_absolute():
                cand = (cwd / cand).resolve(strict=False)
            else:
                cand = cand.resolve(strict=False)
        except Exception as exc:
            return False, f"Invalid path syntax: {exc}", None
        root = cwd.resolve(strict=False)
        try:
            cand.relative_to(root)
        except ValueError:
            dest_resolved = explicit_destination.resolve(strict=False) if explicit_destination else None
            if dest_resolved and (cand == dest_resolved or str(cand).startswith(str(dest_resolved))):
                pass
            else:
                return False, f"Path outside workspace root '{root}': '{cand}'", None
        return True, "", cand

    def safe_read_file(path: Path, max_bytes: int = 1_000_000) -> Tuple[bool, str]:  # type: ignore
        try:
            if not path.exists() or not path.is_file():
                return False, f"File does not exist: {path}"
            return True, path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            return False, f"Error reading file '{path}': {exc}"

    def safe_list_directory(path: Path, max_entries: int = 100) -> Tuple[bool, str]:  # type: ignore
        try:
            if not path.exists() or not path.is_dir():
                return False, f"Directory does not exist: {path}"
            entries = []
            for item in sorted(path.iterdir()):
                prefix = "[DIR] " if item.is_dir() else "[FILE]"
                entries.append(f"{prefix} {item.name}")
            return True, "\n".join(entries) if entries else "(empty directory)"
        except Exception as exc:
            return False, f"Error listing directory '{path}': {exc}"

    def safe_write_file(path: Path, content: str) -> Tuple[bool, str, Dict[str, Any]]:  # type: ignore
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            return True, f"File written successfully: {path.name}", {"path": str(path), "size": len(content)}
        except Exception as exc:
            return False, f"Write error for '{path}': {exc}", {}


def permission_response_is_approved(response: Any, request_id: int) -> bool:
    if not isinstance(response, dict) or response.get("id") != request_id:
        return False
    result = response.get("result")
    outcome = result.get("outcome") if isinstance(result, dict) else None
    return (
        isinstance(outcome, dict)
        and outcome.get("outcome") == "selected"
        and outcome.get("optionId") == "allow"
    )


_STD_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_OPENROUTER_REFERER = "http://localhost:8765"
_OPENROUTER_TITLE = "Vega-IDE Orchestrator"

_COOLDOWN_LOCK = threading.Lock()
_CIRCUIT_STORE = orchestrator_runtime.CircuitBreakerStore(BRIDGE_DIR / "state" / "circuit_breakers.json")
_ORIGINAL_URLOPEN = urllib.request.urlopen
_retry_sleep = time.sleep
# cache_key -> (expires_monotonic, [model_id, ...])
_MODEL_DISCOVERY_CACHE: Dict[str, Tuple[float, List[str]]] = {}
_RESOLVED_GEMINI_MODEL_CACHE: Dict[str, str] = {}
_FAILED_GEMINI_MODELS: Dict[str, set[str]] = {}
_VERIFIED_DISCOVERED_MODELS: set[Tuple[str, str]] = set()
_DISCOVERY_TTL_SECONDS = 600.0
_PROVIDER_COOLDOWN_SECONDS = 60.0
_HTTP_CONNECT_TIMEOUT_SECONDS = 8.0
# Longest silence accepted from a provider. A probe or a short question should fail over quickly. Before
# a multi-file edit a model can think for a minute without sending anything, and Gemini does not report it.
ASK_IDLE_SECONDS = 30
EDIT_IDLE_SECONDS = 100
_ZAI_HTTP_TIMEOUT_SECONDS = 30
_TRANSIENT_HTTP_CODES = frozenset({502, 503, 504})
_IMMEDIATE_FAILOVER_HTTP_CODES = frozenset({401, 402, 403, 404, 429})
_SHORT_RETRY_AFTER_LIMIT_SECONDS = 3.0
_STREAM_REJECT_HTTP_CODES = frozenset({400, 422})
_STREAM_REJECT_RE = re.compile(r"(?i)stream|include_usage|reasoning|thinking|chat_template|unrecognized|unsupported|unknown (?:field|name|parameter)|extra (?:fields|inputs)")
# Providers whose endpoint refused a streaming flag, mapped to the ladder step that worked.
_STREAM_LADDER_START: Dict[str, int] = {}


@dataclass
class ProviderCallResult:
    """Structured result returned by all bridge provider callers."""

    text: str = ""
    usage: Dict[str, Any] = field(default_factory=dict)
    finish_reason: Optional[str] = None
    status_code: Optional[int] = None
    retry_after: Optional[float] = None
    error_category: Optional[str] = None
    error_summary: Optional[str] = None
    provider: str = ""
    model: str = ""

    @property
    def ok(self) -> bool:
        return self.error_category is None and bool(self.text.strip())


def _is_token_depleted(finish_reason: Optional[str]) -> bool:
    return str(finish_reason or "").strip().lower() in {"length", "max_tokens"}


def _coerce_provider_result(raw: Any, provider: str = "", model: str = "") -> ProviderCallResult:
    if isinstance(raw, ProviderCallResult):
        return raw
    if isinstance(raw, str):
        return ProviderCallResult(
            text=raw,
            status_code=200,
            finish_reason="stop",
            provider=provider,
            model=model,
        )
    return ProviderCallResult(
        text="",
        error_category="invalid_response",
        error_summary=f"{provider.title()} returned unexpected response type: {type(raw).__name__}",
        provider=provider,
        model=model,
    )


def _get_circuit_store() -> orchestrator_runtime.CircuitBreakerStore:
    return _CIRCUIT_STORE


def _provider_quota_group(provider: str) -> Optional[str]:
    spec = PROVIDERS.get((provider or "").strip().lower())
    return spec.quota_group if spec else None

# Approved NVIDIA routes that answer for a free account, best first. The /models list also names
# models the account may not call; those return 404.
_NVIDIA_UNAVAILABLE: set[str] = set()
_NVIDIA_MODELS: Tuple[str, ...] = (
    "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
)

CASCADE_STAGES: Tuple[Dict[str, Any], ...] = (
    {
        "stage": 1,
        "provider": "gemini",
        "label": "Google Gemini",
        "env_var": "GEMINI_API_KEY",
        "default_model": "gemini-3.5-flash-lite",
    },
    {
        "stage": 2,
        "provider": "github",
        "label": "GitHub Copilot CLI",
        "env_var": "GitHub CLI (copilot.exe)",
        "default_model": "copilot-cli",
    },
    {
        "stage": 3,
        "provider": "groq",
        "label": "Groq",
        "env_var": "GROQ_API_KEY",
        "default_model": "openai/gpt-oss-120b",
    },
    {
        "stage": 4,
        "provider": "cloudflare",
        "label": "Cloudflare Workers AI",
        "env_var": "CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID",
        "default_model": "@cf/zai-org/glm-4.7-flash",
    },
    {
        "stage": 5,
        "provider": "nvidia",
        "label": "Nvidia NIM",
        "env_var": "NVIDIA_API_KEY",
        "default_model": _NVIDIA_MODELS[0],
    },
    {
        "stage": 6,
        "provider": "openrouter",
        "label": "OpenRouter",
        "env_var": "OPENROUTER_API_KEY",
        "default_model": "openrouter/free",
    },
    {
        "stage": 7,
        "provider": "cohere",
        "label": "Cohere",
        "env_var": "COHERE_API_KEY",
        "default_model": "north-mini-code-1-0",
    },
    {
        "stage": 8,
        "provider": "zai",
        "label": "Z.ai",
        "env_var": "ZAI_API_KEY",
        "default_model": "glm-4.5-flash",
    },
    {
        "stage": 9,
        "provider": "ollama",
        "label": "Local Ollama (Fallback)",
        "env_var": "OLLAMA_HOST (local 127.0.0.1:11434)",
        "default_model": "vega:latest",
    },
)


class ProviderCooldownError(RuntimeError):
    """Raised immediately (<0.3s) when a provider is in cooldown or key-invalid state."""


def sanitize_env_value(value: Any) -> str:
    """Strip quotes, spaces, and carriage returns from .env values."""
    text = str(value or "").replace("\r", "").replace("\n", "").strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()
    return text.strip("\"'").strip()


def set_provider_cooldown(
    provider: str,
    seconds: float = _PROVIDER_COOLDOWN_SECONDS,
    reason: str = "COOLDOWN",
    detail: str = "",
    model: str = "",
) -> None:
    prov = (provider or "").strip().lower()
    if not prov or prov == "ollama":
        return
    _get_circuit_store().record_failure(
        prov,
        model or "*",
        detail or reason,
        quota_group=_provider_quota_group(prov),
        duration_override=float(seconds),
        kind_override=reason,
        scope="provider",
        detail=detail[:300],
    )


def get_provider_cooldown(provider: str, model: str = "") -> Optional[Tuple[float, str, str]]:
    prov = (provider or "").strip().lower()
    if not prov or prov == "ollama":
        return None
    is_open, rem, reason, detail = _get_circuit_store().remaining_seconds(
        prov,
        model or "*",
        quota_group=_provider_quota_group(prov),
    )
    if not is_open:
        return None
    return (rem, str(reason or "COOLDOWN"), str(detail or ""))


def clear_provider_cooldowns(provider: Optional[str] = None, model: str = "") -> None:
    store = _get_circuit_store()
    if provider:
        prov = provider.strip().lower()
        store.clear(prov, model, quota_group=_provider_quota_group(prov))
    else:
        store.reset_all()


def _sanitize_error_body(raw_body: str, env_values: Optional[Dict[str, str]] = None) -> str:
    """Extract and sanitize an upstream HTTP error body without leaking credentials."""
    text = str(raw_body or "").strip()
    if not text:
        return ""
    extracted = text
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict):
                parts = [str(err_obj.get(k) or "").strip() for k in ("message", "type", "code", "status") if err_obj.get(k)]
                if parts:
                    extracted = " | ".join(parts)
            elif isinstance(err_obj, str) and err_obj.strip():
                extracted = err_obj.strip()
            else:
                for k in ("message", "detail", "errors"):
                    val = parsed.get(k)
                    if isinstance(val, str) and val.strip():
                        extracted = val.strip()
                        break
                    if isinstance(val, list) and val:
                        first = val[0]
                        if isinstance(first, dict) and first.get("message"):
                            extracted = str(first["message"]).strip()
                            break
                        if isinstance(first, str) and first.strip():
                            extracted = first.strip()
                            break
    except Exception:
        pass
    extracted = re.sub(r"<[^>]+>", " ", extracted)
    extracted = re.sub(r"(?i)bearer\s+[A-Za-z0-9._\-+/=]+", "Bearer [REDACTED]", extracted)
    extracted = re.sub(r"\b(?:sk|gsk|pk|rk|hf|ghp|github_pat)_[A-Za-z0-9_\-]{12,}\b", "[REDACTED]", extracted)
    extracted = re.sub(r"\bsk-[A-Za-z0-9_\-]{16,}\b", "[REDACTED]", extracted)
    extracted = re.sub(r"\bAIza[0-9A-Za-z_\-]{20,}\b", "[REDACTED]", extracted)
    secrets_pool: List[str] = []
    for k in (
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "NVIDIA_API_KEY",
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_API_KEY",
        "ZAI_API_KEY",
        "GLM_API_KEY",
        "COHERE_API_KEY",
    ):
        val = (env_values or {}).get(k) or os.environ.get(k, "")
        clean_val = sanitize_env_value(val)
        if len(clean_val) >= 8:
            secrets_pool.append(clean_val)
    for sec in secrets_pool:
        extracted = extracted.replace(sec, "[REDACTED]")
    extracted = re.sub(r"\s+", " ", extracted).strip()
    return extracted[:400]


def _parse_retry_after(headers: Any) -> Optional[float]:
    """Parse HTTP Retry-After header as seconds (float) if present and valid."""
    if not headers:
        return None
    raw = None
    try:
        raw = headers.get("Retry-After") if hasattr(headers, "get") else None
        if raw is None and hasattr(headers, "get"):
            raw = headers.get("retry-after")
    except Exception:
        return None
    if raw is None:
        return None
    val_str = str(raw).strip()
    if not val_str:
        return None
    try:
        secs = float(val_str)
        return max(0.0, secs)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(val_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return None


def _classify_http_error(code: int, body_text: str) -> str:
    body_lower = str(body_text or "").lower()
    if code == 401:
        return "auth_error"
    if code == 402:
        return "quota_exhausted"
    if code == 403:
        if any(tok in body_lower for tok in ("quota", "credit", "free-models-per-day", "insufficient")):
            return "quota_exhausted"
        return "auth_error"
    if code == 404:
        return "model_not_found"
    if code == 429:
        if any(
            tok in body_lower
            for tok in ("free-models-per-day", "daily quota", "monthly quota", "account quota", "usage limit", "3036")
        ):
            return "shared_quota"
        return "rate_limit"
    if code in _TRANSIENT_HTTP_CODES:
        return "transient_server_error"
    if code == 500:
        return "server_error"
    if code == 400:
        if any(
            tok in body_lower
            for tok in ("api_key_invalid", "invalid api key", "invalid_api_key", "incorrect api key")
        ):
            return "auth_error"
        return "bad_request"
    return "http_error"


def _format_http_error(provider: str, exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        body_hint = ""
        try:
            raw_body = exc.read()
            if isinstance(raw_body, bytes):
                body_hint = _sanitize_error_body(raw_body.decode("utf-8", errors="replace"))
            elif isinstance(raw_body, str):
                body_hint = _sanitize_error_body(raw_body)
        except Exception:
            body_hint = ""
        reason_part = body_hint or str(exc.reason or "Request rejected")
        return f"{provider.title()} HTTP {exc.code}: {reason_part}"
    msg = _sanitize_error_body(str(exc or ""))
    return f"{provider.title()}: {msg[:240]}" if msg else f"{provider.title()} request failed"


def _record_http_error_cooldown(
    provider: str,
    exc: urllib.error.HTTPError,
    *,
    body_text: str = "",
    retry_after: Optional[float] = None,
    model: str = "",
) -> Tuple[str, str]:
    """Record HTTP error cooldown in CircuitBreakerStore; return (category, detail)."""
    code = int(getattr(exc, "code", 0) or 0)
    if not body_text:
        try:
            raw_body = exc.read()
            if isinstance(raw_body, bytes):
                body_text = _sanitize_error_body(raw_body.decode("utf-8", errors="replace"))
            elif isinstance(raw_body, str):
                body_text = _sanitize_error_body(raw_body)
        except Exception:
            body_text = ""
    category = _classify_http_error(code, body_text)
    detail = f"HTTP {code}: {body_text or exc.reason or 'error'}"
    if category == "model_not_found":
        return category, detail
    if category == "auth_error":
        set_provider_cooldown(provider, 300.0, reason="INVALID_KEY", detail=detail, model=model)
    elif category == "shared_quota":
        cd_secs = float(retry_after) if (retry_after and retry_after > 0) else 3600.0
        _get_circuit_store().record_failure(
            provider,
            model or "*",
            detail,
            quota_group=_provider_quota_group(provider),
            duration_override=cd_secs,
            kind_override="shared_quota",
            scope="group" if _provider_quota_group(provider) else "provider",
            detail=detail[:300],
        )
    elif category == "quota_exhausted":
        cd_secs = float(retry_after) if (retry_after and retry_after > 0) else 900.0
        set_provider_cooldown(provider, cd_secs, reason="quota_exhausted", detail=detail, model=model)
    elif category == "rate_limit":
        cd_secs = float(retry_after) if (retry_after and retry_after > 0) else _PROVIDER_COOLDOWN_SECONDS
        set_provider_cooldown(provider, cd_secs, reason="COOLDOWN", detail=detail, model=model)
    elif category == "transient_server_error":
        cd_secs = float(retry_after) if (retry_after and retry_after > 0) else _PROVIDER_COOLDOWN_SECONDS
        set_provider_cooldown(provider, cd_secs, reason="COOLDOWN", detail=detail, model=model)
    elif code == 400:
        set_provider_cooldown(provider, _PROVIDER_COOLDOWN_SECONDS, reason="COOLDOWN", detail=detail, model=model)
    return category, detail


class _SplitTimeoutHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: Optional[int] = None, timeout: float = 30.0, connect_timeout: float = 8.0, **kwargs: Any):
        self._connect_timeout = float(connect_timeout)
        self._read_timeout = float(timeout)
        super().__init__(host, port=port, timeout=self._connect_timeout, **kwargs)

    def connect(self) -> None:
        self.timeout = self._connect_timeout
        super().connect()
        if self.sock is not None:
            self.sock.settimeout(self._read_timeout)
        self.timeout = self._read_timeout


class _SplitTimeoutHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: Optional[int] = None, timeout: float = 30.0, connect_timeout: float = 8.0, **kwargs: Any):
        self._connect_timeout = float(connect_timeout)
        self._read_timeout = float(timeout)
        super().__init__(host, port=port, timeout=self._connect_timeout, **kwargs)

    def connect(self) -> None:
        self.timeout = self._connect_timeout
        super().connect()
        if self.sock is not None:
            self.sock.settimeout(self._read_timeout)
        self.timeout = self._read_timeout


class _SplitTimeoutHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, connect_timeout: float, read_timeout: float):
        super().__init__()
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout

    def http_open(self, req: urllib.request.Request) -> Any:
        def _factory(host: str, **kwargs: Any) -> _SplitTimeoutHTTPConnection:
            kwargs.pop("timeout", None)
            return _SplitTimeoutHTTPConnection(
                host,
                timeout=self._read_timeout,
                connect_timeout=self._connect_timeout,
                **kwargs,
            )

        return self.do_open(_factory, req)


class _SplitTimeoutHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, connect_timeout: float, read_timeout: float):
        super().__init__()
        self._connect_timeout = connect_timeout
        self._read_timeout = read_timeout

    def https_open(self, req: urllib.request.Request) -> Any:
        def _factory(host: str, **kwargs: Any) -> _SplitTimeoutHTTPSConnection:
            kwargs.pop("timeout", None)
            return _SplitTimeoutHTTPSConnection(
                host,
                timeout=self._read_timeout,
                connect_timeout=self._connect_timeout,
                **kwargs,
            )

        return self.do_open(_factory, req, context=self._context)


def _urlopen_with_timeouts(
    req: urllib.request.Request,
    *,
    connect_timeout: float = _HTTP_CONNECT_TIMEOUT_SECONDS,
    read_timeout: float = 30.0,
) -> Any:
    """Perform HTTP request with separate connect (8s) and read (30s) timeouts.

    Falls back to urllib.request.urlopen when tests monkeypatch it.
    """
    if urllib.request.urlopen is not _ORIGINAL_URLOPEN:
        return urllib.request.urlopen(req, timeout=read_timeout)
    opener = urllib.request.build_opener(
        _SplitTimeoutHTTPHandler(connect_timeout, read_timeout),
        _SplitTimeoutHTTPSHandler(connect_timeout, read_timeout),
    )
    return opener.open(req, timeout=read_timeout)


def _http_post_json(
    provider: str,
    model: str,
    req: urllib.request.Request,
    *,
    read_timeout: float = 30.0,
    connect_timeout: float = _HTTP_CONNECT_TIMEOUT_SECONDS,
    max_transient_retries: int = 2,
    record_cooldown_codes: bool = True,
    reader: Optional[Callable[[Any], Any]] = None,
    may_step_down: bool = False,
    has_output: Callable[[], bool] = lambda: False,
) -> Tuple[Optional[int], Optional[Dict[str, Any]], Optional[ProviderCallResult]]:
    """POST JSON with 1-2 short jittered retries ONLY on 502/503/504 (and single retry for 429 Retry-After <= 3s).

    Fails over immediately on 401/402/403/404/429 (unless Retry-After <= 3s) and preserves sanitized error bodies.
    ``reader`` consumes a streamed body. ``may_step_down`` reports a refused stream flag as category
    ``stream_rejected`` without a cooldown, so the caller can resend a plainer request. Once ``has_output``
    is true the request is never resent, because the UI has already shown part of the answer.
    """
    for attempt in range(max_transient_retries + 1):
        try:
            with (
                provider_streaming.stream_limits(
                    max(provider_streaming.MAX_STREAM_SECONDS, read_timeout + provider_streaming.WRITING_GRACE_SECONDS),
                    extend_while_writing=True,
                ),
                _urlopen_with_timeouts(req, connect_timeout=connect_timeout, read_timeout=read_timeout) as resp,
            ):
                status = int(getattr(resp, "status", 200) or 200)
                parsed = reader(resp) if reader is not None else json.loads(resp.read().decode("utf-8"))
            if not isinstance(parsed, dict):
                return status, None, ProviderCallResult(
                    status_code=status,
                    error_category="invalid_response",
                    error_summary=f"{provider.title()} returned an invalid JSON response object",
                    provider=provider,
                    model=model,
                )
            return status, parsed, None
        except urllib.error.HTTPError as he:
            code = int(getattr(he, "code", 0) or 0)
            raw_body = ""
            try:
                b = he.read()
                raw_body = b.decode("utf-8", errors="replace") if isinstance(b, bytes) else str(b or "")
            except Exception:
                raw_body = ""
            sanitized_body = _sanitize_error_body(raw_body)
            retry_after = _parse_retry_after(getattr(he, "headers", None))
            category = _classify_http_error(code, sanitized_body)
            reason_text = sanitized_body or str(he.reason or "Request rejected")
            error_summary = f"{provider.title()} HTTP {code}: {reason_text}"

            if (
                may_step_down
                and code in _STREAM_REJECT_HTTP_CODES
                and (not sanitized_body or _STREAM_REJECT_RE.search(sanitized_body))
            ):
                return code, None, ProviderCallResult(
                    status_code=code,
                    error_category="stream_rejected",
                    error_summary=error_summary,
                    provider=provider,
                    model=model,
                )

            if code in _TRANSIENT_HTTP_CODES and attempt < max_transient_retries and not has_output():
                delay = min(2.0, 0.35 * (2 ** attempt) + random.uniform(0.05, 0.25))
                _retry_sleep(delay)
                continue

            if (
                code == 429
                and attempt == 0
                and not has_output()
                and retry_after is not None
                and 0.0 < retry_after <= _SHORT_RETRY_AFTER_LIMIT_SECONDS
            ):
                _retry_sleep(retry_after)
                continue

            if record_cooldown_codes and code in {400, 401, 402, 403, 429, 502, 503, 504}:
                _record_http_error_cooldown(
                    provider,
                    he,
                    body_text=sanitized_body,
                    retry_after=retry_after,
                    model=model,
                )
            return code, None, ProviderCallResult(
                status_code=code,
                retry_after=retry_after,
                error_category=category,
                error_summary=error_summary,
                provider=provider,
                model=model,
            )
        except provider_streaming.OversizedEditError as oe:
            return None, None, ProviderCallResult(
                error_category="oversized_edit", error_summary=str(oe), provider=provider, model=model
            )
        except provider_streaming.RepeatedOutputError as re_err:
            return None, None, ProviderCallResult(
                text=re_err.answer,
                error_category="repeated_output",
                error_summary=f"{provider.title()} request stopped: {re_err}",
                provider=provider,
                model=model,
            )
        except (provider_streaming.StreamCancelledError, provider_streaming.StreamDeadlineError) as se:
            cancelled = isinstance(se, provider_streaming.StreamCancelledError)
            return None, None, ProviderCallResult(
                error_category="cancelled" if cancelled else "timeout",
                error_summary=f"{provider.title()} request stopped: {se}",
                provider=provider,
                model=model,
            )
        except (TimeoutError, socket.timeout):
            return None, None, ProviderCallResult(
                error_category="timeout",
                error_summary=f"{provider.title()} request timed out after {int(read_timeout)}s",
                provider=provider,
                model=model,
            )
        except urllib.error.URLError as ue:
            reason = getattr(ue, "reason", ue)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                return None, None, ProviderCallResult(
                    error_category="timeout",
                    error_summary=f"{provider.title()} request timed out after {int(read_timeout)}s",
                    provider=provider,
                    model=model,
                )
            return None, None, ProviderCallResult(
                error_category="network_error",
                error_summary=f"{provider.title()} network error: {_sanitize_error_body(str(reason))}",
                provider=provider,
                model=model,
            )
        except json.JSONDecodeError as je:
            return None, None, ProviderCallResult(
                error_category="invalid_response",
                error_summary=f"{provider.title()} returned invalid JSON: {je}",
                provider=provider,
                model=model,
            )
        except (OSError, http.client.HTTPException) as oe:
            return None, None, ProviderCallResult(
                error_category="network_error",
                error_summary=f"{provider.title()} connection error: {_sanitize_error_body(str(oe))}",
                provider=provider,
                model=model,
            )
    return None, None, ProviderCallResult(
        error_category="transient_server_error",
        error_summary=f"{provider.title()} failed after {max_transient_retries} retries",
        provider=provider,
        model=model,
    )


def _post_streaming(
    provider: str,
    model: str,
    ladder: List[urllib.request.Request],
    telemetry: provider_streaming.CallTelemetry,
    reader: Callable[[Any, provider_streaming.DeltaCallback], Any],
    *,
    read_timeout: float,
    record_cooldown_codes: bool = True,
) -> Tuple[Optional[int], Optional[Dict[str, Any]], Optional[ProviderCallResult]]:
    """Send the richest streaming request the endpoint accepts, stepping down to a plain one if refused."""
    step = min(_STREAM_LADDER_START.get(provider, 0), len(ladder) - 1)
    while True:
        status, data, err = _http_post_json(
            provider,
            model,
            ladder[step],
            read_timeout=read_timeout,
            connect_timeout=_HTTP_CONNECT_TIMEOUT_SECONDS,
            record_cooldown_codes=record_cooldown_codes,
            reader=lambda resp: reader(resp, telemetry.on_delta),
            may_step_down=step < len(ladder) - 1,
            has_output=lambda: telemetry.output_chars > 0,
        )
        if err is not None and err.error_category == "stream_rejected":
            step += 1
            continue
        if err is None and step:
            _STREAM_LADDER_START[provider] = step
        return status, data, err


def _finish_call(telemetry: provider_streaming.CallTelemetry, result: ProviderCallResult) -> ProviderCallResult:
    telemetry.finish(
        result.usage,
        result.text,
        failed=result.error_category is not None,
        rejected=result.error_category is not None and result.status_code not in (None, 200),
    )
    return result


def load_env() -> Dict[str, str]:
    env: Dict[str, str] = {}
    env_file = BRIDGE_DIR / ".env"
    if env_file.exists():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.replace("\r", "").strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k = sanitize_env_value(k)
                    v = sanitize_env_value(v)
                    if k:
                        env[k] = v
                        if not os.environ.get(k):
                            os.environ[k] = v
        except Exception:
            pass
    for key_name in (
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "NVIDIA_API_KEY",
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_API_KEY",
        "CLOUDFLARE_ACCOUNT_ID",
        "ZAI_API_KEY",
        "GLM_API_KEY",
        "COHERE_API_KEY",
    ):
        val = sanitize_env_value(env.get(key_name) or os.environ.get(key_name, ""))
        if val:
            env[key_name] = val
    if not env.get("CLOUDFLARE_API_TOKEN") and env.get("CLOUDFLARE_API_KEY"):
        env["CLOUDFLARE_API_TOKEN"] = env["CLOUDFLARE_API_KEY"]
    if not env.get("ZAI_API_KEY") and env.get("GLM_API_KEY"):
        env["ZAI_API_KEY"] = env["GLM_API_KEY"]
    return env


def _discover_groq_models(api_key: str, timeout: int = 10) -> List[str]:
    cache_key = f"groq:{hashlib.sha256(api_key.encode('utf-8')).hexdigest()[:12]}"
    now = time.monotonic()
    with _COOLDOWN_LOCK:
        cached = _MODEL_DISCOVERY_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return list(cached[1])
    url = "https://api.groq.com/openai/v1/models"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": _STD_USER_AGENT,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        rows = data.get("data") if isinstance(data, dict) else []
        ids = [
            str(r.get("id", "")).strip()
            for r in (rows or [])
            if isinstance(r, dict) and r.get("active", True) and r.get("id")
        ]
        if ids:
            with _COOLDOWN_LOCK:
                _MODEL_DISCOVERY_CACHE[cache_key] = (now + _DISCOVERY_TTL_SECONDS, list(ids))
        return ids
    except Exception:
        return []


def _select_best_groq_model(requested_model: str, api_key: str) -> Tuple[str, bool]:
    """Return (selected_model, catalog_verified) for Groq using 10-min cached /models discovery."""
    preferred = [
        "openai/gpt-oss-120b",
        "llama-3.3-70b-versatile",
        "qwen/qwen3-32b",
        "llama-3.1-8b-instant",
    ]
    approved = APPROVED_FREE_MODELS.get("groq", frozenset())
    active = _discover_groq_models(api_key)
    if active:
        active_lower = {m.lower(): m for m in active}
        if requested_model and requested_model.lower() in active_lower:
            return active_lower[requested_model.lower()], True
        for cand in preferred:
            if cand.lower() in active_lower:
                return active_lower[cand.lower()], True
        chat_candidates = [
            m for m in active
            if not any(bad in m.lower() for bad in ("whisper", "guard", "tts", "safeguard", "orpheus"))
        ]
        if chat_candidates:
            return chat_candidates[0], True
    if requested_model and requested_model.lower() in approved:
        return requested_model, False
    return "openai/gpt-oss-120b", False


def _gemini_key_hash(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]


def _clear_gemini_cache(api_key: str) -> None:
    kh = _gemini_key_hash(api_key)
    with _COOLDOWN_LOCK:
        _MODEL_DISCOVERY_CACHE.pop(f"gemini:{kh}", None)
        _RESOLVED_GEMINI_MODEL_CACHE.pop(kh, None)


def _discover_gemini_models(api_key: str, timeout: int = 10, force_refresh: bool = False) -> List[str]:
    kh = _gemini_key_hash(api_key)
    cache_key = f"gemini:{kh}"
    now = time.monotonic()
    if not force_refresh:
        with _COOLDOWN_LOCK:
            cached = _MODEL_DISCOVERY_CACHE.get(cache_key)
            if cached and cached[0] > now:
                return list(cached[1])
    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={urllib.parse.quote(api_key, safe='')}"
    req = urllib.request.Request(url, headers={"User-Agent": _STD_USER_AGENT}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        rows = data.get("models") if isinstance(data, dict) else []
        ids: List[str] = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            methods = row.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = str(row.get("name", "")).strip()
            if name.startswith("models/"):
                name = name[len("models/"):]
            if name:
                ids.append(name)
        if ids:
            with _COOLDOWN_LOCK:
                _MODEL_DISCOVERY_CACHE[cache_key] = (now + _DISCOVERY_TTL_SECONDS, list(ids))
        return ids
    except Exception:
        return []


def _gemini_model_candidates(preferred_model: str, api_key: str, force_refresh: bool = False) -> Tuple[List[str], bool]:
    """Return ordered text generateContent Gemini models from live discovery and fallback preferences."""
    clean_req = preferred_model[len("models/"):] if preferred_model.startswith("models/") else preferred_model
    kh = _gemini_key_hash(api_key)
    with _COOLDOWN_LOCK:
        persisted = _RESOLVED_GEMINI_MODEL_CACHE.get(kh, "")
        failed_set = set(_FAILED_GEMINI_MODELS.get(kh, set()))

    active = _discover_gemini_models(api_key, force_refresh=force_refresh)
    if not active:
        fallback_list = [
            m
            for m in (
                persisted,
                clean_req,
                "gemini-3.5-flash-lite",
                "gemini-4-hydrogen",
                "gemini-3.8-flash",
            )
            if m and m.lower() not in failed_set
        ]
        return (fallback_list or [clean_req or "gemini-3.5-flash-lite"]), False

    def _is_text_gemini(m: str) -> bool:
        ml = m.lower()
        if not ml.startswith("gemini-"):
            return False
        bad_tokens = (
            "embedding", "-tts", "-image", "transcribe", "robotics",
            "computer-use", "lyria", "nano-banana", "omni", "antigravity",
            "deep-research", "aqa",
        )
        return not any(tok in ml for tok in bad_tokens)

    def _version_sort_key(m: str) -> Tuple[int, float, int, str]:
        ml = m.lower()
        tier_score = 3 if "flash" in ml and "lite" not in ml else (2 if "flash-lite" in ml else (1 if "pro" in ml else 0))
        ver_match = re.match(r"gemini-(\d+(?:\.\d+)?)", ml)
        ver_num = float(ver_match.group(1)) if ver_match else 0.0
        stable_score = 0 if ("preview" in ml or "exp" in ml) else 1
        return (tier_score, ver_num, stable_score, ml)

    text_models = [m for m in active if _is_text_gemini(m)]
    if not text_models:
        text_models = [m for m in active if "embedding" not in m.lower() and "-tts" not in m.lower()] or list(active)

    active_lower = {m.lower(): m for m in text_models}
    ordered: List[str] = []

    def _add(slug: str) -> None:
        if not slug:
            return
        canon = active_lower.get(slug.lower(), slug if slug in active else "")
        if canon and canon.lower() not in failed_set and canon not in ordered:
            ordered.append(canon)

    _add(persisted)

    # Prefer known-working fast flash models first so the first probe succeeds
    # without wasting time on deprecated or non-existent model IDs.
    for fixed in (
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
    ):
        _add(fixed)
    if clean_req and "preview" not in clean_req.lower():
        _add(clean_req)
    for m in sorted(text_models, key=_version_sort_key, reverse=True):
        _add(m)

    if not ordered:
        ordered = [clean_req or text_models[0]]
    return ordered, True


def resolve_gemini_model(preferred_model: str, api_key: str, *, force_refresh: bool = False) -> Tuple[str, bool]:
    """Resolve the newest non-deprecated live generateContent model for Google Gemini."""
    candidates, verified = _gemini_model_candidates(preferred_model, sanitize_env_value(api_key), force_refresh=force_refresh)
    return candidates[0], verified


def _select_best_gemini_model(requested_model: str, api_key: str) -> Tuple[str, bool]:
    return resolve_gemini_model(requested_model, api_key)


def _call_openrouter_via_curl(
    url: str,
    payload: Dict[str, Any],
    api_key: str,
    timeout: int = 30,
) -> Optional[Dict[str, Any]]:
    curl_exe = shutil.which("curl.exe") or shutil.which("curl")
    if not curl_exe:
        return None
    cmd = [
        curl_exe,
        "-sS",
        "--max-time",
        str(max(5, int(timeout))),
        "-X",
        "POST",
        url,
        "-H",
        "Content-Type: application/json",
        "-H",
        f"Authorization: Bearer {api_key}",
        "-H",
        f"HTTP-Referer: {_OPENROUTER_REFERER}",
        "-H",
        f"X-Title: {_OPENROUTER_TITLE}",
        "-H",
        f"User-Agent: {_STD_USER_AGENT}",
        "-d",
        json.dumps(payload, ensure_ascii=False),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout + 5, shell=False)
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return None
        parsed = json.loads(proc.stdout)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _check_bridge_authorization(provider: str, model: str, catalog_verified: bool = False) -> None:
    decision = authorize_model_request(provider, model)
    if decision.eligible:
        return
    if catalog_verified or (provider.lower(), model.lower()) in _VERIFIED_DISCOVERED_MODELS:
        if getattr(decision, "status", "") != "PAID":
            return
    raise RuntimeError(f"Zero-cost policy blocked {provider} model: {decision.reason}")


def _extract_openai_chat_meta(data: Dict[str, Any]) -> Tuple[str, Optional[str], Dict[str, Any]]:
    choices = data.get("choices")
    finish_reason: Optional[str] = None
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        fr = choices[0].get("finish_reason")
        if fr is not None:
            finish_reason = str(fr)
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return _extract_openai_chat_text(data), finish_reason, usage


def _call_gemini_once(
    clean_model: str,
    messages: List[Dict[str, str]],
    clean_key: str,
    timeout: int,
    catalog_verified: bool,
) -> ProviderCallResult:
    if catalog_verified:
        _VERIFIED_DISCOVERED_MODELS.add(("gemini", clean_model.lower()))
    _check_bridge_authorization("gemini", clean_model, catalog_verified=catalog_verified)
    base_url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(clean_model, safe='-_.')}"

    contents: List[Dict[str, Any]] = []
    system_parts: List[str] = []
    for m in messages:
        role = m.get("role", "user")
        content = str(m.get("content", ""))
        text_val = content.strip() or "Hello"
        if role == "system":
            system_parts.append(text_val)
        elif role in ("assistant", "model"):
            contents.append({"role": "model", "parts": [{"text": text_val}]})
        else:
            contents.append({"role": "user", "parts": [{"text": text_val}]})

    # Merge consecutive identical roles for Gemini API format conformance
    merged: List[Dict[str, Any]] = []
    for c in contents:
        if merged and merged[-1]["role"] == c["role"]:
            merged[-1]["parts"][0]["text"] += "\n\n" + c["parts"][0]["text"]
        else:
            merged.append(c)
    if not merged:
        merged = [{"role": "user", "parts": [{"text": "Continue"}]}]
    elif merged[0]["role"] != "user":
        merged.insert(0, {"role": "user", "parts": [{"text": "Hello"}]})

    payload: Dict[str, Any] = {
        "contents": merged,
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": GEMINI_OUTPUT_TOKENS},
    }
    if system_parts:
        sys_text = "\n\n".join(system_parts)
        payload["systemInstruction"] = {"parts": [{"text": sys_text}]}

    ladder = [
        urllib.request.Request(
            base_url + suffix,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": clean_key,
                "User-Agent": _STD_USER_AGENT,
            },
            method="POST",
        )
        for suffix in (":streamGenerateContent?alt=sse", ":generateContent")
    ]
    telemetry = provider_streaming.CallTelemetry("gemini", clean_model, messages)
    status_code, data, err_result = _post_streaming(
        "gemini",
        clean_model,
        ladder,
        telemetry,
        provider_streaming.read_gemini_stream,
        read_timeout=float(timeout),
        record_cooldown_codes=False,
    )
    if err_result is not None:
        return _finish_call(telemetry, err_result)
    assert data is not None
    candidates_list = data.get("candidates", [])
    if not candidates_list:
        return _finish_call(telemetry, ProviderCallResult(
            status_code=status_code,
            error_category="empty_response",
            error_summary="Gemini returned no candidates",
            provider="gemini",
            model=clean_model,
        ))
    cand0 = candidates_list[0] if isinstance(candidates_list[0], dict) else {}
    finish_reason = str(cand0.get("finishReason")) if cand0.get("finishReason") is not None else None
    usage = data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {}
    parts = (cand0.get("content") or {}).get("parts", []) if isinstance(cand0.get("content"), dict) else []
    text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
    if not text:
        return _finish_call(telemetry, ProviderCallResult(
            status_code=status_code,
            finish_reason=finish_reason,
            usage=usage,
            error_category="empty_response",
            error_summary="Gemini returned no text content",
            provider="gemini",
            model=clean_model,
        ))
    return _finish_call(telemetry, ProviderCallResult(
        text=text,
        usage=usage,
        finish_reason=finish_reason,
        status_code=status_code,
        provider="gemini",
        model=clean_model,
    ))


# Large enough for a real multi-file edit. Gemini was cut off at 4096 in the middle of one.
OUTPUT_TOKENS = 8192
GEMINI_OUTPUT_TOKENS = 16384
# Files named in the task are sent with it, up to this size, which saves a round of reading.
PRELOAD_CHARS = 60_000
# Files a model asks for in one step stop being added after this much text.
READ_CHARS_PER_STEP = 120_000
# Kept free for the answer when checking a request against a tokens-per-minute limit.
REPLY_RESERVE_TOKENS = 1000


def _request_options(provider: str, model: str) -> Dict[str, Any]:
    """Output limit and thinking settings. Left alone, these models can think until their time is up."""
    if provider == "openrouter":
        return {"max_tokens": OUTPUT_TOKENS, "reasoning": {"enabled": False}}
    if provider == "nvidia":
        options: Dict[str, Any] = {"max_tokens": OUTPUT_TOKENS}
        if "/nemotron-3" in model:
            options.update(reasoning_budget=512, chat_template_kwargs={"enable_thinking": True})
        return options
    if provider == "cloudflare":
        return {"max_tokens": OUTPUT_TOKENS, "chat_template_kwargs": {"enable_thinking": False}}
    if provider == "groq" and "gpt-oss" in model:
        return {"reasoning_effort": "low"}
    return {}


def call_gemini(model: str, messages: str | List[Dict[str, str]], api_key: str, timeout: int = 30) -> ProviderCallResult:
    clean_key = sanitize_env_value(api_key)
    kh = _gemini_key_hash(clean_key)
    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]

    clean_model, catalog_verified = resolve_gemini_model(model, clean_key)
    primary_timeout = max(int(timeout), 1)
    # The first model may use all of its time and still leave some for a second one.
    wall_deadline = time.monotonic() + min(
        45 if primary_timeout <= ASK_IDLE_SECONDS else primary_timeout + 60, provider_streaming.seconds_left()
    )
    first_res = _call_gemini_once(clean_model, messages, clean_key, primary_timeout, catalog_verified)
    if first_res.error_category in {"oversized_edit", "repeated_output"}:
        return first_res
    if first_res.ok or _is_token_depleted(first_res.finish_reason):
        with _COOLDOWN_LOCK:
            _RESOLVED_GEMINI_MODEL_CACHE[kh] = clean_model
        return first_res

    # Fail over immediately on auth, quota, forbidden, or rate-limit errors.
    if first_res.status_code in {401, 402, 403, 429} or first_res.error_category in {
        "auth_error",
        "quota_exhausted",
        "shared_quota",
        "rate_limit",
    }:
        if first_res.status_code is not None:
            fake_exc = urllib.error.HTTPError("https://generativelanguage.googleapis.com", first_res.status_code, first_res.error_summary or "error", {}, None)
            _record_http_error_cooldown(
                "gemini",
                fake_exc,
                body_text=first_res.error_summary or "",
                retry_after=first_res.retry_after,
                model=clean_model,
            )
        return first_res

    # Only fall back to another Gemini model on 404 or timeout/network/transient server error.
    with _COOLDOWN_LOCK:
        _FAILED_GEMINI_MODELS.setdefault(kh, set()).add(clean_model.lower())
    is_404 = first_res.status_code == 404
    if is_404:
        _clear_gemini_cache(clean_key)

    candidates, retry_verified = _gemini_model_candidates(model, clean_key, force_refresh=is_404)
    last_res = first_res
    max_fallbacks = 1 if is_404 else 2
    tried = 0
    for cand in candidates:
        if cand.lower() == clean_model.lower():
            continue
        if tried >= max_fallbacks or time.monotonic() >= wall_deadline:
            break
        remaining_budget = int(min(primary_timeout, wall_deadline - time.monotonic()))
        if tried and remaining_budget < 10:
            break  # too short for an answer; the next provider gets the time instead
        remaining_budget = max(5, remaining_budget)
        tried += 1
        cand_res = _call_gemini_once(cand, messages, clean_key, remaining_budget, retry_verified)
        if cand_res.ok or _is_token_depleted(cand_res.finish_reason):
            with _COOLDOWN_LOCK:
                _RESOLVED_GEMINI_MODEL_CACHE[kh] = cand
            return cand_res
        last_res = cand_res
        if cand_res.status_code in {401, 402, 403, 429} or cand_res.error_category in {
            "auth_error",
            "quota_exhausted",
            "shared_quota",
            "rate_limit",
        }:
            break
        with _COOLDOWN_LOCK:
            _FAILED_GEMINI_MODELS.setdefault(kh, set()).add(cand.lower())

    if last_res.status_code is not None and last_res.status_code in {400, 401, 402, 403, 429, 502, 503, 504}:
        fake_exc = urllib.error.HTTPError("https://generativelanguage.googleapis.com", last_res.status_code, last_res.error_summary or "error", {}, None)
        _record_http_error_cooldown(
            "gemini",
            fake_exc,
            body_text=last_res.error_summary or "",
            retry_after=last_res.retry_after,
            model=last_res.model or clean_model,
        )
    return last_res


def call_cohere(model: str, messages: str | List[Dict[str, str]], api_key: str, timeout: int = 30) -> ProviderCallResult:
    clean_key = sanitize_env_value(api_key)
    decision = authorize_model_request("cohere", model)
    if not decision.eligible:
        raise RuntimeError(f"Zero-cost policy blocked Cohere model: {decision.reason}")

    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]

    url = "https://api.cohere.com/v2/chat"
    cohere_msgs: List[Dict[str, str]] = []
    for m in messages:
        role = m.get("role", "user")
        if role not in {"user", "assistant", "system"}:
            role = "user"
        cohere_msgs.append({"role": role, "content": str(m.get("content", ""))})

    candidate_models = [model] if model else ["north-mini-code-1-0"]
    for alt in ("north-mini-code-1-0", "command-a-03-2025"):
        if alt not in candidate_models:
            candidate_models.append(alt)

    last_res: Optional[ProviderCallResult] = None
    for cand_model in candidate_models:
        if not authorize_model_request("cohere", cand_model).eligible:
            continue
        payload = {"model": cand_model, "messages": cohere_msgs}
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {clean_key}",
                "Content-Type": "application/json",
                "User-Agent": _STD_USER_AGENT,
            },
            method="POST",
        )
        telemetry = provider_streaming.CallTelemetry("cohere", cand_model, cohere_msgs)
        status_code, data, err_res = _http_post_json(
            "cohere",
            cand_model,
            req,
            read_timeout=float(timeout),
            connect_timeout=_HTTP_CONNECT_TIMEOUT_SECONDS,
        )
        if err_res is not None:
            last_res = _finish_call(telemetry, err_res)
            if err_res.status_code in _IMMEDIATE_FAILOVER_HTTP_CODES or err_res.status_code == 400:
                if err_res.status_code != 404:
                    return err_res
            continue
        assert data is not None
        msg = data.get("message", {})
        content = msg.get("content", [])
        text = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        finish_reason = str(data.get("finish_reason")) if data.get("finish_reason") is not None else None
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        if text.strip():
            return _finish_call(telemetry, ProviderCallResult(
                text=text,
                usage=usage,
                finish_reason=finish_reason,
                status_code=status_code,
                provider="cohere",
                model=cand_model,
            ))
        last_res = _finish_call(telemetry, ProviderCallResult(
            status_code=status_code,
            finish_reason=finish_reason,
            usage=usage,
            error_category="empty_response",
            error_summary="Cohere returned empty content",
            provider="cohere",
            model=cand_model,
        ))
    if last_res is not None:
        return last_res
    return ProviderCallResult(
        error_category="empty_response",
        error_summary="Cohere returned no content",
        provider="cohere",
        model=model,
    )


def _extract_openai_chat_text(data: Dict[str, Any]) -> str:
    choices = data.get("choices")
    content: Any = ""
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg_obj = choices[0].get("message")
        msg_obj = msg_obj if isinstance(msg_obj, dict) else {}
        content = msg_obj.get("content")
        if isinstance(content, list):
            content = "".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type", "text") in {"text", "output_text"}
            )
        elif not isinstance(content, str):
            content = ""
        if not content.strip():
            content = msg_obj.get("reasoning") or msg_obj.get("reasoning_content") or ""
    if not str(content).strip():
        result = data.get("result")
        if isinstance(result, dict):
            content = result.get("response") or ""
    return str(content)


def call_openai_compatible(
    url: str,
    model: str,
    messages: str | List[Dict[str, str]],
    api_key: str,
    timeout: int = 30,
    provider: str | None = None,
) -> ProviderCallResult:
    allowed_providers = {"openrouter", "groq", "zai", "nvidia", "cloudflare"}
    if provider not in allowed_providers:
        raise RuntimeError("Zero-cost policy blocked an unregistered OpenAI-compatible provider")
    clean_key = sanitize_env_value(api_key)
    _check_bridge_authorization(provider, model, catalog_verified=(provider, model.lower()) in _VERIFIED_DISCOVERED_MODELS)

    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]

    std_msgs: List[Dict[str, str]] = []
    for m in messages:
        role = m.get("role", "user")
        if role not in {"user", "assistant", "system"}:
            role = "user"
        std_msgs.append({"role": role, "content": str(m.get("content", ""))})

    payload = {
        "model": model,
        "messages": std_msgs,
        "temperature": 0.2,
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": _STD_USER_AGENT,
    }
    if provider == "openrouter":
        headers["HTTP-Referer"] = _OPENROUTER_REFERER
        headers["X-Title"] = _OPENROUTER_TITLE
    if clean_key:
        headers["Authorization"] = f"Bearer {clean_key}"

    options = _request_options(provider, model)
    ladder = [
        urllib.request.Request(
            url,
            data=json.dumps({**payload, **flags}).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        for flags in (
            *([{"stream": True, "stream_options": {"include_usage": True}, **options}] if options else []),
            {"stream": True, "stream_options": {"include_usage": True}},
            {"stream": True},
            {},
        )
    ]
    telemetry = provider_streaming.CallTelemetry(provider, model, std_msgs)
    status_code, data, err_res = _post_streaming(
        provider,
        model,
        ladder,
        telemetry,
        provider_streaming.read_openai_stream,
        read_timeout=float(timeout),
    )
    if err_res is not None:
        if provider == "openrouter" and err_res.status_code == 403:
            curl_data = _call_openrouter_via_curl(url, payload, clean_key, timeout=timeout)
            if isinstance(curl_data, dict) and not curl_data.get("error"):
                text, finish_reason, usage = _extract_openai_chat_meta(curl_data)
                if text.strip():
                    return _finish_call(telemetry, ProviderCallResult(
                        text=text,
                        usage=usage,
                        finish_reason=finish_reason,
                        status_code=200,
                        provider=provider,
                        model=model,
                    ))
        return _finish_call(telemetry, err_res)

    assert data is not None
    content, finish_reason, usage = _extract_openai_chat_meta(data)
    if not content.strip():
        return _finish_call(telemetry, ProviderCallResult(
            status_code=status_code,
            finish_reason=finish_reason,
            usage=usage,
            error_category="empty_response",
            error_summary=f"{provider.title()} returned empty content",
            provider=provider,
            model=model,
        ))
    return _finish_call(telemetry, ProviderCallResult(
        text=content,
        usage=usage,
        finish_reason=finish_reason,
        status_code=status_code,
        provider=provider,
        model=model,
    ))


def call_openrouter(model: str, messages: str | List[Dict[str, str]], api_key: str, timeout: int = 30) -> ProviderCallResult:
    clean_key = sanitize_env_value(api_key)
    url = "https://openrouter.ai/api/v1/chat/completions"
    target_model = model or "openrouter/free"
    res = _coerce_provider_result(
        call_openai_compatible(url, target_model, messages, clean_key, timeout=timeout, provider="openrouter"),
        provider="openrouter",
        model=target_model,
    )
    if res.ok or _is_token_depleted(res.finish_reason):
        return res
    # Never clear OpenRouter cooldowns on error and never retry on 401/402/403/429/shared_quota.
    if (
        target_model != "openrouter/free"
        and res.status_code in {400, 404}
        and res.error_category in {"model_not_found", "bad_request"}
    ):
        return _coerce_provider_result(
            call_openai_compatible(url, "openrouter/free", messages, clean_key, timeout=timeout, provider="openrouter"),
            provider="openrouter",
            model="openrouter/free",
        )
    return res


_GROQ_RECENT: List[Tuple[float, int]] = []


def call_groq(model: str, messages: str | List[Dict[str, str]], api_key: str, timeout: int = 30) -> ProviderCallResult:
    """Call Groq, unless the request cannot fit in what is left of this minute's token limit."""
    limit = TOKENS_PER_MINUTE["groq"]
    texts = [messages] if isinstance(messages, str) else [str(m.get("content") or "") for m in messages]
    need = provider_streaming.estimate_tokens(sum(map(len, texts))) + REPLY_RESERVE_TOKENS
    now = time.monotonic()
    _GROQ_RECENT[:] = [(at, used) for at, used in _GROQ_RECENT if now - at < 60]
    recent = sum(used for _, used in _GROQ_RECENT)
    if need + recent > limit:
        return ProviderCallResult(
            error_category="request_too_large",
            error_summary=(
                f"Not sent: Groq allows {limit} tokens a minute, this step needs about {need} "
                f"and {recent} were just used"
            ),
            provider="groq",
            model=model,
        )
    res = _call_groq(model, messages, api_key, timeout)
    if res.ok:
        usage = provider_streaming.normalize_usage(res.usage)
        _GROQ_RECENT.append((time.monotonic(), usage[2] if usage else need))
    return res


def _call_groq(model: str, messages: str | List[Dict[str, str]], api_key: str, timeout: int) -> ProviderCallResult:
    clean_key = sanitize_env_value(api_key)
    clean_model, catalog_verified = _select_best_groq_model(model, clean_key)
    if catalog_verified:
        _VERIFIED_DISCOVERED_MODELS.add(("groq", clean_model.lower()))
    res = _coerce_provider_result(
        call_openai_compatible(
            "https://api.groq.com/openai/v1/chat/completions",
            clean_model,
            messages,
            clean_key,
            timeout=timeout,
            provider="groq",
        ),
        provider="groq",
        model=clean_model,
    )
    if res.ok or _is_token_depleted(res.finish_reason):
        return res
    if (
        res.status_code in {400, 404}
        and res.error_category in {"model_not_found", "bad_request"}
        and clean_model != "openai/gpt-oss-120b"
    ):
        return _coerce_provider_result(
            call_openai_compatible(
                "https://api.groq.com/openai/v1/chat/completions",
                "openai/gpt-oss-120b",
                messages,
                clean_key,
                timeout=timeout,
                provider="groq",
            ),
            provider="groq",
            model="openai/gpt-oss-120b",
        )
    return res


def call_nvidia(model: str, messages: str | List[Dict[str, str]], api_key: str, timeout: int = 30) -> ProviderCallResult:
    clean_key = sanitize_env_value(api_key)
    url = "https://integrate.api.nvidia.com/v1/chat/completions"
    candidates = list(dict.fromkeys([model or _NVIDIA_MODELS[0], *_NVIDIA_MODELS]))
    with _COOLDOWN_LOCK:
        # A 404 means this account cannot call the model, so asking again is a wasted round trip.
        candidates = [m for m in candidates if m not in _NVIDIA_UNAVAILABLE] or candidates[:1]
    for cand in candidates:
        res = _coerce_provider_result(
            call_openai_compatible(url, cand, messages, clean_key, timeout=timeout, provider="nvidia"),
            provider="nvidia",
            model=cand,
        )
        if res.status_code != 404:
            break
        with _COOLDOWN_LOCK:
            _NVIDIA_UNAVAILABLE.add(cand)
    return res


def call_zai(model: str, messages: str | List[Dict[str, str]], api_key: str, timeout: int = 30) -> ProviderCallResult:
    clean_key = sanitize_env_value(api_key)
    url = "https://api.z.ai/api/paas/v4/chat/completions"
    candidates = []
    if model:
        candidates.append(model)
    for alt in ("glm-4.5-flash", "glm-4-flash"):
        if alt not in candidates:
            candidates.append(alt)
    last_res: Optional[ProviderCallResult] = None
    eff_timeout = min(max(int(timeout), 1), _ZAI_HTTP_TIMEOUT_SECONDS)
    for idx, cand in enumerate(candidates):
        _VERIFIED_DISCOVERED_MODELS.add(("zai", cand.lower()))
        res = _coerce_provider_result(
            call_openai_compatible(
                url,
                cand,
                messages,
                clean_key,
                timeout=eff_timeout,
                provider="zai",
            ),
            provider="zai",
            model=cand,
        )
        if res.ok or _is_token_depleted(res.finish_reason):
            return res
        last_res = res
        if res.status_code in {401, 402, 403, 429} or res.error_category in {
            "auth_error",
            "quota_exhausted",
            "shared_quota",
            "rate_limit",
        }:
            return res
        if res.status_code == 400 and idx >= len(candidates) - 1:
            set_provider_cooldown(
                "zai",
                seconds=_PROVIDER_COOLDOWN_SECONDS,
                reason="COOLDOWN",
                detail=f"HTTP 400 rejected by Z.ai on {cand}",
                model=cand,
            )
            return res
        if res.status_code in {400, 404} and idx < len(candidates) - 1:
            continue
        return res
    return last_res or ProviderCallResult(
        error_category="request_failed",
        error_summary="Z.ai request failed",
        provider="zai",
        model=model,
    )


def call_cloudflare(
    model: str,
    messages: str | List[Dict[str, str]],
    token: str,
    account_id: str,
    timeout: int = 30,
) -> ProviderCallResult:
    clean_token = sanitize_env_value(token)
    clean_acc = sanitize_env_value(account_id)
    url = f"https://api.cloudflare.com/client/v4/accounts/{urllib.parse.quote(clean_acc, safe='')}/ai/v1/chat/completions"
    candidates = []
    if model:
        candidates.append(model)
    for alt in ("@cf/zai-org/glm-4.7-flash", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"):
        if alt not in candidates:
            candidates.append(alt)
    last_res: Optional[ProviderCallResult] = None
    for idx, cand in enumerate(candidates):
        _VERIFIED_DISCOVERED_MODELS.add(("cloudflare", cand.lower()))
        res = _coerce_provider_result(
            call_openai_compatible(
                url,
                cand,
                messages,
                clean_token,
                timeout=timeout,
                provider="cloudflare",
            ),
            provider="cloudflare",
            model=cand,
        )
        if res.ok or _is_token_depleted(res.finish_reason):
            return res
        last_res = res
        if res.status_code in {401, 402, 403, 429} or res.error_category in {
            "auth_error",
            "quota_exhausted",
            "shared_quota",
            "rate_limit",
        }:
            return res
        if res.status_code in {400, 404} and idx < len(candidates) - 1:
            continue
        return res
    return last_res or ProviderCallResult(
        error_category="request_failed",
        error_summary="Cloudflare Workers AI request failed",
        provider="cloudflare",
        model=model,
    )


# Strict failover latency caps for the GitHub Copilot CLI stage (Stage 8): a
# network blip must time out quickly and cascade to Stage 9 (Ollama) instead of
# hanging for minutes on a wedged `copilot` subprocess.
_COPILOT_ONESHOT_TIMEOUT_SECONDS = 30
_COPILOT_ACP_TIMEOUT_SECONDS = 35


def _find_copilot_exe() -> Optional[str]:
    found = shutil.which("copilot") or shutil.which("copilot.exe")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(local_app) / "Programs" / "Microsoft VS Code" / "bin" / "copilot-shim" / "copilot.exe" if local_app else None,
        Path.home() / "AppData" / "Local" / "Programs" / "Microsoft VS Code" / "bin" / "copilot-shim" / "copilot.exe",
    ]
    for cand in candidates:
        if cand and cand.exists():
            return str(cand)
    return None


def _copilot_mcp_config_args() -> List[str]:
    cfg = sanitize_env_value(os.environ.get("COPILOT_MCP_CONFIG", ""))
    if cfg:
        return ["--additional-mcp-config", cfg]
    return []


class _PersistentCopilotACPClient:
    """Maintains a persistent `copilot --acp --stdio --disable-builtin-mcps` session."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.proc: Optional[subprocess.Popen[str]] = None
        self.lines: "queue.Queue[Optional[str]]" = queue.Queue()
        self.session_id: Optional[str] = None
        self.next_id: int = 1
        self._cwd: str = str(BRIDGE_DIR)
        self._mcp_cfg: str = ""

    def close(self) -> None:
        proc = self.proc
        self.proc = None
        self.session_id = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _start_reader(self, proc: subprocess.Popen[str]) -> None:
        q = self.lines

        def _reader() -> None:
            try:
                if proc.stdout:
                    for raw in proc.stdout:
                        q.put(raw)
            except Exception:
                pass
            finally:
                q.put(None)

        def _stderr_drain() -> None:
            try:
                if proc.stderr:
                    for _ in proc.stderr:
                        pass
            except Exception:
                pass

        threading.Thread(target=_reader, daemon=True).start()
        threading.Thread(target=_stderr_drain, daemon=True).start()

    def _send(self, payload: Dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise RuntimeError("Copilot ACP process stdin unavailable")
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _drain(self) -> None:
        """Drop output that arrived after the previous turn, so it cannot join the next answer."""
        while True:
            try:
                if self.lines.get_nowait() is None:
                    self.lines.put(None)
                    return
            except queue.Empty:
                return

    def _wait_response(self, req_id: int, timeout: float) -> Tuple[Dict[str, Any], str]:
        deadline = time.monotonic() + float(timeout)
        chunks: List[str] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Copilot ACP request {req_id} timed out after {timeout}s")
            try:
                raw_line = self.lines.get(timeout=min(remaining, 1.0))
            except queue.Empty:
                if self.proc is not None and self.proc.poll() is not None:
                    raise EOFError(f"Copilot ACP process exited ({self.proc.returncode})")
                continue
            if raw_line is None:
                raise EOFError("Copilot ACP stdout closed")
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue

            if msg.get("id") == req_id and ("result" in msg or "error" in msg):
                if "error" in msg and msg["error"]:
                    raise RuntimeError(f"Copilot ACP error: {msg['error']}")
                return msg.get("result") or {}, "".join(chunks)

            method = msg.get("method")
            if method == "session/request_permission" and "id" in msg:
                opts = (msg.get("params") or {}).get("options") or []
                opt_id = next(
                    (
                        str(o.get("optionId"))
                        for o in opts
                        if isinstance(o, dict) and o.get("optionId") and "allow" in str(o.get("kind", "")).lower()
                    ),
                    "allow",
                )
                self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {"outcome": {"outcome": "selected", "optionId": opt_id}}})
            elif method == "session/update":
                sid = (msg.get("params") or {}).get("sessionId")
                if sid and self.session_id and sid != self.session_id:
                    continue
                upd = (msg.get("params") or {}).get("update") or {}
                if isinstance(upd, dict) and upd.get("sessionUpdate") in {"agent_message_chunk", "agent_message", "text"}:
                    content = upd.get("content")
                    if isinstance(content, dict) and content.get("type", "text") == "text":
                        chunks.append(str(content.get("text", "")))
                    elif isinstance(content, list):
                        for b in content:
                            if isinstance(b, dict) and b.get("type", "text") == "text":
                                chunks.append(str(b.get("text", "")))
                    elif isinstance(content, str):
                        chunks.append(content)

    def _ensure_session(self, exe: str, cwd: str, timeout: float = 20.0) -> str:
        mcp_cfg = sanitize_env_value(os.environ.get("COPILOT_MCP_CONFIG", ""))
        alive = self.proc is not None and self.proc.poll() is None and self.session_id is not None and self._mcp_cfg == mcp_cfg
        if alive and self.session_id:
            return self.session_id

        self.close()
        self.lines = queue.Queue()
        self.next_id = 1
        self._cwd = cwd
        self._mcp_cfg = mcp_cfg
        cmd = [exe, "--acp", "--stdio", "--disable-builtin-mcps", "--allow-all-tools", *_copilot_mcp_config_args()]
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            shell=False,
        )
        self._start_reader(self.proc)

        init_id = self.next_id
        self.next_id += 1
        self._send({
            "jsonrpc": "2.0",
            "id": init_id,
            "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": {}},
        })
        self._wait_response(init_id, timeout=timeout)

        sess_id_req = self.next_id
        self.next_id += 1
        self._send({
            "jsonrpc": "2.0",
            "id": sess_id_req,
            "method": "session/new",
            "params": {"cwd": cwd, "mcpServers": []},
        })
        sess_res, _ = self._wait_response(sess_id_req, timeout=timeout)
        sid = str(sess_res.get("sessionId") or "")
        if not sid:
            raise RuntimeError("Copilot ACP session/new returned empty sessionId")
        self.session_id = sid
        return sid

    def prompt(self, prompt_text: str, timeout: float = 45.0, cwd: Optional[str] = None) -> str:
        exe = _find_copilot_exe()
        if not exe:
            raise FileNotFoundError("GitHub Copilot CLI executable not found")
        work_dir = cwd if (cwd and Path(cwd).is_dir()) else str(BRIDGE_DIR)
        with self._lock:
            sid = self._ensure_session(exe, work_dir, timeout=min(float(timeout), _COPILOT_ACP_TIMEOUT_SECONDS))
            self._drain()
            pid = self.next_id
            self.next_id += 1
            try:
                self._send({
                    "jsonrpc": "2.0",
                    "id": pid,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": prompt_text}]},
                })
                _res, text = self._wait_response(pid, timeout=float(timeout))
            except Exception:
                # The turn may still be running, so its session must never serve another prompt.
                try:
                    self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})
                except Exception:
                    pass
                self.close()
                raise
            if not text.strip():
                raise RuntimeError("Copilot ACP returned empty text")
            return text.strip()


_COPILOT_ACP_CLIENT = _PersistentCopilotACPClient()
atexit.register(_COPILOT_ACP_CLIENT.close)


def _call_copilot_oneshot(exe: str, prompt_text: str, timeout: int = _COPILOT_ONESHOT_TIMEOUT_SECONDS) -> str:
    cmd = [exe, "-p", prompt_text, "--allow-all-tools", "--disable-builtin-mcps", *_copilot_mcp_config_args()]
    proc = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=min(int(timeout), _COPILOT_ONESHOT_TIMEOUT_SECONDS),
        shell=False,
    )
    out = (proc.stdout or "").strip()
    cleaned_lines = [
        ln for ln in out.splitlines()
        if not ln.strip().startswith("● Copilot ") and not ln.strip().startswith("available")
    ]
    cleaned_out = "\n".join(cleaned_lines).strip() or out
    if proc.returncode != 0 or not cleaned_out:
        err = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"GitHub Copilot CLI failed: {err[:180]}")
    return cleaned_out


def call_copilot_cli(messages: str | List[Dict[str, str]], timeout: int = 45) -> str:
    exe = _find_copilot_exe()
    if not exe:
        raise FileNotFoundError("GitHub Copilot CLI executable not found")
    if isinstance(messages, list):
        parts = []
        for m in messages:
            role = str(m.get("role", "user")).upper()
            content = str(m.get("content", "")).strip()
            if content:
                parts.append(f"[{role}]\n{content}")
        prompt_text = "\n\n".join(parts)
    else:
        prompt_text = str(messages or "")

    # Strict caps: the ACP session (init + prompt) never waits longer than
    # _COPILOT_ACP_TIMEOUT_SECONDS and the one-shot subprocess never longer
    # than _COPILOT_ONESHOT_TIMEOUT_SECONDS, so a network blip cascades to
    # Stage 9 (Ollama) instead of hanging for minutes.
    eff_timeout = min(int(timeout), _COPILOT_ACP_TIMEOUT_SECONDS)
    try:
        return _COPILOT_ACP_CLIENT.prompt(prompt_text, timeout=eff_timeout)
    except TimeoutError:
        # A blip that already burned the full ACP budget will not recover on an
        # immediate retry; go straight to the strict one-shot call.
        _COPILOT_ACP_CLIENT.close()
        return _call_copilot_oneshot(exe, prompt_text, timeout=_COPILOT_ONESHOT_TIMEOUT_SECONDS)
    except Exception:
        _COPILOT_ACP_CLIENT.close()
        try:
            return _COPILOT_ACP_CLIENT.prompt(prompt_text, timeout=eff_timeout)
        except Exception:
            _COPILOT_ACP_CLIENT.close()
            return _call_copilot_oneshot(exe, prompt_text, timeout=_COPILOT_ONESHOT_TIMEOUT_SECONDS)


def call_ollama(model: str, messages: str | List[Dict[str, str]], timeout: int = 180) -> ProviderCallResult:
    target_model = model or "vega:latest"
    decision = authorize_model_request("ollama", target_model)
    if not decision.eligible:
        raise RuntimeError(f"Local model is not in the approved Ollama catalogue: {decision.reason}")

    if isinstance(messages, str):
        messages = [{"role": "user", "content": messages}]

    std_msgs: List[Dict[str, str]] = []
    for m in messages:
        role = m.get("role", "user")
        if role not in {"user", "assistant", "system"}:
            role = "user"
        std_msgs.append({"role": role, "content": str(m.get("content", ""))})

    url = "http://127.0.0.1:11434/api/chat"
    payload = {
        "model": target_model,
        "messages": std_msgs,
        "stream": True,
        "options": {"temperature": 0.2}
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    telemetry = provider_streaming.CallTelemetry("ollama", target_model, std_msgs)
    try:
        with (
            provider_streaming.stream_limits(
                max(timeout, provider_streaming.MAX_STREAM_SECONDS), extend_while_writing=True
            ),
            urllib.request.urlopen(req, timeout=timeout) as resp,
        ):
            data = provider_streaming.read_ollama_stream(resp, telemetry.on_delta)
    except Exception as exc:
        # Nothing was generated unless the stream had started.
        telemetry.finish(failed=True, rejected=isinstance(exc, urllib.error.URLError))
        raise
    done_reason = data.get("done_reason")
    return _finish_call(telemetry, ProviderCallResult(
        text=str(data["message"].get("content") or ""),
        usage={k: data[k] for k in ("prompt_eval_count", "eval_count") if k in data},
        finish_reason=str(done_reason) if done_reason else "stop",
        status_code=200,
        provider="ollama",
        model=target_model,
    ))


# When a model fails and another one answers, later steps go straight to the one that works. The
# time limit is for the proxy, which outlives a turn; a bridge process ends with its turn.
PINNED_MODEL_SECONDS = 600.0
_PINNED_MODELS: Dict[Tuple[str, str], Tuple[str, float]] = {}


def active_model(provider: str, model: str) -> str:
    """The model that requests for this route go to now: the configured one or its working fallback."""
    prov = provider.lower().strip()
    model = normalize_model_id(prov, model)
    with _COOLDOWN_LOCK:
        pinned, until = _PINNED_MODELS.get((prov, model), ("", 0.0))
    return pinned if time.monotonic() < until else model


def call_provider_messages(
    provider: str,
    model: str,
    messages: List[Dict[str, str]],
    env: Dict[str, str],
    timeout: int = 30,
) -> ProviderCallResult:
    """Unified multi-message conversation caller returning structured ProviderCallResult."""
    prov = provider.lower().strip()
    wanted = normalize_model_id(prov, model)
    using = active_model(prov, wanted)
    res = _call_provider_route(prov, using, messages, env, timeout)
    with _COOLDOWN_LOCK:
        if res.ok and res.model and wanted and res.model != using:
            _PINNED_MODELS[(prov, wanted)] = (res.model, time.monotonic() + PINNED_MODEL_SECONDS)
        elif not res.ok and using != wanted and res.error_category not in {"oversized_edit", "repeated_output"}:
            _PINNED_MODELS.pop((prov, wanted), None)
    return res


def _call_provider_route(
    prov: str,
    model: str,
    messages: List[Dict[str, str]],
    env: Dict[str, str],
    timeout: int,
) -> ProviderCallResult:
    cd = get_provider_cooldown(prov, model=model)
    if cd is not None:
        rem, reason, detail = cd
        raise ProviderCooldownError(f"{prov} in {reason} cooldown ({int(rem)}s left): {detail}")

    def _get(name: str) -> str:
        return sanitize_env_value(env.get(name) or os.environ.get(name, ""))

    if prov == "gemini":
        key = _get("GEMINI_API_KEY")
        if not key:
            raise ValueError("Gemini API key is missing from .env or environment")
        return _coerce_provider_result(call_gemini(model, messages, key, timeout=timeout), prov, model)
    elif prov == "cohere":
        key = _get("COHERE_API_KEY")
        if not key:
            raise ValueError("Cohere API key is missing from .env or environment")
        return _coerce_provider_result(call_cohere(model, messages, key, timeout=timeout), prov, model)
    elif prov == "groq":
        key = _get("GROQ_API_KEY")
        if not key:
            raise ValueError("Groq API key is missing from .env or environment")
        return _coerce_provider_result(call_groq(model, messages, key, timeout=timeout), prov, model)
    elif prov == "openrouter":
        key = _get("OPENROUTER_API_KEY")
        if not key:
            raise ValueError("OpenRouter API key is missing from .env or environment")
        return _coerce_provider_result(call_openrouter(model, messages, key, timeout=timeout), prov, model)
    elif prov == "nvidia":
        key = _get("NVIDIA_API_KEY")
        if not key:
            raise ValueError("Nvidia NIM API key is missing from .env or environment")
        return _coerce_provider_result(call_nvidia(model, messages, key, timeout=timeout), prov, model)
    elif prov == "cloudflare":
        token = _get("CLOUDFLARE_API_TOKEN") or _get("CLOUDFLARE_API_KEY")
        acc_id = _get("CLOUDFLARE_ACCOUNT_ID")
        if not token or not acc_id:
            raise ValueError("Cloudflare API token or account ID is missing from .env or environment")
        return _coerce_provider_result(call_cloudflare(model, messages, token, acc_id, timeout=timeout), prov, model)
    elif prov == "zai":
        key = _get("ZAI_API_KEY") or _get("GLM_API_KEY")
        if not key:
            raise ValueError("Z.ai API key is missing from .env or environment")
        return _coerce_provider_result(call_zai(model, messages, key, timeout=timeout), prov, model)
    elif prov in {"github", "copilot"}:
        allowance = provider_policy.copilot_allowance(BRIDGE_DIR / "state", max_age=60)
        decision = provider_policy.evaluate_route({"name": "copilot", "type": "acp", "enabled": True, **allowance})
        if not allowance or not decision.eligible:
            raise RuntimeError(f"Zero-cost policy blocked GitHub Copilot: {decision.reason}")
        telemetry = provider_streaming.CallTelemetry(prov, model or "copilot-cli", messages)
        try:
            text = call_copilot_cli(messages, timeout=timeout)
        except Exception:
            telemetry.finish(failed=True)
            raise
        return _finish_call(telemetry, _coerce_provider_result(text, prov, model or "copilot-cli"))
    elif prov == "ollama":
        return _coerce_provider_result(call_ollama(model, messages, timeout=timeout), prov, model or "vega:latest")
    else:
        raise ValueError(f"Unknown provider '{prov}'")


def cascade_chat(
    messages: List[Dict[str, str]],
    env: Optional[Dict[str, str]] = None,
    timeout: int = 30,
    include_local: bool = True,
) -> Tuple[str, str, str]:
    """Execute the strict 9-stage cascade (Stages 1-8 cloud/CLI, Stage 9 local Ollama fallback)."""
    merged_env = dict(load_env())
    if env:
        for k, v in env.items():
            merged_env[k] = sanitize_env_value(v)

    errors: List[str] = []
    for stage in CASCADE_STAGES:
        prov = stage["provider"]
        if prov == "ollama":
            continue
        cd = get_provider_cooldown(prov)
        if cd is not None:
            errors.append(f"Stage {stage['stage']} {prov}: in cooldown")
            continue
        model_id = stage["default_model"]
        try:
            res = _coerce_provider_result(
                call_provider_messages(prov, model_id, messages, merged_env, timeout=timeout),
                prov,
                model_id,
            )
            if res.ok and not _is_token_depleted(res.finish_reason):
                return res.text, prov, res.model or model_id
            if _is_token_depleted(res.finish_reason):
                errors.append(f"Stage {stage['stage']} {prov}: token depleted ({res.finish_reason})")
            else:
                errors.append(f"Stage {stage['stage']} {prov}: {res.error_summary or 'empty response'}")
        except Exception as exc:
            errors.append(f"Stage {stage['stage']} {prov}: {_format_http_error(prov, exc)}")

    if include_local:
        for local_model in ("vega:latest", "qwen2.5-coder-backup:3b", "qwen2.5:3b"):
            try:
                res = _coerce_provider_result(
                    call_provider_messages("ollama", local_model, messages, merged_env, timeout=max(timeout, 90)),
                    "ollama",
                    local_model,
                )
                if res.ok:
                    return res.text, "ollama", local_model
            except Exception as exc:
                errors.append(f"Stage 9 ollama/{local_model}: {_format_http_error('ollama', exc)}")

    raise RuntimeError("All 9 cascade stages failed: " + "; ".join(errors[:5]))


def _classify_stage_exception(provider: str, exc: BaseException) -> Tuple[str, str]:
    cd = get_provider_cooldown(provider)
    if cd is not None:
        _, reason, detail = cd
        if reason == "INVALID_KEY":
            return "INVALID_KEY", detail
        return "COOLDOWN", detail
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 401 or (exc.code == 400 and "key" in str(exc.reason or "").lower()):
            return "INVALID_KEY", f"HTTP {exc.code}: {exc.reason}"
        if exc.code == 429:
            return "COOLDOWN", "HTTP 429: rate limit"
        return "ERROR", f"HTTP {exc.code}: {exc.reason}"
    if isinstance(exc, ValueError) and "missing" in str(exc).lower():
        return "MISSING_KEY", str(exc)
    if isinstance(exc, ProviderCooldownError):
        return ("INVALID_KEY" if "INVALID_KEY" in str(exc) else "COOLDOWN"), str(exc)
    return "ERROR", _format_http_error(provider, exc)


def test_all_models(env: Optional[Dict[str, str]] = None, probe_timeout: int = 20) -> List[Dict[str, Any]]:
    """Test all 9 cascade stages in order and return status rows."""
    merged_env = dict(load_env())
    if env:
        for k, v in env.items():
            merged_env[k] = sanitize_env_value(v)

    probe_messages = [{"role": "user", "content": "Reply with exactly: OK"}]
    rows: List[Dict[str, Any]] = []

    for stage in CASCADE_STAGES:
        stage_num = stage["stage"]
        prov = stage["provider"]
        label = stage["label"]
        env_var = stage["env_var"]
        model_id = stage["default_model"]
        t0 = time.monotonic()

        if prov == "groq":
            k = merged_env.get("GROQ_API_KEY") or os.environ.get("GROQ_API_KEY", "")
            if k:
                model_id, _ = _select_best_groq_model(model_id, sanitize_env_value(k))
        elif prov == "gemini":
            k = merged_env.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY", "")
            if k:
                model_id, _ = _select_best_gemini_model(model_id, sanitize_env_value(k))

        if prov == "ollama":
            # Verify final local fallback chain in exact order
            ollama_ok = False
            ollama_detail = ""
            chosen_local = model_id
            for cand_local in ("vega:latest", "qwen2.5-coder-backup:3b", "qwen2.5:3b"):
                try:
                    out_res = _coerce_provider_result(
                        call_provider_messages("ollama", cand_local, probe_messages, merged_env, timeout=max(probe_timeout, 45)),
                        "ollama",
                        cand_local,
                    )
                    if out_res.ok:
                        ollama_ok = True
                        chosen_local = cand_local
                        ollama_detail = f"Responded ({len(out_res.text.strip())} chars)"
                        break
                    ollama_detail = out_res.error_summary or "Empty response"
                except Exception as exc:
                    ollama_detail = _format_http_error("ollama", exc)
            latency_ms = int((time.monotonic() - t0) * 1000)
            rows.append({
                "stage": stage_num,
                "provider": prov,
                "label": label,
                "model": chosen_local,
                "status": "WORKING" if ollama_ok else "OFFLINE",
                "env_var": env_var,
                "latency_ms": latency_ms,
                "detail": ollama_detail or "Local Ollama fallback",
            })
            continue

        clear_provider_cooldowns(prov)
        try:
            eff_timeout = min(probe_timeout, _COPILOT_ACP_TIMEOUT_SECONDS) if prov in {"github", "copilot"} else probe_timeout
            out_res = _coerce_provider_result(
                call_provider_messages(prov, model_id, probe_messages, merged_env, timeout=eff_timeout),
                prov,
                model_id,
            )
            if prov == "gemini":
                gkey = sanitize_env_value(merged_env.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY", ""))
                if gkey:
                    with _COOLDOWN_LOCK:
                        model_id = _RESOLVED_GEMINI_MODEL_CACHE.get(_gemini_key_hash(gkey), model_id)
            elif prov in {"github", "copilot"}:
                if _COPILOT_ACP_CLIENT.session_id:
                    model_id = "copilot --acp --disable-builtin-mcps"
            latency_ms = int((time.monotonic() - t0) * 1000)
            if out_res.ok:
                status = "WORKING"
                detail = f"Responded ({len(out_res.text.strip())} chars)"
            elif out_res.error_category == "auth_error":
                status = "INVALID_KEY"
                detail = out_res.error_summary or "Authentication error"
            elif out_res.error_category in {"rate_limit", "shared_quota", "quota_exhausted"}:
                status = "COOLDOWN"
                detail = out_res.error_summary or "Rate/quota limited"
            else:
                status = "ERROR"
                detail = out_res.error_summary or "Empty response"
        except Exception as exc:
            latency_ms = int((time.monotonic() - t0) * 1000)
            status, detail = _classify_stage_exception(prov, exc)

        rows.append({
            "stage": stage_num,
            "provider": prov,
            "label": label,
            "model": model_id,
            "status": status,
            "env_var": env_var,
            "latency_ms": latency_ms,
            "detail": detail,
        })

    return rows


def format_test_all_models_table(rows: List[Dict[str, Any]]) -> str:
    lines = [
        "| Stage | Provider | Model | Status | Env Var | Latency | Detail |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append(
            f"| {r['stage']} | {r['label']} | `{r['model']}` | {r['status']} | `{r['env_var']}` | {r['latency_ms']}ms | {str(r.get('detail', ''))[:80]} |"
        )
    return "\n".join(lines)


def clean_chat_response_text(text: str) -> str:
    """Strip internal tool markers, broken diff markers, and duplicate FILE blocks."""
    if not isinstance(text, str) or not text:
        return ""
    cleaned = provider_streaming.INSPECT_MARKER_RE.sub("", text)
    cleaned = provider_streaming.strip_tool_markup(cleaned)
    cleaned = re.sub(r"@@(?:READ|LIST):\s*@@", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*<<<<<<<\s*END\s*$\r?\n?", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*>>>>>>>\s*END\s*$\r?\n?", "", cleaned)
    # Deduplicate repeated ### FILE: <path> fenced code blocks
    file_block_re = re.compile(
        r"((?:^|\r?\n)\s*#{1,4}\s*FILE:\s*([^\r\n`*?<>|]+\.[a-zA-Z0-9_]{1,10})\s*\r?\n+```[^\r\n]*\r?\n.*?```)",
        re.DOTALL | re.IGNORECASE,
    )
    seen_hashes: set[Tuple[str, str]] = set()
    parts: List[str] = []
    last_idx = 0
    for m in file_block_re.finditer(cleaned):
        parts.append(cleaned[last_idx:m.start()])
        fpath = m.group(2).strip().replace("\\", "/").lower()
        body_hash = hashlib.sha256(re.sub(r"\s+", " ", m.group(1)).strip().encode("utf-8")).hexdigest()[:16]
        sig = (fpath, body_hash)
        if sig not in seen_hashes:
            seen_hashes.add(sig)
            parts.append(m.group(1))
        last_idx = m.end()
    parts.append(cleaned[last_idx:])
    cleaned = "".join(parts)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def extract_code_block(text: str) -> Optional[str]:
    """Extract code block content if markdown code block is present."""
    m = re.search(r"```(?:[a-zA-Z0-9_\-\.:\\/]+)?[^\r\n]*\r?\n(.*?)```", text, re.DOTALL)
    if m:
        return m.group(1).rstrip() + "\n"
    return None


_FILE_HEADER_RE = re.compile(r"(?im)^[ \t]*#{1,4}[ \t]*FILE:[ \t]*[`*\"']*([^\r\n`*?<>|\"']+\.[a-z0-9_]{1,10})[`*\"']*[ \t]*\r?$")
_SEARCH_BLOCK_RE = re.compile(r"(?ms)^<<<<<<< SEARCH[ \t]*\r?\n.*?^>>>>>>> REPLACE")


def _join_split_blocks(text: str) -> str:
    """Repair a form seen from OpenRouter models: the two halves in separate fences, joined by "<<<<<<< REPLACE"."""
    if not re.search(r"(?m)^<<<<<<< REPLACE", text):
        return text
    out: List[str] = []
    state = ""
    for line in text.split("\n"):
        mark = line.rstrip()
        if mark == "<<<<<<< SEARCH":
            state = "search"
        elif mark == "<<<<<<< REPLACE" and state in {"search", "between"}:
            state, line = "replace", "======="
        elif state in {"search", "between"} and mark.startswith("```"):
            state = "between"
            continue
        elif state == "between" and not mark:
            continue
        elif state == "replace" and mark.startswith("```"):
            out.append(">>>>>>> REPLACE")
            state = ""
        elif mark in {"=======", ">>>>>>> REPLACE"} or state == "between":
            state = ""
        out.append(line)
    return "\n".join(out)


def _undefined_names(source: str) -> set[str]:
    """Names that functions use but nothing in the file defines, such as a variable whose first line was edited away."""
    top = symtable.symtable(source, "file", "exec")
    known = {s.get_name() for s in top.get_symbols() if s.is_assigned() or s.is_imported() or s.is_namespace()}
    known |= set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__path__", "__class__", "__spec__", "__package__"}
    used: set[str] = set()
    tables = [top]
    while tables:
        table = tables.pop()
        tables.extend(table.get_children())
        for symbol in table.get_symbols():
            if symbol.is_global() or table is top:
                (known if symbol.is_assigned() else used).add(symbol.get_name())
    return used - known


def python_problem(new: str, old: str) -> str:
    """Say how an edit broke a Python file, with the lines around it, or return an empty string."""
    new, old = new.lstrip("\ufeff"), old.lstrip("\ufeff")
    try:
        compile(new, "file", "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as exc:
        line = getattr(exc, "lineno", None) or 1
        problem = f"{getattr(exc, 'msg', exc)} at line {line}"
    else:
        if "import *" in new:
            return ""
        try:
            missing = _undefined_names(new) - _undefined_names(old)
        except (SyntaxError, ValueError):
            return ""
        if not missing:
            return ""
        name = sorted(missing)[0]
        line = next((n for n, text in enumerate(new.splitlines(), 1) if re.search(rf"\b{re.escape(name)}\b", text)), 1)
        problem = f"the name '{name}' is used at line {line} but never defined"
    lines = new.splitlines()
    start = max(0, line - 9)
    around = "\n".join(f"{n}: {text}" for n, text in enumerate(lines[start:line + 5], start + 1))
    return f"{problem}. With the edit, the file would read:\n{around}"


def extract_search_blocks(text: str) -> List[Tuple[str, str]]:
    """Every complete SEARCH/REPLACE block under its ``### FILE:`` line, however it is fenced or explained."""
    text = _join_split_blocks(text.replace("\r\n", "\n"))
    headers = list(_FILE_HEADER_RE.finditer(text))
    found: Dict[str, List[str]] = {}
    for i, header in enumerate(headers):
        section = text[header.end():headers[i + 1].start() if i + 1 < len(headers) else len(text)]
        blocks = [m.group(0) for m in _SEARCH_BLOCK_RE.finditer(section)]
        if blocks:
            found.setdefault(header.group(1).strip(), []).extend(blocks)
    return [(path, "\n".join(blocks) + "\n") for path, blocks in found.items()]


def extract_multi_file_blocks(text: str | None) -> List[Tuple[str, str]]:
    """Extract (relative_or_abs_path, code_or_patch_content) pairs from fenced markdown blocks."""
    if not isinstance(text, str) or not text:
        return []
    results: List[Tuple[str, str]] = []
    seen_spans: set[Tuple[int, int]] = set()

    # Pattern 1: Info-string path on fence, e.g. ```python path/to/file.py or ```ts:src/app.ts or ```C:\path\file.py
    # The path must be on the fence line itself: a block that lists file names is not an edit.
    fence_with_path = re.compile(
        r"```(?:[a-zA-Z0-9_+#\-]+[: \t]+|file[: \t]*)([^\r\n`]+\.[a-zA-Z0-9_]{1,10})\s*\r?\n(.*?)```",
        re.DOTALL,
    )
    for m in fence_with_path.finditer(text):
        fpath = m.group(1).strip().strip("\"'`")
        body = m.group(2).rstrip() + "\n"
        if fpath and body.strip() and not any(part in fpath for part in ("*", "?", "<", ">", "|")):
            seen_spans.add(m.span())
            results.append((fpath, body))

    # Pattern 2: Header line immediately before a fenced block:
    # ### FILE: path/to/file.py / ### path/to/file.py / **File: `path/to/file.py`** / File: path/to/file.py
    hdr_then_fence = re.compile(
        r"(?:^|\r?\n)\s*(?:#{1,4}\s*(?:FILE:?)?\s*|(?:\*\*|`)?(?:File|Path)\s*:?\s*[`*]?)\s*([^\r\n`*?<>|]+\.[a-zA-Z0-9_]{1,10})[`*:]*\s*\r?\n+```[^\r\n]*\r?\n(.*?)```",
        re.DOTALL | re.IGNORECASE,
    )
    for m in hdr_then_fence.finditer(text):
        fence_start = text.find("```", m.start())
        if any(s <= fence_start < e for s, e in seen_spans):
            continue
        raw_path = m.group(1).strip().strip("\"'`*")
        if len(raw_path) > 200 or (" " in raw_path and ":" not in raw_path and "\\" not in raw_path and "/" not in raw_path):
            continue
        body = m.group(2).rstrip() + "\n"
        if raw_path and body.strip():
            seen_spans.add((fence_start, m.end()))
            results.append((raw_path, body))

    return results


def _prompt_task_text(prompt_text: str) -> str:
    """Keep task-intent and target scans away from workspace summaries and policy text."""
    original_marker = "\nORIGINAL TASK:\n"
    current_marker = "\nCURRENT INSTRUCTION FOR THIS AGENT:\n"
    state_marker = "\nPROJECT STATE:\n"
    original_start = prompt_text.find(original_marker)
    if original_start < 0:
        return prompt_text

    original_start += len(original_marker)
    current_start = prompt_text.find(current_marker, original_start)
    if current_start < 0:
        return prompt_text[original_start:]

    sections = [prompt_text[original_start:current_start].strip()]
    current_start += len(current_marker)
    state_start = prompt_text.find(state_marker, current_start)
    current_section = prompt_text[current_start:state_start if state_start >= 0 else None].strip()
    if current_section:
        sections.append(current_section)
    return "\n".join(section for section in sections if section)


# Installed packages, caches and Git's own data. A task names files in here only to run them.
_NOT_SOURCE_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "site-packages", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".tox",
})


def named_workspace_files(task_text: str, cwd: Path) -> List[str]:
    """Existing text files that the task mentions by path, without programs, databases and installed packages."""
    found: List[str] = []
    for m in re.finditer(
        r'(?:^|[\s"\'`(])((?:[a-zA-Z0-9_.\-/\\]+\.[a-zA-Z0-9_]{1,6})|(?:[a-zA-Z0-9_.\-/\\]*[/\\])?(?:Dockerfile|Makefile)\b)',
        task_text,
    ):
        cand_f = m.group(1).strip().rstrip(".,;:?!")
        cand_p = (cwd / cand_f) if not Path(cand_f).is_absolute() else Path(cand_f)
        if cand_f in found or cand_f.lower() in {"config.json", "config.yaml", "latest.json"}:
            continue
        if _NOT_SOURCE_DIRS.intersection(part.lower() for part in Path(cand_f.replace("\\", "/")).parts):
            continue
        if cand_p.is_file() and not is_binary_file(cand_p):
            found.append(cand_f)
    return found


def request_chars(provider: str, prompt_text: str, cwd: Path, staged: Dict[str, str]) -> int:
    """Size of what is really sent for this prompt: the prompt, our instructions and the files the task names."""
    chars = len(_build_system_instruction(provider, cwd)) + len(prompt_text) + len(EDIT_RULES)
    for path in {(cwd / name).resolve(strict=False) for name in named_workspace_files(_prompt_task_text(prompt_text), cwd)}:
        text = staged.get(str(path))
        if text is None:
            ok, text = safe_read_file(path)
            if not ok:
                continue
        if text not in prompt_text:
            chars += len(text)
    return chars


def _is_write_intent(prompt_text: str, task_text: str) -> bool:
    if re.search(
        r"(?i)\[MODE: READ-ONLY Q&A / CHAT EXPLANATION\]|\[ACTIVE EDITOR: UNTITLED",
        prompt_text,
    ):
        return False
    if re.search(r"(?i)\b(?:do not|don't|never|avoid)\s+(?:create|write|modify|update|edit|patch)\b", task_text):
        return False
    return bool(
        re.search(r"(?i)\b(create|write|modify|update|edit|patch|implement|refactor|fix|save|add)\b", task_text)
        or re.search(r"(?m)^\[PRIMARY TARGET FILE\]:", prompt_text)
    )


def _single_explicit_target_path(
    prompt_text: str,
    task_text: str,
    cwd: Path,
    explicit_destination: Optional[Path],
) -> Optional[Path]:
    candidates: List[str] = []
    if explicit_destination is not None:
        candidates.append(str(explicit_destination))

    candidates.extend(
        match.group(1).strip().strip("\"'`")
        for match in re.finditer(r"(?m)^\[PRIMARY TARGET FILE\]:\s*(.+?)\s*$", prompt_text)
    )
    for match in re.finditer(
        r"(?i)\b(?:file|script|module)\s+(?:named|called)\s+([^\s\"'`<>]+)",
        task_text,
    ):
        candidate = match.group(1).rstrip(".,;:!?)]}")
        if candidate:
            candidates.append(candidate)

    resolved: dict[str, Path] = {}
    for candidate in candidates:
        path = Path(candidate).expanduser()
        if not path.is_absolute():
            path = cwd / path
        path = path.resolve(strict=False)
        valid, _, safe_path = validate_safe_path(cwd, str(path), explicit_destination)
        if not valid or safe_path is None:
            return None
        resolved[os.path.normcase(str(safe_path))] = safe_path

    if len(resolved) != 1:
        return None
    return next(iter(resolved.values()))


def _wrap_single_unlabelled_code_block(
    response_text: str,
    target_path: Optional[Path],
    cwd: Path,
) -> str:
    if not target_path or extract_multi_file_blocks(response_text):
        return response_text
    if re.search(r"(?im)^\s*(?:#{1,4}\s*FILE\s*:|(?:FILE|PATH)\s*:)", response_text):
        return response_text

    fence_pattern = re.compile(
        r"^[ \t]*```(?P<info>[^`\r\n]*)\r?\n(?P<body>.*?)^[ \t]*```[ \t]*$",
        re.MULTILINE | re.DOTALL,
    )
    matches = list(fence_pattern.finditer(response_text))
    if len(matches) != 1:
        return response_text

    match = matches[0]
    if not match.group("body").strip():
        return response_text
    info = match.group("info").strip()
    if "/" in info or "\\" in info:
        return response_text

    try:
        display_path = target_path.resolve(strict=False).relative_to(cwd.resolve(strict=False)).as_posix()
    except ValueError:
        display_path = str(target_path)
    prefix = response_text[:match.start()].rstrip()
    header = f"### FILE: {display_path}\n"
    return (prefix + "\n" if prefix else "") + header + response_text[match.start():]


EDIT_RULES = """HOW TO SEND EDITS TO EXISTING FILES (a program applies them; keep every SEARCH block under 25 lines):
- Write one small block for each spot that changes. Copy only the changed lines plus 1-2 unchanged lines, exactly as they are in the file.
- For several changes in one function, write several small blocks under one ### FILE: line. Never paste a whole function, its docstring or lines that stay the same.
- To replace a longer part, such as a whole function, SEARCH for its first 2 lines, then a line with only ..., then its last 2 lines. REPLACE then has all the new lines. The first and last lines must each be found once in the file.
- To insert code, SEARCH for the one line it goes after and repeat that line in REPLACE.
- Do not use unified diffs (@@ lines, + and - prefixes).
Example with two small edits and one longer part in one file:
### FILE: pkg/shop.py
```python
<<<<<<< SEARCH
    total = price * count
=======
    total = price * count * (1 - discount)
>>>>>>> REPLACE
<<<<<<< SEARCH
    for row in rows:
        save(conn, row)
=======
    save_many(conn, rows)
>>>>>>> REPLACE
<<<<<<< SEARCH
def report(rows):
    lines = []
...
    logger.info("Report has %d lines", len(lines))
    return lines
=======
def report(rows):
    return [str(row) for row in rows]
>>>>>>> REPLACE
```"""

_PERMISSION_STALL_RE = re.compile(
    r"(?i)\b(?:need|needs|require|requires|grant|give|awaiting)\b[^.\n]{0,40}\b(?:permission|access|approval)\b"
    r"[^.\n]{0,40}\b(?:read|open|view|inspect|list|edit|modify|change)"
)
_UNIFIED_DIFF_RE = re.compile(r"(?m)^(?:@@(?: |$)|--- a/|\+\+\+ b/)")


def _build_system_instruction(provider: str, cwd: Path, read_only: bool = False) -> str:
    if read_only:
        return (
            "You are a coding assistant in read-only mode. Operating workspace root: "
            f"{cwd}\n"
            "Answer, explain, or plan in Markdown. File writes and staging are disabled, so never use "
            "### FILE: headers or SEARCH/REPLACE blocks. Never expose credentials.\n"
            "To inspect the workspace, emit @@READ: relative/path@@ or @@LIST: relative/dir@@ and wait for the result."
        )
    if provider in {"openrouter", "groq"}:
        return (
            "You are a concise coding assistant. Operating workspace root: "
            f"{cwd}\n"
            "Only create or modify files when the task explicitly asks for it. Never expose credentials "
            "or write outside the workspace or an explicitly approved destination.\n"
            "For a file-write request, put the target path on a ### FILE: line immediately before its "
            "fenced code block. Never use a standalone, unlabelled code fence for a file write.\n"
            "Example response for a request to create hello.py:\n"
            "### FILE: hello.py\n"
            "```python\n"
            "def hello():\n"
            "    return 'Hello, world!'\n"
            "```\n"
            "For edits, use a ### FILE: path header and the supported SEARCH/REPLACE patch format. "
            "For inspection only, use @@READ: relative/path@@, @@READ_FILES: a.py, b.py@@, or @@LIST: relative/dir@@. "
            "Before editing an existing file you have not been shown, @@READ@@ it first and wait. "
            "If the request is conversational or lacks a concrete target, answer normally without file changes."
        )

    return (
        "You are an expert autonomous coding agent in the AI Agent Orchestrator.\n"
        f"Operating workspace root: {cwd}\n\n"
        "RULES FOR CREATING OR MODIFYING FILES:\n"
        "- NEVER wrap file code or diffs inside JSON string values!\n"
        "- ALWAYS use standard Markdown file headers and fenced code blocks:\n"
        "  ### FILE: relative/path/to/file.ext\n"
        "  ```lang\n"
        "  <<<<<<< SEARCH\n"
        "  exact lines to replace\n"
        "  =======\n"
        "  replacement lines\n"
        "  >>>>>>> REPLACE\n"
        "  ```\n"
        "- For new files, write the full file content inside the fenced block under ### FILE: <path>.\n"
        "- For reading or listing files (inspection only), emit:\n"
        "  @@READ: relative/path.py@@\n"
        "  @@READ_FILES: file1.py, file2.py@@  (read multiple files concurrently in one turn)\n"
        "  @@LIST: relative/dir@@\n"
        "- Before editing an existing file you have not been shown, @@READ@@ it first and wait; never guess its contents.\n"
        "- Each SEARCH holds only the lines that change plus one or two lines around them, at most 25 lines, copied "
        "exactly. Use several blocks per file. Never repeat a whole function.\n"
        "- Conclude your work with a clear summary when all files are updated.\n"
    )


def extract_and_apply_edits(
    response_text: str,
    cwd: Path,
    explicit_dest: Optional[Path] = None,
    staged: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Universal multi-pattern edit extractor: parses Pattern A, B, C edits and applies them via diff_engine.

    ``staged`` holds content that is waiting for review. In staged mode edits build on it, and it is updated.
    """
    staged = {} if staged is None else staged
    if not response_text:
        return []

    edits: List[Dict[str, Any]] = []
    seen_paths: set[str] = set()
    extracted_blocks: List[Tuple[str, str]] = []

    # Pattern A & B
    for p_str, b_code in extract_search_blocks(response_text) + extract_multi_file_blocks(response_text):
        if p_str not in seen_paths:
            seen_paths.add(p_str)
            extracted_blocks.append((p_str, b_code))

    # Pattern C: Broken / Escaped JSON rescue
    json_tools = extract_tool_requests(response_text)
    for tr in json_tools:
        tname = tr.get("tool", "")
        if tname in {"apply_patch", "patch"}:
            ppath = tr.get("path") or tr.get("file") or ""
            ppatch = tr.get("patch") or tr.get("patch_block") or ""
            if ppath and ppatch and ppath not in seen_paths:
                seen_paths.add(ppath)
                extracted_blocks.append((ppath, ppatch))
        elif tname in {"write_file", "write_to_file", "write"}:
            wpath = tr.get("path") or tr.get("file") or ""
            wcontent = tr.get("content") or ""
            if wpath and wcontent and wpath not in seen_paths:
                seen_paths.add(wpath)
                extracted_blocks.append((wpath, wcontent))

    if "\\n" in response_text and ">>>>>>> REPLACE" in response_text:
        unescaped = response_text.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
        more_blocks = extract_multi_file_blocks(unescaped)
        for p_str, b_code in more_blocks:
            if p_str not in seen_paths:
                seen_paths.add(p_str)
                extracted_blocks.append((p_str, b_code))

    # Apply extracted blocks (or stage them in-memory when ORCHESTRATOR_STAGED_REVIEW=1)
    staged_mode = os.environ.get("ORCHESTRATOR_STAGED_REVIEW") == "1"
    for fpath_str, code_body in extracted_blocks:
        val_ok, val_err, target_path = validate_safe_path(cwd, fpath_str, explicit_dest)
        if not val_ok or target_path is None:
            edits.append({
                "path": fpath_str,
                "status": "error",
                "error": f"Path validation error: {val_err}",
            })
            continue

        is_patch = "<<<<<<< SEARCH" in code_body
        if not is_patch and target_path.is_file() and _UNIFIED_DIFF_RE.search(code_body):
            edits.append({
                "path": str(target_path),
                "relative_path": fpath_str,
                "status": "error",
                "error": "This was a unified diff, which cannot be applied. Send SEARCH/REPLACE blocks.",
            })
            continue

        if not is_patch and target_path.is_file():
            existing = staged.get(str(target_path)) or safe_read_file(target_path)[1]
            if existing.count("\n") >= 60 and code_body.count("\n") * 3 < existing.count("\n"):
                edits.append({
                    "path": str(target_path),
                    "relative_path": fpath_str,
                    "status": "error",
                    "error": "This is only a part of the file, and it would replace all of it. Send SEARCH/REPLACE blocks.",
                })
                continue

        if staged_mode:
            staged_content = code_body
            before = staged.get(str(target_path))
            if before is None and target_path.is_file():
                before = safe_read_file(target_path)[1]
            if is_patch:
                try:
                    base_txt = staged.get(str(target_path))
                    if base_txt is None:
                        base_txt = ""
                        if target_path.exists():
                            with open(target_path, encoding="utf-8", errors="replace", newline="") as fh:
                                base_txt = fh.read()
                    staged_content = patch_text(base_txt, code_body)
                except (OSError, ValueError) as exc:
                    edits.append({
                        "path": str(target_path),
                        "relative_path": fpath_str,
                        "status": "error",
                        "error": str(exc),
                    })
                    continue
            syntax_error = python_problem(staged_content, before or "") if target_path.suffix.lower() == ".py" else ""
            if syntax_error and before and not python_problem(before, before):
                # The file was fine, so keep it that way for the user, this model and the next one.
                edits.append({
                    "path": str(target_path),
                    "relative_path": fpath_str,
                    "status": "error",
                    "error": f"The edit was not kept because it breaks the file: {syntax_error}",
                })
                continue
            if response_grounding.is_noop_staged_file(target_path, staged_content, project=cwd):
                staged.pop(str(target_path), None)
                edits.append({
                    "path": str(target_path),
                    "relative_path": fpath_str,
                    "status": "unchanged",
                    "result": {"status": "unchanged", "message": "No net diff (+0 -0); skipped staging."},
                    "syntax_ok": not syntax_error,
                    "syntax_error": syntax_error,
                })
                continue
            staged[str(target_path)] = staged_content
            edits.append({
                "path": str(target_path),
                "relative_path": fpath_str,
                "status": "staged",
                "staged_content": staged_content,
                "result": {"status": "staged", "message": "File changes staged for user review."},
                "syntax_ok": not syntax_error,
                "syntax_error": syntax_error,
            })
            continue

        try:
            if apply_edit_block is not None:
                res = apply_edit_block(str(target_path), code_body)
            elif apply_patch is not None and "<<<<<<< SEARCH" in code_body:
                res = apply_patch(str(target_path), code_body)
            else:
                ok_w, msg_w, meta = safe_write_file(target_path, code_body)
                res = {"status": "success" if ok_w else "error", "error": msg_w}

            syn_ok = True
            syn_err = ""
            if target_path.suffix.lower() == ".py" and target_path.exists() and validator is not None:
                syn_ok, syn_err = validator.verify_python_syntax(str(target_path))

            edits.append({
                "path": str(target_path),
                "relative_path": fpath_str,
                "status": res.get("status", "success"),
                "result": res,
                "syntax_ok": syn_ok,
                "syntax_error": syn_err,
            })
        except Exception as exc:
            edits.append({
                "path": str(target_path),
                "relative_path": fpath_str,
                "status": "error",
                "error": str(exc),
            })

    return edits


def safe_json_loads(s: str) -> Optional[Any]:
    """Parse JSON with fallback for unescaped Windows backslashes and control characters."""
    try:
        return json.loads(s)
    except Exception:
        pass
    try:
        fixed = re.sub(r'\\(?![/"\\bfnrt]|u[0-9a-fA-F]{4})', r'\\\\', s)
        return json.loads(fixed, strict=False)
    except Exception:
        pass
    try:
        return json.loads(s, strict=False)
    except Exception:
        return None


def extract_json_objects(text: str) -> List[Dict[str, Any]]:
    """Scan text for balanced JSON object structures with string escape handling."""
    objs: List[Dict[str, Any]] = []
    idx = 0
    while idx < len(text):
        start = text.find("{", idx)
        if start == -1:
            break
        depth = 0
        in_string = False
        escape = False
        end = -1
        for i in range(start, len(text)):
            ch = text[i]
            if escape:
                escape = False
                continue
            if ch == "\\":
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if not in_string:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
        if end != -1:
            cand = text[start:end]
            parsed = safe_json_loads(cand)
            if isinstance(parsed, dict):
                objs.append(parsed)
            idx = end
        else:
            idx = start + 1
    return objs


def _normalize_tool_dict(parsed: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalize arbitrary JSON tool call structures into standard dictionary formats."""
    tool_name = parsed.get("tool") or parsed.get("function") or parsed.get("name") or parsed.get("action")
    if not isinstance(tool_name, str):
        return None
    tn = tool_name.lower().strip()
    params = parsed.get("parameters") or parsed.get("params") or parsed.get("args") or parsed.get("arguments") or parsed
    if not isinstance(params, dict):
        params = {}

    if tn in {"bash", "sh", "shell", "exec"}:
        cmd = params.get("cmd") or params.get("command") or parsed.get("cmd") or parsed.get("command") or ""
        return {"tool": "shell", "cmd": str(cmd)}
    elif tn in {"read_file", "read", "view_file"}:
        path = params.get("path") or params.get("file") or parsed.get("path") or parsed.get("file") or ""
        return {"tool": "read_file", "path": str(path)}
    elif tn in {"read_files", "read_multiple_files", "batch_read"}:
        raw_paths = params.get("paths") or params.get("files") or parsed.get("paths") or parsed.get("files") or []
        if isinstance(raw_paths, str):
            paths_list = [p.strip() for p in re.split(r"[,\n]+", raw_paths) if p.strip()]
        elif isinstance(raw_paths, list):
            paths_list = [str(p).strip() for p in raw_paths if str(p).strip()]
        else:
            paths_list = []
        return {"tool": "read_files", "paths": paths_list}
    elif tn in {"list_directory", "list_dir", "ls", "dir"}:
        path = params.get("path") or params.get("dir") or parsed.get("path") or parsed.get("dir") or "."
        return {"tool": "list_directory", "path": str(path)}
    elif tn in {"write_file", "write_to_file", "write", "create_file"}:
        path = params.get("path") or params.get("file") or parsed.get("path") or parsed.get("file") or ""
        content = params.get("content") or parsed.get("content") or ""
        return {"tool": "write_file", "path": str(path), "content": str(content)}
    elif tn in {"apply_patch", "patch"}:
        path = params.get("path") or params.get("file") or parsed.get("path") or parsed.get("file") or ""
        patch = params.get("patch") or params.get("patch_block") or parsed.get("patch") or parsed.get("patch_block") or ""
        return {"tool": "apply_patch", "path": str(path), "patch": str(patch)}
    return {"tool": tn, **params}


def extract_tool_requests(text: str) -> List[Dict[str, Any]]:
    """Extract tool requests (JSON or XML-style <tool_call>) from model response text."""
    requests: List[Dict[str, Any]] = []
    if not text:
        return requests

    # 1. XML style <tool_call> ... </tool_call>
    xml_matches = re.finditer(
        r"<tool_call>[\s\S]*?<function=([a-zA-Z0-9_\-]+)>([\s\S]*?)</function>[\s\S]*?</tool_call>",
        text,
        re.IGNORECASE,
    )
    for m in xml_matches:
        fn_name = m.group(1).lower().strip()
        body = m.group(2)
        params: Dict[str, Any] = {}
        for p in re.finditer(r"<parameter=([a-zA-Z0-9_\-]+)>([\s\S]*?)</parameter>", body, re.IGNORECASE):
            params[p.group(1).strip()] = p.group(2).strip()
        if fn_name in {"bash", "sh", "shell"}:
            cmd = params.get("command") or params.get("cmd") or body.strip()
            requests.append({"tool": "shell", "cmd": cmd})
        elif fn_name in {"read_file", "read"}:
            path = params.get("path") or params.get("file") or body.strip()
            requests.append({"tool": "read_file", "path": path})
        elif fn_name in {"read_files", "read_multiple_files", "batch_read"}:
            raw_paths = params.get("paths") or params.get("files") or body.strip()
            parsed_paths = safe_json_loads(raw_paths) if raw_paths.startswith("[") else None
            if isinstance(parsed_paths, list):
                paths_list = [str(p).strip() for p in parsed_paths if str(p).strip()]
            else:
                paths_list = [p.strip() for p in re.split(r"[,\n]+", raw_paths) if p.strip()]
            requests.append({"tool": "read_files", "paths": paths_list})
        elif fn_name in {"list_directory", "ls", "dir"}:
            path = params.get("path") or params.get("dir") or "."
            requests.append({"tool": "list_directory", "path": path})
        elif fn_name in {"write_file", "write_to_file", "write"}:
            path = params.get("path") or params.get("file") or ""
            content = params.get("content") or ""
            requests.append({"tool": "write_file", "path": path, "content": content})
        elif fn_name in {"apply_patch", "patch"}:
            path = params.get("path") or params.get("file") or ""
            patch = params.get("patch") or params.get("patch_block") or ""
            requests.append({"tool": "apply_patch", "path": path, "patch": patch})
        else:
            requests.append({"tool": fn_name, **params})

    # GLM style: <tool_call>name<arg_key>k</arg_key><arg_value>v</arg_value></tool_call>
    for m in re.finditer(r"<tool_call>\s*([\w\-]+)\s*(<arg_key>(?:(?!<tool_call>)[\s\S])*?)</tool_call>", text, re.IGNORECASE):
        args = re.findall(
            r"<arg_key>\s*([\w\-]+)\s*</arg_key>\s*<arg_value>([\s\S]*?)</arg_value>", m.group(2), re.IGNORECASE
        )
        if args:
            norm = _normalize_tool_dict({"tool": m.group(1).lower(), "args": {k: v.strip() for k, v in args}})
            if norm and norm not in requests:
                requests.append(norm)

    # 2. Balanced JSON objects anywhere in text or fenced code blocks
    for obj in extract_json_objects(text):
        if any(k in obj for k in ("tool", "name", "function", "action")):
            norm = _normalize_tool_dict(obj)
            if norm and norm not in requests:
                requests.append(norm)

    return requests


def execute_shell_inspection(cmd_str: str, cwd: Path, explicit_destination: Optional[Path] = None) -> str:
    """Execute safe read-only inspection commands (ls, dir, cat) without spawning arbitrary shell."""
    clean_cmd = str(cmd_str or "").strip()
    path_matches = re.findall(
        r'["\']([a-zA-Z]:[\\/][^"\']+|[^"\']+\.[a-zA-Z0-9]+)["\']|([a-zA-Z]:[\\/][^\s;]+)',
        clean_cmd,
    )
    candidate_paths: List[str] = []
    for qm, uqm in path_matches:
        raw_p = qm or uqm
        if raw_p:
            candidate_paths.append(raw_p.strip().rstrip(";"))

    if not candidate_paths:
        if re.search(r"\b(?:ls|dir)\b", clean_cmd, re.IGNORECASE):
            ok_list, list_txt = safe_list_directory(cwd)
            return f"[DIR LISTING: .]\n{list_txt}"
        return f"[SHELL OUTPUT]: Command '{clean_cmd}' acknowledged."

    outputs: List[str] = []
    for cp in candidate_paths:
        val_ok, val_err, full_p = validate_safe_path(cwd, cp, explicit_destination)
        if not val_ok or full_p is None:
            outputs.append(f"[PATH ERROR for '{cp}']: {val_err}")
            continue
        if full_p.is_dir():
            ok_l, txt_l = safe_list_directory(full_p)
            outputs.append(f"[DIR LISTING: {full_p.name}]\n{txt_l}")
        elif full_p.is_file():
            ok_r, txt_r = safe_read_file(full_p)
            outputs.append(f"[FILE CONTENT: {full_p.name}]\n{txt_r}")
        else:
            outputs.append(f"[PATH NOT FOUND]: '{full_p}' does not exist.")

    return "\n\n".join(outputs) if outputs else f"[SHELL OUTPUT]: Executed {clean_cmd}"


class ACPBridgeServer:
    def __init__(
        self,
        provider: str,
        model: str,
        auto_approve: bool = False,
        explicit_destination: Optional[str] = None,
        read_only: bool = False,
    ):
        self.read_only = bool(read_only)
        self.provider = provider.lower()
        self.model = normalize_model_id(self.provider, model)
        self.auto_approve = bool(auto_approve or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1")
        self.explicit_destination = Path(explicit_destination).expanduser().resolve(strict=False) if explicit_destination else None
        self.env = load_env()
        self.session_id: Optional[str] = None
        self.cwd: Path = BRIDGE_DIR
        self.req_counter = 100
        self.written_files: List[str] = []
        # Full content of files that are staged for review, including edits by earlier agents in this run.
        self.staged: Dict[str, str] = {}
        overlay = os.environ.get("ORCHESTRATOR_STAGED_OVERLAY")
        if overlay:
            try:
                self.staged = {str(k): str(v) for k, v in json.loads(Path(overlay).read_text(encoding="utf-8")).items()}
            except (OSError, ValueError, AttributeError):
                self.staged = {}
        self._prompt_update_count = 0
        self.last_call_meta: Dict[str, Any] = {}
        self.inbox: Optional[provider_streaming.AcpInbox] = None

    def send_json(self, data: Dict[str, Any]) -> None:
        payload = json.dumps(data, ensure_ascii=False)
        sys.stdout.write(payload + "\n")
        sys.stdout.flush()

    def send_update(self, text: str) -> None:
        if not self.session_id or not text:
            return
        msg = {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": self.session_id,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text}
                }
            }
        }
        self.send_json(msg)
        self._prompt_update_count += 1

    def send_telemetry(self, event: Dict[str, Any]) -> None:
        """Forward one live UI event; the orchestrator prints it as a single NDJSON line."""
        self.send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": self.session_id,
                "update": {"sessionUpdate": provider_streaming.TELEMETRY_UPDATE_KIND, "event": event},
            },
        })

    def report_file_read(self, path: Path) -> None:
        """Tell the orchestrator which file was read, so a later agent does not have to start over."""
        self.send_json({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": self.session_id,
                "update": {"sessionUpdate": provider_streaming.FILE_READ_UPDATE_KIND, "path": str(path)},
            },
        })

    def request_permission(self, title: str, raw_input: Any) -> bool:
        if self.auto_approve or os.environ.get("ORCHESTRATOR_AUTO_APPROVE") == "1":
            return True
        self.req_counter += 1
        req_id = self.req_counter
        msg = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": self.session_id,
                "toolCall": {
                    "kind": "execute",
                    "title": title,
                    "rawInput": raw_input
                },
                "options": [
                    {"optionId": "allow", "kind": "allow_once", "name": "Approve this once"},
                    {"optionId": "deny", "kind": "reject_once", "name": "Cancel / Deny"}
                ]
            }
        }
        self.send_json(msg)
        for line in self.inbox or sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                resp = json.loads(line)
                if isinstance(resp, dict) and resp.get("id") == req_id:
                    return permission_response_is_approved(resp, req_id)
            except Exception:
                pass
        return False

    def _apply_response_edits(self, response_text: str) -> List[Dict[str, Any]]:
        if self.read_only:
            return []
        edits = extract_and_apply_edits(response_text, self.cwd, self.explicit_destination, self.staged)
        for ed in edits:
            if ed.get("status") == "staged":
                target_p = ed.get("path")
                if target_p:
                    if target_p not in self.written_files:
                        self.written_files.append(target_p)
                    event_line = json.dumps(
                        {
                            "type": "stage_file",
                            "path": target_p,
                            "content": ed.get("staged_content", ""),
                            "tool": "write_to_file",
                        },
                        ensure_ascii=False,
                    )
                    self.send_update("\n" + event_line + "\n")
            elif ed.get("status") == "success":
                target_p = ed.get("path")
                if target_p and target_p not in self.written_files:
                    self.written_files.append(target_p)
        return edits

    def _current_text(self, path: Path) -> Tuple[bool, str]:
        """The file as the task has left it so far, including edits that are still waiting for review."""
        if str(path) in self.staged:
            return True, self.staged[str(path)]
        return safe_read_file(path)

    def _blind_overwrites(self, response_text: str, prompt_text: str, seen: set[Path]) -> List[Path]:
        """Existing files the model would replace wholesale without having been shown them."""
        blind: List[Path] = []
        for raw_path, code in extract_multi_file_blocks(response_text):
            if "<<<<<<< SEARCH" in code:
                continue
            ok, _, full = validate_safe_path(self.cwd, raw_path, self.explicit_destination)
            if not ok or full is None or not full.is_file() or full in seen or full in blind:
                continue
            if str(full) in self.written_files or full.stat().st_size == 0:
                continue
            attached = rf"(?m)^--- (?:Attached Context|Active Editor)[^\r\n]*{re.escape(full.name)}"
            if not re.search(attached, prompt_text):
                blind.append(full)
        return blind

    def handle_prompt(self, prompt_text: str) -> str:
        """Runs the autonomous coding agent tool loop (up to 10 turns) until completion."""
        task_text = _prompt_task_text(prompt_text)
        write_intent = not self.read_only and _is_write_intent(prompt_text, task_text)
        explicit_target = (
            _single_explicit_target_path(
                prompt_text,
                task_text,
                self.cwd,
                self.explicit_destination,
            )
            if write_intent
            else None
        )
        expected_files = named_workspace_files(task_text, self.cwd)

        system_instruction = _build_system_instruction(self.provider, self.cwd, self.read_only)

        messages: List[Dict[str, str]] = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": prompt_text},
        ]

        # What the model has been shown of each file, so the same content is never sent twice.
        shown: Dict[Path, str] = {}

        def show_file(path: Path, name: str) -> str:
            ok, text = self._current_text(path)
            header = f"[TOOL: read_file '{name}']:"
            if not ok:
                return f"{header}\n{text}"
            self.report_file_read(path)
            if path not in shown and len(text) > 40 and text in prompt_text:
                shown[path] = text
            old = shown.get(path)
            if old == text:
                return f"{header} unchanged, its current content is already shown above."
            if old and len(old) > 40:
                for message in messages:
                    message["content"] = message["content"].replace(old, "[older copy removed]")
            shown[path] = text
            return f"{header}\n{text}"

        seen_files: set[Path] = set()
        if write_intent:
            preload_candidates: List[str] = []
            for name in expected_files:
                ok, _, path = validate_safe_path(self.cwd, name, self.explicit_destination)
                if not ok or path is None or not path.is_file() or path in seen_files:
                    continue
                if re.search(rf"(?m)^--- (?:Attached Context|Active Editor)[^\r\n]*{re.escape(path.name)}", prompt_text):
                    continue
                preload_candidates.append(name)
            if preload_candidates:
                batch_pre = repo_context.read_files(
                    self.cwd,
                    preload_candidates,
                    per_file_chars=PRELOAD_CHARS + 1,
                    total_chars=(PRELOAD_CHARS + 1) * len(preload_candidates),
                    staged=self.staged,
                    explicit_destination=self.explicit_destination,
                )
                room = PRELOAD_CHARS
                for item in batch_pre:
                    if not item.ok or item.resolved_path is None or item.truncated:
                        continue
                    if len(item.content) > room:
                        continue
                    if item.resolved_path in seen_files:
                        continue
                    room -= len(item.content)
                    seen_files.add(item.resolved_path)
                    messages[1]["content"] += "\n\n" + show_file(item.resolved_path, item.requested)
            if shown:
                messages[1]["content"] += (
                    "\n\nThe files above are complete and current. Do not read them again. Unless another file is "
                    "really needed for this change, answer now with the edits."
                )
            messages[1]["content"] += "\n\n" + EDIT_RULES

        max_turns = 10
        accumulated_text = ""
        syntax_fix_attempts = 0
        last_resp = ""
        reminded_files: List[str] = []
        file_edit_notes: List[str] = []
        emitted_note_count = 0
        wrote_file_in_prompt = False
        self.last_call_meta = {}
        call_timeout = 120 if self.provider == "ollama" else EDIT_IDLE_SECONDS if write_intent else ASK_IDLE_SECONDS
        cancelled = self.inbox.cancelled if self.inbox else None
        budget = provider_streaming.prompt_budget_seconds(600.0)
        prompt_deadline = time.monotonic() + budget
        tool_retries_left = 2
        edit_retries_left = 2
        loops_left = 1
        # Gemini copies a whole function even after being stopped and told not to. It writes one in about 15
        # seconds and well inside its output limit, so stopping it would only add a second request.
        small_edits = write_intent and self.provider != "gemini"
        unresolved: Dict[str, str] = {}
        syntax_checked: Dict[str, None] = {}

        def call_model() -> ProviderCallResult:
            remaining = prompt_deadline - time.monotonic()
            if cancelled is not None and cancelled.is_set():
                category, summary = "cancelled", "The turn was cancelled"
            elif remaining < 3:
                category = "timeout"
                summary = f"{self.provider.title()} used its whole {int(budget)}s time limit for this task"
            else:
                with (
                    provider_streaming.stream_limits(remaining, cancelled),
                    provider_streaming.small_edits_only(small_edits),
                ):
                    raw = call_provider_messages(
                        self.provider, self.model, messages, self.env, timeout=max(3, min(call_timeout, int(remaining)))
                    )
                return _coerce_provider_result(raw, self.provider, self.model)
            return ProviderCallResult(
                error_category=category, error_summary=summary, provider=self.provider, model=self.model
            )

        for turn in range(max_turns):
            if turn:
                provider_streaming.start_new_answer()
            think = provider_streaming.Step(
                "think",
                "Reading the request" if turn == 0 else f"Continuing (step {turn + 1})",
                route_label(self.provider, active_model(self.provider, self.model)),
            )
            try:
                call_res = call_model()
            except Exception as exc:
                think.finish("error", _sanitize_error_body(str(exc))[:200])
                call_error: Optional[Exception] = exc
            else:
                call_error = None
                if call_res.error_category == "oversized_edit":
                    think.finish("done", "Asked for smaller edits")
                elif call_res.error_category == "repeated_output" and loops_left and call_res.text.strip():
                    think.finish("warning", "Stopped a loop and kept the answer before it")
                elif call_res.error_category is not None:
                    think.finish("error", (call_res.error_summary or call_res.error_category)[:200])
                elif _is_token_depleted(call_res.finish_reason):
                    think.finish("error", f"Output limit reached (finish_reason={call_res.finish_reason})")
                elif not str(call_res.text or "").strip():
                    think.finish("error", "Empty response")
                else:
                    think.finish()
            try:
                if call_error is not None:
                    raise call_error
            except urllib.error.HTTPError as he:
                body_txt = ""
                try:
                    raw_b = he.read()
                    body_txt = _sanitize_error_body(raw_b.decode("utf-8", errors="replace") if isinstance(raw_b, bytes) else str(raw_b))
                except Exception:
                    body_txt = ""
                cat = _classify_http_error(int(getattr(he, "code", 0) or 0), body_txt)
                retry_after = _parse_retry_after(getattr(he, "headers", None))
                summary = f"{self.provider.title()} HTTP {he.code}: {body_txt or he.reason or 'Request rejected'}"
                self.last_call_meta = {
                    "error_category": cat,
                    "error_summary": summary,
                    "status_code": int(getattr(he, "code", 0) or 0),
                    "retry_after": retry_after,
                    "usage": {},
                    "finish_reason": None,
                    "token_depleted": False,
                }
                err_msg = f"[PROVIDER_ERROR category={cat} status={he.code}] {summary}\n\nORCHESTRATOR_STATUS: HANDOFF"
                self.send_update(err_msg)
                return (accumulated_text + "\n" + err_msg).strip()
            except ProviderCooldownError as ce:
                summary = _sanitize_error_body(str(ce))
                self.last_call_meta = {
                    "error_category": "cooldown_active",
                    "error_summary": summary,
                    "status_code": 429,
                    "retry_after": None,
                    "usage": {},
                    "finish_reason": None,
                    "token_depleted": False,
                }
                err_msg = f"[PROVIDER_ERROR category=cooldown_active status=429] {summary}\n\nORCHESTRATOR_STATUS: HANDOFF"
                self.send_update(err_msg)
                return (accumulated_text + "\n" + err_msg).strip()
            except Exception as exc:
                summary = _sanitize_error_body(str(exc))
                cat = "missing_key" if (isinstance(exc, ValueError) and "missing" in summary.lower()) else "request_failed"
                self.last_call_meta = {
                    "error_category": cat,
                    "error_summary": summary,
                    "status_code": None,
                    "retry_after": None,
                    "usage": {},
                    "finish_reason": None,
                    "token_depleted": False,
                }
                err_msg = (
                    f"[PROVIDER_ERROR category={cat} status=0] {self.provider.title()} API request failed: {summary}"
                    "\n\nORCHESTRATOR_STATUS: HANDOFF"
                )
                self.send_update(err_msg)
                return (accumulated_text + "\n" + err_msg).strip()

            self.last_call_meta = {
                "error_category": call_res.error_category,
                "error_summary": call_res.error_summary,
                "status_code": call_res.status_code,
                "retry_after": call_res.retry_after,
                "usage": call_res.usage or {},
                "finish_reason": call_res.finish_reason,
                "token_depleted": _is_token_depleted(call_res.finish_reason),
            }

            if call_res.error_category == "oversized_edit":
                # Stopped early, before it could use up the output limit. Asked once; then any size is accepted.
                small_edits = False
                messages.append({
                    "role": "user",
                    "content": (
                        f"Your last answer was stopped because {call_res.error_summary}. Nothing was applied. "
                        "You already have the files, so do not read more. Answer now with small edits: only the lines that change.\n\n" + EDIT_RULES
                    ),
                })
                continue

            if call_res.error_category == "repeated_output" and loops_left and call_res.text.strip():
                # What came before the loop is a normal answer, often with complete edits. A second loop ends the turn.
                loops_left -= 1
                call_res = replace(call_res, error_category=None, error_summary=None)
                self.last_call_meta.update(error_category=None, error_summary=None)

            if call_res.error_category is not None:
                status_val = call_res.status_code or 0
                summary_val = call_res.error_summary or f"{self.provider.title()} request failed"
                err_msg = (
                    f"[PROVIDER_ERROR category={call_res.error_category} status={status_val}] "
                    f"{summary_val}\n\nORCHESTRATOR_STATUS: HANDOFF"
                )
                self.send_update(err_msg)
                return (accumulated_text + "\n" + err_msg).strip()

            raw_resp = call_res.text
            if not isinstance(raw_resp, str) or not raw_resp.strip():
                self.last_call_meta["error_category"] = "empty_response"
                self.last_call_meta["error_summary"] = f"{self.provider.title()} returned no assistant text for model {self.model}"
                err_msg = (
                    f"[PROVIDER_ERROR category=empty_response status=200] {self.provider.title()} returned no assistant text for model {self.model}; "
                    "no file changes were applied.\n\nORCHESTRATOR_STATUS: HANDOFF"
                )
                self.send_update(err_msg)
                return (accumulated_text + "\n" + err_msg).strip()

            # Treat finish_reason in {"length", "MAX_TOKENS"} as mid-stream token depletion.
            # Do NOT apply partial edits or write half-files; trigger continuation handoff instead.
            if _is_token_depleted(call_res.finish_reason):
                self.last_call_meta["token_depleted"] = True
                self.last_call_meta["error_category"] = "token_depleted"
                self.last_call_meta["error_summary"] = (
                    f"Mid-stream token depletion (finish_reason={call_res.finish_reason})"
                )
                clean_partial = re.sub(r'\{[^{}]*"tool"[^{}]*\}', '', raw_resp)
                clean_partial = re.sub(
                    r'(?m)^\s*ORCHESTRATOR_STATUS:\s*(?:COMPLETE|HANDOFF|NEEDS_USER)\s*$',
                    '',
                    clean_partial,
                )
                clean_partial = clean_chat_response_text(clean_partial)
                if clean_partial.strip():
                    self.send_update(clean_partial)
                handoff_tail = (
                    f"\n\n[TOKEN_DEPLETED finish_reason={call_res.finish_reason}] "
                    "Output truncated mid-generation; no partial file edits were applied.\n\n"
                    "ORCHESTRATOR_STATUS: HANDOFF"
                )
                self.send_update(handoff_tail)
                return (accumulated_text + "\n" + clean_partial + handoff_tail).strip()

            clean_display = re.sub(r'\{[^{}]*"tool"[^{}]*\}', '', raw_resp)
            clean_display = re.sub(r'(?m)^\s*ORCHESTRATOR_STATUS:\s*(?:COMPLETE|HANDOFF|NEEDS_USER)\s*$', '', clean_display)
            clean_display = clean_chat_response_text(clean_display)
            if clean_display.strip():
                self.send_update(clean_display)

            accumulated_text += raw_resp + "\n"
            last_resp = raw_resp
            messages.append({"role": "assistant", "content": raw_resp})

            had_file_edit = False
            syntax_errors: List[str] = []

            # 1. Apply edits via universal multi-pattern extractor
            response_for_edits = (
                _wrap_single_unlabelled_code_block(raw_resp, explicit_target, self.cwd)
                if write_intent
                else raw_resp
            )
            blind = self._blind_overwrites(response_for_edits, prompt_text, seen_files) if write_intent else []
            if blind and turn < max_turns - 1:
                seen_files.update(blind)
                current = "\n\n".join(show_file(p, str(p)) for p in blind)
                messages.append({
                    "role": "user",
                    "content": (
                        "Nothing was written: you tried to replace existing files you had not read. "
                        "Here is their current content. Re-send the full set of edits, using SEARCH/REPLACE "
                        "blocks for these files and preserving unrelated code.\n\n" + current
                    ),
                })
                continue
            edit_step = (
                provider_streaming.Step("edit", "Applying file changes")
                if write_intent and extract_multi_file_blocks(response_for_edits)
                else None
            )
            applied_edits = self._apply_response_edits(response_for_edits) if write_intent else []
            if edit_step is not None:
                failed_edits = [e for e in applied_edits if e.get("status") == "error" or e.get("error")]
                names = ", ".join(str(e.get("relative_path") or e.get("path")) for e in applied_edits)
                edit_step.finish("error" if failed_edits else "done", names[:200])
            failed_now: List[str] = []
            for ed in applied_edits:
                rel_p = ed.get("relative_path") or ed.get("path")
                status = ed.get("status")
                edit_key = str(ed.get("path"))
                unresolved.pop(edit_key, None)
                if edit_key.lower().endswith(".py") and status != "error" and not ed.get("error"):
                    syntax_checked[str(rel_p)] = None
                    if not ed.get("syntax_ok", True):
                        unresolved[edit_key] = f"{rel_p} has a syntax error: {ed.get('syntax_error')}"
                if status == "unchanged":
                    continue
                if status == "staged":
                    had_file_edit = True
                    wrote_file_in_prompt = True
                    note = f"> 📝 Staged `{rel_p}` for review\n"
                    file_edit_notes.append(note)
                    if not ed.get("syntax_ok", True):
                        syntax_errors.append(f"File: {rel_p} - SyntaxError: {ed.get('syntax_error')}")
                elif status in {"success", "applied", "completed", "ok"} or (status != "error" and not ed.get("error")):
                    had_file_edit = True
                    wrote_file_in_prompt = True
                    note = f"> 🛠️ Modified `{rel_p}`\n"
                    file_edit_notes.append(note)
                    if not ed.get("syntax_ok", True):
                        syntax_errors.append(f"File: {rel_p} - SyntaxError: {ed.get('syntax_error')}")
                else:
                    err_msg = ed.get("error") or (ed.get("result", {}).get("error") if isinstance(ed.get("result"), dict) else None) or "Unknown edit failure"
                    file_edit_notes.append(f"> ❌ Error editing `{rel_p}`: {err_msg}\n")
                    failed_now.append(f"{rel_p}: {err_msg}")
                    unresolved[edit_key] = f"{rel_p} was not changed: {err_msg}"

            if (
                write_intent
                and explicit_target is not None
                and not had_file_edit
                and "<<<<<<< SEARCH" in raw_resp
                and ">>>>>>> REPLACE" in raw_resp
                and not extract_multi_file_blocks(raw_resp)
            ):
                patches = re.findall(r"<<<<<<< SEARCH.*?>>>>>>> REPLACE", raw_resp, re.DOTALL)
                if len(patches) == 1:
                    target_display = str(explicit_target)
                    try:
                        target_display = explicit_target.relative_to(self.cwd.resolve(strict=False)).as_posix()
                    except ValueError:
                        pass
                    patch_response = f"### FILE: {target_display}\n```\n{patches[0]}\n```"
                    for ed in self._apply_response_edits(patch_response):
                        status = ed.get("status")
                        if status == "success":
                            had_file_edit = True
                            wrote_file_in_prompt = True
                            file_edit_notes.append(f"> 🛠️ Modified `{target_display}`\n")
                        elif status == "staged":
                            had_file_edit = True
                            wrote_file_in_prompt = True
                            file_edit_notes.append(f"> 📝 Staged `{target_display}` for review\n")

            # 2. Parse @@READ:@@, @@READ_FILES:@@, @@LIST:@@, and JSON inspection tool requests
            tool_outputs: List[str] = []
            edited_now = {Path(str(e["path"])) for e in applied_edits if e.get("path") and not e.get("error")}
            learned_more = False
            read_now: set[Path] = set()
            had_inspection_tool = False
            markers = provider_streaming.INSPECT_MARKER_RE.findall(raw_resp)
            parsed_tools = extract_tool_requests(raw_resp)

            def _split_read_files(raw_target: str) -> List[str]:
                cleaned = raw_target.strip()
                if not cleaned:
                    return []
                if re.search(r"[,;\n]", cleaned):
                    return [p.strip() for p in re.split(r"[,;\n]+", cleaned) if p.strip()]
                if " " in cleaned and not (self.cwd / cleaned).exists():
                    return [p.strip() for p in cleaned.split() if p.strip()]
                return [cleaned]

            wants_read: List[str] = []
            for kind, raw_target in markers:
                if kind == "READ_FILES":
                    wants_read.extend(_split_read_files(raw_target))
                else:
                    wants_read.append(raw_target.strip())
            for t in parsed_tools:
                if t.get("tool") == "read_files":
                    wants_read.extend(str(p) for p in (t.get("paths") or []))
                else:
                    wants_read.append(str(t.get("path") or t.get("file") or t.get("dir") or t.get("cmd") or t.get("command") or "."))
            read_step = (
                provider_streaming.Step("read", "Inspecting the workspace", ", ".join(wants_read)[:200])
                if wants_read
                else None
            )

            batch_read_names: List[str] = []
            for kind, raw_target in markers:
                if kind == "READ":
                    batch_read_names.append(raw_target.strip())
                elif kind == "READ_FILES":
                    batch_read_names.extend(_split_read_files(raw_target))

            for tr in parsed_tools:
                tname = tr.get("tool", "")
                if tname in {"read_file", "read"}:
                    batch_read_names.append(str(tr.get("path") or tr.get("file") or ""))
                elif tname == "read_files":
                    batch_read_names.extend(str(p).strip() for p in (tr.get("paths") or []) if str(p).strip())

            if batch_read_names:
                had_inspection_tool = True
                batch_budget = max(0, READ_CHARS_PER_STEP - sum(map(len, tool_outputs)))
                batch_results = repo_context.read_files(
                    self.cwd,
                    batch_read_names,
                    per_file_chars=READ_CHARS_PER_STEP,
                    total_chars=batch_budget,
                    staged=self.staged,
                    explicit_destination=self.explicit_destination,
                )
                for res_item in batch_results:
                    if not res_item.ok or res_item.resolved_path is None:
                        learned_more = True
                        tool_outputs.append(f"[TOOL: read_file '{res_item.requested}'] ERROR: {res_item.error}")
                        continue
                    full_f = res_item.resolved_path
                    if full_f in read_now:
                        continue
                    if sum(map(len, tool_outputs)) > READ_CHARS_PER_STEP:
                        learned_more = True
                        tool_outputs.append(
                            f"[TOOL: read_file '{res_item.requested}'] not shown: too many files at once. Ask again if needed."
                        )
                        continue
                    read_now.add(full_f)
                    seen_files.add(full_f)
                    learned_more = learned_more or full_f not in edited_now
                    header = f"[TOOL: read_file '{res_item.requested}']:"
                    self.report_file_read(full_f)
                    text_body = res_item.content
                    if full_f not in shown and len(text_body) > 40 and text_body in prompt_text:
                        shown[full_f] = text_body
                    old = shown.get(full_f)
                    if old == text_body:
                        tool_outputs.append(f"{header} unchanged, its current content is already shown above.")
                    else:
                        if old and len(old) > 40:
                            for message in messages:
                                message["content"] = message["content"].replace(old, "[older copy removed]")
                        shown[full_f] = text_body
                        tool_outputs.append(f"{header}\n{text_body}")

            for lpath in (path for kind, path in markers if kind == "LIST"):
                val_ok, val_err, full_d = validate_safe_path(self.cwd, lpath.strip(), self.explicit_destination)
                if not val_ok or full_d is None:
                    tool_outputs.append(f"[TOOL: list_directory '{lpath}'] ERROR: {val_err}")
                else:
                    ok_l, list_txt = safe_list_directory(full_d)
                    tool_outputs.append(f"[TOOL: list_directory '{lpath}']:\n{list_txt}")
                had_inspection_tool = learned_more = True

            for tr in parsed_tools:
                tname = tr.get("tool", "")
                if tname == "shell":
                    cmd = tr.get("cmd") or tr.get("command") or ""
                    out_shell = execute_shell_inspection(cmd, self.cwd, self.explicit_destination)
                    tool_outputs.append(f"[TOOL: shell '{cmd}']:\n{out_shell}")
                    had_inspection_tool = learned_more = True
                elif tname in {"list_directory", "ls", "dir"}:
                    dpath = tr.get("path") or tr.get("dir") or "."
                    val_ok, val_err, full_d = validate_safe_path(self.cwd, dpath, self.explicit_destination)
                    if not val_ok or full_d is None:
                        tool_outputs.append(f"[TOOL: list_directory '{dpath}'] ERROR: {val_err}")
                    else:
                        ok_l, list_txt = safe_list_directory(full_d)
                        tool_outputs.append(f"[TOOL: list_directory '{dpath}']:\n{list_txt}")
                    had_inspection_tool = learned_more = True

            if read_step is not None:
                read_failed = bool(tool_outputs) and all("] ERROR:" in o for o in tool_outputs)
                read_step.finish("error" if read_failed else "done")

            if any(str(e.get("path") or "").lower().endswith(".py") for e in applied_edits):
                provider_streaming.Step("verify", "Checking Python syntax").finish(
                    "error" if syntax_errors else "done",
                    "; ".join(syntax_errors)[:200] or ", ".join(p.name for p in sorted(edited_now) if p.suffix == ".py"),
                )

            if len(file_edit_notes) > emitted_note_count:
                notes_text = "".join(file_edit_notes[emitted_note_count:])
                emitted_note_count = len(file_edit_notes)
                self.send_update(notes_text)

            edit_state = (
                "Your edits to " + ", ".join(sorted(p.name for p in edited_now)) + " are saved"
                + (" for the user's review" if os.environ.get("ORCHESTRATOR_STAGED_REVIEW") == "1" else "")
                + " and included in any content shown to you from now on. Do not send them again. "
                if edited_now else ""
            )

            # An edit that did not apply changed nothing in that file, so ask for that part again.
            if failed_now and edit_retries_left and turn < max_turns - 1:
                edit_retries_left -= 1
                failed_paths = [Path(str(e["path"])) for e in applied_edits if e.get("status") == "error" or e.get("error")]
                messages.append({
                    "role": "user",
                    "content": (
                        edit_state + "These files were NOT changed:\n" + "\n".join(failed_now)
                        + ("\n" + "\n".join(syntax_errors) if syntax_errors else "")
                        + "\nSend all the edits for the unchanged files again. SEARCH must match the current content exactly.\n\n"
                        + "\n\n".join(show_file(p, p.name) for p in failed_paths if p.is_file())
                        + "\n\n" + EDIT_RULES
                    ),
                })
                continue

            # 3. Check for syntax errors and trigger auto-healing pass
            if syntax_errors and syntax_fix_attempts < 2 and turn < max_turns - 1:
                syntax_fix_attempts += 1
                heal_prompt = (
                    "[SYNTAX AUTO-REPAIR REQUIRED]: One or more Python files have syntax errors:\n"
                    + "\n".join(syntax_errors)
                    + "\nFix the SyntaxError(s) above immediately using surgical SEARCH/REPLACE edits or complete valid code."
                )
                messages.append({"role": "user", "content": heal_prompt})
                continue

            remaining_expected = [
                f for f in expected_files
                if not any(Path(f).name.lower() == Path(w).name.lower() or f.lower() in w.lower().replace("\\", "/") for w in self.written_files)
            ]

            # 4. If inspection tools were called, feed output to next turn. Reading back files that were
            # just edited adds nothing: the edits are known to have applied and their syntax was checked.
            if had_inspection_tool and turn < max_turns - 1 and (learned_more or remaining_expected or not edited_now):
                feedback_content = edit_state + "[TOOL OUTPUT]:\n" + "\n\n".join(tool_outputs)
                if write_intent and not self.written_files:
                    feedback_content += "\n\nHere is the requested directory/file data. Now apply the required code changes using ### FILE: <path> blocks."
                else:
                    feedback_content += "\n\nHere is the requested inspection data. Please conclude your response and summary now."
                messages.append({"role": "user", "content": feedback_content})
                continue

            if (
                write_intent and not had_inspection_tool and not applied_edits and tool_retries_left
                and turn < max_turns - 1 and len(raw_resp) < 1500 and _PERMISSION_STALL_RE.search(raw_resp)
            ):
                tool_retries_left -= 1
                messages.append({
                    "role": "user",
                    "content": (
                        "You already have permission to read files in the workspace and to propose edits, so do not ask "
                        "for it. To read a file, write @@READ: relative/path@@ on its own line. Otherwise send the edits now."
                    ),
                })
                continue

            # A tool call that could not be read ran nothing. Ask again, then let another agent try.
            if not had_inspection_tool and not applied_edits and provider_streaming.has_tool_markup(raw_resp):
                if tool_retries_left and turn < max_turns - 1:
                    tool_retries_left -= 1
                    messages.append({
                        "role": "user",
                        "content": (
                            "Your tool call was empty or malformed, so nothing was run. Do not use <tool_call> tags. "
                            "To read a file, write @@READ: relative/path@@ on its own line. To list a folder, write "
                            "@@LIST: relative/dir@@."
                            + (" To change a file, use a ### FILE: <path> block." if write_intent else "")
                        ),
                    })
                    continue
                summary = f"{self.provider.title()} kept sending malformed tool calls, so nothing was run"
                self.last_call_meta["error_category"] = "malformed_tool_call"
                self.last_call_meta["error_summary"] = summary
                err_msg = f"[PROVIDER_ERROR category=malformed_tool_call status=200] {summary}\n\nORCHESTRATOR_STATUS: HANDOFF"
                self.send_update(err_msg)
                return (accumulated_text + "\n" + err_msg).strip()

            # 5. Multi-turn checklist enforcement across expected target files
            # A task often names a file only for context, such as a failing test. Ask once per set.
            if write_intent and remaining_expected and remaining_expected != reminded_files and turn < max_turns - 1:
                reminded_files = remaining_expected
                rem_str = ", ".join(remaining_expected)
                done_str = ", ".join(Path(w).name for w in self.written_files) if self.written_files else "none"
                messages.append({
                    "role": "user",
                    "content": edit_state + f"You have updated [{done_str}]. The task also names: [{rem_str}]. If the task requires changes there, proceed with the ### FILE: <path> blocks for those files; if you have not seen a file yet, request it with @@READ: path@@ first. If they need no changes, leave them as they are and finish with a short summary."
                })
                continue

            # 6. If write intent exists and no files have been modified yet on turn 0, remind the model
            if turn == 0 and write_intent and not self.written_files and not had_inspection_tool and turn < max_turns - 1:
                messages.append({
                    "role": "user",
                    "content": "No files were created or modified yet. Please apply the required changes using a markdown fenced code block with the relative file path (e.g., ### FILE: path/to/file.py)."
                })
                continue

            # All turns completed or no further tool interactions needed
            break

        # Finalize response text
        clean_last = re.sub(r'\{[^{}]*"tool"[^{}]*\}', '', last_resp).strip()
        clean_last = re.sub(r'(?m)^\s*ORCHESTRATOR_STATUS:\s*(?:COMPLETE|HANDOFF|NEEDS_USER)\s*$', '', clean_last).strip()
        clean_last = clean_chat_response_text(clean_last)
        if not clean_last:
            if write_intent and not wrote_file_in_prompt:
                clean_last = "No assistant response or file change was produced."
            else:
                clean_last = "All requested file operations have been completed in the workspace."
        final_output = clean_last
        if file_edit_notes:
            final_output += "\n\n" + "".join(file_edit_notes)

        checks = ["Not finished: " + problem for problem in unresolved.values()]
        if syntax_checked and not unresolved:
            checks.append("Python syntax check passed: " + ", ".join(syntax_checked) + ".")
        if wrote_file_in_prompt:
            # Models sometimes list a file as changed when they sent no edit for it.
            edited = {Path(p).resolve(strict=False) for p in [*self.written_files, *self.staged]}
            edited |= {(self.cwd / p).resolve(strict=False) for p in self.written_files}
            untouched = [f for f in expected_files if (self.cwd / f).resolve(strict=False) not in edited]
            if untouched:
                checks.append("Named in the task but not changed: " + ", ".join(untouched) + ".")
        if checks:
            self.send_update("\n\n" + "\n".join(checks))
            final_output += "\n\n" + "\n".join(checks)

        if not re.search(r"(?im)^\s*ORCHESTRATOR_STATUS:\s*(?:COMPLETE|HANDOFF|NEEDS_USER)\s*$", final_output):
            if unresolved or (write_intent and not wrote_file_in_prompt) or "[FILE WRITE ERROR]" in final_output or "[PERMISSION DENIED]" in final_output:
                final_output += ("\n\nORCHESTRATOR_STATUS: HANDOFF" if self.auto_approve else "\n\nORCHESTRATOR_STATUS: NEEDS_USER")
            else:
                final_output += "\n\nORCHESTRATOR_STATUS: COMPLETE"

        return final_output

    def run(self) -> None:
        self.inbox = provider_streaming.AcpInbox(sys.stdin)
        for line in self.inbox:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue

            method = msg.get("method")
            ident = msg.get("id")
            params = msg.get("params") or {}

            if method == "initialize":
                self.send_json({
                    "jsonrpc": "2.0",
                    "id": ident,
                    "result": {
                        "protocolVersion": 1,
                        "agentInfo": {
                            "name": f"acp-bridge-{self.provider}",
                            "title": f"ACP Bridge ({self.provider.title()}: {self.model})",
                            "version": "1.0.0"
                        },
                        "agentCapabilities": {"loadSession": False}
                    }
                })

            elif method == "initialized":
                pass

            elif method == "session/new":
                cwd_val = params.get("cwd")
                if cwd_val:
                    self.cwd = Path(cwd_val)
                self.session_id = f"sess_{self.provider}_{uuid.uuid4().hex}"
                self.send_json({
                    "jsonrpc": "2.0",
                    "id": ident,
                    "result": {
                        "sessionId": self.session_id,
                        "models": {
                            "currentModelId": self.model,
                            "availableModels": [{"modelId": self.model, "name": self.model}],
                        },
                        "currentProviderId": self.provider,
                        "provider": self.provider,
                    },
                })

            elif method == "session/set_config_option":
                self.send_json({"jsonrpc": "2.0", "id": ident, "result": {}})

            elif method == "session/prompt":
                prompt_parts = params.get("prompt", [])
                text_prompt = ""
                for part in prompt_parts:
                    if isinstance(part, dict):
                        text_prompt += part.get("text", "")
                    elif isinstance(part, str):
                        text_prompt += part

                self._prompt_update_count = 0
                resp_text = self.handle_prompt(text_prompt)
                if resp_text and self._prompt_update_count == 0:
                    self.send_update(resp_text)
                elif not self.last_call_meta.get("error_category"):
                    # Status lines are cut from the shown text, so the verdict has not been sent yet.
                    verdict = re.findall(r"(?im)^\s*(ORCHESTRATOR_STATUS:\s*\w+)", resp_text)
                    if verdict:
                        self.send_update("\n\n" + verdict[-1])

                prompt_result_obj = {
                    "stopReason": "max_tokens" if self.last_call_meta.get("token_depleted") else "end_turn",
                    "finishReason": self.last_call_meta.get("finish_reason"),
                    "usage": self.last_call_meta.get("usage") or {},
                    "errorCategory": self.last_call_meta.get("error_category"),
                    "errorSummary": self.last_call_meta.get("error_summary"),
                    "statusCode": self.last_call_meta.get("status_code"),
                    "retryAfter": self.last_call_meta.get("retry_after"),
                }
                self.send_json({
                    "jsonrpc": "2.0",
                    "id": ident,
                    "result": prompt_result_obj,
                })

            else:
                if ident is not None:
                    self.send_json({
                        "jsonrpc": "2.0",
                        "id": ident,
                        "error": {"code": -32601, "message": f"Method '{method}' not found"}
                    })


def main() -> None:
    parser = argparse.ArgumentParser(description="Unified ACP Provider Bridge")
    parser.add_argument("--provider", required=True, help="Provider name (openrouter, groq, gemini, nvidia, cloudflare, zai, cohere, github, ollama)")
    parser.add_argument("--model", required=True, help="Model ID")
    parser.add_argument("--auto-approve", "--yes", dest="auto_approve", action="store_true", help="Auto-approve file operations in unattended proxy mode")
    parser.add_argument("--explicit-destination", help="Optional approved destination path outside workspace root")
    parser.add_argument("--read-only", action="store_true", help="Ask/Plan mode: never write or stage files")
    args = parser.parse_args()

    server = ACPBridgeServer(
        provider=args.provider,
        model=args.model,
        auto_approve=bool(args.auto_approve),
        explicit_destination=args.explicit_destination,
        read_only=args.read_only,
    )
    provider_streaming.exit_when_parent_dies()
    if provider_streaming.ui_telemetry_requested():
        provider_streaming.set_sink(server.send_telemetry)
    server.run()


if __name__ == "__main__":
    main()
