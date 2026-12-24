"""Task definitions for re_bench."""
from importlib.util import find_spec

from . import snake
from .base import TaskSpec

TASKS = {}
if find_spec(f"{__name__}.local") is not None:
    from .local import LOCAL_TASKS
    TASKS.update(LOCAL_TASKS)
TASKS["snake"] = snake.load_task
DEFAULT_TASK = "snake"
UNNAMED_TASK = next(iter(TASKS))  # what a run did if it is too old to have recorded its task


def load_task(name: str) -> TaskSpec:
    if name not in TASKS:
        raise ValueError(f"unknown task: {name!r} (known: {', '.join(TASKS)})")
    return TASKS[name]()
