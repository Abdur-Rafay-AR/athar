import asyncio
import hashlib
import inspect
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Union

from ..core.registry import get_registry
from ..core.serialization import (
    canonical_json_dumps,
    capture_environment_state,
    capture_rng_state,
    serialize_value,
)
from ..core.tracer import (
    get_active_branch_id,
    get_active_parent_node_id,
    get_active_trace_id,
    get_trace_store,
)
from ..storage.sqlite_store import TraceStore

try:
    from langchain_core.callbacks.base import BaseCallbackHandler
except ImportError:
    # Graceful fallback: class can operate standalone without hard langchain dependency
    class BaseCallbackHandler:
        pass


def _compute_hash(inputs_json: str, outputs_json: str) -> str:
    hasher = hashlib.sha256()
    hasher.update(inputs_json.encode("utf-8"))
    hasher.update(outputs_json.encode("utf-8"))
    return hasher.hexdigest()


def _infer_runnable_kind(runnable: Any) -> str:
    cls_name = type(runnable).__name__.lower()
    if hasattr(runnable, "generate") or "llm" in cls_name or "chat" in cls_name:
        return "llm"
    if "tool" in cls_name or (hasattr(runnable, "args_schema") and hasattr(runnable, "description")):
        return "tool"
    return "chain"


def _derive_runnable_name(runnable: Any) -> str:
    return (
        getattr(runnable, "name", None)
        or getattr(runnable, "__name__", None)
        or type(runnable).__name__
    )


def _call_with_optional_callbacks(method: Callable, arg: Any, callback: BaseCallbackHandler, use_config: bool = True) -> Any:
    if use_config:
        try:
            return method(arg, config={"callbacks": [callback]})
        except TypeError:
            return method(arg)
    try:
        return method(arg, callbacks=[callback])
    except TypeError:
        return method(arg)


async def _acall_with_optional_callbacks(method: Callable, arg: Any, callback: BaseCallbackHandler, use_config: bool = True) -> Any:
    if use_config:
        try:
            return await method(arg, config={"callbacks": [callback]})
        except TypeError:
            return await method(arg)
    try:
        return await method(arg, callbacks=[callback])
    except TypeError:
        return await method(arg)


def _prepare_runnable_input(kind: str, args: tuple, kwargs: Dict[str, Any]) -> Any:
    if kind == "tool":
        if len(args) == 1 and not kwargs:
            return args[0]
        if "inputs" in kwargs and kwargs["inputs"] is not None:
            return kwargs["inputs"]
        if "input" in kwargs and len(kwargs) == 1:
            return kwargs["input"]
        return kwargs if kwargs else (args[0] if args else "")

    if kind == "llm":
        if len(args) == 1 and not kwargs:
            return args[0]
        if "messages" in kwargs:
            msgs = kwargs["messages"]
            if isinstance(msgs, list) and len(msgs) == 1 and isinstance(msgs[0], list):
                return msgs[0]
            return msgs
        if "prompts" in kwargs:
            prompts = kwargs["prompts"]
            if isinstance(prompts, list) and len(prompts) == 1:
                return prompts[0]
            return prompts
        return kwargs if kwargs else (args[0] if args else "")

    # chain / graph / generic runnable
    if len(args) == 1 and not kwargs:
        return args[0]
    if kwargs:
        return kwargs
    return args[0] if args else {}


