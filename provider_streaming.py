"""Incremental stream parsing and live telemetry shared by the provider bridge and the local Ollama agent.

Readers turn a streamed HTTP body (OpenAI-style SSE, Gemini SSE, Ollama NDJSON) into the same
dict the endpoint would have returned without streaming, so callers keep one parsing path.
"""
from __future__ import annotations

import io
import itertools
import json
import os
import re
import sys
import threading
import time
import urllib.error
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

DeltaCallback = Callable[[str, bool], None]
EventSink = Callable[[Dict[str, Any]], None]

TELEMETRY_UPDATE_KIND = "orchestrator_telemetry"
STREAM_EMIT_SECONDS = 0.4
STREAM_EMIT_TOKENS = 60
DELTA_FLUSH_SECONDS = 0.1
DELTA_FLUSH_CHARS = 80

_clock = time.monotonic
_sink: Optional[EventSink] = None
_session_tokens = 0
_step_ids = itertools.count(1)
_failed_route: Optional[Tuple[str, str]] = None


# ---------------------------------------------------------------- stream readers


class StreamInterruptedError(ConnectionError):
    """The stream closed before the provider reported that generation finished."""


class StreamHTTPError(urllib.error.HTTPError):
    """An error object delivered inside a stream whose HTTP status was 200."""


def _no_delta(_text: str, _visible: bool) -> None:
    return None


def _iter_lines(resp: Any) -> Iterator[str]:
    if hasattr(resp, "readline"):
        while True:
            raw = resp.readline()
            if not raw:
                return
            yield raw.decode("utf-8", errors="replace").rstrip("\r\n")
    else:
        yield from resp.read().decode("utf-8", errors="replace").splitlines()


def _raise_stream_error(error: Any) -> None:
    info = error if isinstance(error, dict) else {"message": str(error)}
    try:
        code = int(info.get("code") or info.get("status_code") or 0)
    except (TypeError, ValueError):
        code = 0
    if not 400 <= code <= 599:
        code = 502
    body = json.dumps({"error": info}, ensure_ascii=False).encode("utf-8")
    raise StreamHTTPError("", code, str(info.get("message") or "Stream error"), {}, io.BytesIO(body))  # type: ignore[arg-type]


def iter_sse_json(lines: Iterable[str]) -> Iterator[Any]:
    """Yield each SSE event's decoded data; ``None`` stands for ``[DONE]``."""
    data: List[str] = []
    for line in itertools.chain(lines, [""]):
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
            # Some gateways omit the blank separator, so emit as soon as the payload is complete.
            payload = "\n".join(data).strip()
            if payload == "[DONE]":
                yield None
                return
            try:
                event = json.loads(payload)
            except json.JSONDecodeError:
                continue
            data = []
            yield event
        elif not line.strip():
            data = []


def _sse_or_document(resp: Any) -> Tuple[Optional[Dict[str, Any]], Iterator[Any]]:
    """Return (document, events): a plain JSON body when the endpoint ignored the stream flag."""
    lines = _iter_lines(resp)
    first = next((ln for ln in lines if ln.strip()), "")
    if first.lstrip().startswith(("{", "[")):
        return json.loads("\n".join([first, *lines])), iter(())
    return None, iter_sse_json(itertools.chain([first], lines))


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def read_openai_stream(resp: Any, on_delta: DeltaCallback = _no_delta) -> Dict[str, Any]:
    document, events = _sse_or_document(resp)
    if document is not None:
        return document
    content: List[str] = []
    reasoning: List[str] = []
    usage: Dict[str, Any] = {}
    finish_reason: Optional[str] = None
    done = False
    for event in events:
        if event is None:
            done = True
            break
        if not isinstance(event, dict):
            continue
        if event.get("error"):
            _raise_stream_error(event["error"])
        groq = event.get("x_groq")
        found = event.get("usage") or (groq.get("usage") if isinstance(groq, dict) else None)
        if isinstance(found, dict):
            usage = found
        choices = event.get("choices")
        if not (isinstance(choices, list) and choices and isinstance(choices[0], dict)):
            continue
        choice = choices[0]
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
        text = _content_text(delta.get("content"))
        thought = _content_text(delta.get("reasoning") or delta.get("reasoning_content"))
        if text:
            content.append(text)
            on_delta(text, True)
        if thought:
            reasoning.append(thought)
            on_delta(thought, False)
        if choice.get("finish_reason") is not None:
            finish_reason = str(choice["finish_reason"])
    if not done and finish_reason is None:
        raise StreamInterruptedError("stream ended before the response was complete")
    return {
        "choices": [{
            "message": {"content": "".join(content), "reasoning": "".join(reasoning)},
            "finish_reason": finish_reason,
        }],
        "usage": usage,
    }


