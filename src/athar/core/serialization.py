import base64
import copy
import dataclasses
import datetime
import decimal
import enum
import hashlib
import importlib
import inspect
import json
import math
import os
import pathlib
import random
import re
import sys
import types
import uuid
import weakref
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

_TYPE_TAG = "__athar_type__"
_KNOWN_TYPES: "weakref.WeakValueDictionary[Tuple[str, str], type]" = weakref.WeakValueDictionary()


def _register_type(cls: type) -> None:
    """Tracks seen classes weakly so even locally scoped types can be reconstructed in-process."""
    try:
        _KNOWN_TYPES[(cls.__module__, cls.__qualname__)] = cls
    except TypeError:
        pass


def _resolve_type(module_name: str, qualname: str) -> Optional[type]:
    """Resolves a class from in-process cache or module attributes without dynamic code execution."""
    cls = _KNOWN_TYPES.get((module_name, qualname))
    if cls is not None:
        return cls
    if "<locals>" in qualname or not module_name:
        return None
    try:
        mod = sys.modules.get(module_name) or importlib.import_module(module_name)
        obj: Any = mod
        for part in qualname.split("."):
            obj = getattr(obj, part)
        if isinstance(obj, type):
            return obj
    except Exception:
        return None
    return None


def _is_pydantic_model(obj: Any) -> bool:
    return hasattr(obj, "model_dump") and callable(getattr(obj, "model_dump")) or (
        hasattr(obj, "dict") and hasattr(obj, "__fields__")
    )


def serialize_value(obj: Any, _seen: Optional[Set[int]] = None) -> Any:
    """
    Losslessly encodes Python values into JSON-compatible structures with type tags
    so non-JSON types can be reconstructed faithfully during replay.
    """
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj

    if isinstance(obj, float):
        if math.isnan(obj):
            return {_TYPE_TAG: "float", "value": "nan"}
        if math.isinf(obj):
            return {_TYPE_TAG: "float", "value": "inf" if obj > 0 else "-inf"}
        return obj

    if isinstance(obj, complex):
        return {_TYPE_TAG: "complex", "real": obj.real, "imag": obj.imag}

    if isinstance(obj, bytes):
        return {_TYPE_TAG: "bytes", "base64": base64.b64encode(obj).decode("ascii")}

    if isinstance(obj, bytearray):
        return {_TYPE_TAG: "bytearray", "base64": base64.b64encode(bytes(obj)).decode("ascii")}

    if isinstance(obj, datetime.datetime):
        return {_TYPE_TAG: "datetime", "value": obj.isoformat()}

    if isinstance(obj, datetime.date):
        return {_TYPE_TAG: "date", "value": obj.isoformat()}

    if isinstance(obj, datetime.time):
        return {_TYPE_TAG: "time", "value": obj.isoformat()}

    if isinstance(obj, datetime.timedelta):
        return {_TYPE_TAG: "timedelta", "seconds": obj.total_seconds()}

    if isinstance(obj, uuid.UUID):
        return {_TYPE_TAG: "uuid", "value": str(obj)}

    if isinstance(obj, decimal.Decimal):
        return {_TYPE_TAG: "decimal", "value": str(obj)}

    if isinstance(obj, pathlib.PurePath):
        return {_TYPE_TAG: "path", "value": str(obj)}

    if isinstance(obj, re.Pattern):
        return {_TYPE_TAG: "regex", "pattern": obj.pattern, "flags": obj.flags}

    if isinstance(obj, enum.Enum):
        cls = type(obj)
        _register_type(cls)
        return {
            _TYPE_TAG: "enum",
            "module": cls.__module__,
            "qualname": cls.__qualname__,
            "name": obj.name,
            "value": serialize_value(obj.value, _seen),
        }

    # Cycle guard for container / object graphs
    seen = _seen if _seen is not None else set()
    obj_id = id(obj)
    if obj_id in seen:
        return {_TYPE_TAG: "cycle_ref", "repr": repr(obj)}

    if isinstance(obj, list):
        seen.add(obj_id)
        try:
            return [serialize_value(item, seen) for item in obj]
        finally:
            seen.discard(obj_id)

    if isinstance(obj, tuple):
        seen.add(obj_id)
        try:
            return {_TYPE_TAG: "tuple", "items": [serialize_value(item, seen) for item in obj]}
        finally:
            seen.discard(obj_id)

    if isinstance(obj, (set, frozenset)):
        seen.add(obj_id)
        try:
            tag = "frozenset" if isinstance(obj, frozenset) else "set"
            items = [serialize_value(item, seen) for item in sorted(obj, key=lambda x: repr(x))]
            return {_TYPE_TAG: tag, "items": items}
        finally:
            seen.discard(obj_id)

    if isinstance(obj, dict):
        seen.add(obj_id)
        try:
            if all(isinstance(k, str) for k in obj.keys()):
                encoded = {k: serialize_value(v, seen) for k, v in obj.items()}
                if _TYPE_TAG in encoded:
                    return {_TYPE_TAG: "escaped_dict", "data": encoded}
                return encoded
            return {
                _TYPE_TAG: "dict",
                "items": [[serialize_value(k, seen), serialize_value(v, seen)] for k, v in obj.items()],
            }
        finally:
            seen.discard(obj_id)

    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        cls = type(obj)
        _register_type(cls)
        seen.add(obj_id)
        try:
            fields_data = {
                f.name: serialize_value(getattr(obj, f.name), seen)
                for f in dataclasses.fields(obj)
                if hasattr(obj, f.name)
            }
            return {
                _TYPE_TAG: "dataclass",
                "module": cls.__module__,
                "qualname": cls.__qualname__,
                "fields": fields_data,
            }
        finally:
            seen.discard(obj_id)

    if _is_pydantic_model(obj):
        cls = type(obj)
        _register_type(cls)
        seen.add(obj_id)
        try:
            raw_dump = obj.model_dump() if hasattr(obj, "model_dump") else obj.dict()
            return {
                _TYPE_TAG: "pydantic",
                "module": cls.__module__,
                "qualname": cls.__qualname__,
                "fields": serialize_value(raw_dump, seen),
            }
        finally:
            seen.discard(obj_id)

    if callable(obj) and isinstance(obj, (types.FunctionType, types.MethodType, types.BuiltinFunctionType, type)):
        return {
            _TYPE_TAG: "callable_ref",
            "module": getattr(obj, "__module__", None),
            "qualname": getattr(obj, "__qualname__", getattr(obj, "__name__", repr(obj))),
            "repr": repr(obj),
        }

    # Generic Python object with __dict__ or __slots__
    cls = type(obj)
    _register_type(cls)
    state: Dict[str, Any] = {}
    if hasattr(obj, "__dict__"):
        state = dict(vars(obj))
    elif hasattr(cls, "__slots__"):
        slots = [cls.__slots__] if isinstance(cls.__slots__, str) else cls.__slots__
        for slot in slots:
            if slot not in ("__dict__", "__weakref__") and hasattr(obj, slot):
                state[slot] = getattr(obj, slot)

    if state:
        seen.add(obj_id)
        try:
            return {
                _TYPE_TAG: "object",
                "module": cls.__module__,
                "qualname": cls.__qualname__,
                "state": {str(k): serialize_value(v, seen) for k, v in state.items()},
                "repr": repr(obj),
            }
        finally:
            seen.discard(obj_id)

    return {_TYPE_TAG: "unserializable", "type": f"{cls.__module__}.{cls.__qualname__}", "repr": repr(obj)}


