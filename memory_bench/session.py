import json
from dataclasses import dataclass
from pathlib import Path

import yaml

from memory_bench.tasks import get_task


@dataclass
class SessionPaths:
    omnigibson_data_root: Path
    intervent_rawdata_root: Path
    output_root: Path
    session_id: str
    scene_model: str

    def __post_init__(self):
        roots = [
            Path(root).expanduser() for root in (self.omnigibson_data_root, self.intervent_rawdata_root, self.output_root)
        ]
        if any(not root.is_absolute() for root in roots):
            raise ValueError("Session root paths must be absolute, independent of the working directory")
        self.omnigibson_data_root, self.intervent_rawdata_root, self.output_root = [root.resolve() for root in roots]
        self.task_instances_dir = self.output_root / "memory-bench-task-instances"
        self.scene_json_dir = self.task_instances_dir / "scenes" / self.scene_model / "json"
        self.session_dir = self.output_root / "sessions" / self.session_id
        self.recordings_dir = self.output_root / "recordings" / self.session_id
        self.recipes_dir = self.output_root / "recipes" / self.session_id
        self.bridges_dir = self.output_root / "bridges" / self.session_id
        self.episodes_dir = self.output_root / "episodes" / self.session_id
        self.export_dir = self.output_root / "lerobot_shards" / self.session_id
        self.reports_dir = self.output_root / "reports" / self.session_id

    def resolve(self, path):
        """Resolve an output-relative reference or an absolute external input."""
        return self.output_root / path


