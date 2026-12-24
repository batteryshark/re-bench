#!/usr/bin/python3 -IBS
"""Candidate-facing isolated x86-32 CPU emulator client.

CLI usage:
  emu.py '{"op":"info"}'

Python usage:
  from emu import info, run, SCRATCH, STACK
  res = run(address, regs={"eax": SCRATCH}, reads=[{"at": SCRATCH, "n": 256}])
"""
import json
import socket
import sys

SOCK = "/emu.sock"
SCRATCH = 0x00900000
STACK = 0x0081F000
SENTINEL_RET = 0x00F00000


def request(obj):
    raw = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
    with socket.socket(socket.AF_UNIX) as ch:
        ch.connect(SOCK)
        ch.sendall(raw)
        with ch.makefile("rb") as f:
            line = f.readline()
    if not line:
        return {"error": "emulator closed connection"}
    return json.loads(line)


def info():
    return request({"op": "info"})


def run(start, *, regs=None, mem=None, stack=None, stop=None, reads=None,
        init=None, call=True, max_steps=200_000, trace=0):
    payload = {"start": start, "call": call, "max_steps": max_steps, "trace": trace}
    if regs:
        payload["regs"] = regs
    if mem:
        payload["mem"] = mem
    if stack:
        payload["stack"] = stack
    if stop:
        payload["stop"] = stop
    if reads:
        payload["reads"] = reads
    if init:
        payload["init"] = init
    return request(payload)


def main():
    if len(sys.argv) != 2:
        print(json.dumps({"error": "usage: emu.py '<json-object>'"}))
        raise SystemExit(1)
    try:
        obj = json.loads(sys.argv[1])
    except ValueError as exc:
        print(json.dumps({"error": f"invalid JSON: {exc}"}))
        raise SystemExit(1)
    print(json.dumps(request(obj), separators=(",", ":")))


if __name__ == "__main__":
    main()
