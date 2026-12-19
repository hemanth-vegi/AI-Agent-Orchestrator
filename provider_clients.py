"""Dependency-free provider adapters with a shared zero-cost inference gate.

Catalog refresh is an explicit metadata GET. It never issues an inference
request and discovered models are returned as untrusted metadata only.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping

from provider_policy import PROVIDERS, authorize_model_request


class ProviderRequestError(RuntimeError):
    def __init__(self, provider: str, category: str, message: str, *, retryable: bool = False, status_code: int | None = None):
        self.provider = provider
        self.category = category
        self.retryable = retryable
        self.status_code = status_code
        super().__init__(f"{provider} {category}: {message}")


@dataclass(frozen=True)
class InferenceResult:
    text: str
    provider: str
    model: str
    request_id: str | None
    usage: dict[str, Any]
    latency_ms: int


def _redact(value: str) -> str:
    value = re.sub(r"(?i)(bearer\s+)[^\s,;]+", r"\1[REDACTED]", value)
    value = re.sub(r"(?i)(api[_-]?key|access[_-]?token|secret|authorization)(\s*[:=]\s*)[^\s,;]+", r"\1\2[REDACTED]", value)
    return value[:600]


def _error(provider: str, exc: BaseException) -> ProviderRequestError:
    if isinstance(exc, urllib.error.HTTPError):
        # Do not retain provider error bodies: they can echo submitted content.
        message = f"HTTP {exc.code}; provider response body omitted"
        if exc.code in {401, 403}:
            category, retryable = "authentication", False
        elif exc.code == 429:
            category, retryable = "rate_limit_or_quota", False
        elif exc.code in {408, 425, 500, 502, 503, 504}:
            category, retryable = "temporary_unavailable", True
        else:
            category, retryable = "request_rejected", False
        return ProviderRequestError(provider, category, message, retryable=retryable, status_code=exc.code)
    if isinstance(exc, (TimeoutError, urllib.error.URLError)):
        return ProviderRequestError(provider, "network_or_timeout", _redact(str(exc)), retryable=True)
    return ProviderRequestError(provider, "invalid_response", _redact(str(exc)), retryable=False)


def _json_request(url: str, *, method: str = "GET", headers: Mapping[str, str] | None = None, body: Mapping[str, Any] | None = None, timeout: int = 30, provider: str) -> tuple[dict[str, Any], str | None, int]:
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=payload, headers=dict(headers or {}), method=method)
    if payload is not None and "Content-Type" not in req.headers:
        req.add_header("Content-Type", "application/json")
    if "User-Agent" not in req.headers:
        req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 AI-Agent-Orchestrator/1.0")
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read(8_000_000)
            request_id = response.headers.get("x-request-id") or response.headers.get("cf-ray")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("provider returned a non-object JSON response")
        return data, request_id, int((time.monotonic() - started) * 1000)
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise _error(provider, exc) from exc


def _credential(provider: str) -> tuple[str | None, dict[str, str]]:
    spec = PROVIDERS[provider]
    values = {name: os.environ.get(name, "").strip() for name in spec.credential_env}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ProviderRequestError(provider, "credential_missing", "required credential variable is missing: " + ", ".join(missing))
    return (next(iter(values.values())) if values else None), values


def _auth_header(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def chat(provider: str, model: str, messages: list[dict[str, str]], *, timeout: int = 60, max_tokens: int = 2048, evaluation_task: bool = False, config: Mapping[str, Any] | None = None) -> InferenceResult:
    """Issue one inference call only after the exact model passes the common gate."""
    provider = provider.strip().lower()
    if provider not in PROVIDERS:
        raise ProviderRequestError(provider, "unavailable", "provider is not in the selected inventory")
    decision = authorize_model_request(provider, model, evaluation_task=evaluation_task, config=config)
    if not decision.eligible:
        raise ProviderRequestError(provider, "policy_blocked", decision.reason)
    token, credentials = _credential(provider)
    spec = PROVIDERS[provider]
    config = config or {}
    override = str((config.get("provider_overrides") or {}).get(provider, {}).get("base_url", "")).strip() if isinstance(config.get("provider_overrides"), Mapping) else ""
    base = override.rstrip("/") or str(spec.base_url or "").rstrip("/")
    clean_messages = [{"role": str(m.get("role", "user")), "content": str(m.get("content", ""))} for m in messages]
    if not clean_messages:
        raise ProviderRequestError(provider, "invalid_request", "at least one message is required")

    try:
        if provider in {"openrouter", "groq", "zai", "nvidia"}:
            headers = _auth_header(token)
            if provider == "openrouter":
                headers.update({"HTTP-Referer": "https://localhost/ai-agent-orchestrator", "X-Title": "AI Agent Orchestrator"})
            data, request_id, latency = _json_request(base + "/chat/completions", method="POST", headers=headers, body={
                "model": model, "messages": clean_messages, "temperature": 0.2, "max_tokens": max_tokens, "stream": False,
            }, timeout=timeout, provider=provider)
            choices = data.get("choices") or []
            if not choices or not isinstance(choices[0], dict):
                raise ValueError("chat completion has no choices")
            msg = choices[0].get("message") or {}
            raw_text = msg.get("content")
            if raw_text is None or not str(raw_text).strip():
                raw_text = msg.get("reasoning") or msg.get("reasoning_content") or raw_text or ""
            text = str(raw_text)
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            return InferenceResult(text, provider, model, request_id or data.get("id"), usage, latency)

        if provider == "gemini":
            contents = []
            system_text = []
            for msg in clean_messages:
                if msg["role"] == "system":
                    system_text.append(msg["content"])
                else:
                    contents.append({"role": "model" if msg["role"] == "assistant" else "user", "parts": [{"text": msg["content"]}]})
            url = f"{base}/models/{urllib.parse.quote(model, safe='-_.')}:generateContent"
            headers = {"x-goog-api-key": token or ""}
            body: dict[str, Any] = {"contents": contents, "generationConfig": {"temperature": 0.2, "maxOutputTokens": max_tokens}}
            if system_text:
                body["systemInstruction"] = {"parts": [{"text": "\n".join(system_text)}]}
            data, request_id, latency = _json_request(url, method="POST", headers=headers, body=body, timeout=timeout, provider=provider)
            parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
            if not text:
                raise ValueError("Gemini returned no text content")
            return InferenceResult(text, provider, model, request_id, data.get("usageMetadata") or {}, latency)

        if provider == "cohere":
            body = {"model": model, "messages": clean_messages, "max_tokens": max_tokens, "temperature": 0.2}
            data, request_id, latency = _json_request(base + "/chat", method="POST", headers=_auth_header(token), body=body, timeout=timeout, provider=provider)
            content = (data.get("message") or {}).get("content") or []
            text = "".join(c.get("text", "") for c in content if isinstance(c, dict))
            if not text:
                raise ValueError("Cohere returned no text content")
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            return InferenceResult(text, provider, model, request_id or data.get("id"), usage, latency)

        if provider == "cloudflare":
            account_id = credentials.get("CLOUDFLARE_ACCOUNT_ID", "")
            url = f"{base}/accounts/{urllib.parse.quote(account_id, safe='')}/ai/run/{urllib.parse.quote(model, safe='@/:._-')}"
            data, request_id, latency = _json_request(url, method="POST", headers=_auth_header(token), body={"messages": clean_messages, "max_tokens": max_tokens, "temperature": 0.2}, timeout=timeout, provider=provider)
            result = data.get("result") or {}
            text = ""
            if isinstance(result, dict):
                choices = result.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    raw_text = msg.get("content")
                    if raw_text is None or not str(raw_text).strip():
                        raw_text = msg.get("reasoning") or msg.get("reasoning_content") or raw_text or ""
                    text = str(raw_text)
                if not text:
                    text = str(result.get("response") or "")
            if not text:
                raise ValueError("Cloudflare Workers AI returned no text content")
            return InferenceResult(text, provider, model, request_id, data.get("usage") if isinstance(data.get("usage"), dict) else {}, latency)

        if provider == "ollama":
            url = base + "/api/chat"
            data, request_id, latency = _json_request(url, method="POST", headers={}, body={"model": model, "messages": clean_messages, "stream": False, "options": {"temperature": 0.2}}, timeout=timeout, provider=provider)
            message = data.get("message") or {}
            text = message.get("content", "") if isinstance(message, dict) else ""
            if not isinstance(text, str) or not text:
                raise ValueError("Ollama returned no text content")
            usage = {k: data[k] for k in ("prompt_eval_count", "eval_count", "total_duration") if k in data}
            return InferenceResult(text, provider, model, request_id, usage, latency)

        raise ProviderRequestError(provider, "unavailable", "no adapter is registered")
    except ProviderRequestError:
        raise
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        raise _error(provider, exc) from exc


def discover_models(provider: str, *, timeout: int = 15) -> list[dict[str, Any]]:
    """Fetch model metadata only; results are untrusted and never activate routes."""
    provider = provider.strip().lower()
    spec = PROVIDERS.get(provider)
    if spec is None or not spec.catalog_url:
        raise ProviderRequestError(provider, "catalog_unavailable", "no model catalogue endpoint is defined")
    _, credentials = _credential(provider) if spec.credential_env else (None, {})
    url = spec.catalog_url
    headers = _auth_header(next(iter(credentials.values())) if credentials else None)
    if provider == "gemini":
        headers["x-goog-api-key"] = credentials.get("GEMINI_API_KEY", "")
    if provider == "cloudflare":
        account_id = credentials.get("CLOUDFLARE_ACCOUNT_ID", "")
        url = url.format(account_id=urllib.parse.quote(account_id, safe=""))
    try:
        data, _, _ = _json_request(url, headers=headers, timeout=timeout, provider=provider)
    except ProviderRequestError:
        raise
    raw_models = data.get("data") or data.get("models") or data.get("result") or []
    if isinstance(raw_models, dict):
        raw_models = raw_models.get("models", [])
    if not isinstance(raw_models, list):
        raise ProviderRequestError(provider, "catalog_invalid", "model catalogue response has an unsupported shape")
    results = []
    for row in raw_models:
        if not isinstance(row, dict):
            continue
        model_id = row.get("id") or row.get("name") or row.get("model")
        if not model_id:
            continue
        price = row.get("pricing") if isinstance(row.get("pricing"), dict) else {}
        reported_prices = {
            str(key): str(value)
            for key, value in price.items()
            if isinstance(value, (str, int, float))
            and len(str(value)) <= 32
            and all(character in "0123456789.eE+-" for character in str(value))
        }
        zero_price = (
            bool(reported_prices)
            and {"prompt", "completion"}.issubset(reported_prices)
            and all(value in {"0", "0.0", "0.00", "0.000000"} for value in reported_prices.values())
        )
        results.append({
            "provider": provider,
            "model": str(model_id),
            "discovered": True,
            "pricing_status": "zero_reported_unverified" if zero_price else "unknown",
            "pricing": reported_prices,
            "eligible": False,
            "reason": "Discovery never enables a model; add it to the reviewed free catalogue first.",
            "capabilities": row.get("supported_parameters") or row.get("capabilities") or [],
            "context_length": row.get("context_length"),
        })
    return results

