import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call

from athar import TraceStore
from athar.adapters import import_hexagon_run


def page(*items):
    return {"events": [
        {"id": str(num), "type": kind, "data": {"result": "private"},
         "source_id": "private", "created_at": "private"}
        for num, kind in items
    ]}


class HexagonImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "trace.db")
        self.client = Mock(spec=["external_events"])

    def load(self, workspace="dev"):
        store = TraceStore(self.path)
        self.addCleanup(store.conn.close)
        trace_id = import_hexagon_run("private", workspace=workspace, store=store, client=self.client)
        return trace_id, store.get_nodes(trace_id)

    def test_resume_from_committed_node_after_reader_failure(self):
        read = self.client.external_events
        read.side_effect = [
            page((1, "run.started"), (2, "tool.started")), OSError("offline"),
            page((3, "tool.failed")), page((4, "run.failed")), page(), page(),
        ]
        with self.assertRaises(OSError):
            self.load()
        trace_id, nodes = self.load()
        self.assertEqual([n["seq_num"] for n in nodes], [1, 2, 3, 4])
        self.assertEqual(nodes[-1]["func_name"], "hexagon.run.failed")
        self.assertEqual(self.load(), (trace_id, nodes))
        self.assertEqual(read.call_args_list, [
            call("private", after=str(n)) for n in (0, 2, 2, 3, 4, 4)
        ])

    def test_custom_labels_payloads_and_identifiers_stay_out_of_storage(self):
        self.client.external_events.side_effect = [page((1, "private")), page()] * 2
        trace_id, nodes = self.load()
        self.assertEqual(nodes[0]["output_data"], {"event": "custom"})
        self.assertNotIn("private", repr(nodes))
        other_id, other_nodes = self.load("another")
        self.assertNotEqual(other_id, trace_id)
        self.assertNotEqual(other_nodes[0]["node_id"], nodes[0]["node_id"])

    def test_tool_call_and_result_survive_a_debugger_restart(self):
        self.client.external_events.side_effect = [
            page((1, "agent.tool_call")), page(),
            page((2, "agent.tool_result"), (3, "agent.done"),
                 (4, "agent.tool_result.private")), page(),
        ]
        trace_id, prefix = self.load()
        resumed, nodes = self.load()
        self.assertEqual(trace_id, resumed)
        self.assertEqual(nodes[:1], prefix)
        self.assertEqual([n["func_name"] for n in nodes], [
            "hexagon.agent.tool_call", "hexagon.agent.tool_result",
            "hexagon.agent.done", "hexagon.custom",
        ])
        self.assertNotIn("private", repr(nodes))

    def test_gap_does_not_advance_the_cursor(self):
        self.client.external_events.side_effect = [
            page((1, "run.started"), (3, "run.completed")),
            page((2, "run.completed")), page(),
        ]
        with self.assertRaisesRegex(ValueError, "Expected external event 2"):
            self.load()
        _, nodes = self.load()
        self.assertEqual([n["seq_num"] for n in nodes], [1, 2])