def _build_replay_callable(runnable: Any, kind: str, store: TraceStore) -> tuple:
    """
    Creates a FunctionRegistry-compatible callable for a LangChain/LangGraph runnable
    that preserves the active ReplayScope when invoked by execute_replay.
    """
    has_invoke = hasattr(runnable, "invoke") and callable(runnable.invoke)
    has_ainvoke = hasattr(runnable, "ainvoke") and callable(runnable.ainvoke)
    has_run = hasattr(runnable, "run") and callable(runnable.run)
    has_arun = hasattr(runnable, "arun") and callable(runnable.arun)
    is_async_fn = (has_ainvoke and not has_invoke) or (
        callable(runnable) and asyncio.iscoroutinefunction(getattr(runnable, "__call__", runnable))
    )

    def _make_replay_handler() -> Optional["AtharCallbackHandler"]:
        active_trace = get_active_trace_id()
        if not active_trace:
            return None
        active_parent = get_active_parent_node_id()
        active_branch = get_active_branch_id()
        active_store = get_trace_store() or store
        return AtharCallbackHandler(
            trace_id=active_trace,
            store=active_store,
            branch_id=active_branch,
            _root_parent_node_id=active_parent,
            _skip_root_insert=True,
        )

    if is_async_fn:
        async def async_adapter(*args, **kwargs):
            cb = _make_replay_handler()
            inp = _prepare_runnable_input(kind, args, kwargs)
            if has_ainvoke:
                if cb is not None:
                    return await _acall_with_optional_callbacks(runnable.ainvoke, inp, cb, use_config=True)
                return await runnable.ainvoke(inp)
            if has_arun:
                if cb is not None:
                    return await _acall_with_optional_callbacks(runnable.arun, inp, cb, use_config=False)
                return await runnable.arun(inp)
            if args or not kwargs:
                return await runnable(*args, **kwargs)
            try:
                return await runnable(**kwargs)
            except TypeError:
                return await runnable(inp)

        return async_adapter, True

    def sync_adapter(*args, **kwargs):
        cb = _make_replay_handler()
        inp = _prepare_runnable_input(kind, args, kwargs)

        if kind == "llm" and hasattr(runnable, "generate") and "prompts" in kwargs and isinstance(kwargs["prompts"], list):
            if cb is not None:
                try:
                    return runnable.generate(kwargs["prompts"], callbacks=[cb])
                except TypeError:
                    return runnable.generate(kwargs["prompts"])
            return runnable.generate(kwargs["prompts"])

        if has_invoke:
            if cb is not None:
                return _call_with_optional_callbacks(runnable.invoke, inp, cb, use_config=True)
            return runnable.invoke(inp)

        if has_run:
            if cb is not None:
                return _call_with_optional_callbacks(runnable.run, inp, cb, use_config=False)
            return runnable.run(inp)

        if callable(runnable):
            if args or not kwargs:
                return runnable(*args, **kwargs)
            try:
                return runnable(**kwargs)
            except TypeError:
                return runnable(inp)

        raise TypeError(f"Registered runnable {runnable!r} is neither a Runnable nor callable.")

    return sync_adapter, False


