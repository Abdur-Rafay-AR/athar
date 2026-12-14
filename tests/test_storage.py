import unittest
import os
import tempfile
from athar.storage.sqlite_store import TraceStore

class TestTraceStore(unittest.TestCase):
    def setUp(self):
        self.temp_db_fd, self.temp_db_path = tempfile.mkstemp(suffix=".db")
        self.store = TraceStore(db_path=self.temp_db_path)

    def tearDown(self):
        # Close connection before deleting
        if hasattr(self.store._local, "conn"):
            self.store._local.conn.close()
            delattr(self.store._local, "conn")
        os.close(self.temp_db_fd)
        try:
            os.remove(self.temp_db_path)
        except PermissionError:
            pass

    def test_ensure_trace_and_list(self):
        self.store.ensure_trace("trace_001", name="Test Session")
        traces = self.store.list_traces()
        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0]["trace_id"], "trace_001")
        self.assertEqual(traces[0]["name"], "Test Session")

    def test_insert_node_and_query(self):
        node_id = self.store.insert_node(
            node_id="node_001",
            trace_id="trace_002",
            parent_node_id=None,
            func_name="orchestrator",
            input_data={"prompt": "hello"},
            output_data={"response": "world"},
            state_snapshot={"status": "ok"},
            latency=0.15,
            cost=0.001,
            step_hash="hash_123"
        )
        self.assertEqual(node_id, "node_001")

        nodes = self.store.get_nodes("trace_002")
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["func_name"], "orchestrator")
        self.assertEqual(nodes[0]["input_data"], {"prompt": "hello"})
        self.assertEqual(nodes[0]["output_data"], {"response": "world"})
        self.assertEqual(nodes[0]["cost"], 0.001)

    def test_fork_node(self):
        self.store.insert_node(
            node_id="root_node",
            trace_id="trace_fork",
            parent_node_id=None,
            func_name="agent_step",
            input_data={"val": 1},
            output_data={"val": 2}
        )

        fork_res = self.store.fork_node(
            node_id="root_node",
            new_state={"val": 99},
            branch_name="experimental_branch"
        )
        self.assertEqual(fork_res["branch_id"], "experimental_branch")
        self.assertEqual(fork_res["trace_id"], "trace_fork")

        nodes = self.store.get_nodes("trace_fork")
        self.assertEqual(len(nodes), 2)
        forked_node = [n for n in nodes if n["node_id"] == fork_res["new_node_id"]][0]
        self.assertEqual(forked_node["branch_id"], "experimental_branch")

    def test_delete_trace(self):
        self.store.ensure_trace("trace_del", name="To Delete")
        self.store.insert_node("node_del", "trace_del", None, "dummy", {}, {})
        self.assertTrue(self.store.delete_trace("trace_del"))
        self.assertIsNone(self.store.get_trace("trace_del"))
        self.assertEqual(len(self.store.get_nodes("trace_del")), 0)

    def test_delete_branch(self):
        self.store.ensure_trace("trace_branch_del", name="Branch Delete Test")
        self.store.insert_node("node_main", "trace_branch_del", None, "step1", {}, {}, branch_id="main")
        self.store.insert_node("node_fork", "trace_branch_del", "node_main", "step2", {}, {}, branch_id="experimental")

        # Deleting the experimental branch should leave main intact
        self.assertTrue(self.store.delete_branch("trace_branch_del", "experimental"))
        nodes = self.store.get_nodes("trace_branch_del")
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["branch_id"], "main")

        # Deleting non-existent branch returns False
        self.assertFalse(self.store.delete_branch("trace_branch_del", "non_existent"))

    def test_monotonic_seq_num_ordering_within_same_second(self):
        trace_id = "subsecond_order_trace"
        self.store.ensure_trace(trace_id, name="Subsecond Ordering")
        inserted_names = []
        for i in range(30):
            name = f"step_{i:02d}"
            inserted_names.append(name)
            self.store.insert_node(
                node_id=f"node_{i:02d}",
                trace_id=trace_id,
                parent_node_id=None,
                func_name=name,
                input_data={"i": i},
                output_data={"i": i},
            )

        nodes = self.store.get_nodes(trace_id)
        self.assertEqual([n["func_name"] for n in nodes], inserted_names)
        self.assertEqual([n["seq_num"] for n in nodes], list(range(1, 31)))

    def test_legacy_db_migration_adds_seq_num(self):
        import sqlite3
        legacy_fd, legacy_path = tempfile.mkstemp(suffix=".db")
        os.close(legacy_fd)
        try:
            conn = sqlite3.connect(legacy_path)
            conn.execute('''
                CREATE TABLE traces (
                    trace_id TEXT PRIMARY KEY,
                    name TEXT,
                    status TEXT DEFAULT 'completed',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    metadata TEXT
                )
            ''')
            conn.execute('''
                CREATE TABLE nodes (
                    node_id TEXT PRIMARY KEY,
                    trace_id TEXT NOT NULL,
                    parent_node_id TEXT,
                    branch_id TEXT DEFAULT 'main',
                    func_name TEXT NOT NULL,
                    input_data TEXT,
                    output_data TEXT,
                    state_snapshot TEXT,
                    cost REAL DEFAULT 0.0,
                    latency REAL DEFAULT 0.0,
                    step_hash TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            conn.execute("INSERT INTO traces (trace_id, name) VALUES ('legacy_tr', 'Legacy')")
            conn.execute("INSERT INTO nodes (node_id, trace_id, func_name) VALUES ('n1', 'legacy_tr', 'first')")
            conn.execute("INSERT INTO nodes (node_id, trace_id, func_name) VALUES ('n2', 'legacy_tr', 'second')")
            conn.commit()
            conn.close()

            migrated_store = TraceStore(db_path=legacy_path)
            nodes = migrated_store.get_nodes("legacy_tr")
            self.assertEqual([n["func_name"] for n in nodes], ["first", "second"])
            self.assertEqual([n["seq_num"] for n in nodes], [1, 2])
            if hasattr(migrated_store._local, "conn"):
                migrated_store._local.conn.close()
                delattr(migrated_store._local, "conn")
        finally:
            try:
                os.remove(legacy_path)
            except PermissionError:
                pass

if __name__ == "__main__":
    unittest.main()
