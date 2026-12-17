"""Prepare a test-only session by reusing held-out recordings from existing sessions."""

import argparse
import json
import random
from copy import deepcopy
from pathlib import Path

from memory_bench.collection.prepare_intervent import prepare_intervents, scan_sources
from memory_bench.session import Session
from memory_bench.tasks import get_task
from memory_bench.utils.recording.reader import FrameReader, RecordingContext
from memory_bench.utils.recording.segments import describe_intervent
from memory_bench.utils.scene.instances import (
    build_instance_tro,
    crop_session_scene,
    load_intervent_assignments,
    restore_instance_scene,
)
from memory_bench.utils.scene.state import (
    get_state_tolerances,
    merge_scene_assets,
    read_json,
    remap_robot_name,
    require_objects_match,
    scene_objects,
    write_json_atomic,
)


def _parent_paths(spec: dict) -> dict[str, Path]:
    source_root = Path(spec["source_root"]).expanduser().resolve()
    session_id = spec["session_id"]
    return {
        "source_root": source_root,
        "session_dir": source_root / "sessions" / session_id,
        "recordings_dir": source_root / "recordings" / session_id,
    }


def _find_complete_manifest(recordings_dir: Path, instance_id: int, required_segments: set[str], demo_id: int | None):
    inst_dir = recordings_dir / f"instance_{instance_id:04d}"
    if not inst_dir.is_dir():
        return None
    if demo_id is not None:
        candidates = [inst_dir / f"demo_{demo_id:03d}" / "manifest.json"]
    else:
        candidates = sorted(
            (p for p in inst_dir.glob("demo_*/manifest.json") if p.parent.name[5:].isdigit()),
            key=lambda p: (int(p.parent.name[5:]), p.parent.name),
        )
    for manifest_path in candidates:
        if not manifest_path.is_file():
            continue
        record = read_json(manifest_path)
        if record.get("status") != "complete" or record.get("invalid_reason"):
            continue
        if required_segments.issubset(record.get("segments", {})):
            return manifest_path, record
    return None


def _resolve_test_pool(
    spec: dict,
    required_segments: set[str],
    demo_id: int | None,
    *,
    split_override: Path | None = None,
    ids_override: list[int] | None = None,
) -> tuple[list[int], dict[int, tuple[Path, dict]]]:
    """Return strictly held-out test instance IDs and their verified collection manifests."""
    session_id = spec["session_id"]
    paths = _parent_paths(spec)
    split_ref = split_override or (Path(spec["split_file"]).expanduser().resolve() if spec.get("split_file") else None)
    explicit_ids = ids_override if ids_override is not None else spec.get("instance_ids")

    if split_ref is not None:
        split = read_json(split_ref)
        if split.get("task_name") != session_id:
            raise ValueError(f"Split file {split_ref} belongs to {split.get('task_name')!r}, expected {session_id!r}")
        train_ids = {int(ep) + 1 for ep in split.get("train", [])}
        test_ids = [int(ep) + 1 for ep in split.get("test", [])]
        if explicit_ids is not None:
            requested = [int(i) for i in explicit_ids]
            leaked = sorted(set(requested) & train_ids)
            if leaked:
                raise ValueError(f"Data leakage blocked for {session_id}: train instances {leaked} cannot enter a test-only reused session")
            not_test = sorted(set(requested) - set(test_ids))
            if not_test:
                raise ValueError(f"Requested instances for {session_id} are outside held-out test split: {not_test}")
            candidate_ids = requested
        else:
            candidate_ids = test_ids
    elif explicit_ids is not None:
        candidate_ids = [int(i) for i in explicit_ids]
    else:
        raise ValueError(
            f"Session reuse for {session_id!r} requires split_file (held-out test split) or explicit instance_ids"
        )

    if len(set(candidate_ids)) != len(candidate_ids):
        raise ValueError(f"Duplicate candidate instance IDs for {session_id}: {candidate_ids}")

    manifests = {}
    valid_ids = []
    missing = []
    for inst_id in candidate_ids:
        found = _find_complete_manifest(paths["recordings_dir"], inst_id, required_segments, demo_id)
        if found is None:
            missing.append(inst_id)
            continue
        manifests[inst_id] = found
        valid_ids.append(inst_id)
    if missing:
        raise FileNotFoundError(
            f"Missing complete recordings for {session_id} test instances {missing} in {paths['recordings_dir']}"
        )
    return valid_ids, manifests


