"""First program in a command's sandbox: tell the runner how to watch and end it, then become bash.

Usage: enter.py COMMAND WORKDIR, with a socket to the runner as standard input.
"""
import os
import socket
import sys

with socket.socket(fileno=0) as ch:
    # PID 1 here is bwrap's own init. When it is gone, so is every process of this command.
    init = os.pidfd_open(1)
    socket.send_fds(ch, [b"init"], [init])
    os.close(init)
    if ch.recv(1) != b"+":
        raise SystemExit(1)
os.dup2(os.open("/dev/null", os.O_RDONLY), 0, inheritable=True)
command, workdir = sys.argv[1:]
try:
    os.chdir(workdir)
except OSError as exc:
    raise SystemExit(f"[gym] cannot start in {workdir}: {exc.strerror}")
os.execv("/bin/bash", ["bash", "-c", command])
