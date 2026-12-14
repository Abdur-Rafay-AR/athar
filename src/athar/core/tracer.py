import asyncio
import contextvars
import functools
import hashlib
import time
import uuid
from typing import Callable, Any, Optional, Dict, Tuple

from ..storage.sqlite_store import TraceStore
from .registry import get_registry
from .serialization import (
    canonical_json_dumps,
    capture_environment_state,
    capture_rng_state,
    capture_shared_state,
    serialize_value,
)

# Context variables for tracking active trace execution context across async/threads
_active_trace_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("active_trace_id", default=None)
_active_parent_node_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("active_parent_node_id", default=None)
_active_branch_id: contextvars.ContextVar[str] = contextvars.ContextVar("active_branch_id", default="main")
_active_trace_store: contextvars.ContextVar[Optional[TraceStore]] = contextvars.ContextVar("active_trace_store", default=None)
_global_store: Optional[TraceStore] = None


def get_trace_store() -> TraceStore:
    """Returns the context-scoped store if active, otherwise the global TraceStore."""
    scoped = _active_trace_store.get()
    if scoped is not None:
        return scoped
    global _global_store
    if _global_store is None:
        _global_store = TraceStore()
    return _global_store


def set_trace_store(store: TraceStore):
    """Overrides the global trace store (useful for testing or custom paths)."""
    global _global_store
    _global_store = store


def get_active_trace_id() -> Optional[str]:
    """Returns the currently active trace ID if running inside a trace context."""
    return _active_trace_id.get()


def set_active_trace_id(trace_id: Optional[str]):
    """Manually sets the active trace ID for the current context."""
    _active_trace_id.set(trace_id)


def get_active_parent_node_id() -> Optional[str]:
    """Returns the currently active parent node ID."""
    return _active_parent_node_id.get()


def set_active_parent_node_id(parent_node_id: Optional[str]):
    """Manually sets the active parent node ID for the current context."""
    _active_parent_node_id.set(parent_node_id)


def get_active_branch_id() -> str:
    """Returns the currently active branch ID (defaults to 'main')."""
    return _active_branch_id.get()


def set_active_branch_id(branch_id: str):
    """Manually sets the active branch ID for the current context."""
    _active_branch_id.set(branch_id or "main")


class ReplayScope:
    """
    Context manager used during replay so nested @traced calls and adapters
    attach to the target store, trace_id, parent_node_id, and branch_id.
    """
    def __init__(
        self,
        store: TraceStore,
        trace_id: str,
        parent_node_id: Optional[str],
        branch_id: str,
    ):
        self.store = store
        self.trace_id = trace_id
        self.parent_node_id = parent_node_id
        self.branch_id = branch_id or "main"
        self._tokens: Optional[Tuple[contextvars.Token, ...]] = None

    def __enter__(self):
        self._tokens = (
            _active_trace_store.set(self.store),
            _active_trace_id.set(self.trace_id),
            _active_parent_node_id.set(self.parent_node_id),
            _active_branch_id.set(self.branch_id),
        )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._tokens is not None:
            t_store, t_trace, t_parent, t_branch = self._tokens
            _active_trace_store.reset(t_store)
            _active_trace_id.reset(t_trace)
            _active_parent_node_id.reset(t_parent)
            _active_branch_id.reset(t_branch)
            self._tokens = None


class TracerContext:
    """
    Context manager to scope a sequence of agent calls under a single trace session.
    Supports both synchronous ('with') and asynchronous ('async with') execution.
    """
    def __init__(
        self,
        trace_id: Optional[str] = None,
        name: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        branch_id: str = "main",
        store: Optional[TraceStore] = None,
    ):
        self.trace_id = trace_id or f"trace_{uuid.uuid4().hex[:12]}"
        self.name = name
        self.metadata = metadata or {}
        self.branch_id = branch_id or "main"
        self.store = store
        self._token_trace: Optional[contextvars.Token] = None
        self._token_parent: Optional[contextvars.Token] = None
        self._token_branch: Optional[contextvars.Token] = None
        self._token_store: Optional[contextvars.Token] = None

    def __enter__(self):
        if self.store is not None:
            self._token_store = _active_trace_store.set(self.store)
        store = get_trace_store()
        store.ensure_trace(self.trace_id, name=self.name, metadata=self.metadata)
        self._token_trace = _active_trace_id.set(self.trace_id)
        self._token_parent = _active_parent_node_id.set(None)
        self._token_branch = _active_branch_id.set(self.branch_id)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._token_trace is not None:
            _active_trace_id.reset(self._token_trace)
        if self._token_parent is not None:
            _active_parent_node_id.reset(self._token_parent)
        if self._token_branch is not None:
            _active_branch_id.reset(self._token_branch)
        if self._token_store is not None:
            _active_trace_store.reset(self._token_store)

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return self.__exit__(exc_type, exc_val, exc_tb)