def _load_parent_bundle(spec: dict) -> dict:
    paths = _parent_paths(spec)
    session_dir = paths["session_dir"]
    template = read_json(session_dir / "scene_template.json")
    assets = read_json(session_dir / "assets.json")
    assignments = read_json(session_dir / "variant_assignments.json")
    by_id = {int(item["instance_id"]): item for item in assignments["instances"]}
    return {
        "spec": spec,
        "paths": paths,
        "session_id": spec["session_id"],
        "task": get_task(spec["session_id"]),
        "template": template,
        "assets": assets,
        "assignments": assignments,
        "by_id": by_id,
    }


def _strip_ignored_doors(session: Session, scene: dict, required_names: set[str]) -> None:
    ignored_doors = set(session.config.get("ignored_doors", []))
    initializers = scene["objects_info"]["init_info"]
    missing = ignored_doors - set(initializers)
    if missing:
        raise ValueError(f"Ignored doors are missing from the scene: {sorted(missing)}")
    overlap = ignored_doors & required_names
    if overlap:
        raise ValueError(f"Ignored doors are required by the tasks: {sorted(overlap)}")
    for name in ignored_doors:
        if initializers[name]["args"].get("category") not in {"door", "sliding_door"}:
            raise ValueError(f"Ignored object is not a door: {name}")
        del initializers[name]
        del scene_objects(scene)[name]


def _required_segments_by_source(session: Session) -> tuple[set[str], dict[str, set[str]], dict[str, str]]:
    primary_segs = set()
    ext_segs: dict[str, set[str]] = {}
    ext_first_seg: dict[str, str] = {}
    for seg_id, seg in session.segments.items():
        role = seg["role"]
        src = seg.get("source") or {}
        if role in {"key_task", "query_task"}:
            primary_segs.add(src.get("segment_id", seg_id))
        elif role == "external_task":
            alias = src["session"]
            src_seg_id = src["segment_id"]
            ext_segs.setdefault(alias, set()).add(src_seg_id)
            if not seg.get("depends_on") and alias not in ext_first_seg:
                ext_first_seg[alias] = src_seg_id
    return primary_segs, ext_segs, ext_first_seg