def read_gemini_stream(resp: Any, on_delta: DeltaCallback = _no_delta) -> Dict[str, Any]:
    document, events = _sse_or_document(resp)
    if document is not None:
        return document
    text_parts: List[str] = []
    usage: Dict[str, Any] = {}
    finish_reason: Optional[str] = None
    blocked: Any = None
    for event in events:
        if not isinstance(event, dict):
            continue
        if event.get("error"):
            _raise_stream_error(event["error"])
        if isinstance(event.get("usageMetadata"), dict):
            usage = event["usageMetadata"]  # cumulative: the last one wins
        feedback = event.get("promptFeedback")
        if isinstance(feedback, dict) and feedback.get("blockReason"):
            blocked = feedback
        candidates = event.get("candidates")
        if not (isinstance(candidates, list) and candidates and isinstance(candidates[0], dict)):
            continue
        candidate = candidates[0]
        body = candidate.get("content")
        text = _content_text(body.get("parts")) if isinstance(body, dict) else ""
        if text:
            text_parts.append(text)
            on_delta(text, True)
        if candidate.get("finishReason") is not None:
            finish_reason = str(candidate["finishReason"])
    if blocked is not None and not text_parts:
        return {"candidates": [], "promptFeedback": blocked, "usageMetadata": usage}
    if finish_reason is None:
        raise StreamInterruptedError("stream ended before the response was complete")
    return {
        "candidates": [{"content": {"parts": [{"text": "".join(text_parts)}]}, "finishReason": finish_reason}],
        "usageMetadata": usage,
    }


def read_ollama_stream(resp: Any, on_delta: DeltaCallback = _no_delta) -> Dict[str, Any]:
    content: List[str] = []
    message: Dict[str, Any] = {"role": "assistant"}
    tool_calls: List[Any] = []
    for line in _iter_lines(resp):
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("Ollama returned non-dictionary response")
        if event.get("error"):
            raise RuntimeError(f"Ollama error: {event['error']}")
        part = event.get("message") if isinstance(event.get("message"), dict) else {}
        if part.get("role"):
            message["role"] = part["role"]
        if isinstance(part.get("tool_calls"), list):
            tool_calls.extend(part["tool_calls"])
        if part.get("thinking"):
            on_delta(str(part["thinking"]), False)
        text = str(part.get("content") or "")
        if text:
            content.append(text)
            on_delta(text, True)
        # A non-streaming server answers with one object and may omit "done".
        if event.get("done", True):
            message["content"] = "".join(content)
            if tool_calls:
                message["tool_calls"] = tool_calls
            return {**event, "message": message}
    raise StreamInterruptedError("Ollama stream ended before the response was complete")


# ---------------------------------------------------------------- telemetry


def set_sink(sink: Optional[EventSink]) -> None:
    """Install the event consumer (None disables telemetry) and restart the session total."""
    global _sink, _session_tokens, _failed_route
    _sink = sink
    _session_tokens = 0
    _failed_route = None


def session_total() -> int:
    return _session_tokens


def set_session_total(tokens: int) -> None:
    global _session_tokens
    _session_tokens = max(0, int(tokens))


def ui_telemetry_requested() -> bool:
    return os.environ.get("ORCHESTRATOR_UI_MODE") == "1"


def emit(event: Dict[str, Any]) -> None:
    if _sink is not None:
        _sink(event)


