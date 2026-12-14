import difflib
import json
from typing import Any, Dict, List, Optional, Tuple

from ..storage.sqlite_store import TraceStore


def _compute_json_diff(obj_a: Any, obj_b: Any) -> str:
    """Generates a unified text diff between two JSON-serializable payloads."""
    str_a = json.dumps(obj_a, indent=2, sort_keys=True, default=str).splitlines()
    str_b = json.dumps(obj_b, indent=2, sort_keys=True, default=str).splitlines()
    diff = difflib.unified_diff(str_a, str_b, fromfile="branch_a", tofile="branch_b", lineterm="")
    return "\n".join(diff)


def _canonical_func_name(func_name: str) -> str:
    """Normalizes '(forked)' suffixes so forked steps align with their base counterparts."""
    name = func_name or ""
    suffix = " (forked)"
    while name.endswith(suffix):
        name = name[:-len(suffix)]
    return name


def _format_step_summary(step: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not step:
        return None
    return {
        "node_id": step["node_id"],
        "func_name": step["func_name"],
        "latency": step.get("latency", 0.0),
        "cost": step.get("cost", 0.0),
        "output_data": step.get("output_data"),
    }


def _align_steps(
    nodes_a: List[Dict[str, Any]],
    nodes_b: List[Dict[str, Any]],
) -> List[Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], str]]:
    """
    Aligns execution steps between two branches using fork-anchor detection
    and Myers/LCS sequence matching over canonical function names so inserted
    or skipped steps do not misalign downstream steps.
    """
    if not nodes_a or not nodes_b:
        return (
            [(a, None, "only_a") for a in nodes_a]
            + [(None, b, "only_b") for b in nodes_b]
        )

    first_b = nodes_b[0]
    first_b_canon = _canonical_func_name(first_b.get("func_name", ""))
    forked_from_id = (
        first_b["input_data"].get("forked_from")
        if isinstance(first_b.get("input_data"), dict)
        else None
    )

    split_idx = 0
    if forked_from_id:
        f_idx = next((i for i, n in enumerate(nodes_a) if n["node_id"] == forked_from_id), None)
        if f_idx is not None:
            if _canonical_func_name(nodes_a[f_idx].get("func_name", "")) == first_b_canon:
                split_idx = f_idx
            else:
                split_idx = f_idx + 1
    elif first_b.get("parent_node_id"):
        p_idx = next((i for i, n in enumerate(nodes_a) if n["node_id"] == first_b["parent_node_id"]), None)
        if p_idx is not None and _canonical_func_name(nodes_a[p_idx].get("func_name", "")) != first_b_canon:
            split_idx = p_idx + 1

    aligned: List[Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], str]] = []
    for pre_a in nodes_a[:split_idx]:
        aligned.append((pre_a, None, "only_a"))

    rem_a = nodes_a[split_idx:]
    keys_a = [_canonical_func_name(n.get("func_name", "")) for n in rem_a]
    keys_b = [_canonical_func_name(n.get("func_name", "")) for n in nodes_b]

    matcher = difflib.SequenceMatcher(None, keys_a, keys_b, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                aligned.append((rem_a[i1 + k], nodes_b[j1 + k], "matched"))
        elif tag == "delete":
            for i in range(i1, i2):
                aligned.append((rem_a[i], None, "only_a"))
        elif tag == "insert":
            for j in range(j1, j2):
                aligned.append((None, nodes_b[j], "only_b"))
        elif tag == "replace":
            for i in range(i1, i2):
                aligned.append((rem_a[i], None, "only_a"))
            for j in range(j1, j2):
                aligned.append((None, nodes_b[j], "only_b"))

    return aligned


def compare_branches(
    store: TraceStore,
    trace_id: str,
    branch_a: str = "main",
    branch_b: str = "",
) -> Dict[str, Any]:
    """
    Compares two execution branches in a trace using sequence alignment.
    Computes:
      - Fork point & divergence step
      - Cost delta (delta_cost = cost_b - cost_a)
      - Latency delta (delta_latency = latency_b - latency_a)
      - Step count & alignment comparison
      - Per-step output diffs
    """
    all_nodes = store.get_nodes(trace_id)
    if not all_nodes:
        raise ValueError(f"Trace '{trace_id}' contains no nodes.")

    # Group nodes by branch_id
    nodes_a = [n for n in all_nodes if (n.get("branch_id") or "main") == branch_a]
    nodes_b = [n for n in all_nodes if (n.get("branch_id") or "main") == branch_b]

    if not nodes_a:
        raise ValueError(f"Branch '{branch_a}' not found in trace '{trace_id}'.")
    if not nodes_b:
        raise ValueError(f"Branch '{branch_b}' not found in trace '{trace_id}'.")

    # Aggregate metrics
    cost_a = sum(n.get("cost", 0.0) or 0.0 for n in nodes_a)
    cost_b = sum(n.get("cost", 0.0) or 0.0 for n in nodes_b)
    latency_a = sum(n.get("latency", 0.0) or 0.0 for n in nodes_a)
    latency_b = sum(n.get("latency", 0.0) or 0.0 for n in nodes_b)

    delta_cost = round(cost_b - cost_a, 6)
    delta_latency = round(latency_b - latency_a, 4)

    # Detect divergence / fork point
    fork_point = None
    first_b_node = nodes_b[0]

    forked_from_id = None
    if isinstance(first_b_node.get("input_data"), dict):
        forked_from_id = first_b_node["input_data"].get("forked_from")

    if forked_from_id:
        ancestor = next((n for n in nodes_a if n["node_id"] == forked_from_id), None)
        if ancestor:
            fork_point = {
                "node_id": ancestor["node_id"],
                "func_name": ancestor["func_name"],
                "step_hash": ancestor.get("step_hash"),
            }
    elif first_b_node.get("parent_node_id"):
        ancestor = next((n for n in nodes_a if n["node_id"] == first_b_node["parent_node_id"]), None)
        if ancestor:
            fork_point = {
                "node_id": ancestor["node_id"],
                "func_name": ancestor["func_name"],
                "step_hash": ancestor.get("step_hash"),
            }

    aligned_pairs = _align_steps(nodes_a, nodes_b)
    step_diffs = []
    matched_steps = 0
    only_in_a = 0
    only_in_b = 0

    for idx, (step_a, step_b, alignment) in enumerate(aligned_pairs, start=1):
        if alignment in ("matched", "replaced"):
            matched_steps += 1
        elif alignment == "only_a":
            only_in_a += 1
        elif alignment == "only_b":
            only_in_b += 1

        diff_item: Dict[str, Any] = {
            "index": idx,
            "alignment": alignment,
            "step_a": _format_step_summary(step_a),
            "step_b": _format_step_summary(step_b),
        }

        if step_a and step_b:
            diff_item["output_diff"] = _compute_json_diff(
                step_a.get("output_data"),
                step_b.get("output_data"),
            )
            hash_a = step_a.get("step_hash")
            hash_b = step_b.get("step_hash")
            if hash_a and hash_b:
                diff_item["is_identical"] = hash_a == hash_b
            else:
                diff_item["is_identical"] = step_a.get("output_data") == step_b.get("output_data")
        else:
            diff_item["output_diff"] = None
            diff_item["is_identical"] = False

        step_diffs.append(diff_item)

    return {
        "trace_id": trace_id,
        "branch_a": branch_a,
        "branch_b": branch_b,
        "summary": {
            "steps_branch_a": len(nodes_a),
            "steps_branch_b": len(nodes_b),
            "cost_branch_a": cost_a,
            "cost_branch_b": cost_b,
            "delta_cost": delta_cost,
            "latency_branch_a": latency_a,
            "latency_branch_b": latency_b,
            "delta_latency": delta_latency,
            "fork_point": fork_point,
            "matched_steps": matched_steps,
            "only_in_a": only_in_a,
            "only_in_b": only_in_b,
        },
        "step_diffs": step_diffs,
    }
