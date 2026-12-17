import random
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Mapping


@dataclass(frozen=True)
class MemoryTask:
    # Task and scene.
    task_name: str
    scene_model: str
    room_types: tuple[str, ...]
    whitelist: dict[str, dict[str, dict[str, Any]]]

    # Activities and instructions.
    key_activities: tuple[str, ...]
    intervent_activities: tuple[str, ...]
    query_activity: str
    query_instruction: str
    key_instructions: dict[str, dict[str, str]] = field(default_factory=dict, kw_only=True)

    # Variant bindings.
    variants: dict[str, dict[str, str]]

    # Object access.
    object_usage: dict[str, dict[str, tuple[str, ...]]]

    # BDDL initial and goal conditions, indexed by variant and segment.
    init: dict[str, dict[str, list[list[Any]]]]
    goal: dict[str, dict[str, list[list[Any]]]]

    # BDDL predicates indicating first commitment to a candidate variant during Query.
    memory_decision: dict[str, list[list[Any]]] = field(default_factory=dict, kw_only=True)

    # Optional sampling constraints and variant bindings.
    activity_whitelists: dict[str, dict[str, dict[str, dict[str, Any]]]] = field(default_factory=dict)
    activity_variants: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)
    variant_weights: dict[str, float] = field(default_factory=dict)
    variant_object_models: dict[str, tuple[str, str]] = field(default_factory=dict)

    def instruction_for(self, activity: str, variant_id: str | None = None) -> str:
        """Return the instruction frozen for an activity and sampled variant."""
        if variant_id is not None and variant_id not in self.variants:
            raise KeyError(f"Unknown variant {variant_id!r} for {self.task_name}")
        if activity == self.query_activity:
            return self.query_instruction
        try:
            return self.key_instructions[variant_id][activity]
        except KeyError as error:
            raise KeyError(
                f"No Key instruction declared for {activity!r} in variant {variant_id!r} of {self.task_name}"
            ) from error

    def whitelist_for(self, activity: str) -> dict[str, dict[str, dict[str, Any]]]:
        """Return activity-specific sampling constraints, falling back to the task-wide set."""
        return self.activity_whitelists.get(activity, self.whitelist)

    def bind_variant(
        self,
        inst_to_name: Mapping[str, str],
        variant_id: str,
        activity: str | None = None,
        variant_objects: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Apply frozen bindings while keeping every sampled scene object assigned once."""
        bindings = dict(inst_to_name)
        if variant_id not in self.variants:
            raise KeyError(f"Unknown variant {variant_id!r} for {self.task_name}")
        if activity is not None and activity in self.activity_variants.get(variant_id, {}):
            overrides = self.activity_variants[variant_id][activity]
        else:
            overrides = self.variants[variant_id]
        if variant_objects is not None:
            overrides = {instance: variant_objects.get(name, name) for instance, name in overrides.items()}
        missing_instances = set(overrides) - set(bindings)
        if missing_instances:
            raise ValueError(f"{activity or self.task_name} is missing BDDL instances: {sorted(missing_instances)}")

        original_bindings = dict(bindings)
        for instance, object_name in overrides.items():
            if object_name not in original_bindings.values():
                raise ValueError(f"Variant object {object_name!r} is absent from the sampled bindings")
            holder = next(name for name, bound_object in original_bindings.items() if bound_object == object_name)
            if holder not in overrides:
                bindings[holder] = original_bindings[instance]
        bindings.update(overrides)
        if len(set(bindings.values())) != len(bindings):
            raise ValueError("Variant bindings must map BDDL instances to distinct scene objects")
        return bindings

    def sample_variants(self, count: int, seed: int) -> dict[int, str]:
        """Create a balanced, shuffled variant assignment and freeze it by instance ID."""
        names = sorted(self.variants)
        weights = {name: self.variant_weights.get(name, 1.0) for name in names}
        total_weight = sum(weights.values())
        if not names or any(weight <= 0 for weight in weights.values()) or total_weight <= 0:
            raise ValueError(f"Variant weights must be positive for every variant in {self.task_name}")
        exact = {name: count * weights[name] / total_weight for name in names}
        counts = {name: int(exact[name]) for name in names}
        remainder = count - sum(counts.values())
        for name in sorted(names, key=lambda item: exact[item] - counts[item], reverse=True)[:remainder]:
            counts[name] += 1

        assignments = [name for name in names for _ in range(counts[name])]
        random.Random(seed).shuffle(assignments)
        return dict(enumerate(assignments, start=1))

    @cached_property
    def _compiled_conditions(self):
        # Runtime expressions are excluded from dataclass fields and saved task definitions.
        return {}

    def _compile_conditions(self, phase, segment_id, objects, variant_id):
        from bddl.condition_evaluation import compile_state

        names = tuple(sorted(objects))
        key = (phase, segment_id, variant_id, names)
        if key not in self._compiled_conditions:
            if phase == "memory_decision":
                conditions = self.memory_decision[variant_id]
            else:
                conditions = (self.init if phase == "init" else self.goal)[variant_id][segment_id]
            object_map = {}
            for name in names:
                synset = name.rsplit("_", 1)[0]
                object_map.setdefault(synset, []).append(name)
            self._compiled_conditions[key] = compile_state(
                conditions, scope=set(names), object_map=object_map, generate_ground_options=False
            )
        return self._compiled_conditions[key]

    def prepare_conditions(self, bindings, variant_id: str):
        """Compile each segment once from logical names, without retaining scene objects."""
        for segment_id, objects in bindings.items():
            self._compile_conditions("init", segment_id, objects, variant_id)
            self._compile_conditions("goal", segment_id, objects, variant_id)

    def _evaluate_conditions(self, compiled, objects: Mapping[str, Any]) -> tuple[bool, dict[str, list[int]]]:
        from bddl.condition_evaluation import evaluate_state
        from omnigibson.utils.bddl_utils import evaluate_bddl_predicate

        def evaluate(predicate, *names):
            return evaluate_bddl_predicate(predicate, *(objects[name] for name in names))

        return evaluate_state(compiled, evaluate)

    def check_init(self, segment_id: str, objects: Mapping[str, Any], variant_id: str) -> bool:
        """Check the BDDL initial conditions at a Key or Query entry boundary."""
        compiled = self._compile_conditions("init", segment_id, objects, variant_id)
        return self._evaluate_conditions(compiled, objects)[0]

    def sample_initial_states(self, segment_id: str, objects: Mapping[str, Any], variant_id: str) -> None:
        """Initialize native unary states during preparation, preserving sampled geometry."""
        from bddl.predicates import UnaryPredicate
        from omnigibson.utils.bddl_utils import (
            UNSAMPLEABLE_PREDICATES,
            evaluate_bddl_predicate,
            process_single_condition,
            sample_bddl_predicate,
        )

        for head in self._compile_conditions("init", segment_id, objects, variant_id):
            condition, positive = process_single_condition(head)
            if not isinstance(condition, UnaryPredicate) or type(condition) in UNSAMPLEABLE_PREDICATES:
                continue
            obj = objects[condition.inputs[0]]
            if evaluate_bddl_predicate(type(condition), obj) == positive:
                continue
            if not sample_bddl_predicate(type(condition), obj, positive):
                raise RuntimeError(
                    f"Could not initialize {condition.STATE_NAME} {condition.body} to {positive} "
                    f"for {self.task_name}/{segment_id}/{variant_id}"
                )

    def check_goal(self, segment_id: str, objects: Mapping[str, Any], variant_id: str) -> bool:
        """Check the segment's BDDL goal conditions against live objects."""
        compiled = self._compile_conditions("goal", segment_id, objects, variant_id)
        return self._evaluate_conditions(compiled, objects)[0]

    def check_memory_decision(self, objects: Mapping[str, Any], variant_id: str) -> bool:
        """Check whether the live scene satisfies a candidate variant's memory decision predicates."""
        if not self.memory_decision:
            return False
        compiled = self._compile_conditions("memory_decision", "query", objects, variant_id)
        return self._evaluate_conditions(compiled, objects)[0]

    def variant_object_scopes(
        self, object_scope: Mapping[str, Any], variant_id: str
    ) -> dict[str, dict[str, Any]]:
        """Remap the restored ground-truth Query object scope onto every candidate variant."""
        gt_overrides = self.activity_variants.get(variant_id, {}).get(self.query_activity, self.variants[variant_id])
        by_name = {obj.name: obj for obj in object_scope.values()}
        inst_to_name = {role: obj.name for role, obj in object_scope.items()}
        variant_objects = {
            logical: inst_to_name[role]
            for role, logical in gt_overrides.items()
            if logical in self.variant_object_models
        }
        return {
            candidate: {
                role: by_name[name]
                for role, name in self.bind_variant(
                    inst_to_name, candidate, activity=self.query_activity, variant_objects=variant_objects
                ).items()
            }
            for candidate in self.variants
        }
