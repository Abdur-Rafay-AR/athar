import copy
import hashlib
import time
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from ..storage.sqlite_store import TraceStore
from .registry import get_registry
from .serialization import (
    canonical_json_dumps,
    capture_environment_state,
    capture_rng_state,
    capture_shared_state,
    deserialize_value,
    restore_callable_shared_state,
    restore_environment_state,
    restore_rng_state,
    rollback_shared_state,
    serialize_value,
)
from .tracer import ReplayScope


def _compute_hash(inputs_json: str, outputs_json: str) -> str:
    hasher = hashlib.sha256()
    hasher.update(inputs_json.encode("utf-8"))
    hasher.update(outputs_json.encode("utf-8"))
    return hasher.hexdigest()


def _canonical_func_name(func_name: str) -> str:
    """Strips trailing ' (forked)' suffixes so re-replayed nodes still match registered callables."""
    name = func_name
    suffix = " (forked)"
    while name.endswith(suffix):
        name = name[:-len(suffix)]
    return name


def _extract_args_kwargs(orig_inputs: Any, mutated_input: Optional[Any]) -> Tuple[Tuple[Any, ...], Dict[str, Any]]:
    """Deserializes original node inputs and merges any user-provided mutation."""
    decoded_orig = deserialize_value(orig_inputs) if orig_inputs is not None else {}
    args: Tuple[Any, ...] = ()
    kwargs: Dict[str, Any] = {}

    if isinstance(decoded_orig, dict):
        if "args" in decoded_orig or "kwargs" in decoded_orig:
            raw_args = decoded_orig.get("args") or ()
            args = tuple(raw_args) if isinstance(raw_args, (list, tuple)) else (raw_args,)
            raw_kwargs = decoded_orig.get("kwargs") or {}
            kwargs = dict(raw_kwargs) if isinstance(raw_kwargs, dict) else {}
        else:
            kwargs = {k: v for k, v in decoded_orig.items() if k != "forked_from"}
    elif isinstance(decoded_orig, (list, tuple)):
        args = tuple(decoded_orig)

    if mutated_input is not None:
        decoded_mut = deserialize_value(mutated_input)
        if isinstance(decoded_mut, dict):
            if "args" in decoded_mut or "kwargs" in decoded_mut:
                raw_args = decoded_mut.get("args") or ()
                args = tuple(raw_args) if isinstance(raw_args, (list, tuple)) else (raw_args,)
                raw_kwargs = decoded_mut.get("kwargs") or {}
                kwargs = dict(raw_kwargs) if isinstance(raw_kwargs, dict) else {}
            else:
                kwargs = {**kwargs, **{k: v for k, v in decoded_mut.items() if k != "forked_from"}}
        else:
            args = (decoded_mut,)

    return args, kwargs


def _apply_replacements(value: Any, replacements: List[Tuple[Any, Any]]) -> Any:
    """Propagates updated upstream outputs into downstream step inputs."""
    if not replacements:
        return value

    for orig_val, new_val in reversed(replacements):
        if orig_val is not None and not isinstance(orig_val, bool):
            try:
                if value == orig_val and type(value) is type(orig_val):
                    return copy.deepcopy(new_val)
            except Exception:
                pass

    if isinstance(value, tuple):
        return tuple(_apply_replacements(item, replacements) for item in value)
    if isinstance(value, list):
        return [_apply_replacements(item, replacements) for item in value]
    if isinstance(value, dict):
        return {k: _apply_replacements(v, replacements) for k, v in value.items()}
    return value


def _record_replacements(orig_output_data: Any, new_result: Any, replacements: List[Tuple[Any, Any]]) -> None:
    """Records changed upstream outputs (and changed non-trivial dict fields) for downstream substitution."""
    decoded_out = deserialize_value(orig_output_data) if orig_output_data is not None else None
    if isinstance(decoded_out, dict) and "result" in decoded_out:
        orig_result = decoded_out.get("result")
    else:
        orig_result = decoded_out

    if orig_result is None or isinstance(orig_result, bool):
        return

    try:
        changed = orig_result != new_result
    except Exception:
        changed = True

    if changed:
        replacements.append((orig_result, new_result))

    if isinstance(orig_result, dict) and isinstance(new_result, dict):
        for k, orig_v in orig_result.items():
            if k in new_result:
                new_v = new_result[k]
                try:
                    field_changed = orig_v != new_v
                except Exception:
                    field_changed = True
                if field_changed and (
                    (isinstance(orig_v, str) and len(orig_v) >= 3)
                    or (isinstance(orig_v, (dict, list, tuple, set)) and len(orig_v) > 0)
                ):
                    replacements.append((orig_v, new_v))


