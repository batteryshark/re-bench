"""Host-side paged IDA broker for `/ida.sock`.

Wraps any worker callable supporting `map`, `refs`, `text`, `find`, `code`
(<=96 instructions), `bytes` (<=512 bytes), and `sample` (<=512 bytes),
transparently paging larger logical reads with clear error messages.
"""
import json
from socketserver import StreamRequestHandler

PAGE = {"code": 96, "bytes": 512, "sample": 512}
VALID_OPS = {"map", "refs", "text", "find", "code", "bytes", "sample"}
MAX_LOGICAL_N = {"code": 2000, "bytes": 65536, "sample": 65536}


def _parse_u32_str(val) -> int:
    if type(val) is not str:
        raise ValueError("'at' must be a decimal or hex string (e.g. '0x10000')")
    n = int(val, 0)
    if not 0 <= n <= 0xFFFFFFFF:
        raise ValueError("'at' must be a 32-bit unsigned address/offset")
    return n


def parse_request(raw: bytes) -> dict:
    if not raw.endswith(b"\n") or len(raw) > 513:
        raise ValueError("expected one JSON line of at most 512 bytes")
    try:
        q = json.loads(raw.decode())
    except ValueError as exc:
        raise ValueError(f"invalid JSON: {exc}") from None
    if not isinstance(q, dict) or type(q.get("op")) is not str or q["op"] not in VALID_OPS:
        raise ValueError("op must be one of: " + ", ".join(sorted(VALID_OPS)))
    op = q["op"]
    if op == "map":
        if set(q) != {"op"}:
            raise ValueError("map accepts only 'op'")
    elif op in ("text", "find"):
        if set(q) != {"op", "value"} or type(q["value"]) is not str or not 1 <= len(q["value"]) <= 128:
            raise ValueError(f"{op} requires 'value' (1..128 ASCII chars)")
        if op == "find":
            try:
                if not bytes.fromhex(q["value"]):
                    raise ValueError
            except ValueError:
                raise ValueError("find 'value' must be non-empty valid hex bytes") from None
    elif op == "refs":
        if set(q) != {"op", "at"}:
            raise ValueError("refs requires only 'op' and 'at'")
        _parse_u32_str(q["at"])
    else:
        allowed = {"op", "at", "n"}
        extra = set(q) - allowed
        if extra or "at" not in q:
            raise ValueError(f"{op} accepts 'op', 'at', and optional 'n' (unexpected: {sorted(extra)})")
        _parse_u32_str(q["at"])
        if "n" in q:
            if type(q["n"]) is not int or not 1 <= q["n"] <= MAX_LOGICAL_N[op]:
                raise ValueError(f"{op} 'n' must be an integer in 1..{MAX_LOGICAL_N[op]}")
    return q


def _end_of(layout: dict, op: str, at: int) -> int:
    if op == "sample":
        size = layout["sample_size"]
        if 0 <= at < size:
            return size
        raise ValueError(f"sample offset {at} outside sample_size {size}")
    for addr_s, init_sz, mem_sz, _ in layout["objects"]:
        if op == "code" and "executable" in layout and addr_s not in layout["executable"]:
            continue
        start = int(addr_s, 0)
        end = start + (mem_sz if op == "refs" else init_sz)
        if start <= at < end:
            return end
    raise ValueError(f"address {hex(at)} outside valid {op} range")


def execute_paged(q: dict, layout: dict, ask):
    """Execute one logical IDA request, yielding (worker_req, worker_reply) pages plus combined JSON reply."""
    op = q["op"]
    if op not in PAGE:
        if "at" in q:
            _end_of(layout, op, _parse_u32_str(q["at"]))
        reply = ask(q)
        return [(q, reply)], reply

    at = _parse_u32_str(q["at"])
    end = _end_of(layout, op, at)
    left = q.get("n", 32)
    pages = []

    if op == "code":
        func = None
        all_lines = []
        last_next = hex(at)
        first = True
        while left > 0 and at < end:
            count = min(left, PAGE["code"])
            action = {"op": "code", "at": hex(at), "n": count}
            reply = ask(action)
            pages.append((action, reply))
            if isinstance(reply, dict) and "error" in reply:
                return pages, reply
            if first:
                func = reply.get("function")
                first = False
            lines = reply.get("lines", [])
            all_lines.extend(lines)
            last_next = reply.get("next", hex(at))
            at = int(last_next, 0)
            used = len(lines)
            left -= used
            if used < count:
                break
        return pages, {"function": func, "lines": all_lines, "next": last_next}

    chunks = []
    while left > 0 and at < end:
        count = min(left, PAGE[op], end - at)
        action = {"op": op, "at": hex(at), "n": count}
        reply = ask(action)
        pages.append((action, reply))
        if isinstance(reply, dict) and "error" in reply:
            return pages, reply
        chunks.append(reply)
        at += count
        left -= count
    return pages, "".join(chunks)


class IdaHandler(StreamRequestHandler):
    """Unix socket handler for `/ida.sock`."""

    def handle(self):
        session = self.server.session
        self.request.settimeout(5)
        try:
            raw = self.rfile.readline(514)
        except OSError:
            return
        try:
            q = parse_request(raw)
            pages, combined = execute_paged(q, session.ida_layout, session.ida_ask)
        except ValueError as exc:
            reply = {"error": str(exc)}
            try:
                self.wfile.write((json.dumps(reply, separators=(",", ":")) + "\n").encode())
            except OSError:
                pass
            return

        payload = (json.dumps(combined, separators=(",", ":")) + "\n").encode()
        try:
            self.wfile.write(payload)
        except OSError:
            return
        session.record_ida(q, pages)
