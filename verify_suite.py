import urllib.request
import json
import time
import sys

def test_streaming_chat():
    print("=== Check 3: Streaming Chat Check ('hi' test) ===")
    body = json.dumps({
        "model": "auto-failover",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True
    }).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:8765/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"}
    )

    t0 = time.time()
    resp = urllib.request.urlopen(req, timeout=10)
    
    lines = []
    for raw in resp:
        decoded = raw.decode("utf-8", errors="replace").strip()
        if decoded:
            lines.append(decoded)
    dur = time.time() - t0

    print(f"Elapsed Time: {dur:.2f}s")
    print(f"Total SSE lines: {len(lines)}")
    print("Sample chunks:")
    for l in lines[:4]:
        print(" ", l)
    print("End chunks:")
    for l in lines[-2:]:
        print(" ", l)

    assert any("[DONE]" in l for l in lines), "Missing data: [DONE] termination chunk"
    assert dur < 5.0, f"Response too slow ({dur:.2f}s >= 5.0s)"
    print("CHECK 3 RESULT: PASSED in", f"{dur:.2f}s", "\n")


def test_non_streaming_chat():
    print("=== Check 4: Non-Streaming Chat Check ===")
    body = json.dumps({
        "model": "auto-failover",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False
    }).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:8765/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"}
    )

    t0 = time.time()
    resp = urllib.request.urlopen(req, timeout=10)
    dur = time.time() - t0
    data = json.loads(resp.read().decode("utf-8"))

    print(f"Elapsed Time: {dur:.2f}s")
    print("Response JSON Structure:")
    print(json.dumps(data, indent=2))

    assert data.get("object") == "chat.completion", f"Expected object: chat.completion, got {data.get('object')}"
    choices = data.get("choices", [])
    assert choices and len(choices) > 0, "No choices returned"
    content = choices[0].get("message", {}).get("content", "")
    assert content and len(content.strip()) > 0, "Empty content in assistant message"
    print("Assistant reply:", content.strip())
    print("CHECK 4 RESULT: PASSED in", f"{dur:.2f}s", "\n")


if __name__ == "__main__":
    test_streaming_chat()
    test_non_streaming_chat()

