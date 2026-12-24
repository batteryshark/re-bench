"""Local, scripted OpenAI-compatible responses for runner integration tests."""
from base64 import b64decode
from http.server import BaseHTTPRequestHandler
import json


class ScriptedModel(BaseHTTPRequestHandler):
    """Reply with `server.calls`, one tool call per completion, then a final message."""

    def log_message(self, *_):
        pass

    def _json(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._json({"status": "ok"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/input_tokens"):
            return self._json({"input_tokens": 1000})
        turn = len(self.server.requests)
        self.server.requests.append(body)
        if turn < len(self.server.calls):
            name, args = self.server.calls[turn]
            delta = {"tool_calls": [{"index": 0, "id": f"call_{turn}", "type": "function",
                                      "function": {"name": name, "arguments": json.dumps(args)}}]}
            finish = "tool_calls"
        else:
            delta, finish = {"content": "Submitted."}, "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for choice in ({"delta": {"role": "assistant", **delta}, "finish_reason": None},
                       {"delta": {}, "finish_reason": finish}):
            self.wfile.write(b"data: " + json.dumps({"choices": [{"index": 0, **choice}]}).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")


def png_images(requests: list[dict]) -> list[bytes]:
    prefix = "data:image/png;base64,"
    return [
        b64decode(part["image_url"]["url"].removeprefix(prefix))
        for request in requests
        for message in request["messages"] if isinstance(message.get("content"), list)
        for part in message["content"]
        if part.get("type") == "image_url" and part["image_url"]["url"].startswith(prefix)
    ]