def prepare_reused_session(
    session: Session,
    *,
    primary_split: Path | None = None,
    external_splits: dict[str, Path] | None = None,
    primary_ids: list[int] | None = None,
    external_ids: dict[str, list[int]] | None = None,
    stable_scene_path: Path | None = None,
) -> Path:
    """Assemble unified scene metadata and merged test TROs from reused session recordings."""
    if not session.is_reused:
        raise ValueError(f"{session.session_id} does not declare a reuse configuration")

    session_root = session.paths.session_dir
    template_path = session_root / "scene_template.json"
    tro_root = session_root / "tro"
    assets_path = session_root / "assets.json"
    if any(p.exists() for p in (template_path, tro_root, assets_path)):
        raise FileExistsError(f"Reused session already prepared; use a new output_root: {session_root}")

    reuse = session.reuse
    count = int(reuse.get("count", 20))
    seed = int(reuse.get("seed", 0))
    demo_id = session.composition.get("demo_id")
    primary_segs, ext_segs, ext_first_seg = _required_segments_by_source(session)

    primary = _load_parent_bundle(reuse["primary_session"])
    externals = {
        alias: _load_parent_bundle(ext_cfg)
        for alias, ext_cfg in reuse["external_sessions"].items()
    }

    # Check pairwise asset isolation across primary and external sessions.
    primary_protected = set(primary["assets"]["protected"])
    ext_protected = {alias: set(bundle["assets"]["protected"]) for alias, bundle in externals.items()}
    occupied = set(primary_protected)
    for alias, names in ext_protected.items():
        overlap = names & occupied
        if overlap:
            raise ValueError(f"External session {alias} assets overlap another task: {sorted(overlap)}")
        occupied.update(names)
    all_protected = sorted(occupied)

    # Resolve strictly held-out test instance pools.
    ext_splits = external_splits or {}
    ext_id_overrides = external_ids or {}
    p_pool, p_manifests = _resolve_test_pool(
        primary["spec"], primary_segs, demo_id, split_override=primary_split, ids_override=primary_ids
    )
    if len(p_pool) < count:
        raise ValueError(f"Primary session {primary['session_id']} has {len(p_pool)} test instances, need {count}")

    e_pools, e_manifests = {}, {}
    for alias, bundle in externals.items():
        pool, manifests = _resolve_test_pool(
            bundle["spec"],
            ext_segs[alias],
            demo_id,
            split_override=ext_splits.get(alias),
            ids_override=ext_id_overrides.get(alias),
        )
        if len(pool) < count:
            raise ValueError(f"External session {alias} has {len(pool)} test instances, need {count}")
        e_pools[alias] = pool
        e_manifests[alias] = manifests

    rng = random.Random(seed)
    chosen_primary = p_pool[:count] if len(p_pool) == count else rng.sample(p_pool, count)
    chosen_externals = {
        alias: (pool[:count] if len(pool) == count else rng.sample(pool, count))
        for alias, pool in e_pools.items()
    }

    # Build combined variant_assignments.json (preserving primary bindings for K/Q) and source_assignments.json.
    session_root.mkdir(parents=True, exist_ok=True)
    write_json_atomic(session_root / "session.json", {"session_id": session.session_id, "config": session.config})

    combined_requirements = {
        f"primary.{k}": list(v) for k, v in primary["assignments"]["asset_requirements"].items()
    }
    for alias, bundle in externals.items():
        for k, v in bundle["assignments"]["asset_requirements"].items():
            combined_requirements[f"{alias}.{k}"] = list(v)

    variant_instances = []
    source_instances = {}
    for new_id, p_src_id in enumerate(chosen_primary, start=1):
        p_entry = primary["by_id"][p_src_id]
        p_manifest_path, p_manifest = p_manifests[p_src_id]
        # Map K/Q segment IDs to primary bindings.
        kq_bindings = {}
        for seg_id, seg in session.segments.items():
            if seg["role"] in {"key_task", "query_task"}:
                src_seg_id = (seg.get("source") or {}).get("segment_id", seg_id)
                kq_bindings[seg_id] = deepcopy(p_entry["bindings"][src_seg_id])
        variant_instances.append({
            "instance_id": new_id,
            "source_task_instance_id": p_src_id,
            "variant_id": p_entry["variant_id"],
            "bindings": kq_bindings,
        })

        ext_sources = {}
        for alias, bundle in externals.items():
            e_src_id = chosen_externals[alias][new_id - 1]
            e_entry = bundle["by_id"][e_src_id]
            e_manifest_path, e_manifest = e_manifests[alias][e_src_id]
            ext_sources[alias] = {
                "session_id": bundle["session_id"],
                "source_root": str(bundle["paths"]["source_root"]),
                "instance_id": e_src_id,
                "variant_id": e_entry["variant_id"],
                "run_id": e_manifest["run_id"],
                "manifest": str(e_manifest_path.resolve()),
                "tro": str((bundle["paths"]["session_dir"] / "tro" / f"instance_{e_src_id:04d}.json").resolve()),
                "bindings": deepcopy(e_entry["bindings"]),
            }

        source_instances[str(new_id)] = {
            "primary": {
                "session_id": primary["session_id"],
                "source_root": str(primary["paths"]["source_root"]),
                "instance_id": p_src_id,
                "variant_id": p_entry["variant_id"],
                "run_id": p_manifest["run_id"],
                "manifest": str(p_manifest_path.resolve()),
                "tro": str((primary["paths"]["session_dir"] / "tro" / f"instance_{p_src_id:04d}.json").resolve()),
                "bindings": deepcopy(p_entry["bindings"]),
            },
            "external": ext_sources,
        }

    assignments_path = session_root / "variant_assignments.json"
    write_json_atomic(assignments_path, {
        "session_id": session.session_id,
        "count": count,
        "seed": seed,
        "status": "variants_assigned",
        "variants": list(primary["assignments"]["variants"]),
        "asset_requirements": combined_requirements,
        "instances": variant_instances,
    })

    sources_path = session_root / "source_assignments.json"
    write_json_atomic(sources_path, {
        "session_id": session.session_id,
        "instances": source_instances,
    })

    # Prepare official intervening tasks (if configured); otherwise write empty intervent_assignments.json.
    intervent_keys = [k for k, v in session.segments.items() if v["role"] == "intervent_task"]
    intervents_path = session_root / "intervent_assignments.json"
    if intervent_keys:
        inventory = scan_sources(session)
        prepare_intervents(session, inventory)
    else:
        write_json_atomic(intervents_path, {
            "session_id": session.session_id,
            "instances": {str(i): {} for i in range(1, count + 1)},
        })
    intervents = load_intervent_assignments(session)

    intervent_entries = {str(i): {} for i in range(1, count + 1)}
    intervent_objects: dict[str, list[str]] = {}
    if intervent_keys:
        with RecordingContext() as context:
            for key in intervent_keys:
                for inst_id_str, refs in intervents.items():
                    source = refs[key]
                    seg = describe_intervent(session, key, source, int(inst_id_str))
                    with FrameReader(session.paths.resolve(source["hdf5"]), source["demo"], context=context) as reader:
                        seg["entry"] = reader.snapshot(0)
                    intervent_entries[inst_id_str][key] = seg
                    intervent_objects.setdefault(key, seg["objects"]["used"])

    # Load official stable scene and merge primary, external, and intervent assets.
    if stable_scene_path is None:
        stable_scene_path = (
            session.paths.omnigibson_data_root
            / "2026-challenge-task-instances"
            / "scenes"
            / session.scene_model
            / "json"
            / f"{session.scene_model}_stable.json"
        )
    unified = read_json(stable_scene_path)

    for bundle, prot in [(primary, primary_protected), *[(externals[a], ext_protected[a]) for a in externals]]:
        unified = merge_scene_assets(unified, bundle["template"], sorted(prot))

    for key, seg in intervent_entries["1"].items():
        names = seg["objects"]["used"]
        overlap = set(names) & occupied
        if overlap:
            raise ValueError(f"Intervent {key} overlaps primary/external protected assets: {sorted(overlap)}")
        unified = merge_scene_assets(unified, seg["entry"], names)

    required_names = set(all_protected)
    for item in variant_instances:
        for bmap in item["bindings"].values():
            required_names.update(n for b, n in bmap.items() if not b.startswith("agent.n."))
    for item in source_instances.values():
        for ext_info in item["external"].values():
            for bmap in ext_info["bindings"].values():
                required_names.update(n for b, n in bmap.items() if not b.startswith("agent.n."))
    for names in intervent_objects.values():
        required_names.update(names)

    _strip_ignored_doors(session, unified, required_names)
    unified = crop_session_scene(session, unified, required_names)
    unified.setdefault("metadata", {}).setdefault("task", {})["memory_bench_inputs"] = {
        "assignments": str(assignments_path.relative_to(session.paths.output_root)),
        "intervents": str(intervents_path.relative_to(session.paths.output_root)),
        "sources": str(sources_path.relative_to(session.paths.output_root)),
    }
    write_json_atomic(template_path, unified)

    # Assemble frozen assets.json.
    merged_asset_records = deepcopy(primary["assets"].get("assets", {}))
    for alias, bundle in externals.items():
        for name, rec in bundle["assets"].get("assets", {}).items():
            merged_asset_records.setdefault(name, deepcopy(rec))
    write_json_atomic(assets_path, {
        "session_id": session.session_id,
        "status": "frozen",
        "assets": merged_asset_records,
        "requirements": combined_requirements,
        "protected": all_protected,
        "external_objects": {alias: sorted(names) for alias, names in ext_protected.items()},
        "intervent_objects": intervent_objects,
    })

    # Build per-instance merged TROs and validate entry preconditions against source recordings.
    tro_root.mkdir(parents=True, exist_ok=True)
    tolerance = get_state_tolerances()
    first_key_id = session.key_ids[0]
    first_primary_seg = (session.segments[first_key_id].get("source") or {}).get("segment_id", first_key_id)

    for new_id in range(1, count + 1):
        src_info = source_instances[str(new_id)]
        p_info = src_info["primary"]
        p_tro = read_json(Path(p_info["tro"]))
        p_scene = restore_instance_scene(primary["template"], p_tro)
        p_objects = scene_objects(p_scene)

        snapshot = deepcopy(unified)
        snap_objects = scene_objects(snapshot)
        for name in primary_protected:
            snap_objects[name] = deepcopy(p_objects[name])

        # Validate primary first-Key entry objects match the merged snapshot.
        p_manifest = read_json(Path(p_info["manifest"]))
        p_seg_meta = p_manifest["segments"][first_primary_seg]
        p_entry_path = (
            Path(p_info["source_root"]) / p_seg_meta["states"]["directory"] / p_seg_meta["states"]["entry"]
        )
        p_entry = read_json(p_entry_path)
        p_first_act = session.segments[first_key_id]["activity"]
        p_read = sorted({
            p_info["bindings"][first_primary_seg][b]
            for b in primary["task"].object_usage[p_first_act]["read"]
        })
        require_objects_match(snapshot, p_entry, p_read, tolerance, f"Reused instance {new_id} primary entry")

        for alias, e_info in src_info["external"].items():
            bundle = externals[alias]
            e_tro = read_json(Path(e_info["tro"]))
            e_scene = restore_instance_scene(bundle["template"], e_tro)
            e_objects = scene_objects(e_scene)
            for name in ext_protected[alias]:
                snap_objects[name] = deepcopy(e_objects[name])

            # Validate external first-segment entry objects match the merged snapshot.
            e_manifest = read_json(Path(e_info["manifest"]))
            e_first_seg = ext_first_seg[alias]
            e_seg_meta = e_manifest["segments"][e_first_seg]
            e_entry_path = (
                Path(e_info["source_root"]) / e_seg_meta["states"]["directory"] / e_seg_meta["states"]["entry"]
            )
            e_entry = read_json(e_entry_path)
            e_first_act = next(
                seg["activity"]
                for seg in session.segments.values()
                if seg["role"] == "external_task"
                and seg["source"]["session"] == alias
                and seg["source"]["segment_id"] == e_first_seg
            )
            e_read = sorted({
                e_info["bindings"][e_first_seg][b]
                for b in bundle["task"].object_usage[e_first_act]["read"]
            })
            require_objects_match(snapshot, e_entry, e_read, tolerance, f"Reused instance {new_id} external {alias} entry")

        for key, seg in intervent_entries[str(new_id)].items():
            e_objects = scene_objects(seg["entry"])
            for name in seg["objects"]["used"]:
                snap_objects[name] = deepcopy(e_objects[name])

        record = {
            "session_id": session.session_id,
            "instance_id": new_id,
            "scene_template": str(template_path.relative_to(session.paths.output_root)),
            "robot": deepcopy(p_tro["robot"]),
            "validation": {"reused_from": {"primary": p_info["instance_id"], "external": {a: e["instance_id"] for a, e in src_info["external"].items()}}},
        }
        tro = build_instance_tro(unified, snapshot, record)
        write_json_atomic(tro_root / f"instance_{new_id:04d}.json", tro)

    # Also write a ready-to-use test-only split template for pack_single_task.
    write_json_atomic(session_root / "test_split.json", {
        "task_name": session.session_id,
        "primary_session": primary["session_id"],
        "verified_replay_revisions": [],
        "train": [],
        "test": list(range(count)),
        "reserve": [],
    })
    return session_root


