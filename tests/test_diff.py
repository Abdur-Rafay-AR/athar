import unittest
import os
import tempfile
from athar.core.diff import compare_branches
from athar.storage.sqlite_store import TraceStore

class TestBranchDiff(unittest.TestCase):
    def setUp(self):
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        self.store = TraceStore(db_path=self.temp_db_path)
        self.trace_id = "diff_test_trace"
        self.store.ensure_trace(self.trace_id, name="Diff Testing Run")

    def tearDown(self):
        if hasattr(self.store._local, "conn"):
            self.store._local.conn.close()
            delattr(self.store._local, "conn")
        os.close(self.temp_db_fd)
        try:
            os.remove(self.temp_db_path)
        except PermissionError:
            pass

    def test_compare_branches_metrics_and_diff(self):
        # Step 1 on main
        n1 = self.store.insert_node(
            node_id="n1",
            trace_id=self.trace_id,
            parent_node_id=None,
            func_name="search_tool",
            input_data={"query": "AI benchmarks"},
            output_data={"result": "Version 1.0 details"},
            cost=0.002,
            latency=0.5,
            branch_id="main",
            step_hash="hash_a1"
        )

        # Step 2 on main
        self.store.insert_node(
            node_id="n2",
            trace_id=self.trace_id,
            parent_node_id=n1,
            func_name="synthesizer",
            input_data={"context": "Version 1.0 details"},
            output_data={"summary": "Summary 1"},
            cost=0.005,
            latency=1.2,
            branch_id="main",
            step_hash="hash_a2"
        )

        # Forked Step 2 on fork_branch
        self.store.insert_node(
            node_id="n2_fork",
            trace_id=self.trace_id,
            parent_node_id=n1,
            func_name="synthesizer (forked)",
            input_data={"context": "Version 2.0 details", "forked_from": "n1"},
            output_data={"summary": "Summary 2 (optimized)"},
            cost=0.003, # Cost is lower!
            latency=0.8, # Faster!
            branch_id="fork_branch",
            step_hash="hash_b2"
        )

        diff = compare_branches(
            store=self.store,
            trace_id=self.trace_id,
            branch_a="main",
            branch_b="fork_branch"
        )

        summary = diff["summary"]
        self.assertEqual(summary["steps_branch_a"], 2)
        self.assertEqual(summary["steps_branch_b"], 1)
        self.assertAlmostEqual(summary["delta_cost"], 0.003 - (0.002 + 0.005))
        self.assertAlmostEqual(summary["delta_latency"], 0.8 - (0.5 + 1.2))
        self.assertIsNotNone(summary["fork_point"])
        self.assertEqual(summary["fork_point"]["node_id"], "n1")

        # Verify unified diff is present for compared steps
        step_diffs = diff["step_diffs"]
        self.assertGreater(len(step_diffs), 0)
        self.assertIn("output_diff", step_diffs[0])

    def test_invalid_branch_raises_value_error(self):
        with self.assertRaises(ValueError):
            compare_branches(self.store, self.trace_id, branch_a="main", branch_b="non_existent")

    def test_sequence_alignment_with_inserted_and_skipped_steps(self):
        trace_id = "aligned_diff_trace"
        self.store.ensure_trace(trace_id, name="Alignment Test")

        # Main branch: fetch -> validate -> transform -> summarize
        self.store.insert_node("m1", trace_id, None, "fetch", {"q": 1}, {"r": "a"}, branch_id="main", step_hash="h_fetch")
        self.store.insert_node("m2", trace_id, None, "validate", {"r": "a"}, {"ok": True}, branch_id="main", step_hash="h_val")
        self.store.insert_node("m3", trace_id, None, "transform", {"r": "a"}, {"t": "A"}, branch_id="main", step_hash="h_trans")
        self.store.insert_node("m4", trace_id, None, "summarize", {"t": "A"}, {"s": "done"}, branch_id="main", step_hash="h_sum")

        # Branch with inserted 'cache_warmup' and skipped 'validate'
        self.store.insert_node("b1", trace_id, None, "fetch (forked)", {"q": 1}, {"r": "a"}, branch_id="cf_branch", step_hash="h_fetch")
        self.store.insert_node("b_ins", trace_id, None, "cache_warmup", {}, {"warm": True}, branch_id="cf_branch", step_hash="h_warm")
        self.store.insert_node("b3", trace_id, None, "transform (forked)", {"r": "a"}, {"t": "A_v2"}, branch_id="cf_branch", step_hash="h_trans_v2")
        self.store.insert_node("b4", trace_id, None, "summarize (forked)", {"t": "A_v2"}, {"s": "done"}, branch_id="cf_branch", step_hash="h_sum")

        diff = compare_branches(self.store, trace_id, branch_a="main", branch_b="cf_branch")
        pairs = [
            (
                sd["step_a"]["func_name"] if sd["step_a"] else None,
                sd["step_b"]["func_name"] if sd["step_b"] else None,
                sd["alignment"],
                sd["is_identical"],
            )
            for sd in diff["step_diffs"]
        ]

        self.assertEqual(pairs, [
            ("fetch", "fetch (forked)", "matched", True),
            ("validate", None, "only_a", False),
            (None, "cache_warmup", "only_b", False),
            ("transform", "transform (forked)", "matched", False),
            ("summarize", "summarize (forked)", "matched", True),
        ])

if __name__ == "__main__":
    unittest.main()
