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
import queue
import urllib.error
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

from provider_policy import route_label

DeltaCallback = Callable[[str, bool], None]
EventSink = Callable[[Dict[str, Any]], None]

TELEMETRY_UPDATE_KIND = "orchestrator_telemetry"
FILE_READ_UPDATE_KIND = "orchestrator_file_read"
MAX_STREAM_SECONDS = 60.0
# An answer that is still being written may pass that limit, for as long as its text keeps coming.
WRITING_GRACE_SECONDS = 20.0
STREAM_EMIT_SECONDS = 0.4
STREAM_EMIT_TOKENS = 60
DELTA_FLUSH_SECONDS = 0.1
DELTA_FLUSH_CHARS = 80

_clock = time.monotonic
_state_lock = threading.RLock()
_sink: Optional[EventSink] = None
_session_tokens = 0
_step_ids = itertools.count(1)
_failed_route: Optional[Tuple[str, str]] = None


# ---------------------------------------------------------------- stream readers


class StreamInterruptedError(ConnectionError):
    """The stream closed before the provider reported that generation finished."""


class StreamHTTPError(urllib.error.HTTPError):
    """An error object delivered inside a stream whose HTTP status was 200."""


class StreamDeadlineError(TimeoutError):
    """The stream was still open when its total time ran out."""


class OversizedEditError(TimeoutError):
    """The model started to copy a large part of a file into one SEARCH block."""


class RepeatedOutputError(TimeoutError):
    """The model is writing the same text over and over, so waiting longer gives nothing.

    ``answer`` is what it wrote before the loop, with the repeated part kept once.
    """

    def __init__(self, message: str, answer: str = ""):
        super().__init__(message)
        self.answer = answer


class StreamCancelledError(TimeoutError):
    """The client cancelled the turn while the stream was open."""


_limits = threading.local()


@contextmanager
def stream_limits(
    seconds: float, cancelled: Optional[threading.Event] = None, *, extend_while_writing: bool = False
) -> Iterator[None]:
    """Cap the total time of streams read in this thread; an outer, shorter limit still applies.

    A socket timeout only bounds the gap between reads, so keep-alive lines or slow reasoning
    output could otherwise hold a turn open for ever.
    """
    old = (getattr(_limits, "deadline", None), getattr(_limits, "cancelled", None), getattr(_limits, "soft", None))
    deadline = _clock() + max(0.0, seconds)
    if extend_while_writing:
        _limits.soft = deadline
    else:
        _limits.deadline = deadline if old[0] is None else min(old[0], deadline)
    _limits.cancelled = cancelled or old[1]
    try:
        yield
    finally:
        _limits.deadline, _limits.cancelled, _limits.soft = old


# A SEARCH block needs the changed lines and a little context. A copied function takes thousands of
# tokens to send twice, which is what runs into output limits and time limits.
MAX_SEARCH_LINES = 80


@contextmanager
def small_edits_only(active: bool = True) -> Iterator[None]:
    """Stop a stream in this thread as soon as one SEARCH block passes MAX_SEARCH_LINES."""
    old = getattr(_limits, "small_edits", False)
    _limits.small_edits = active
    try:
        yield
    finally:
        _limits.small_edits = old


@contextmanager
def hidden_text() -> Iterator[None]:
    """Report tokens but not text for calls in this thread, whose answers are data for the program."""
    old = getattr(_limits, "hidden_text", False)
    _limits.hidden_text = True
    try:
        yield
    finally:
        _limits.hidden_text = old


# Real files repeat themselves too: table rows, fixtures, matrix entries. A model that is stuck never
# stops, so the check waits for more repeated text, and for much more inside a code block or an edit.
LOOP_CHARS = 1500
LOOP_CHARS_IN_CODE = 6000
# No useful answer asks for the same file, or has the same long line outside of code, this often.
LOOP_SAME_LINE = 8
_CODE_SPAN_RE = re.compile(r"```[\s\S]*?(?:```|$)|<<<<<<< SEARCH[\s\S]*?(?:>>>>>>> REPLACE|$)")
_LOOP_LINE_RE = re.compile(r"(?m)^[ \t]*(?:@@(?:READ|LIST):[^\r\n]*|[^\r\n]{60,})$")


