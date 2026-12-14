import unittest
import asyncio
import os
import tempfile
from athar.core.tracer import traced, TracerContext, set_trace_store
from athar.storage.sqlite_store import TraceStore

class TestTracer(unittest.TestCase):
    def setUp(self):
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        self.store = TraceStore(db_path=self.temp_db_path)
        set_trace_store(self.store)

    def tearDown(self):
        if hasattr(self.store._local, "conn"):
            self.store._local.conn.close()
            delattr(self.store._local, "conn")
        os.close(self.temp_db_fd)
        try:
            os.remove(self.temp_db_path)
        except PermissionError:
            pass

    def test_sync_traced_execution(self):
        @traced
        def add(a: int, b: int) -> int:
            return a + b

        result = add(2, 3)
        self.assertEqual(result, 5)

        traces = self.store.list_traces()
        self.assertEqual(len(traces), 1)
        nodes = self.store.get_nodes(traces[0]["trace_id"])
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["func_name"], "add")
        self.assertEqual(nodes[0]["output_data"]["result"], 5)
        self.assertTrue(nodes[0]["step_hash"])

    def test_async_traced_execution(self):
        @traced
        async def fetch_data(key: str):
            await asyncio.sleep(0.01)
            return {"key": key, "val": 42}

        res = asyncio.run(fetch_data("alpha"))
        self.assertEqual(res["val"], 42)

        traces = self.store.list_traces()
        self.assertEqual(len(traces), 1)
        nodes = self.store.get_nodes(traces[0]["trace_id"])
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["func_name"], "fetch_data")
        self.assertEqual(nodes[0]["output_data"]["result"]["val"], 42)

    def test_traced_error_capture(self):
        @traced
        def failing_tool():
            raise ValueError("Something went wrong in the tool")

        with self.assertRaises(ValueError):
            failing_tool()

        traces = self.store.list_traces()
        nodes = self.store.get_nodes(traces[0]["trace_id"])
        self.assertEqual(len(nodes), 1)
        self.assertIn("Something went wrong", nodes[0]["output_data"]["error"])

    def test_nested_agent_hierarchy(self):
        @traced
        def tool_call(q: str):
            return f"Answer for {q}"

        @traced
        def agent_orchestrator(task: str):
            ans = tool_call(task)
            return f"Final: {ans}"

        with TracerContext(trace_id="session_hierarchical", name="Hierarchy Test"):
            res = agent_orchestrator("What is the meaning?")
            self.assertIn("Final: Answer", res)

        nodes = self.store.get_nodes("session_hierarchical")
        self.assertEqual(len(nodes), 2)

        # Child node (tool_call) should have parent_node_id equal to orchestrator's node_id
        parent_node = [n for n in nodes if n["func_name"] == "agent_orchestrator"][0]
        child_node = [n for n in nodes if n["func_name"] == "tool_call"][0]

        self.assertIsNone(parent_node["parent_node_id"])
        self.assertEqual(child_node["parent_node_id"], parent_node["node_id"])
        # Parent started first, so monotonic seq_num orders parent before child
        self.assertEqual(nodes[0]["func_name"], "agent_orchestrator")
        self.assertEqual(nodes[1]["func_name"], "tool_call")

    def test_lossless_serialization_and_rich_state_capture(self):
        import dataclasses
        import datetime
        import decimal
        import enum
        import pathlib
        import random
        import uuid

        class Mode(enum.Enum):
            FAST = "fast"
            ACCURATE = "accurate"

        @dataclasses.dataclass
        class AgentPayload:
            when: datetime.datetime
            tags: set
            raw: bytes
            amount: decimal.Decimal
            mode: Mode
            uid: uuid.UUID
            location: pathlib.Path

        shared_counter = {"count": 10}
        os.environ["ATHAR_TEST_ENV_VAR"] = "env_alpha"
        random.seed(12345)

        try:
            @traced
            def rich_step(payload: AgentPayload, extra: tuple):
                shared_counter["count"] += 1
                roll = random.randint(1, 100000)
                return {
                    "when": payload.when,
                    "tags": payload.tags,
                    "raw": payload.raw,
                    "amount": payload.amount,
                    "mode": payload.mode,
                    "uid": payload.uid,
                    "location": payload.location,
                    "extra": extra,
                    "roll": roll,
                    "env": os.environ["ATHAR_TEST_ENV_VAR"],
                    "counter": shared_counter["count"],
                }

            uid = uuid.UUID("12345678-1234-5678-1234-567812345678")
            dt = datetime.datetime(2026, 5, 1, 12, 30, 0)
            p = AgentPayload(
                when=dt,
                tags={"a", "b"},
                raw=b"\x00\x01abc",
                amount=decimal.Decimal("19.95"),
                mode=Mode.ACCURATE,
                uid=uid,
                location=pathlib.Path("docs/spec.md"),
            )
            res = rich_step(p, ("x", 42))
            self.assertEqual(res["counter"], 11)

            traces = self.store.list_traces()
            node = self.store.get_nodes(traces[0]["trace_id"])[0]
            snap = node["state_snapshot"]

            # Verify RNG, environment, and shared state captured
            self.assertIn("rng", snap)
            self.assertIn("python_random", snap["rng"])
            self.assertIn("environment", snap)
            self.assertEqual(snap["environment"]["vars"]["ATHAR_TEST_ENV_VAR"], "env_alpha")
            self.assertIn("shared_state", snap)
            self.assertEqual(snap["shared_state"]["nonlocals"]["shared_counter"]["count"], 10)
            self.assertEqual(snap["shared_state_after"]["nonlocals"]["shared_counter"]["count"], 11)

            # Verify lossless deserialization of input payload
            from athar.core.serialization import deserialize_value
            restored_args = deserialize_value(node["input_data"]["args"])
            self.assertIsInstance(restored_args[0], AgentPayload)
            self.assertEqual(restored_args[0].when, dt)
            self.assertEqual(restored_args[0].tags, {"a", "b"})
            self.assertEqual(restored_args[0].raw, b"\x00\x01abc")
            self.assertEqual(restored_args[0].amount, decimal.Decimal("19.95"))
            self.assertEqual(restored_args[0].mode, Mode.ACCURATE)
            self.assertEqual(restored_args[0].uid, uid)
            self.assertIsInstance(restored_args[1], tuple)
            self.assertEqual(restored_args[1], ("x", 42))
        finally:
            os.environ.pop("ATHAR_TEST_ENV_VAR", None)

if __name__ == "__main__":
    unittest.main()
