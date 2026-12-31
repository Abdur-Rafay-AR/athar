"""Read an external run into the local debugger without invoking the worker."""

from typing import Optional
from uuid import NAMESPACE_URL, uuid5

from ..core.tracer import get_trace_store
from ..storage.sqlite_store import TraceStore

# Both the label and the payload of a custom event can contain application data.
_KINDS = {
    "agent.tool_call", "agent.tool_result", "agent.done", "agent.error",
    "agent.session", "agent.started", "agent.progress", "agent.result",
    "run.started", "agent.claimed", "tool.started", "tool.completed",
    "tool.failed", "run.completed", "run.failed", "run.cancelled",
}


def import_hexagon_run(
    run_id: str, *, workspace: str, store: Optional[TraceStore] = None, client=None
) -> str:
    """Copy the available event headers, resuming a previous single-writer import."""
    if not run_id or not workspace:
        raise ValueError("Specify a run ID and a distinct workspace name per local environment")
    if client is None:
        from hexagon import Hexagon

        client = Hexagon.local()
    store = store if store is not None else get_trace_store()
    namespace = uuid5(NAMESPACE_URL, "athar:hexagon:" + workspace)
    trace = uuid5(namespace, run_id)
    trace_id = str(trace)

    # A node and its cursor commit together. Forks in the debugger do not
    # advance the source cursor.
    cursor = 0
    for node in store.get_nodes(trace_id):
        if node["branch_id"] != "main":
            continue
        cursor += 1
        if node["seq_num"] != cursor or node["node_id"] != str(uuid5(trace, str(cursor))):
            raise ValueError("The imported timeline has a gap or an unrelated node")

    while True:
        events = client.external_events(run_id, after=str(cursor))["events"]
        if not events:
            return trace_id
        if cursor == 0:
            store.ensure_trace(trace_id, name=f"Hexagon {trace_id[:8]}")
        for event in events:
            if event["id"] != str(cursor + 1):
                raise ValueError(f"Expected external event {cursor + 1}")
            kind = event["type"] if event["type"] in _KINDS else "custom"
            store.insert_node(
                node_id=str(uuid5(trace, event["id"])),
                trace_id=trace_id,
                parent_node_id=None,
                func_name=f"hexagon.{kind}",
                input_data={"event_id": event["id"]},
                output_data={"event": kind},
                seq_num=cursor + 1,
            )
            cursor += 1