def deserialize_value(data: Any) -> Any:
    """Reconstructs Python values from structures produced by serialize_value."""
    if isinstance(data, list):
        return [deserialize_value(item) for item in data]

    if not isinstance(data, dict):
        return data

    tag = data.get(_TYPE_TAG)
    if tag is None:
        return {k: deserialize_value(v) for k, v in data.items()}

    if tag == "escaped_dict":
        raw = data.get("data", {})
        return {k: deserialize_value(v) for k, v in raw.items()}

    if tag == "float":
        return float(data["value"])

    if tag == "complex":
        return complex(data["real"], data["imag"])

    if tag == "bytes":
        return base64.b64decode(data["base64"].encode("ascii"))

    if tag == "bytearray":
        return bytearray(base64.b64decode(data["base64"].encode("ascii")))

    if tag == "datetime":
        return datetime.datetime.fromisoformat(data["value"])

    if tag == "date":
        return datetime.date.fromisoformat(data["value"])

    if tag == "time":
        return datetime.time.fromisoformat(data["value"])

    if tag == "timedelta":
        return datetime.timedelta(seconds=data["seconds"])

    if tag == "uuid":
        return uuid.UUID(data["value"])

    if tag == "decimal":
        return decimal.Decimal(data["value"])

    if tag == "path":
        return pathlib.Path(data["value"])

    if tag == "regex":
        return re.compile(data["pattern"], data.get("flags", 0))

    if tag == "tuple":
        return tuple(deserialize_value(item) for item in data.get("items", []))

    if tag == "set":
        return set(deserialize_value(item) for item in data.get("items", []))

    if tag == "frozenset":
        return frozenset(deserialize_value(item) for item in data.get("items", []))

    if tag == "dict":
        return {deserialize_value(k): deserialize_value(v) for k, v in data.get("items", [])}

    if tag == "enum":
        cls = _resolve_type(data.get("module", ""), data.get("qualname", ""))
        if cls is not None and issubclass(cls, enum.Enum):
            try:
                return cls[data["name"]]
            except Exception:
                return cls(deserialize_value(data["value"]))
        return deserialize_value(data.get("value"))

    if tag in ("dataclass", "pydantic"):
        fields = {k: deserialize_value(v) for k, v in data.get("fields", {}).items()}
        cls = _resolve_type(data.get("module", ""), data.get("qualname", ""))
        if cls is not None:
            try:
                return cls(**fields)
            except Exception:
                try:
                    instance = cls.__new__(cls)
                    for k, v in fields.items():
                        setattr(instance, k, v)
                    return instance
                except Exception:
                    pass
        return fields

    if tag == "object":
        state = {k: deserialize_value(v) for k, v in data.get("state", {}).items()}
        cls = _resolve_type(data.get("module", ""), data.get("qualname", ""))
        if cls is not None:
            try:
                instance = cls.__new__(cls)
                for k, v in state.items():
                    setattr(instance, k, v)
                return instance
            except Exception:
                pass
        return state

    return data


