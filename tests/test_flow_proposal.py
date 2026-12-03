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
