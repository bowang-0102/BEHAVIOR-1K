from dataclasses import replace

from memory_bench.tasks.mb000_retrieve_bottle_of_milk import TASK as TASK_000
from memory_bench.tasks.mb001_return_book_to_original_bookcase import TASK as TASK_001
from memory_bench.tasks.mb002_place_flashlight_by_previous_state import TASK as TASK_002
from memory_bench.tasks.mb003_place_radio_by_previous_state import TASK as TASK_003
from memory_bench.tasks.mb004_put_away_mug_and_tissue_box import TASK as TASK_004
from memory_bench.tasks.mb005_return_bowl_and_ketchup import TASK as TASK_005
from memory_bench.tasks.mb006_place_gaming_controller_on_original_nightstand import TASK as TASK_006
from memory_bench.tasks.mb007_retrieve_relocated_meat_jar import TASK as TASK_007

# Base tasks (mb000-mb007) include training trajectories; composed tasks (mb008-mb011) are zero-shot eval-only.
TASKS = {task.task_name: task for task in (TASK_000, TASK_001, TASK_002, TASK_003, TASK_004, TASK_005, TASK_006, TASK_007)}
COMPOSED_TASKS = {
    name: replace(base, task_name=name)
    for name, base in {
        "mb008_interleaved_put_away_mug_and_tissue_box": TASK_004,
        "mb009_interleaved_place_gaming_controller": TASK_006,
        "mb010_nested_retrieve_bottle_of_milk": TASK_000,
        "mb011_nested_place_radio_by_previous_state": TASK_003,
    }.items()
}
ALL_TASKS = {**TASKS, **COMPOSED_TASKS}


def get_task(session_id: str):
    """Return the task definition registered for a session ID."""
    if session_id in TASKS:
        return TASKS[session_id]
    if session_id in COMPOSED_TASKS:
        return COMPOSED_TASKS[session_id]
    raise KeyError(f"No Memory Bench task is registered for session {session_id!r}")


__all__ = ["TASKS", "COMPOSED_TASKS", "ALL_TASKS", "get_task"]
