import unittest
import asyncio
import os
import tempfile
from athar.core.tracer import traced, set_trace_store
from athar.core.registry import get_registry
from athar.core.replayer import execute_replay
from athar.storage.sqlite_store import TraceStore

class TestDynamicReplay(unittest.TestCase):
    def setUp(self):
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        self.store = TraceStore(db_path=self.temp_db_path)
        set_trace_store(self.store)
        get_registry().clear()

    def tearDown(self):
        if hasattr(self.store._local, "conn"):
            self.store._local.conn.close()
            delattr(self.store._local, "conn")
        os.close(self.temp_db_fd)
        try:
            os.remove(self.temp_db_path)
        except PermissionError:
            pass
        get_registry().clear()

    def test_live_sync_replay(self):
        call_count = 0

        @traced
        def multiply(x: int, y: int) -> int:
            nonlocal call_count
            call_count += 1
            return x * y

        # Run 1: initial run
        res = multiply(3, 4)
        self.assertEqual(res, 12)
        self.assertEqual(call_count, 1)

        traces = self.store.list_traces()
        nodes = self.store.get_nodes(traces[0]["trace_id"])
        original_node_id = nodes[0]["node_id"]

        # Run 2: Replay with mutated inputs (x=5, y=10)
        replay_res = execute_replay(
            store=self.store,
            node_id=original_node_id,
            mutated_input={"kwargs": {"x": 5, "y": 10}},
            branch_name="experiment_5x10"
        )

        self.assertEqual(call_count, 2)  # Real Python function executed again!
        self.assertEqual(replay_res["execution_mode"], "live_executed")
        self.assertEqual(replay_res["result"], 50)
        self.assertEqual(replay_res["branch_id"], "experiment_5x10")

        # Verify new branch node in database
        updated_nodes = self.store.get_nodes(traces[0]["trace_id"])
        self.assertEqual(len(updated_nodes), 2)
        forked_node = [n for n in updated_nodes if n["branch_id"] == "experiment_5x10"][0]
        self.assertEqual(forked_node["output_data"]["result"], 50)

    def test_live_async_replay(self):
        @traced
        async def async_summarize(text: str) -> str:
            await asyncio.sleep(0.01)
            return f"Summary: {text.upper()}"

        asyncio.run(async_summarize("original text"))
        traces = self.store.list_traces()
        original_node = self.store.get_nodes(traces[0]["trace_id"])[0]

        # Replay with mutated text
        replay_res = execute_replay(
            store=self.store,
            node_id=original_node["node_id"],
            mutated_input={"kwargs": {"text": "mutated prompt"}},
            branch_name="async_branch"
        )

        self.assertEqual(replay_res["execution_mode"], "live_executed")
        self.assertEqual(replay_res["result"], "Summary: MUTATED PROMPT")

    def test_live_replay_exception_capture(self):
        @traced
        def divide(a: int, b: int) -> float:
            return a / b

        divide(10, 2)
        traces = self.store.list_traces()
        orig_node = self.store.get_nodes(traces[0]["trace_id"])[0]

        # Mutate b to 0 to trigger ZeroDivisionError on replay
        replay_res = execute_replay(
            store=self.store,
            node_id=orig_node["node_id"],
            mutated_input={"kwargs": {"a": 10, "b": 0}}
        )

        self.assertEqual(replay_res["execution_mode"], "live_error")
        self.assertIn("division by zero", replay_res["error"])

    def test_fallback_simulation_when_not_registered(self):
        # Insert a raw node not in FunctionRegistry
        node_id = self.store.insert_node(
            node_id="unregistered_node",
            trace_id="tr_sim",
            parent_node_id=None,
            func_name="legacy_external_tool",
            input_data={"data": 1},
            output_data={"data": 2}
        )

        replay_res = execute_replay(
            store=self.store,
            node_id=node_id,
            mutated_input={"data": 99}
        )

        self.assertEqual(replay_res["execution_mode"], "state_mutation")
        self.assertIn("logged without active runtime callable", replay_res["result"]["message"])

    def test_cascading_sequential_replay_propagates_outputs(self):
        from athar.core.tracer import TracerContext

        @traced
        def step_fetch(topic: str) -> dict:
            return {"topic": topic, "summary": f"raw_{topic}"}

        @traced
        def step_enrich(summary: str) -> str:
            return f"enriched({summary})"

        @traced
        def step_format(text: str) -> str:
            return f"FINAL:{text}"

        with TracerContext(trace_id="cascade_seq_trace", name="Sequential Cascade"):
            r1 = step_fetch("alpha")
            r2 = step_enrich(r1["summary"])
            r3 = step_format(r2)

        self.assertEqual(r3, "FINAL:enriched(raw_alpha)")
        main_nodes = self.store.get_nodes("cascade_seq_trace")
        self.assertEqual(len(main_nodes), 3)

        # Replay from step_fetch with mutated topic='beta'
        replay_res = execute_replay(
            store=self.store,
            node_id=main_nodes[0]["node_id"],
            mutated_input={"args": ["beta"]},
            branch_name="cf_beta",
        )

        self.assertEqual(replay_res["execution_mode"], "live_executed")
        self.assertEqual(replay_res["cascaded_steps"], 2)
        self.assertEqual(replay_res["final_result"], "FINAL:enriched(raw_beta)")

        all_nodes = self.store.get_nodes("cascade_seq_trace")
        branch_nodes = [n for n in all_nodes if n["branch_id"] == "cf_beta"]
        self.assertEqual(len(branch_nodes), 3)
        self.assertEqual([n["func_name"] for n in branch_nodes], [
            "step_fetch (forked)",
            "step_enrich (forked)",
            "step_format (forked)",
        ])
        self.assertEqual(branch_nodes[-1]["output_data"]["result"], "FINAL:enriched(raw_beta)")

    def test_nested_traced_calls_attach_to_branch_without_detaching(self):
        from athar.core.tracer import TracerContext

        @traced
        def inner_tool(val: int) -> int:
            return val * 10

        @traced
        def outer_agent(x: int) -> dict:
            t = inner_tool(x + 1)
            return {"total": t + 5}

        @traced
        def final_reporter(payload: dict) -> str:
            return f"Report={payload['total']}"

        with TracerContext(trace_id="nested_replay_trace", name="Nested Replay"):
            out = outer_agent(2)
            final_reporter(out)

        self.assertEqual(len(self.store.list_traces()), 1)
        main_nodes = self.store.get_nodes("nested_replay_trace")
        self.assertEqual(len(main_nodes), 3)  # outer_agent, inner_tool, final_reporter

        outer_node = next(n for n in main_nodes if n["func_name"] == "outer_agent")
        replay_res = execute_replay(
            store=self.store,
            node_id=outer_node["node_id"],
            mutated_input={"args": [4]},
            branch_name="nested_branch",
        )

        # Must NOT spawn any detached trace
        self.assertEqual(len(self.store.list_traces()), 1)
        self.assertEqual(replay_res["final_result"], "Report=55")

        branch_nodes = [n for n in self.store.get_nodes("nested_replay_trace") if n["branch_id"] == "nested_branch"]
        self.assertEqual(len(branch_nodes), 3)
        forked_outer = branch_nodes[0]
        forked_inner = branch_nodes[1]
        forked_reporter = branch_nodes[2]

        self.assertEqual(forked_outer["func_name"], "outer_agent (forked)")
        self.assertEqual(forked_inner["func_name"], "inner_tool")
        # Nested call attached directly to the forked outer node on nested_branch
        self.assertEqual(forked_inner["parent_node_id"], forked_outer["node_id"])
        self.assertEqual(forked_inner["output_data"]["result"], 50)
        self.assertEqual(forked_reporter["func_name"], "final_reporter (forked)")
        self.assertEqual(forked_reporter["output_data"]["result"], "Report=55")

    def test_replay_with_non_json_types_and_state_restoration(self):
        import dataclasses
        import datetime
        import random

        @dataclasses.dataclass
        class ConfigObj:
            ts: datetime.datetime
            items: set

        shared = {"multiplier": 2}
        os.environ["ATHAR_REPLAY_MODE"] = "v1"
        try:
            @traced
            def stateful_op(cfg: ConfigObj) -> dict:
                r = random.randint(1, 1000000)
                return {
                    "year": cfg.ts.year,
                    "count": len(cfg.items) * shared["multiplier"],
                    "rand": r,
                    "mode": os.environ["ATHAR_REPLAY_MODE"],
                }

            random.seed(99)
            orig = stateful_op(ConfigObj(ts=datetime.datetime(2026, 3, 15), items={"x", "y"}))

            # Advance RNG, mutate env and shared state before replay
            random.randint(1, 1000000)
            shared["multiplier"] = 100
            os.environ["ATHAR_REPLAY_MODE"] = "v2"

            trace_id = self.store.list_traces()[0]["trace_id"]
            orig_node = self.store.get_nodes(trace_id)[0]

            replay_res = execute_replay(
                store=self.store,
                node_id=orig_node["node_id"],
                branch_name="deterministic_restore",
                restore_rng=True,
                restore_env=True,
                restore_shared_state=True,
            )

            self.assertEqual(replay_res["execution_mode"], "live_executed")
            self.assertEqual(replay_res["result"], orig)
            # External state rolled back after replay
            self.assertEqual(shared["multiplier"], 100)
            self.assertEqual(os.environ["ATHAR_REPLAY_MODE"], "v2")
        finally:
            os.environ.pop("ATHAR_REPLAY_MODE", None)

    def test_async_nested_replay_inside_running_event_loop(self):
        from athar.core.tracer import TracerContext

        @traced
        async def async_leaf(v: int) -> int:
            await asyncio.sleep(0.005)
            return v + 3

        @traced
        async def async_parent(v: int) -> int:
            return await async_leaf(v * 2)

        async def run_scenario():
            with TracerContext(trace_id="async_nested_replay_tr"):
                await async_parent(5)

            nodes = self.store.get_nodes("async_nested_replay_tr")
            parent_node = next(n for n in nodes if n["func_name"] == "async_parent")
            res = execute_replay(
                store=self.store,
                node_id=parent_node["node_id"],
                mutated_input={"args": [10]},
                branch_name="async_cf",
            )
            return res

        res = asyncio.run(run_scenario())
        self.assertEqual(res["execution_mode"], "live_executed")
        self.assertEqual(res["result"], 23)
        branch_nodes = [n for n in self.store.get_nodes("async_nested_replay_tr") if n["branch_id"] == "async_cf"]
        self.assertEqual(len(branch_nodes), 2)
        self.assertEqual(branch_nodes[1]["parent_node_id"], branch_nodes[0]["node_id"])
        self.assertEqual(len(self.store.list_traces()), 1)

if __name__ == "__main__":
    unittest.main()