def _is_descendant(
    node: Dict[str, Any],
    ancestors: Set[str],
    parent_lookup: Dict[str, Optional[str]],
) -> bool:
    """Returns True if any ancestor of `node` is in `ancestors`."""
    cur = node.get("parent_node_id")
    visited: Set[str] = set()
    while cur and cur not in visited:
        if cur in ancestors:
            return True
        visited.add(cur)
        cur = parent_lookup.get(cur)
    return False


def _execute_single_node(
    store: TraceStore,
    orig_node: Dict[str, Any],
    trace_id: str,
    branch_id: str,
    parent_node_id: Optional[str],
    args: Tuple[Any, ...],
    kwargs: Dict[str, Any],
    restore_rng: bool = True,
    restore_env: bool = False,
    restore_shared_state: bool = False,
) -> Dict[str, Any]:
    """Executes (or simulates) one trace node inside ReplayScope and persists it."""
    registry = get_registry()
    base_func_name = _canonical_func_name(orig_node["func_name"])
    entry = registry.get(base_func_name)
    is_live = entry is not None

    new_node_id = f"node_{uuid.uuid4().hex[:12]}"
    seq_num = store.allocate_seq_num(trace_id)
    snap = orig_node.get("state_snapshot") if isinstance(orig_node.get("state_snapshot"), dict) else {}

    start_time = time.time()
    result = None
    error = None
    execution_mode = "simulated"

    prev_rng = None
    prev_env = None
    shared_rollbacks: List[Tuple[Any, Any]] = []
    shared_before: Dict[str, Any] = {}
    shared_after: Dict[str, Any] = {}

    if is_live:
        fn = entry["func"]
        try:
            if restore_rng and snap.get("rng"):
                prev_rng = restore_rng_state(snap.get("rng"))
            if restore_env and snap.get("environment"):
                prev_env = restore_environment_state(snap.get("environment"))
            if restore_shared_state and snap.get("shared_state"):
                shared_rollbacks = restore_callable_shared_state(fn, snap.get("shared_state"))

            shared_before = capture_shared_state(fn)
            with ReplayScope(store=store, trace_id=trace_id, parent_node_id=new_node_id, branch_id=branch_id):
                result = registry.execute(base_func_name, args=tuple(args), kwargs=dict(kwargs))
            shared_after = capture_shared_state(fn)
            execution_mode = "live_executed"
        except Exception as e:
            error = str(e)
            execution_mode = "live_error"
        finally:
            if shared_rollbacks:
                rollback_shared_state(shared_rollbacks)
            if prev_env is not None:
                restore_environment_state({"vars": prev_env})
            if prev_rng is not None:
                restore_rng_state(prev_rng)
    else:
        result = {"status": "replayed", "message": "State mutation logged without active runtime callable"}
        execution_mode = "state_mutation"

    latency = round(time.time() - start_time, 4)

    encoded_args = [serialize_value(a) for a in args]
    encoded_kwargs = {str(k): serialize_value(v) for k, v in kwargs.items()}
    hash_inputs = {"args": encoded_args, "kwargs": encoded_kwargs}
    input_payload = {"args": encoded_args, "kwargs": encoded_kwargs, "forked_from": orig_node["node_id"]}
    output_payload = {"result": serialize_value(result), "error": error}

    step_hash = _compute_hash(canonical_json_dumps(hash_inputs), canonical_json_dumps(output_payload))

    state_snapshot: Dict[str, Any] = {
        "args": encoded_args,
        "kwargs": encoded_kwargs,
        "args_repr": repr(args),
        "kwargs_repr": repr(kwargs),
        "execution_mode": execution_mode,
        "rng": capture_rng_state(),
        "environment": capture_environment_state(),
        "shared_state": shared_before,
    }
    if shared_after and shared_after != shared_before:
        state_snapshot["shared_state_after"] = shared_after

    store.insert_node(
        node_id=new_node_id,
        trace_id=trace_id,
        parent_node_id=parent_node_id,
        func_name=f"{base_func_name} (forked)",
        input_data=input_payload,
        output_data=output_payload,
        state_snapshot=state_snapshot,
        latency=latency,
        cost=orig_node.get("cost", 0.0),
        step_hash=step_hash,
        branch_id=branch_id,
        seq_num=seq_num,
    )

    return {
        "original_node_id": orig_node["node_id"],
        "new_node_id": new_node_id,
        "func_name": f"{base_func_name} (forked)",
        "execution_mode": execution_mode,
        "result": result,
        "error": error,
        "latency": latency,
        "seq_num": seq_num,
    }


