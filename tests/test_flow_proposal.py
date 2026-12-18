"""修改提案、参数说明，以及校验报错要能指出怎么改。"""

from core.flow_engine import FlowEngine
from core.flow_proposal import apply_one, graph_fingerprint, preview_proposal
from core.node_field_hints import hint_for


def _graph():
    return {
        "start": "a",
        "nodes": [
            {"id": "a", "type": "noop", "label": "起点", "params": {}, "x": 40, "y": 40},
        ],
        "edges": [],
    }


def test_hint_fills_a_blank_field_and_keeps_an_existing_one():
    assert "比较符" in hint_for("condition", {"name": "op", "label": "比较符"}) or "truthy" in hint_for(
        "condition", {"name": "op"})
    kept = hint_for("delay", {"name": "skip_in_dryrun", "hint": "原来的说明"})
    assert kept == "原来的说明"


def test_preview_marks_added_node_and_rejects_a_stale_hash():
    graph = _graph()
    proposal = {
        "base_hash": graph_fingerprint(graph),
        "summary": "加上失败终点",
        "ops": [
            {"op": "add_node", "id": "bad", "type": "fail_flow", "label": "失败",
             "params": {"message": "到此失败"}},
            {"op": "connect", "source": "a", "target": "bad", "when": "default"},
        ],
        "review_items": [{"node": "bad", "field": "message", "note": "确认失败原因"}],
    }
    preview = preview_proposal(graph, proposal)
    assert preview["ok"], preview["errors"]
    assert preview["marks"]["bad"] == "add"
    assert any(n["id"] == "bad" for n in preview["graph"]["nodes"])
    assert graph["nodes"] == [{"id": "a", "type": "noop", "label": "起点", "params": {}, "x": 40, "y": 40}]

    stale = dict(proposal, base_hash="0" * 64)
    rejected = preview_proposal(graph, stale)
    assert not rejected["ok"]
    assert "重新生成" in rejected["errors"][0]


def test_apply_one_connects_and_reports_a_missing_node():
    graph = _graph()
    added = apply_one(graph, {
        "op": "add_node", "id": "bad", "type": "fail_flow", "label": "失败",
        "params": {"message": "到此失败"},
    })
    assert added["ok"]
    linked = apply_one(added["graph"], {
        "op": "connect", "source": "a", "target": "bad", "when": "default",
    })
    assert linked["ok"]
    assert linked["graph"]["edges"][0]["target"] == "bad"
    missing = apply_one(graph, {"op": "set_params", "id": "nope", "params": {"x": 1}})
    assert not missing["ok"]
    assert "不在图上" in missing["error"]


def test_validate_tells_the_user_how_to_fix_a_missing_start():
    errors = FlowEngine({"nodes": [], "edges": []}).validate()
    assert errors
    assert "设为起点" in errors[0]


def test_unsaved_subflow_is_preferred_over_disk():
    from network.flow_api_server import _draft_flow_loader

    def disk(_flow_id):
        return {"start": "disk", "nodes": [{"id": "disk", "type": "noop"}], "edges": []}

    loader = _draft_flow_loader(disk, {
        "child": {"start": "draft", "nodes": [{"id": "draft", "type": "noop"}], "edges": []},
    })
    assert loader("child")["start"] == "draft"
    assert loader("other")["start"] == "disk"


# ---- 现场数值与出处 -------------------------------------------------------

def _plc_graph():
    return {
        "start": "read",
        "nodes": [
            {"id": "read", "type": "plc_read", "label": "读状态",
             "params": {"device": "iso", "point": "status", "variable": "iso_state"}, "x": 40, "y": 40},
            {"id": "wait", "type": "delay", "label": "等", "params": {"seconds": 5}, "x": 40, "y": 160},
        ],
        "edges": [],
    }


def test_values_without_a_verified_source_go_to_the_review_list():
    graph = _plc_graph()
    proposal = {"ops": [
        {"op": "add_node", "id": "hs", "type": "plc_handshake", "label": "握手",
         "params": {"command": "open_start", "state": "open_state", "ready_value": 1, "done_value": 3, "timeout": 120}},
    ]}
    preview = preview_proposal(graph, proposal, check_hash=False)
    assert preview["ok"], preview["errors"]
    fields = {(item["node"], item["field"]) for item in preview["review_items"]}
    assert fields == {("hs", "command"), ("hs", "state"), ("hs", "ready_value"),
                      ("hs", "done_value"), ("hs", "timeout")}
    assert all(item["origin"] == "no_evidence" for item in preview["review_items"])