@dataclass
class Session:
    config: dict
    paths: SessionPaths

    @classmethod
    def load(cls, path):
        config = yaml.safe_load(Path(path).read_text())
        paths = SessionPaths(**config["paths"], session_id=config["session_id"], scene_model=config["scene_model"])
        session = cls(config, paths)
        session.validate()
        return session

    @property
    def session_id(self):
        return self.config["session_id"]

    @property
    def task_index(self):
        """Use the MB number for the published task and storage chunk indices."""
        return int(self.session_id[2:5])

    @property
    def scene_model(self):
        return self.config["scene_model"]

    @property
    def memory_room(self):
        return self.config["memory_room"]

    @property
    def benchmark(self):
        return self.config["benchmark"]

    @property
    def is_reused(self):
        return bool(self.reuse)

    @property
    def reuse(self):
        return self.config.get("reuse", {})

    @property
    def instance_sampling(self):
        if "instance_sampling" in self.config:
            return self.config["instance_sampling"]
        return self.config["reuse"]

    @property
    def variant_sampling(self):
        return self.config.get("variant_sampling", {})

    @property
    def assets(self):
        return self.config["assets"]

    @property
    def composition(self):
        return self.config["composition"]

    @property
    def bridge(self):
        return self.config.get("bridge", {})

    @property
    def action_frequency(self):
        """Use the same action rate for collection and synthesized bridges."""
        return int(self.bridge.get("action_frequency", 30))

    @property
    def export(self):
        return self.config["export"]

    @property
    def instance_count(self):
        """Use the actual variant assignments as the downstream instance count."""
        assignments_path = self.paths.session_dir / "variant_assignments.json"
        assignments = json.loads(assignments_path.read_text())
        return len(assignments["instances"])

    @property
    def segments(self):
        return self.config["segments"]

    @property
    def key_ids(self):
        return sorted(
            (key for key, item in self.segments.items() if item["role"] == "key_task"),
            key=lambda key: int(key.removeprefix("key_")),
        )

    @property
    def external_ids(self):
        return [key for key, item in self.segments.items() if item["role"] == "external_task"]

    @property
    def query_id(self):
        queries = [key for key, item in self.segments.items() if item["role"] == "query_task"]
        if len(queries) != 1:
            raise ValueError("A session must contain exactly one Query")
        return queries[0]

    @property
    def task(self):
        return get_task(self.session_id)

    def validate_order(self, order):
        """Validate a configured episode order against its declared dependencies."""
        if len(order) != len(self.segments) or set(order) != set(self.segments):
            raise ValueError("task_order must contain each task exactly once")
        if order[-1] != self.query_id:
            raise ValueError("Query must be the final task")
        preceding = set()
        for key in order:
            for dependency in self.segments[key]["depends_on"]:
                if dependency not in preceding:
                    raise ValueError(f"Unmet dependency {dependency} -> {key}")
            preceding.add(key)

    def validate(self):
        """Check workflow constraints; consumers read their own configuration fields."""
        query_id = self.query_id
        key_ids = self.key_ids
        query = self.segments[query_id]

        # Task identity and memory dependencies.
        if query["activity"] != self.task.query_activity:
            raise ValueError("Query activity must match the registered task")
        if set(query["depends_on"]) != set(key_ids):
            raise ValueError("Query must declare all of its memory Keys")

        external_ids = self.external_ids
        expected_level = 3 if external_ids else (1 if len(key_ids) == 1 else 2)
        if not key_ids or self.benchmark["level"] != expected_level:
            raise ValueError("benchmark.level must match the session structure")

        if external_ids and not self.is_reused:
            raise ValueError("external_task segments require a reuse configuration")
        if self.is_reused:
            if self.benchmark.get("split") != "test_only":
                raise ValueError("Reused sessions must declare benchmark.split == 'test_only'")
            primary = self.reuse.get("primary_session")
            external_sessions = self.reuse.get("external_sessions")
            if not isinstance(primary, dict) or not primary.get("session_id") or not primary.get("source_root"):
                raise ValueError("reuse.primary_session requires session_id and source_root")
            if not isinstance(external_sessions, dict) or not external_sessions or not external_ids:
                raise ValueError("Reused sessions require reuse.external_sessions and external_task segments")
            primary_task = get_task(primary["session_id"])
            if primary_task.query_activity != self.task.query_activity or primary_task.scene_model != self.scene_model:
                raise ValueError("reuse.primary_session must match task query_activity and scene_model")
            for alias, ext_cfg in external_sessions.items():
                if not isinstance(ext_cfg, dict) or not ext_cfg.get("session_id") or not ext_cfg.get("source_root"):
                    raise ValueError(f"reuse.external_sessions.{alias} requires session_id and source_root")
                if get_task(ext_cfg["session_id"]).scene_model != self.scene_model:
                    raise ValueError(f"External session {alias} scene_model differs from session scene_model")

        # Episode and collection order.
        for order in self.composition["task_orders"]:
            self.validate_order(order)
        for i, key in enumerate(key_ids):
            if not set(self.segments[key]["depends_on"]).issubset(key_ids[:i]):
                raise ValueError(f"Collection order violates dependencies of {key}")

        # Intervening and external tasks have distinct primary rooms outside the memory room.
        memory_room = self.memory_room
        if any(self.segments[key]["room_id"] != memory_room for key in [*key_ids, query_id]):
            raise ValueError("All Keys and Query must share the memory room instance")
        intervent_rooms = [item["room_id"] for item in self.segments.values() if item["role"] == "intervent_task"]
        if memory_room in intervent_rooms or len(intervent_rooms) != len(set(intervent_rooms)):
            raise ValueError("Intervening tasks need distinct room instances outside the memory room as primary rooms")

        if external_ids:
            external_sessions = self.reuse["external_sessions"]
            ext_rooms_by_alias = {}
            ext_segs_by_alias = {}
            for seg_id in external_ids:
                seg = self.segments[seg_id]
                src = seg.get("source") or {}
                alias = src.get("session")
                if alias not in external_sessions or not src.get("segment_id"):
                    raise ValueError(f"external_task {seg_id} must declare valid source.session and source.segment_id")
                ext_task = get_task(external_sessions[alias]["session_id"])
                allowed_acts = {*ext_task.key_activities, ext_task.query_activity}
                if seg["activity"] not in allowed_acts:
                    raise ValueError(f"external_task {seg_id} activity {seg['activity']!r} not in {alias}")
                ext_segs_by_alias.setdefault(alias, set()).add(seg_id)
                prev_room = ext_rooms_by_alias.setdefault(alias, seg["room_id"])
                if prev_room != seg["room_id"]:
                    raise ValueError(f"All external_task segments of {alias} must share one room_id")
            for alias, seg_ids in ext_segs_by_alias.items():
                for seg_id in seg_ids:
                    bad_deps = set(self.segments[seg_id]["depends_on"]) - seg_ids
                    if bad_deps:
                        raise ValueError(f"external_task {seg_id} depends on segments outside {alias}: {sorted(bad_deps)}")
            all_non_memory_rooms = [*intervent_rooms, *ext_rooms_by_alias.values()]
            if memory_room in all_non_memory_rooms or len(all_non_memory_rooms) != len(set(all_non_memory_rooms)):
                raise ValueError("External and intervening tasks need distinct room instances outside the memory room")