def _parse_kv(items: list[str] | None) -> dict[str, str]:
    result = {}
    for item in items or ():
        if "=" not in item:
            raise ValueError(f"Expected ALIAS=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        result[key] = value
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", help="Path to reused session YAML")
    parser.add_argument("--primary-split", type=Path, help="Override primary session split JSON")
    parser.add_argument("--external-split", action="append", metavar="ALIAS=PATH", help="Override external split JSON")
    parser.add_argument("--primary-ids", help="Comma-separated primary instance IDs (e.g. 101,102)")
    parser.add_argument("--external-ids", action="append", metavar="ALIAS=ID1,ID2", help="Explicit external instance IDs")
    args = parser.parse_args()

    session = Session.load(args.config)
    ext_splits = {k: Path(v).expanduser().resolve() for k, v in _parse_kv(args.external_split).items()}
    p_ids = [int(x) for x in args.primary_ids.split(",")] if args.primary_ids else None
    e_ids = {k: [int(x) for x in v.split(",")] for k, v in _parse_kv(args.external_ids).items()}
    root = prepare_reused_session(
        session,
        primary_split=args.primary_split.expanduser().resolve() if args.primary_split else None,
        external_splits=ext_splits,
        primary_ids=p_ids,
        external_ids=e_ids,
    )
    print(f"Prepared reused session: {root}")


if __name__ == "__main__":
    main()
