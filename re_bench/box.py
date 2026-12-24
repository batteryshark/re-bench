"""Isolated C17/C++20 build, seccomp-sandboxed per-input execution and Python scripts (Linux x86-64)."""
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile

TMP = Path("/tmp")
BASE = [
    "bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
    "--new-session", "--die-with-parent", "--cap-drop", "ALL", "--clearenv",
]


def sandbox(command: list, stdin: bytes, cpu: int, limit: int, filter_fd: int | None = None):
    argv = [
        "prlimit", "--core=0", f"--cpu={cpu}", "--as=536870912", "--nofile=64",
        f"--fsize={limit}", *BASE, *command,
    ]
    with TemporaryFile(dir=TMP) as out, TemporaryFile(dir=TMP) as err:
        try:
            result = subprocess.run(
                argv,
                input=stdin,
                stdout=out,
                stderr=err,
                timeout=2 * cpu + 2,
                env={"PATH": "/usr/bin"},
                pass_fds=() if filter_fd is None else (filter_fd,),
            )
        except subprocess.TimeoutExpired:
            return "timeout", b"", b""
        out.seek(0)
        err.seek(0)
        return result.returncode, out.read(limit), err.read(4096)


def _host_layout(*paths: str) -> list[str]:
    """Mount these read-only, keeping links as links.

    Distributions differ: Arch links /lib64 to usr/lib, while Debian and Fedora keep a real /usr/lib64.
    """
    binds = []
    for path in paths:
        if Path(path).is_symlink():
            binds += ["--symlink", str(Path(path).readlink()), path]
        elif Path(path).is_dir():
            binds += ["--ro-bind", path, path]
    return binds


def library_binds() -> list[str]:
    """Shared libraries only: enough to start one dynamically linked program."""
    return _host_layout("/usr/lib", "/usr/lib64", "/lib", "/lib64")


def system_binds() -> list[str]:
    """System programs, their libraries and the compiler's internal programs."""
    return _host_layout("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/libexec", "/etc/alternatives", "/bin", "/lib", "/lib64")


def build(files: dict[str, bytes], sources: list[str], cpp: bool = False):
    """Compile candidate or reference C/C++ sources in a disposable namespace.

    Only `/src` (containing `files`) and read-only system toolchain paths are visible.
    """
    cmd = [
        *system_binds(),
        "--dev-bind", "/dev/null", "/dev/null",
        "--ro-bind", "/usr/include", "/usr/include",
        "--setenv", "PATH", "/usr/bin",
        "--size", "67108864", "--tmpfs", "/tmp",
        "--chdir", "/tmp",
    ]

    with TemporaryDirectory(dir=TMP) as wd:
        for name, data in files.items():
            Path(wd, name).write_bytes(data)
        compiler = (
            ["g++", "-std=c++20", "-ffp-contract=off", "-ffunction-sections", "-fdata-sections", "-Wl,--gc-sections"]
            if cpp
            else ["gcc", "-std=c17", "-pedantic-errors"]
        )
        cmd += [
            "--ro-bind", wd, "/src",
            "--remount-ro", "/",
            "/usr/bin/bash", "-c", '"$@" >&2 && cat /tmp/program', "build",
            *compiler, "-O2", "-static", "-no-pie",
            *("/src/" + x for x in sources), "-lm", "-o", "/tmp/program",
        ]
        return sandbox(cmd, b"", 10, 8 << 20)


def run(program: bytes, data: bytes):
    """Execute a static ELF binary under a strict x86-64 seccomp allowlist (default EPERM)."""
    allowed = (
        0, 1, 3, 5, 8, 9, 10, 11, 12, 13, 14, 15, 16, 20, 25, 28, 39, 59,
        60, 89, 158, 202, 218, 228, 231, 262, 273, 302, 318, 334,
    )
    instructions = [(32, 0, 0, 4), (21, 1, 0, 0xC000003E), (6, 0, 0, 0), (32, 0, 0, 0)]
    for nr in allowed:
        instructions += [(21, 0, 1, nr), (6, 0, 0, 0x7FFF0000)]
    instructions.append((6, 0, 0, 0x50001))

    with TemporaryDirectory(dir=TMP) as wd, TemporaryFile(dir=TMP) as policy:
        for ins in instructions:
            policy.write(struct.pack("HBBI", *ins))
        policy.seek(0)
        exe = Path(wd, "program")
        exe.write_bytes(program)
        exe.chmod(0o500)
        return sandbox(
            [
                "--as-pid-1",
                "--ro-bind", str(exe), "/program",
                "--remount-ro", "/",
                "--seccomp", str(policy.fileno()),
                "/program",
            ],
            data,
            3,
            1 << 20,
            policy.fileno(),
        )


def run_python(repo: Path, script: bytes):
    """Run a script from standard input with the stdlib only, no network and a read-only `/repo`."""
    cmd = [
        *system_binds(),
        "--dev-bind", "/dev/null", "/dev/null",
        "--ro-bind", str(repo), "/repo",
        "--chdir", "/repo",
        "--remount-ro", "/",
        "/usr/bin/python3", "-IBS", "-",
    ]
    return sandbox(cmd, script, 5, 1 << 16)