def estimate_tokens(chars: int) -> int:
    return (max(1, chars // 4)) if chars > 0 else 0


def _count(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def normalize_usage(usage: Any) -> Optional[Tuple[int, int, int]]:
    """Map any supported provider's usage block to (input, output, total); None when absent."""
    if not isinstance(usage, dict):
        return None
    nested = usage.get("tokens") or usage.get("billed_units")
    if isinstance(nested, dict):  # Cohere
        usage = nested
    inp = _count(
        usage.get("prompt_tokens") or usage.get("promptTokenCount")
        or usage.get("input_tokens") or usage.get("prompt_eval_count")
    )
    out = _count(
        usage.get("completion_tokens") or usage.get("output_tokens") or usage.get("eval_count")
    ) or (_count(usage.get("candidatesTokenCount")) + _count(usage.get("thoughtsTokenCount")))
    total = _count(usage.get("total_tokens") or usage.get("totalTokenCount"))
    if not (inp or out or total):
        return None
    return inp, out, total or inp + out


class Step:
    """One agent_step that moves from running to done or error exactly once."""

    def __init__(self, kind: str, label: str, detail: str = ""):
        self.id = f"step-{os.getpid()}-{next(_step_ids)}"
        self.kind, self.label, self.detail = kind, label, detail
        self._started = _clock()
        self._open = True
        self._emit("running")

    def _emit(self, status: str) -> None:
        emit({
            "type": "agent_step", "id": self.id, "kind": self.kind, "label": self.label,
            "detail": self.detail, "status": status,
            "elapsed_ms": 0 if status == "running" else int((_clock() - self._started) * 1000),
        })

    def finish(self, status: str = "done", detail: Optional[str] = None) -> None:
        if not self._open:
            return
        self._open = False
        if detail is not None:
            self.detail = detail
        self._emit(status)


class CallTelemetry:
    """Token and text events for a single provider request: preflight, streaming, final."""

    def __init__(self, provider: str, model: str, messages: Any):
        global _failed_route
        self.provider, self.model = provider, model
        self.input_tokens = estimate_tokens(
            sum(len(str(m.get("content") or "")) for m in messages if isinstance(m, dict))
        )
        self.output_chars = 0
        self._pending: List[str] = []
        self._pending_chars = 0
        self._sent_text = False
        self._last_flush = self._last_usage = _clock()
        self._last_tokens = -1
        self._closed = False
        if _failed_route is not None and _failed_route != (provider, model):
            old = "/".join(_failed_route)
            Step("failover", f"Switched to {provider}/{model}", f"{old} failed").finish()
        _failed_route = None
        self._usage("preflight", self.input_tokens, 0, self.input_tokens, True)

    def _usage(self, phase: str, inp: int, out: int, total: int, estimated: bool) -> None:
        emit({
            "type": "token_usage", "provider": self.provider, "model": self.model,
            "input_tokens": inp, "output_tokens": out, "total_tokens": total,
            "session_total_tokens": _session_tokens + total, "estimated": estimated, "phase": phase,
        })

    def _flush_text(self) -> None:
        if self._pending:
            emit({
                "type": "text_delta", "delta": "".join(self._pending),
                "provider": self.provider, "model": self.model,
            })
            self._pending, self._pending_chars, self._sent_text = [], 0, True
        self._last_flush = _clock()

    def on_delta(self, text: str, visible: bool = True) -> None:
        """Called by the readers; ``visible`` is False for reasoning, which only counts as tokens."""
        now = _clock()
        self.output_chars += len(text)
        if visible:
            self._pending.append(text)
            self._pending_chars += len(text)
            if self._pending_chars >= DELTA_FLUSH_CHARS or now - self._last_flush >= DELTA_FLUSH_SECONDS:
                self._flush_text()
        out = estimate_tokens(self.output_chars)
        if (
            self._last_tokens < 0
            or now - self._last_usage >= STREAM_EMIT_SECONDS
            or out - self._last_tokens >= STREAM_EMIT_TOKENS
        ):
            self._last_usage, self._last_tokens = now, out
            self._usage("streaming", self.input_tokens, out, self.input_tokens + out, True)

    def finish(self, usage: Any = None, text: str = "", *, failed: bool = False, rejected: bool = False) -> None:
        """Close the call. ``rejected`` means the provider refused it, so nothing was generated."""
        global _session_tokens, _failed_route
        if self._closed:
            return
        self._closed = True
        if text and not self._sent_text and not self._pending:
            self._pending.append(text)  # endpoint answered without streaming
            self.output_chars = max(self.output_chars, len(text))
        self._flush_text()
        exact = normalize_usage(usage)
        if exact is not None:
            inp, out, total = exact
        elif rejected and not self.output_chars:
            inp = out = total = 0
        else:
            inp, out = self.input_tokens, estimate_tokens(self.output_chars)
            total = inp + out
        self._usage("final", inp, out, total, exact is None)
        _session_tokens += total
        if failed:
            _failed_route = (self.provider, self.model)


# ---------------------------------------------------------------- lifetime


def exit_when_parent_dies() -> None:
    """End this process as soon as the orchestrator that launched it is gone.

    Stop kills the tree with taskkill, but a child started during the kill, or a taskkill that
    fails, would otherwise leave an agent that keeps calling providers and writing files.
    """
    parent = os.getppid()
    if parent <= 0:
        return
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        handle = kernel32.OpenProcess(0x00100000, False, parent)  # SYNCHRONIZE
        if not handle:
            return

        def wait() -> None:
            kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
            os._exit(1)
    else:
        def wait() -> None:
            while os.getppid() == parent:
                time.sleep(1.0)
            os._exit(1)

    threading.Thread(target=wait, name="parent-watch", daemon=True).start()
