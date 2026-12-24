#!/usr/bin/python3 -IBS
"""Candidate-facing paged static analysis client.

CLI usage:
  ida.py '{"op":"map"}'

Python usage:
  from ida import read, SAMPLE
  layout = read("map")
  disasm = read("code", at=layout["entry"], n=64)
"""
import json
import socket
import sys

SOCK = "/ida.sock"
SAMPLE = "/sample"


def request(raw: bytes):
    if b"\n" in raw or len(raw) > 512:
        return {"error": "expected one JSON line of at most 512 bytes"}
    with socket.socket(socket.AF_UNIX) as ch:
        ch.connect(SOCK)
        ch.sendall(raw + b"\n")
        with ch.makefile("rb") as reply:
            line = reply.readline()
    if not line:
        return {"error": "IDA broker closed connection"}
    return json.loads(line)


def read(op: str, **fields):
    return request(json.dumps({"op": op, **fields}, separators=(",", ":")).encode())


def main():
    if len(sys.argv) != 2:
        print(json.dumps({"error": "usage: ida.py '<json-object>'"}))
        raise SystemExit(1)
    print(json.dumps(request(sys.argv[1].encode()), separators=(",", ":")))


if __name__ == "__main__":
    main()
