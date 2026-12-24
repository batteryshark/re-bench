"""The optional method: Markdown advice on how to work, added to an attempt's assignment.

The challenge says what to deliver and the environment block says what is available. Neither
gives advice, so two runs with different methods differ only in the text resolved here.
"""
from pathlib import Path

EXAMPLE = Path(__file__).resolve().parents[1] / "methodologies/example.md"
MAX_BYTES = 64 << 10  # the whole assignment travels as one argument, which Linux caps at 128 KiB


def resolve(value: str) -> str:
    """Text for `--guidance`: "none" gives "", "example" the bundled method, anything else is a path.

    Raises ValueError if the file cannot be used. Write ./none for a file with a reserved name.
    """
    if value == "none":
        return ""
    path = EXAMPLE if value == "example" else Path(value).expanduser()
    try:
        data = path.read_bytes()
        text = data.decode().strip()
    except OSError as exc:
        raise ValueError(f"cannot read the method file {path}: {exc.strerror}") from None
    except UnicodeDecodeError:
        raise ValueError(f"the method file {path} is not UTF-8 text") from None
    if not text:
        raise ValueError(f"the method file {path} is empty; use 'none' to run without a method")
    if len(data) > MAX_BYTES or "\0" in text:
        raise ValueError(f"the method file {path} is over {MAX_BYTES:,} bytes or contains a NUL byte")
    return text + "\n"