def _in_code(text: str) -> bool:
    return text.count("```") % 2 == 1 or text.rfind("<<<<<<< SEARCH") > text.rfind(">>>>>>> REPLACE")


def loop_start(text: str) -> Optional[int]:
    """Where a useful answer ends if ``text`` is stuck in a loop, or None when it is not."""
    tail = text[-200:]
    period = len(text) - 200 - text.rfind(tail, 0, -1)
    if len(tail) == 200 and len(set(tail)) > 8 and period <= len(text) // 4:
        span = max(4 * period, LOOP_CHARS_IN_CODE if _in_code(text) else LOOP_CHARS)
        if span <= len(text) and text[-span + period:] == text[-span:-period]:
            start = len(text) - span
            while start and text[start - 1] == text[start - 1 + period]:
                start -= 1
            return start + period
    # The same request or command again and again, with a slightly different sentence around it each time.
    plain = _CODE_SPAN_RE.sub(lambda m: " " * len(m.group(0)), text)
    seen: Dict[str, List[int]] = {}
    for match in _LOOP_LINE_RE.finditer(plain):
        line = match.group(0).strip()
        starts = seen.setdefault(line, [])
        starts.append(match.start())
        if len(starts) >= LOOP_SAME_LINE and len(set(line)) > 8:
            return starts[1]
    return None


def note_answer_text() -> None:
    """Answer text arrived, so the current call may go on a little longer."""
    soft = getattr(_limits, "soft", None)
    if soft is not None:
        _limits.soft = max(soft, _clock() + WRITING_GRACE_SECONDS)


def seconds_left() -> float:
    """Time until the outer limit of this turn, or infinity when there is none."""
    deadline = getattr(_limits, "deadline", None)
    return float("inf") if deadline is None else deadline - _clock()


def check_stream_limits() -> None:
    cancelled = getattr(_limits, "cancelled", None)
    if cancelled is not None and cancelled.is_set():
        raise StreamCancelledError("the turn was cancelled")
    now = _clock()
    if any(limit is not None and now >= limit for limit in (
        getattr(_limits, "deadline", None), getattr(_limits, "soft", None),
    )):
        raise StreamDeadlineError("the answer was still incomplete when its time limit was reached")


def _no_delta(_text: str, _visible: bool) -> None:
    return None


def _iter_lines(resp: Any) -> Iterator[str]:
    if hasattr(resp, "readline"):
        while True:
            raw = resp.readline()
            if not raw:
                return
            check_stream_limits()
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
    with _state_lock:
        _sink = sink
        _session_tokens = 0
        _failed_route = None


def session_total() -> int:
    with _state_lock:
        return _session_tokens


def set_session_total(tokens: int) -> None:
    global _session_tokens
    with _state_lock:
        _session_tokens = max(0, int(tokens))


def ui_telemetry_requested() -> bool:
    return os.environ.get("ORCHESTRATOR_UI_MODE") == "1"


def emit(event: Dict[str, Any]) -> None:
    with _state_lock:
        sink = _sink
    if sink is not None:
        sink(event)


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
        or usage.get("input_tokens") or usage.get("inputTokens") or usage.get("prompt_eval_count")
    )
    out = _count(
        usage.get("completion_tokens") or usage.get("output_tokens") or usage.get("outputTokens") or usage.get("eval_count")
    ) or (_count(usage.get("candidatesTokenCount")) + _count(usage.get("thoughtsTokenCount")))
    total = _count(usage.get("total_tokens") or usage.get("totalTokenCount") or usage.get("totalTokens"))
    if not (inp or out or total):
        return None
    return inp, out, total or inp + out