def execute_replay(
    store: TraceStore,
    node_id: str,
    mutated_input: Optional[Dict[str, Any]] = None,
    branch_name: Optional[str] = None,
    cascade: bool = True,
    restore_rng: bool = True,
    restore_env: bool = False,
    restore_shared_state: bool = False,
    continue_on_error: bool = False,
) -> Dict[str, Any]:
    """
    Executes a time-travel fork-and-replay from an existing trace node.

    - Re-runs the target node (live via FunctionRegistry if registered, or as a state mutation)
      with active ReplayScope contextvars so nested @traced / adapter calls attach to `branch_id`.
    - When `cascade=True`, continues replaying downstream nodes on the source branch with
      updated upstream outputs propagated into downstream inputs.
    """
    node = store.get_node(node_id)
    if not node:
        raise ValueError(f"Trace node '{node_id}' does not exist.")

    trace_id = node["trace_id"]
    source_branch = node.get("branch_id") or "main"
    branch_id = branch_name or f"replay_{uuid.uuid4().hex[:6]}"

    # Snapshot source branch nodes BEFORE inserting the forked branch steps
    all_nodes = store.get_nodes(trace_id)
    source_nodes = [n for n in all_nodes if (n.get("branch_id") or "main") == source_branch]
    parent_lookup = {n["node_id"]: n.get("parent_node_id") for n in source_nodes}

    args, kwargs = _extract_args_kwargs(node.get("input_data"), mutated_input)

    root_exec = _execute_single_node(
        store=store,
        orig_node=node,
        trace_id=trace_id,
        branch_id=branch_id,
        parent_node_id=node.get("parent_node_id"),
        args=args,
        kwargs=kwargs,
        restore_rng=restore_rng,
        restore_env=restore_env,
        restore_shared_state=restore_shared_state,
    )

    start_seq = root_exec["seq_num"]
    id_map: Dict[str, str] = {node_id: root_exec["new_node_id"]}
    live_executed_ids: Set[str] = set()
    errored_ids: Set[str] = set()
    replacements: List[Tuple[Any, Any]] = []

    if root_exec["execution_mode"] == "live_executed":
        live_executed_ids.add(node_id)
        _record_replacements(node.get("output_data"), root_exec["result"], replacements)
    elif root_exec["execution_mode"] == "live_error":
        errored_ids.add(node_id)

    cascaded_count = 0
    last_result = root_exec["result"]

    if cascade and (root_exec["execution_mode"] != "live_error" or continue_on_error):
        start_idx = next((idx for idx, n in enumerate(source_nodes) if n["node_id"] == node_id), None)
        if start_idx is not None:
            for cand in source_nodes[start_idx + 1 :]:
                # Skip internal descendants of nodes that already ran live (or errored)
                if _is_descendant(cand, live_executed_ids | errored_ids, parent_lookup):
                    continue

                orig_parent = cand.get("parent_node_id")
                mapped_parent = id_map.get(orig_parent, orig_parent)

                cand_args, cand_kwargs = _extract_args_kwargs(cand.get("input_data"), None)
                cand_args = _apply_replacements(cand_args, replacements)
                cand_kwargs = _apply_replacements(cand_kwargs, replacements)

                cand_exec = _execute_single_node(
                    store=store,
                    orig_node=cand,
                    trace_id=trace_id,
                    branch_id=branch_id,
                    parent_node_id=mapped_parent,
                    args=cand_args,
                    kwargs=cand_kwargs,
                    restore_rng=restore_rng,
                    restore_env=restore_env,
                    restore_shared_state=restore_shared_state,
                )
                cascaded_count += 1
                id_map[cand["node_id"]] = cand_exec["new_node_id"]
                last_result = cand_exec["result"]

                if cand_exec["execution_mode"] == "live_executed":
                    live_executed_ids.add(cand["node_id"])
                    _record_replacements(cand.get("output_data"), cand_exec["result"], replacements)
                elif cand_exec["execution_mode"] == "live_error":
                    errored_ids.add(cand["node_id"])
                    if not continue_on_error:
                        break

    branch_nodes = [
        n for n in store.get_nodes(trace_id)
        if (n.get("branch_id") or "main") == branch_id and (n.get("seq_num") or 0) >= start_seq
    ]
    replayed_steps = [
        {
            "node_id": n["node_id"],
            "func_name": n["func_name"],
            "parent_node_id": n.get("parent_node_id"),
            "latency": n.get("latency", 0.0),
            "output_data": n.get("output_data"),
        }
        for n in branch_nodes
    ]

    return {
        "status": "success",
        "execution_mode": root_exec["execution_mode"],
        "trace_id": trace_id,
        "original_node_id": node_id,
        "new_node_id": root_exec["new_node_id"],
        "branch_id": branch_id,
        "result": root_exec["result"],
        "error": root_exec["error"],
        "latency": root_exec["latency"],
        "cascaded_steps": cascaded_count,
        "final_result": last_result,
        "replayed_steps": replayed_steps,
    }
