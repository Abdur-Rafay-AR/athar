import unittest
import os
import tempfile
import uuid
from athar.adapters.langchain import AtharCallbackHandler
from athar.storage.sqlite_store import TraceStore

class DummyLLMResult:
    def __init__(self, text: str, total_tokens: int = 250):
        self.generations = [[type("Gen", (), {"text": text})()]]
        self.llm_output = {"token_usage": {"total_tokens": total_tokens}}

class TestLangChainAdapter(unittest.TestCase):
    def setUp(self):
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        self.store = TraceStore(db_path=self.temp_db_path)
        self.trace_id = "lc_test_trace"
        self.handler = AtharCallbackHandler(trace_id=self.trace_id, store=self.store)

    def tearDown(self):
        if hasattr(self.store._local, "conn"):
            self.store._local.conn.close()
            delattr(self.store._local, "conn")
        os.close(self.temp_db_fd)
        try:
            os.remove(self.temp_db_path)
        except PermissionError:
            pass

    def test_chain_llm_and_tool_hierarchy(self):
        chain_run_id = uuid.uuid4()
        llm_run_id = uuid.uuid4()
        tool_run_id = uuid.uuid4()

        # 1. Chain starts
        self.handler.on_chain_start(
            serialized={"name": "ResearchChain"},
            inputs={"topic": "Quantum Computing"},
            run_id=chain_run_id
        )

        # 2. Nested LLM call starts & ends
        self.handler.on_llm_start(
            serialized={"name": "ChatOpenAI"},
            prompts=["What is quantum supremacy?"],
            run_id=llm_run_id,
            parent_run_id=chain_run_id
        )
        self.handler.on_llm_end(
            response=DummyLLMResult("Quantum supremacy achieved.", total_tokens=400),
            run_id=llm_run_id
        )

        # 3. Nested Tool call starts & ends
        self.handler.on_tool_start(
            serialized={"name": "ArxivSearch"},
            input_str="quantum computing papers",
            run_id=tool_run_id,
            parent_run_id=chain_run_id
        )
        self.handler.on_tool_end(
            output="3 papers found",
            run_id=tool_run_id
        )

        # 4. Chain ends
        self.handler.on_chain_end(
            outputs={"final_output": "Summary of 3 papers"},
            run_id=chain_run_id
        )

        nodes = self.store.get_nodes(self.trace_id)
        self.assertEqual(len(nodes), 3)

        chain_node = next(n for n in nodes if "chain:" in n["func_name"])
        llm_node = next(n for n in nodes if "llm:" in n["func_name"])
        tool_node = next(n for n in nodes if "tool:" in n["func_name"])

        # Hierarchy assertion
        self.assertIsNone(chain_node["parent_node_id"])
        self.assertEqual(llm_node["parent_node_id"], chain_node["node_id"])
        self.assertEqual(tool_node["parent_node_id"], chain_node["node_id"])

        # Tokens & output assertion
        self.assertGreater(llm_node["cost"], 0.0)
        self.assertIn("Quantum supremacy", str(llm_node["output_data"]))

    def test_error_handling_in_callbacks(self):
        tool_run_id = uuid.uuid4()
        self.handler.on_tool_start(
            serialized={"name": "FaultyTool"},
            input_str="bad input",
            run_id=tool_run_id
        )
        self.handler.on_tool_error(
            error=RuntimeError("API rate limit exceeded"),
            run_id=tool_run_id
        )

        nodes = self.store.get_nodes(self.trace_id)
        self.assertEqual(len(nodes), 1)
        self.assertIn("API rate limit exceeded", nodes[0]["output_data"]["error"])

    def test_llm_error_and_chat_model_callbacks_and_snapshots(self):
        llm_run_id = uuid.uuid4()
        self.handler.on_chat_model_start(
            serialized={"name": "ChatAnthropic"},
            messages=[[{"role": "user", "content": "Hello"}]],
            run_id=llm_run_id,
            tags=["prod"],
            invocation_params={"model": "claude-sonnet"},
        )
        self.handler.on_llm_error(
            error=TimeoutError("LLM request timed out"),
            run_id=llm_run_id,
        )

        nodes = self.store.get_nodes(self.trace_id)
        self.assertEqual(len(nodes), 1)
        node = nodes[0]
        self.assertEqual(node["func_name"], "llm:ChatAnthropic")
        self.assertIn("timed out", node["output_data"]["error"])
        self.assertIn("rng", node["state_snapshot"])
        self.assertIn("environment", node["state_snapshot"])
        self.assertEqual(node["state_snapshot"]["tags"], ["prod"])
        self.assertEqual(node["state_snapshot"]["invocation_params"]["model"], "claude-sonnet")

    def test_chain_and_tool_capture_nonempty_state_snapshot(self):
        c_id = uuid.uuid4()
        t_id = uuid.uuid4()
        self.handler.on_chain_start(
            serialized={"name": "PlannerChain"},
            inputs={"goal": "ship"},
            run_id=c_id,
            metadata={"step": "plan"},
        )
        self.handler.on_tool_start(
            serialized={"name": "SearchTool"},
            input_str="athar",
            run_id=t_id,
            parent_run_id=c_id,
        )
        self.handler.on_tool_end(output="ok", run_id=t_id)
        self.handler.on_chain_end(outputs={"done": True}, run_id=c_id)

        nodes = self.store.get_nodes(self.trace_id)
        # Start-time seq_num puts chain before tool
        self.assertEqual([n["func_name"] for n in nodes], ["chain:PlannerChain", "tool:SearchTool"])
        for node in nodes:
            self.assertTrue(node["state_snapshot"])
            self.assertIn("rng", node["state_snapshot"])
            self.assertIn("environment", node["state_snapshot"])

    def test_registered_langchain_runnable_live_replay_with_nested_callbacks(self):
        from athar.core.registry import get_registry
        from athar.core.replayer import execute_replay

        get_registry().clear()
        try:
            class FakeTool:
                name = "MultiplierTool"

                def invoke(self, inp, config=None):
                    cbs = (config or {}).get("callbacks") or []
                    rid = uuid.uuid4()
                    parent_rid = (config or {}).get("_parent_run_id")
                    for cb in cbs:
                        cb.on_tool_start({"name": self.name}, str(inp), run_id=rid, parent_run_id=parent_rid)
                    out = int(inp) * 3
                    for cb in cbs:
                        cb.on_tool_end(out, run_id=rid)
                    return out

            class FakeChain:
                name = "MathGraph"

                def __init__(self, tool):
                    self.tool = tool

                def invoke(self, inputs, config=None):
                    cbs = (config or {}).get("callbacks") or []
                    rid = uuid.uuid4()
                    for cb in cbs:
                        cb.on_chain_start({"name": self.name}, inputs, run_id=rid)
                    val = self.tool.invoke(inputs["n"], config={"callbacks": cbs, "_parent_run_id": rid})
                    result = {"answer": val + 1}
                    for cb in cbs:
                        cb.on_chain_end(result, run_id=rid)
                    return result

            tool = FakeTool()
            chain = FakeChain(tool)
            handler = AtharCallbackHandler(
                trace_id="lc_live_replay_trace",
                store=self.store,
                runnables={"chain:MathGraph": chain, "tool:MultiplierTool": tool},
            )

            wrapped_chain = handler.wrap(chain, name="MathGraph", kind="chain")
            res1 = wrapped_chain.invoke({"n": 5})
            self.assertEqual(res1, {"answer": 16})

            main_nodes = self.store.get_nodes("lc_live_replay_trace")
            self.assertEqual(len(main_nodes), 2)
            chain_node = main_nodes[0]
            self.assertEqual(chain_node["func_name"], "chain:MathGraph")

            # Replay chain with mutated input n=10 -> must run live (not state_mutation)
            replay_res = execute_replay(
                store=self.store,
                node_id=chain_node["node_id"],
                mutated_input={"n": 10},
                branch_name="lc_branch",
            )

            self.assertEqual(replay_res["execution_mode"], "live_executed")
            self.assertEqual(replay_res["result"], {"answer": 31})

            branch_nodes = [
                n for n in self.store.get_nodes("lc_live_replay_trace")
                if n["branch_id"] == "lc_branch"
            ]
            # Root chain node (forked) + nested tool node attached to it, no duplicate root
            self.assertEqual(len(branch_nodes), 2)
            self.assertEqual(branch_nodes[0]["func_name"], "chain:MathGraph (forked)")
            self.assertEqual(branch_nodes[1]["func_name"], "tool:MultiplierTool")
            self.assertEqual(branch_nodes[1]["parent_node_id"], branch_nodes[0]["node_id"])
            self.assertEqual(branch_nodes[1]["output_data"]["result"], 30)
        finally:
            get_registry().clear()

if __name__ == "__main__":
    unittest.main()