class WrappedRunnable:
    """Thin proxy around a LangChain/LangGraph runnable that auto-attaches AtharCallbackHandler."""
    def __init__(self, runnable: Any, handler: "AtharCallbackHandler"):
        self._runnable = runnable
        self._handler = handler

    def _inject_config(self, config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        cfg = dict(config or {})
        callbacks = list(cfg.get("callbacks") or [])
        if self._handler not in callbacks:
            callbacks.append(self._handler)
        cfg["callbacks"] = callbacks
        return cfg

    def invoke(self, input_data: Any, config: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
        return self._runnable.invoke(input_data, config=self._inject_config(config), **kwargs)

    async def ainvoke(self, input_data: Any, config: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
        return await self._runnable.ainvoke(input_data, config=self._inject_config(config), **kwargs)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._runnable, item)


class AtharCallbackHandler(BaseCallbackHandler):
    """
    Universal LangChain & LangGraph callback handler for Athar.
    Captures LLM calls, chat models, chain invocations, tool executions, and errors
    directly into Athar's local SQLite trace store, and registers provided runnables
    in FunctionRegistry for live time-travel replay.

    Usage:
        from athar.adapters import AtharCallbackHandler

        handler = AtharCallbackHandler(trace_name="Research Agent Run", runnables={"ResearchChain": chain})
        chain.invoke({"topic": "AI"}, config={"callbacks": [handler]})
    """
    def __init__(
        self,
        trace_id: Optional[str] = None,
        trace_name: Optional[str] = None,
        store: Optional[TraceStore] = None,
        runnables: Optional[Union[Dict[str, Any], Iterable[Any]]] = None,
        branch_id: Optional[str] = None,
        _root_parent_node_id: Optional[str] = None,
        _skip_root_insert: bool = False,
    ):
        super().__init__()
        self.store = store or get_trace_store()
        self.trace_id = trace_id or f"trace_{uuid.uuid4().hex[:12]}"
        self.trace_name = trace_name or f"LangChain Run: {self.trace_id[:8]}"
        self.branch_id = branch_id
        self._root_parent_node_id = _root_parent_node_id
        self._skip_root_insert = _skip_root_insert
        self._root_run_key: Optional[str] = None
        self._lock = threading.RLock()

        self.store.ensure_trace(self.trace_id, name=self.trace_name)

        # Map run_id -> active step metadata
        self._runs: Dict[str, Dict[str, Any]] = {}

        if runnables is not None:
            if isinstance(runnables, dict):
                for name, obj in runnables.items():
                    self.register_runnable(name, obj)
            else:
                for obj in runnables:
                    self.register_runnable(obj)

    def register_runnable(
        self,
        name_or_runnable: Any,
        runnable: Optional[Any] = None,
        kind: Optional[str] = None,
    ) -> str:
        """
        Registers a LangChain/LangGraph runnable or callable into FunctionRegistry
        so nodes captured by this handler can execute live on replay.
        """
        if runnable is None:
            target = name_or_runnable
            base_name = _derive_runnable_name(target)
        else:
            target = runnable
            base_name = str(name_or_runnable)

        inferred_kind = kind
        if inferred_kind is None:
            if base_name.startswith(("chain:", "tool:", "llm:")):
                inferred_kind = base_name.split(":", 1)[0]
            else:
                inferred_kind = _infer_runnable_kind(target)

        adapter_fn, is_async = _build_replay_callable(target, inferred_kind, self.store)
        registry = get_registry()
        meta = {"adapter": "langchain", "kind": inferred_kind}

        if base_name.startswith(("chain:", "tool:", "llm:")):
            registry.register(base_name, adapter_fn, is_async=is_async, metadata=meta)
            return base_name

        prefixed = f"{inferred_kind}:{base_name}"
        registry.register(prefixed, adapter_fn, is_async=is_async, metadata=meta)
        registry.register(base_name, adapter_fn, is_async=is_async, metadata=meta)
        return prefixed

    def wrap(self, runnable: Any, name: Optional[str] = None, kind: Optional[str] = None) -> WrappedRunnable:
        """Registers a runnable in FunctionRegistry and returns a wrapper that injects this handler."""
        self.register_runnable(name or _derive_runnable_name(runnable), runnable, kind=kind)
        return WrappedRunnable(runnable, self)

    def _auto_register_from_callback(
        self,
        func_name: str,
        kind: str,
        serialized: Dict[str, Any],
        kwargs: Dict[str, Any],
    ) -> None:
        registry = get_registry()
        if registry.is_registered(func_name):
            return
        candidate = (
            kwargs.get("runnable")
            or kwargs.get("func")
            or kwargs.get("callable")
            or (serialized.get("runnable") if isinstance(serialized, dict) else None)
            or (serialized.get("func") if isinstance(serialized, dict) else None)
        )
        if candidate is not None and (
            callable(candidate)
            or hasattr(candidate, "invoke")
            or hasattr(candidate, "ainvoke")
            or hasattr(candidate, "run")
        ):
            self.register_runnable(func_name, candidate, kind=kind)

    def _build_state_snapshot(
        self,
        serialized: Dict[str, Any],
        input_data: Any,
        kwargs: Dict[str, Any],
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        snapshot: Dict[str, Any] = {
            "serialized": serialize_value(serialized or {}),
            "inputs": serialize_value(input_data),
            "tags": serialize_value(kwargs.get("tags", [])),
            "metadata": serialize_value(kwargs.get("metadata", {})),
            "invocation_params": serialize_value(kwargs.get("invocation_params", {})),
            "rng": capture_rng_state(),
            "environment": capture_environment_state(),
        }
        if extra:
            snapshot.update(extra)
        return snapshot

    def _start_run(
        self,
        *,
        kind: str,
        name: str,
        serialized: Dict[str, Any],
        input_data: Any,
        run_id: Any,
        parent_run_id: Optional[Any],
        kwargs: Dict[str, Any],
    ) -> None:
        run_key = str(run_id)
        func_name = f"{kind}:{name}"
        self._auto_register_from_callback(func_name, kind, serialized, kwargs)

        with self._lock:
            trace_id = self.trace_id
            branch_id = self.branch_id or get_active_branch_id() or "main"
            parent_key = str(parent_run_id) if parent_run_id else None

            if parent_key and parent_key in self._runs:
                parent_node_id = self._runs[parent_key]["node_id"]
            elif self._root_parent_node_id is not None:
                parent_node_id = self._root_parent_node_id
            else:
                parent_node_id = get_active_parent_node_id()

            skip_insert = False
            if self._skip_root_insert and self._root_run_key is None and parent_key is None:
                self._root_run_key = run_key
                node_id = self._root_parent_node_id or f"node_{uuid.uuid4().hex[:12]}"
                skip_insert = True
                seq_num = None
            else:
                node_id = f"node_{uuid.uuid4().hex[:12]}"
                seq_num = self.store.allocate_seq_num(trace_id)

            self._runs[run_key] = {
                "node_id": node_id,
                "trace_id": trace_id,
                "branch_id": branch_id,
                "parent_node_id": parent_node_id,
                "func_name": func_name,
                "input_data": serialize_value(input_data),
                "state_snapshot": self._build_state_snapshot(serialized, input_data, kwargs),
                "start_time": time.time(),
                "seq_num": seq_num,
                "skip_insert": skip_insert,
            }

    def _finish_run(
        self,
        *,
        run_id: Any,
        output_payload: Dict[str, Any],
        cost: float = 0.0,
        snapshot_extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        run_key = str(run_id)
        with self._lock:
            run_info = self._runs.pop(run_key, None)
        if not run_info or run_info.get("skip_insert"):
            return

        latency = round(time.time() - run_info["start_time"], 4)
        encoded_output = serialize_value(output_payload)
        input_json = canonical_json_dumps(run_info["input_data"])
        output_json = canonical_json_dumps(encoded_output)
        step_hash = _compute_hash(input_json, output_json)

        state_snapshot = dict(run_info["state_snapshot"])
        if snapshot_extra:
            state_snapshot.update(snapshot_extra)

        self.store.insert_node(
            node_id=run_info["node_id"],
            trace_id=run_info["trace_id"],
            parent_node_id=run_info["parent_node_id"],
            func_name=run_info["func_name"],
            input_data=run_info["input_data"],
            output_data=encoded_output,
            state_snapshot=state_snapshot,
            latency=latency,
            cost=cost,
            step_hash=step_hash,
            branch_id=run_info["branch_id"],
            seq_num=run_info["seq_num"],
        )

    def on_chain_start(
        self,
        serialized: Dict[str, Any],
        inputs: Dict[str, Any],
        *,
        run_id: Any,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any
    ) -> None:
        name = (serialized or {}).get("name") or (serialized or {}).get("id", ["Chain"])[-1]
        self._start_run(
            kind="chain",
            name=name,
            serialized=serialized,
            input_data=inputs,
            run_id=run_id,
            parent_run_id=parent_run_id,
            kwargs=kwargs,
        )

    def on_chain_end(self, outputs: Dict[str, Any], *, run_id: Any, **kwargs: Any) -> None:
        self._finish_run(run_id=run_id, output_payload={"result": outputs, "error": None})

    def on_chain_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        self._finish_run(run_id=run_id, output_payload={"result": None, "error": str(error)})

    def on_tool_start(
        self,
        serialized: Dict[str, Any],
        input_str: str,
        *,
        run_id: Any,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any
    ) -> None:
        name = (serialized or {}).get("name") or (serialized or {}).get("id", ["Tool"])[-1]
        payload: Dict[str, Any] = {"input": input_str}
        if "inputs" in kwargs and kwargs["inputs"] is not None:
            payload["inputs"] = kwargs["inputs"]
        self._start_run(
            kind="tool",
            name=name,
            serialized=serialized,
            input_data=payload,
            run_id=run_id,
            parent_run_id=parent_run_id,
            kwargs=kwargs,
        )

    def on_tool_end(self, output: Any, *, run_id: Any, **kwargs: Any) -> None:
        self._finish_run(run_id=run_id, output_payload={"result": output, "error": None})

    def on_tool_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        self._finish_run(run_id=run_id, output_payload={"result": None, "error": str(error)})

    def on_llm_start(
        self,
        serialized: Dict[str, Any],
        prompts: List[str],
        *,
        run_id: Any,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any
    ) -> None:
        name = (serialized or {}).get("name") or (serialized or {}).get("id", ["LLM"])[-1]
        self._start_run(
            kind="llm",
            name=name,
            serialized=serialized,
            input_data={"prompts": prompts},
            run_id=run_id,
            parent_run_id=parent_run_id,
            kwargs=kwargs,
        )

    def on_chat_model_start(
        self,
        serialized: Dict[str, Any],
        messages: List[List[Any]],
        *,
        run_id: Any,
        parent_run_id: Optional[Any] = None,
        **kwargs: Any
    ) -> None:
        name = (serialized or {}).get("name") or (serialized or {}).get("id", ["ChatModel"])[-1]
        self._start_run(
            kind="llm",
            name=name,
            serialized=serialized,
            input_data={"messages": messages},
            run_id=run_id,
            parent_run_id=parent_run_id,
            kwargs=kwargs,
        )

    def on_llm_end(self, response: Any, *, run_id: Any, **kwargs: Any) -> None:
        generations = []
        if hasattr(response, "generations"):
            for gen_list in response.generations:
                for gen in gen_list:
                    generations.append(getattr(gen, "text", str(gen)))
        else:
            generations = [str(response)]

        llm_output = getattr(response, "llm_output", {}) or {}
        token_usage = llm_output.get("token_usage", {})
        cost = token_usage.get("total_tokens", 0) * 0.000002

        output_payload = {
            "generations": generations,
            "token_usage": token_usage,
            "error": None,
        }
        self._finish_run(
            run_id=run_id,
            output_payload=output_payload,
            cost=cost,
            snapshot_extra={"token_usage": token_usage},
        )

    def on_llm_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        self._finish_run(
            run_id=run_id,
            output_payload={"generations": [], "token_usage": {}, "error": str(error)},
            snapshot_extra={"token_usage": {}},
        )