def test_a_verified_source_for_the_same_value_clears_the_item():
    graph = _plc_graph()
    proposal = {"ops": [
        {"op": "add_node", "id": "hs", "type": "plc_handshake", "label": "握手",
         "params": {"command": "open_start", "done_value": 3},
         "evidence": [
             {"field": "command", "kind": "existing_config", "ref": "plc.points.open_start", "verified": True},
             {"field": "done_value", "kind": "user_message", "quote": "完成是状态 3", "value": 3, "verified": True},
         ]},
    ]}
    preview = preview_proposal(graph, proposal, check_hash=False)
    assert preview["review_items"] == []


def test_a_source_that_is_not_marked_verified_does_not_count():
    graph = _plc_graph()
    proposal = {"ops": [
        {"op": "set_params", "id": "wait", "params": {"seconds": 7200},
         "evidence": [{"field": "seconds", "kind": "user_message", "quote": "2 小时", "value": 7200}]},
    ]}
    preview = preview_proposal(graph, proposal, check_hash=False)
    assert [(i["node"], i["field"]) for i in preview["review_items"]] == [("wait", "seconds")]


def test_a_source_for_another_value_does_not_cover_this_one():
    graph = _plc_graph()
    proposal = {"ops": [
        {"op": "set_params", "id": "wait", "params": {"seconds": 60},
         "evidence": [{"field": "seconds", "kind": "user_message", "value": 30, "verified": True}]},
    ]}
    assert preview_proposal(graph, proposal, check_hash=False)["review_items"]


def test_set_params_only_counts_values_that_actually_change():
    graph = _plc_graph()
    proposal = {"ops": [{"op": "set_params", "id": "wait", "params": {"seconds": 5}}]}
    assert preview_proposal(graph, proposal, check_hash=False)["review_items"] == []


def test_a_condition_on_a_plc_variable_counts_as_a_site_value():
    graph = _plc_graph()
    proposal = {"ops": [
        {"op": "add_node", "id": "done", "type": "condition", "label": "完成了吗",
         "params": {"var": "iso_state", "op": "==", "value": 3}},
        {"op": "add_node", "id": "count", "type": "condition", "label": "次数够了吗",
         "params": {"var": "loop_count", "op": ">", "value": 10}},
    ]}
    preview = preview_proposal(graph, proposal, check_hash=False)
    assert [(i["node"], i["field"]) for i in preview["review_items"]] == [("done", "value")]


def test_accepting_one_op_writes_the_gaps_into_the_graph():
    graph = _plc_graph()
    applied = apply_one(graph, {"op": "set_params", "id": "wait", "params": {"seconds": 9}})
    assert applied["ok"]
    assert [(i["node"], i["field"]) for i in applied["graph"]["review_items"]] == [("wait", "seconds")]
    again = apply_one(applied["graph"], {"op": "set_params", "id": "wait", "params": {"seconds": 10}})
    assert len(again["graph"]["review_items"]) == 1


def test_evidence_pool_references_are_expanded_and_unknown_ones_are_reported():
    from core.flow_proposal import normalize_proposal

    proposal = {
        "evidence_pool": [{"id": "e1", "kind": "user_message", "quote": "2 小时"}],
        "ops": [{"op": "set_params", "id": "wait", "params": {"seconds": 7200},
                 "evidence": [{"use": "e1", "field": "seconds", "value": 7200}]}],
    }
    data, errors = normalize_proposal(proposal)
    assert not errors
    assert data["ops"][0]["evidence"][0]["quote"] == "2 小时"
    _, bad = normalize_proposal({"ops": [{"op": "noop", "evidence": [{"use": "missing"}]}]})
    assert bad and "evidence_pool" in bad[0]


def test_a_proposal_with_too_many_ops_is_sent_back():
    from core.flow_proposal import MAX_OPS

    ops = [{"op": "set_label", "id": "wait", "label": f"x{i}"} for i in range(MAX_OPS + 1)]
    preview = preview_proposal(_plc_graph(), {"ops": ops}, check_hash=False)
    assert not preview["ok"] and "拆成几份" in preview["errors"][0]


def test_new_nodes_without_coordinates_do_not_stack_on_each_other():
    graph = _plc_graph()
    proposal = {"ops": [
        {"op": "add_node", "id": "a1", "type": "noop", "near": "wait"},
        {"op": "add_node", "id": "a2", "type": "noop"},
    ]}
    nodes = {n["id"]: n for n in preview_proposal(graph, proposal, check_hash=False)["graph"]["nodes"]}
    assert (nodes["a1"]["x"], nodes["a1"]["y"]) == (40, 280)
    assert nodes["a2"]["y"] > nodes["wait"]["y"]
    assert (nodes["a2"]["x"], nodes["a2"]["y"]) != (nodes["a1"]["x"], nodes["a1"]["y"])


def test_value_equality_treats_numbers_and_numeric_text_alike():
    from core.site_values import same_value

    assert same_value(3, "3") and same_value(3.0, 3) and same_value(" open ", "open")
    assert not same_value(3, 4) and not same_value(True, 1)