def canonical_json_dumps(obj: Any) -> str:
    """Serializes any Python object deterministically after lossless type encoding."""
    return json.dumps(serialize_value(obj), sort_keys=True)


def capture_rng_state() -> Dict[str, Any]:
    """Captures Python (and loaded NumPy) RNG state for deterministic replay."""
    rng: Dict[str, Any] = {
        "python_random": serialize_value(random.getstate()),
    }
    np_mod = sys.modules.get("numpy")
    if np_mod is not None and hasattr(np_mod, "random") and hasattr(np_mod.random, "get_state"):
        try:
            alg, keys, pos, has_gauss, cached_gaussian = np_mod.random.get_state()
            rng["numpy_random"] = {
                "alg": alg,
                "keys": keys.tolist(),
                "pos": int(pos),
                "has_gauss": int(has_gauss),
                "cached_gaussian": float(cached_gaussian),
            }
        except Exception:
            pass
    return rng


def restore_rng_state(rng_snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Restores RNG state from a snapshot and returns the previous RNG state."""
    previous = capture_rng_state()
    if not rng_snapshot:
        return previous

    py_state = rng_snapshot.get("python_random")
    if py_state is not None:
        try:
            restored = deserialize_value(py_state)
            # Ensure inner state is a tuple of ints as required by random.setstate
            if isinstance(restored, list):
                restored = tuple(restored)
            if isinstance(restored, tuple) and len(restored) == 3 and isinstance(restored[1], list):
                restored = (restored[0], tuple(restored[1]), restored[2])
            random.setstate(restored)
        except Exception:
            pass

    np_state = rng_snapshot.get("numpy_random")
    np_mod = sys.modules.get("numpy")
    if np_state is not None and np_mod is not None and hasattr(np_mod, "array"):
        try:
            np_mod.random.set_state((
                np_state["alg"],
                np_mod.array(np_state["keys"], dtype=np_mod.uint32),
                np_state["pos"],
                np_state["has_gauss"],
                np_state["cached_gaussian"],
            ))
        except Exception:
            pass

    return previous


def capture_environment_state() -> Dict[str, Any]:
    """Captures process environment variables, working directory, and an env hash."""
    env_vars = dict(os.environ)
    env_hash = hashlib.sha256(
        json.dumps(sorted(env_vars.items()), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    return {
        "cwd": os.getcwd(),
        "env_hash": env_hash,
        "vars": env_vars,
    }


def restore_environment_state(env_snapshot: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Temporarily applies snapshot environment variables and returns the prior os.environ dict."""
    previous = dict(os.environ)
    if not env_snapshot:
        return previous
    snap_vars = env_snapshot.get("vars")
    if isinstance(snap_vars, dict):
        os.environ.clear()
        os.environ.update({str(k): str(v) for k, v in snap_vars.items()})
    return previous


def _is_state_value(val: Any) -> bool:
    """Filters out modules, classes, and functions when capturing shared closure/global state."""
    if isinstance(val, (types.ModuleType, type, types.FunctionType, types.MethodType, types.BuiltinFunctionType)):
        return False
    # Skip wrapped @traced functions or lock/store internals
    if hasattr(val, "__wrapped__") and callable(val):
        return False
    return True


def capture_shared_state(func: Callable) -> Dict[str, Any]:
    """
    Inspects closure nonlocals, referenced module globals, and bound instance state
    for a callable without capturing unrelated module symbols.
    """
    shared: Dict[str, Any] = {"globals": {}, "nonlocals": {}}
    target = inspect.unwrap(func)
    bound_self = getattr(func, "__self__", None) or getattr(target, "__self__", None)

    if bound_self is not None and hasattr(bound_self, "__dict__"):
        shared["self_state"] = {
            k: serialize_value(v)
            for k, v in vars(bound_self).items()
            if _is_state_value(v)
        }

    code_fn = getattr(target, "__func__", target)
    if inspect.isfunction(code_fn):
        try:
            cvars = inspect.getclosurevars(code_fn)
            for k, v in cvars.nonlocals.items():
                if _is_state_value(v):
                    shared["nonlocals"][k] = serialize_value(v)
            for k, v in cvars.globals.items():
                if not k.startswith("__") and _is_state_value(v):
                    shared["globals"][k] = serialize_value(v)
        except Exception:
            pass

    return {k: v for k, v in shared.items() if v}


def restore_callable_shared_state(
    func: Callable,
    shared_snapshot: Optional[Dict[str, Any]],
) -> List[Tuple[Any, Any]]:
    """
    Restores mutable container/global shared state for a callable from a snapshot,
    returning rollback handles so the caller can revert changes after replay.
    """
    if not shared_snapshot:
        return []

    rollbacks: List[Tuple[Any, Any]] = []
    target = inspect.unwrap(func)
    bound_self = getattr(func, "__self__", None) or getattr(target, "__self__", None)

    if bound_self is not None and hasattr(bound_self, "__dict__") and "self_state" in shared_snapshot:
        prev_self = copy.deepcopy(vars(bound_self))
        rollbacks.append(("self", (bound_self, prev_self)))
        for k, v in shared_snapshot["self_state"].items():
            setattr(bound_self, k, deserialize_value(v))

    code_fn = getattr(target, "__func__", target)
    if inspect.isfunction(code_fn):
        try:
            cvars = inspect.getclosurevars(code_fn)
        except Exception:
            return rollbacks

        # Restore mutable containers in nonlocals in-place (dict / list / set / object __dict__)
        for k, encoded in shared_snapshot.get("nonlocals", {}).items():
            if k in cvars.nonlocals:
                live_obj = cvars.nonlocals[k]
                restored_obj = deserialize_value(encoded)
                _apply_in_place_restore(live_obj, restored_obj, rollbacks)

        # Restore globals in function's __globals__
        fn_globals = getattr(code_fn, "__globals__", None)
        if isinstance(fn_globals, dict):
            for k, encoded in shared_snapshot.get("globals", {}).items():
                if k in fn_globals:
                    live_obj = fn_globals[k]
                    restored_obj = deserialize_value(encoded)
                    if isinstance(live_obj, (dict, list, set)) and type(live_obj) is type(restored_obj):
                        _apply_in_place_restore(live_obj, restored_obj, rollbacks)
                    else:
                        rollbacks.append(("global_key", (fn_globals, k, fn_globals[k])))
                        fn_globals[k] = restored_obj

    return rollbacks


def _apply_in_place_restore(live_obj: Any, restored_obj: Any, rollbacks: List[Tuple[Any, Any]]) -> None:
    if isinstance(live_obj, dict) and isinstance(restored_obj, dict):
        rollbacks.append(("dict", (live_obj, copy.deepcopy(live_obj))))
        live_obj.clear()
        live_obj.update(restored_obj)
    elif isinstance(live_obj, list) and isinstance(restored_obj, list):
        rollbacks.append(("list", (live_obj, list(live_obj))))
        live_obj[:] = restored_obj
    elif isinstance(live_obj, set) and isinstance(restored_obj, set):
        rollbacks.append(("set", (live_obj, set(live_obj))))
        live_obj.clear()
        live_obj.update(restored_obj)
    elif hasattr(live_obj, "__dict__") and type(live_obj) is type(restored_obj):
        rollbacks.append(("self", (live_obj, copy.deepcopy(vars(live_obj)))))
        live_obj.__dict__.clear()
        live_obj.__dict__.update(vars(restored_obj))


def rollback_shared_state(rollbacks: List[Tuple[Any, Any]]) -> None:
    """Reverts changes made by restore_callable_shared_state."""
    for kind, payload in reversed(rollbacks):
        if kind == "dict":
            target_dict, prev = payload
            target_dict.clear()
            target_dict.update(prev)
        elif kind == "list":
            target_list, prev = payload
            target_list[:] = prev
        elif kind == "set":
            target_set, prev = payload
            target_set.clear()
            target_set.update(prev)
        elif kind == "self":
            target_obj, prev_dict = payload
            target_obj.__dict__.clear()
            target_obj.__dict__.update(prev_dict)
        elif kind == "global_key":
            fn_globals, key, prev_val = payload
            fn_globals[key] = prev_val
