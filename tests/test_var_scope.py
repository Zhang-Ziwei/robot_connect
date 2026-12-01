"""流程变量可见性：private、protected、public。旧名仍可读。"""
import unittest

from core.flow_engine import FlowEngine


def _engine(graph, loader):
    return FlowEngine(graph, handlers={}, flow_loader=loader)


class TestVarScope(unittest.TestCase):
    def test_legacy_subflow_still_shares_undeclared_variables(self):
        sub = {
            "start": "set",
            "nodes": [{"id": "set", "type": "set_variable", "params": {"var": "flag", "value": "1"}}],
            "edges": [],
        }
        parent = {
            "start": "call",
            "nodes": [{"id": "call", "type": "sub_flow", "params": {"flow": "sub"}}],
            "edges": [],
        }
        result = _engine(parent, lambda fid: sub if fid == "sub" else None).run()
        self.assertTrue(result.success, result.message)
        self.assertEqual(result.context.get("flag"), "1")

    def test_graph_scope_stays_on_the_current_flow(self):
        sub = {
            "start": "set",
            "context_vars": {"secret": "from-child"},
            "var_scope": {"secret": "private"},
            "nodes": [{"id": "set", "type": "set_variable", "params": {"var": "secret", "value": "changed"}}],
            "edges": [],
        }
        parent = {
            "start": "call",
            "context_vars": {"secret": "from-parent", "mine": "keep"},
            "var_scope": {"secret": "private", "mine": "auto"},
            "nodes": [{"id": "call", "type": "sub_flow", "params": {"flow": "sub"}}],
            "edges": [],
        }
        result = _engine(parent, lambda fid: sub if fid == "sub" else None).run()
        self.assertTrue(result.success, result.message)
        self.assertEqual(result.context.get("secret"), "from-parent")
        self.assertEqual(result.context.get("mine"), "keep")

    def test_child_scope_is_visible_to_subflow_and_comes_back(self):
        sub = {
            "start": "set",
            "nodes": [{"id": "set", "type": "set_variable", "params": {"var": "open_pick_done", "value": "1"}}],
            "edges": [],
        }
        parent = {
            "start": "call",
            "context_vars": {"open_pick_done": ""},
            "var_scope": {"open_pick_done": "protected"},
            "nodes": [{"id": "call", "type": "sub_flow", "params": {"flow": "sub"}}],
            "edges": [],
        }
        result = _engine(parent, lambda fid: sub if fid == "sub" else None).run()
        self.assertEqual(result.context.get("open_pick_done"), "1")

    def test_global_scope_is_shared_by_a_later_subflow(self):
        reader = {
            "start": "read",
            "nodes": [{"id": "read", "type": "set_variable", "params": {"var": "seen", "value": "{{token}}"}}],
            "edges": [],
        }
        parent = {
            "start": "mark",
            "context_vars": {"token": ""},
            "var_scope": {"token": "public"},
            "nodes": [
                {"id": "mark", "type": "set_variable", "params": {"var": "token", "value": "yes"}},
                {"id": "call", "type": "sub_flow", "params": {"flow": "reader"}},
            ],
            "edges": [{"source": "mark", "target": "call"}],
        }
        result = _engine(parent, lambda fid: reader if fid == "reader" else None).run()
        self.assertTrue(result.success, result.message)
        self.assertEqual(result.context.get("seen"), "yes")
        self.assertEqual(result.context.get("token"), "yes")

    def test_protected_write_is_visible_to_parent_immediately(self):
        seen = {}

        def observe(node, ctx):
            parent = ctx.extra["flow_engine"]._run_ctx
            seen["during"] = parent.get("flag")
            return True

        sub = {
            "start": "set",
            "nodes": [
                {"id": "set", "type": "set_variable", "params": {"var": "flag", "value": "1"}},
                {"id": "look", "type": "observe", "params": {}},
            ],
            "edges": [{"source": "set", "target": "look"}],
        }
        parent = {
            "start": "call",
            "context_vars": {"flag": ""},
            "var_scope": {"flag": "protected"},
            "nodes": [{"id": "call", "type": "sub_flow", "params": {"flow": "sub"}}],
            "edges": [],
        }
        engine = FlowEngine(parent, handlers={"observe": observe}, flow_loader=lambda fid: sub if fid == "sub" else None)
        result = engine.run()
        self.assertTrue(result.success, result.message)
        self.assertEqual(seen.get("during"), "1")
        self.assertEqual(result.context.get("flag"), "1")


if __name__ == "__main__":
    unittest.main()