class Step:
    """One agent_step that moves from running to done or error exactly once."""

    def __init__(self, kind: str, label: str, detail: str = ""):
        self.id = f"step-{os.getpid()}-{next(_step_ids)}"
        self.kind, self.label, self.detail = kind, label, detail
        self.output = ""  # shown under the step when it is expanded
        self._started = _clock()
        self._open = True
        self._emit("running")

    def _emit(self, status: str) -> None:
        emit({
            "type": "agent_step", "id": self.id, "kind": self.kind, "label": self.label,
            "detail": self.detail, "status": status,
            "elapsed_ms": 0 if status == "running" else int((_clock() - self._started) * 1000),
            **({"output": self.output} if self.output else {}),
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
        self._loop_checked = 0
        self._answer = ""
        self._sent_text = False
        self._last_flush = self._last_usage = _clock()
        self._last_tokens = -1
        self._closed = False
        with _state_lock:
            prev_failed = _failed_route
            _failed_route = None
        if prev_failed is not None and prev_failed != (provider, model):
            Step(
                "failover", f"Switched to {route_label(provider, model)}", f"{route_label(*prev_failed)} failed"
            ).finish()
        self._usage("preflight", self.input_tokens, 0, self.input_tokens, True)

    def _usage(self, phase: str, inp: int, out: int, total: int, estimated: bool) -> None:
        with _state_lock:
            session_total_now = _session_tokens + total
        emit({
            "type": "token_usage", "provider": self.provider, "model": self.model,
            "input_tokens": inp, "output_tokens": out, "total_tokens": total,
            "session_total_tokens": session_total_now, "estimated": estimated, "phase": phase,
        })

    def _flush_text(self) -> None:
        if self._pending:
            if not getattr(_limits, "hidden_text", False):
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
            note_answer_text()
            self._answer += text
            if len(self._answer) - self._loop_checked >= 1000:
                self._loop_checked = len(self._answer)
                end = loop_start(self._answer)
                if end is not None:
                    kept = self._answer[:end]
                    raise RepeatedOutputError("it kept repeating the same text", kept[:kept.rfind("\n") + 1])
            if getattr(_limits, "small_edits", False):
                start = self._answer.rfind("<<<<<<< SEARCH")
                block = self._answer[start:] if start >= 0 else ""
                if "\n=======" not in block and block.count("\n") > MAX_SEARCH_LINES:
                    raise OversizedEditError(f"one SEARCH block passed {MAX_SEARCH_LINES} lines")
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
        with _state_lock:
            _session_tokens += total
            if failed:
                _failed_route = (self.provider, self.model)


def start_new_answer() -> None:
    """The text shown so far was a working step, so the UI moves it out of the answer."""
    emit({"type": "answer_reset"})


# ---------------------------------------------------------------- agent text


# Quoted code comes first so that it is matched, and kept, before anything inside it can be. The chat
# panel applies the same rules to text that is still streaming: TOOL_MARKUP in liveTurn.ts.
_TOOL_MARKUP_RE = re.compile(
    r"(```[\s\S]*?(?:```|$)|`[^`\n]*`)"
    r"|<tool_call>(?:(?!<tool_call>)[\s\S])*?</tool_call>"
    r"|<tool_call>(?:(?!\n\s*\n|<tool_call>|```)[\s\S])*"
    r"|<(?:arg_key|arg_value)>[^<]*</(?:arg_key|arg_value)>"
    r"|</?(?:tool_call|tool_response|arg_key|arg_value|function(?:=[^>\n]*)?|parameter(?:=[^>\n]*)?)>",
    re.IGNORECASE,
)
_TOOL_CALL_OPEN_RE = re.compile(r"(?:```[\s\S]*?(?:```|$)|`[^`\n]*`)|(<tool_call>|<function=)", re.IGNORECASE)


def strip_tool_markup(text: str) -> str:
    """Remove raw tool-call tags that a model printed as text; quoted code is kept as it is."""
    return _TOOL_MARKUP_RE.sub(lambda m: m.group(1) or "", text or "")


def has_tool_markup(text: str) -> bool:
    """True when the model tried to call a tool in text, or printed nothing but parts of a call."""
    if any(m.group(1) for m in _TOOL_CALL_OPEN_RE.finditer(text or "")):
        return True
    stripped = strip_tool_markup(text)
    return stripped != (text or "") and not stripped.strip()


def parse_text_tool_calls(text: str, known: Iterable[str]) -> List[Dict[str, Any]]:
    """Tool calls that a small model printed as JSON text instead of calling the tool."""
    names = set(known)
    body = re.sub(r"(?i)</?tool_call>", "", text or "")
    body = re.sub(r"(?im)^\s*(?:```[\w-]*|ORCHESTRATOR_STATUS:.*)\s*$", "", body).strip()
    decoder = json.JSONDecoder()
    calls: List[Dict[str, Any]] = []
    while body:
        try:
            value, end = decoder.raw_decode(body)
        except json.JSONDecodeError:
            return []
        for item in value if isinstance(value, list) else [value]:
            args = item.get("arguments", item.get("parameters")) if isinstance(item, dict) else None
            if not isinstance(args, dict) or item.get("name") not in names:
                return []
            calls.append({"function": {"name": item["name"], "arguments": args}})
        body = body[end:].lstrip(" \t\r\n,;")
    return calls


# Models often leave out the closing @@ or end a marker like a tag, so ">" and the end of the line close it too.
INSPECT_MARKER_RE = re.compile(r"(?m)@@(READ_FILES|READ|LIST):[ \t]*([^@\r\n<>]+?)[ \t]*(?:@@|>|\r?$)")


def is_empty_agent_text(text: str) -> bool:
    """True when nothing is left once status lines and unexecuted tool requests are taken out."""
    text = strip_tool_markup(INSPECT_MARKER_RE.sub("", text or ""))
    body = re.sub(r"(?im)^\s*(?:```[\w-]*|</?tool_call>|[*`_]*ORCHESTRATOR_STATUS\b.*)\s*$", "", text or "").strip()
    decoder = json.JSONDecoder()
    while body:
        try:
            value, end = decoder.raw_decode(body)
        except json.JSONDecodeError:
            return False
        items = value if isinstance(value, list) else [value]
        if not all(
            isinstance(i, dict) and ("tool" in i or ("name" in i and ("arguments" in i or "parameters" in i)))
            for i in items
        ):
            return False
        body = body[end:].lstrip(" \t\r\n,;")
    return True


# ---------------------------------------------------------------- lifetime


class AcpInbox:
    """Reads JSON-RPC lines on a thread, so session/cancel is seen while a prompt is still running."""

    def __init__(self, stream: Iterable[str]):
        self.cancelled = threading.Event()
        self._lines: "queue.Queue[Optional[str]]" = queue.Queue()
        threading.Thread(target=self._pump, args=(stream,), name="acp-inbox", daemon=True).start()

    def _pump(self, stream: Iterable[str]) -> None:
        try:
            for line in stream:
                try:
                    method = json.loads(line).get("method")
                except (ValueError, AttributeError):
                    method = None
                if method == "session/cancel":
                    self.cancelled.set()
                    continue
                if method == "session/prompt":
                    self.cancelled.clear()
                self._lines.put(line)
        finally:
            self._lines.put(None)

    def __iter__(self) -> Iterator[str]:
        while True:
            line = self._lines.get()
            if line is None:
                self._lines.put(None)
                return
            yield line


def prompt_budget_seconds(default: float) -> float:
    """Total time for one session/prompt, set a little below the client's own limit."""
    try:
        return max(5.0, float(os.environ.get("ORCHESTRATOR_PROMPT_BUDGET_SECONDS", "")))
    except ValueError:
        return default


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
