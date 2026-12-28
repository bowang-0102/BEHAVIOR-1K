from memory_bench.tasks.base_task import MemoryTask

_VARIANTS = ("AB", "AC", "BA", "BC", "CA", "CB")
_OBJECTS = (
    "bratwurst.n.01_1",
    "hinged_jar.n.01_1",
    "chopping_board.n.01_1",
    "countertop.n.01_1",
    "countertop.n.01_2",
    "cabinet.n.01_1",
    "cabinet.n.01_2",
    "cabinet.n.01_3",
)
_CABINETS = {
    "A": ("top_cabinet_lkxmne_2", "the wall cabinet nearest the microwave"),
    "B": ("top_cabinet_lkxmne_1", "the middle wall cabinet"),
    "C": ("top_cabinet_lkxmne_0", "the wall cabinet farthest from the microwave"),
}


TASK = MemoryTask(
    task_name="mb007_retrieve_relocated_meat_jar",
    scene_model="house_single_floor",
    room_types=("kitchen",),
    # Shorter, slightly wider jar (body ~8.6 cm for 10 cm gripper) with a smaller sausage so it fits upright and stays stabler.
    whitelist={
        "hinged_jar.n.01": {"hinged_jar": {"jnjtrl": [0.125, 0.096, 0.135]}},
        "bratwurst.n.01": {"bratwurst": {"pqfrrn": [0.085, 0.042, 0.015]}},
        "chopping_board.n.01": {"cutting_board": {"jfrbuz": [0.5141, 0.3012, 0.0254]}},
        "countertop.n.01": {"bar": {"udatjt": None}, "countertop": {"kelker": None}},
        "cabinet.n.01": {"top_cabinet": {"lkxmne": None}},
    },
    key_activities=("mb_can_and_store_meat", "mb_relocate_meat_jar"),
    intervent_activities=("outfit_a_basic_toolbox", "bringing_water"),
    query_activity="mb_retrieve_relocated_meat_jar",
    query_instruction=(
    "Put the jar containing the sausage on the bar and close the cabinet door."
    ),
    key_instructions={
        variant: {
            "mb_can_and_store_meat": (
                f"Take the empty jar from {_CABINETS[variant[0]][1]}, "
                "put the cooked sausage from the cutting board into it and close the lid, "
                "then return the jar to the same cabinet and close all cabinet doors."
            ),
            "mb_relocate_meat_jar": (
                f"Move the jar containing the sausage to {_CABINETS[variant[1]][1]} "
                "and close all cabinet doors."
            ),
        }
        for variant in _VARIANTS
    },
    # Roles 1 and 2 are the old and new cabinets; role 3 is the unused candidate.
    # The first Key takes the empty jar from role 1, fills it, and returns it there.
    # Countertop roles 1 and 2 are the Query's bar and the counter beside the microwave.
    variants={
        variant: {
            "cabinet.n.01_1": _CABINETS[variant[0]][0],
            "cabinet.n.01_2": _CABINETS[variant[1]][0],
            "cabinet.n.01_3": next(value[0] for label, value in _CABINETS.items() if label not in variant),
            "countertop.n.01_1": "bar_udatjt_0",
            "countertop.n.01_2": "countertop_kelker_0",
        }
        for variant in _VARIANTS
    },
    object_usage={
        activity: {
            "used": _OBJECTS,
            "read": _OBJECTS,
            # The sausage moves physically with its jar in Key 2 and Query.
            "write": (
                "bratwurst.n.01_1",
                "hinged_jar.n.01_1",
                "cabinet.n.01_1",
                "cabinet.n.01_2",
                "cabinet.n.01_3",
            ),
            "protected": _OBJECTS,
        }
        for activity in ("mb_can_and_store_meat", "mb_relocate_meat_jar", "mb_retrieve_relocated_meat_jar")
    },
    init={
        variant: {
            "key_1": [
                ["inside", "hinged_jar.n.01_1", "cabinet.n.01_1"],
                ["ontop", "chopping_board.n.01_1", "countertop.n.01_2"],
                ["ontop", "bratwurst.n.01_1", "chopping_board.n.01_1"],
                ["cooked", "bratwurst.n.01_1"],
                ["not", ["open", "hinged_jar.n.01_1"]],
                ["not", ["open", "cabinet.n.01_1"]],
                ["not", ["open", "cabinet.n.01_2"]],
                ["not", ["open", "cabinet.n.01_3"]],
            ],
            "key_2": [
                ["inside", "hinged_jar.n.01_1", "cabinet.n.01_1"],
                ["inside", "bratwurst.n.01_1", "hinged_jar.n.01_1"],
                ["cooked", "bratwurst.n.01_1"],
                ["ontop", "chopping_board.n.01_1", "countertop.n.01_2"],
                ["not", ["open", "hinged_jar.n.01_1"]],
                ["not", ["open", "cabinet.n.01_1"]],
                ["not", ["open", "cabinet.n.01_2"]],
                ["not", ["open", "cabinet.n.01_3"]],
            ],
            "query": [
                ["inside", "hinged_jar.n.01_1", "cabinet.n.01_2"],
                ["inside", "bratwurst.n.01_1", "hinged_jar.n.01_1"],
                ["cooked", "bratwurst.n.01_1"],
                ["ontop", "chopping_board.n.01_1", "countertop.n.01_2"],
                ["not", ["open", "hinged_jar.n.01_1"]],
                ["not", ["open", "cabinet.n.01_1"]],
                ["not", ["open", "cabinet.n.01_2"]],
                ["not", ["open", "cabinet.n.01_3"]],
            ],
        }
        for variant in _VARIANTS
    },
    goal={
        variant: {
            "key_1": [
                ["inside", "hinged_jar.n.01_1", "cabinet.n.01_1"],
                ["inside", "bratwurst.n.01_1", "hinged_jar.n.01_1"],
                ["cooked", "bratwurst.n.01_1"],
                ["ontop", "chopping_board.n.01_1", "countertop.n.01_2"],
                ["not", ["open", "hinged_jar.n.01_1"]],
                ["not", ["open", "cabinet.n.01_1"]],
                ["not", ["open", "cabinet.n.01_2"]],
                ["not", ["open", "cabinet.n.01_3"]],
            ],
            "key_2": [
                ["inside", "hinged_jar.n.01_1", "cabinet.n.01_2"],
                ["inside", "bratwurst.n.01_1", "hinged_jar.n.01_1"],
                ["cooked", "bratwurst.n.01_1"],
                ["ontop", "chopping_board.n.01_1", "countertop.n.01_2"],
                ["not", ["open", "hinged_jar.n.01_1"]],
                ["not", ["open", "cabinet.n.01_1"]],
                ["not", ["open", "cabinet.n.01_2"]],
                ["not", ["open", "cabinet.n.01_3"]],
            ],
            "query": [
                ["ontop", "hinged_jar.n.01_1", "countertop.n.01_1"],
                ["inside", "bratwurst.n.01_1", "hinged_jar.n.01_1"],
                ["cooked", "bratwurst.n.01_1"],
                ["ontop", "chopping_board.n.01_1", "countertop.n.01_2"],
                ["not", ["open", "hinged_jar.n.01_1"]],
                ["not", ["open", "cabinet.n.01_1"]],
                ["not", ["open", "cabinet.n.01_2"]],
                ["not", ["open", "cabinet.n.01_3"]],
            ],
        }
        for variant in _VARIANTS
    },
    memory_decision={
        variant: {"cabinet": ["open", "cabinet.n.01_2"]}
        for variant in _VARIANTS
    },
)