def _compute_hash(inputs_json: str, outputs_json: str) -> str:
    """Computes a deterministic SHA-256 content hash of inputs and outputs."""
    hasher = hashlib.sha256()
    hasher.update(inputs_json.encode("utf-8"))
    hasher.update(outputs_json.encode("utf-8"))
    return hasher.hexdigest()


def _begin_step(func_display_name: str, fn: Callable, args: Tuple[Any, ...], kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """Allocates trace context, sequence number, lossless inputs, and rich pre-execution state snapshot."""
    store = get_trace_store()
    trace_id = _active_trace_id.get()
    if not trace_id:
        trace_id = f"trace_{uuid.uuid4().hex[:12]}"
        store.ensure_trace(trace_id, name=f"Run: {func_display_name}")

    parent_id = _active_parent_node_id.get()
    branch_id = _active_branch_id.get() or "main"
    node_id = f"node_{uuid.uuid4().hex[:12]}"
    seq_num = store.allocate_seq_num(trace_id)

    encoded_args = [serialize_value(a) for a in args]
    encoded_kwargs = {str(k): serialize_value(v) for k, v in kwargs.items()}
    input_payload = {"args": encoded_args, "kwargs": encoded_kwargs}
    input_json = canonical_json_dumps(input_payload)

    shared_before = capture_shared_state(fn)
    state_snapshot = {
        "args": encoded_args,
        "kwargs": encoded_kwargs,
        "args_repr": repr(args),
        "kwargs_repr": repr(kwargs),
        "rng": capture_rng_state(),
        "environment": capture_environment_state(),
        "shared_state": shared_before,
    }

    parent_token = _active_parent_node_id.set(node_id)
    trace_token = _active_trace_id.set(trace_id)
    branch_token = _active_branch_id.set(branch_id)

    return {
        "store": store,
        "trace_id": trace_id,
        "parent_id": parent_id,
        "branch_id": branch_id,
        "node_id": node_id,
        "seq_num": seq_num,
        "input_payload": input_payload,
        "input_json": input_json,
        "state_snapshot": state_snapshot,
        "shared_before": shared_before,
        "start_time": time.time(),
        "parent_token": parent_token,
        "trace_token": trace_token,
        "branch_token": branch_token,
    }


def _finish_step(ctx: Dict[str, Any], func_display_name: str, fn: Callable, cost: float, result: Any, error: Optional[str]) -> None:
    """Restores context tokens, computes post-execution diff/hash, and persists the node."""
    latency = round(time.time() - ctx["start_time"], 4)
    _active_parent_node_id.reset(ctx["parent_token"])
    _active_trace_id.reset(ctx["trace_token"])
    _active_branch_id.reset(ctx["branch_token"])

    shared_after = capture_shared_state(fn)
    if shared_after != ctx["shared_before"]:
        ctx["state_snapshot"]["shared_state_after"] = shared_after

    output_payload = {"result": serialize_value(result), "error": error}
    output_json = canonical_json_dumps(output_payload)
    step_hash = _compute_hash(ctx["input_json"], output_json)

    ctx["store"].insert_node(
        node_id=ctx["node_id"],
        trace_id=ctx["trace_id"],
        parent_node_id=ctx["parent_id"],
        func_name=func_display_name,
        input_data=ctx["input_payload"],
        output_data=output_payload,
        state_snapshot=ctx["state_snapshot"],
        latency=latency,
        cost=cost,
        step_hash=step_hash,
        branch_id=ctx["branch_id"],
        seq_num=ctx["seq_num"],
    )


def traced(func: Optional[Callable] = None, *, name: Optional[str] = None, cost: float = 0.0) -> Callable:
    """
    Decorator to wrap an agent or tool function to record inputs, outputs, state snapshots,
    latency, and content hashes into Athar's local trace store.

    Usage:
        @traced
        def my_agent(prompt: str):
            ...

        @traced(name="SummarizerTool", cost=0.002)
        async def call_llm(messages):
            ...
    """
    def decorator(fn: Callable) -> Callable:
        func_display_name = name or fn.__name__
        get_registry().register(func_display_name, fn)

        if asyncio.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def async_wrapper(*args, **kwargs):
                ctx = _begin_step(func_display_name, fn, args, kwargs)
                result = None
                error = None
                try:
                    result = await fn(*args, **kwargs)
                    return result
                except Exception as e:
                    error = str(e)
                    raise
                finally:
                    _finish_step(ctx, func_display_name, fn, cost, result, error)
            return async_wrapper
        else:
            @functools.wraps(fn)
            def sync_wrapper(*args, **kwargs):
                ctx = _begin_step(func_display_name, fn, args, kwargs)
                result = None
                error = None
                try:
                    result = fn(*args, **kwargs)
                    return result
                except Exception as e:
                    error = str(e)
                    raise
                finally:
                    _finish_step(ctx, func_display_name, fn, cost, result, error)
            return sync_wrapper

    if func is not None:
        return decorator(func)
    return decorator
