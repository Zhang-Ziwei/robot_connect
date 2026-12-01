"""内置数据块，以及「流程失败」选择整个流程时不停成 stopped。"""

from core.data_nodes import get_field, list_get, list_update
from core.flow_engine import FlowContext, FlowEngine, FlowNode


def test_get_field_uses_first_nonempty_alias_and_casts_bool():
    ctx = FlowContext({"last_return_params": {"hasBox": "true", "gaugeCount": "3"}})
    assert get_field(ctx, {
        "source": "last_return_params", "paths": "has_box,hasBox",
        "cast": "bool", "default": False, "var": "has_box",
    })[0]
    assert get_field(ctx, {
        "source": "last_return_params", "paths": "gauge_count,gaugeCount",
        "cast": "int", "default": 0, "var": "gauge_count",
    })[0]
    assert ctx.get("has_box") is True
    assert ctx.get("gauge_count") == 3


def test_get_field_keeps_zero_and_false():
    ctx = FlowContext({"box": {"has_box": False, "gauge_count": 0}})
    get_field(ctx, {"source": "box", "paths": "has_box", "cast": "bool",
                    "default": True, "var": "has_box"})
    get_field(ctx, {"source": "box", "paths": "gauge_count", "cast": "int",
                    "default": 9, "var": "gauge_count"})
    assert ctx.get("has_box") is False
    assert ctx.get("gauge_count") == 0


def test_list_get_matches_volume_text_and_skips_placed():
    ctx = FlowContext({"rear_bottles": [
        {"bottle_id": "a", "volume_ml": 100, "placed": True},
        {"bottle_id": "b", "volume_ml": 200, "placed": False},
        {"bottle_id": "c", "volume_ml": 100, "placed": False},
    ]})
    ok, _ = list_get(ctx, {
        "list": "rear_bottles", "filter_field": "volume_ml", "filter_value": "100",
        "exclude_field": "placed", "exclude_value": True,
        "expand": True, "found_var": "has_item",
        "assign": [{"from": "bottle_id", "to": "bound_bottle_id"}],
    })
    assert ok
    assert ctx.get("has_item") is True
    assert ctx.get("bound_bottle_id") == "c"
    assert ctx.get("bottle_id") == "c"


def test_list_get_missing_clears_assignment_and_can_fail():
    ctx = FlowContext({"bound_bottle_id": "old", "slots": ["P3_1"] , "P3_1_state": "FULL"})
    ok, _ = list_get(ctx, {
        "list": "slots", "match_var": "{{item}}_state", "match_value": "EMPTY",
        "into": "p3_n", "found_var": "", "missing": "failure",
    })
    assert ok is False
    assert ctx.get("p3_n") is None

    ok, _ = list_get(ctx, {
        "list": "rear_bottles", "found_var": "has_item", "missing": "success",
        "assign": [{"from": "bottle_id", "to": "bound_bottle_id"}],
    })
    assert ok is True
    assert ctx.get("has_item") is False
    assert ctx.get("bound_bottle_id") is None


def test_list_get_increments_index_only_when_found():
    ctx = FlowContext({"queue": [{"pick_nav": "A"}], "piece_index": 0})
    list_get(ctx, {
        "list": "queue", "index": "piece_index", "increment": True,
        "expand": True, "found_var": "has_piece", "total_var": "piece_total",
        "index_alias": "piece_idx", "missing": "success",
    })
    assert ctx.get("piece_index") == 1
    assert ctx.get("piece_idx") == 1
    assert ctx.get("pick_nav") == "A"
    assert ctx.get("piece_total") == 1
    list_get(ctx, {
        "list": "queue", "index": "piece_index", "increment": True,
        "expand": True, "found_var": "has_piece", "total_var": "piece_total",
        "index_alias": "piece_idx",
    })
    assert ctx.get("has_piece") is False
    assert ctx.get("piece_index") == 1
    assert ctx.get("piece_idx") == 1


def test_list_update_appends_unique_and_subtract_can_be_clamped_by_set_variable():
    ctx = FlowContext({"installed_stations": [1], "remaining": 0})
    list_update(ctx, {"list": "installed_stations", "action": "append_unique", "value": 1})
    list_update(ctx, {"list": "installed_stations", "action": "append_unique", "value": 2})
    assert ctx.get("installed_stations") == [1, 2]
    engine = FlowEngine({
        "start": "dec",
        "nodes": [{"id": "dec", "type": "set_variable",
                   "params": {"var": "remaining", "op": "sub", "value": 1, "min": 0}}],
        "edges": [],
    })
    result = engine.run(initial_context={"remaining": 0})
    assert result.success
    assert result.context["remaining"] == 0
    missing = engine.run()
    assert missing.success
    assert missing.context["remaining"] == 0


def test_delay_skip_in_dryrun_does_not_wait():
    engine = FlowEngine({
        "start": "d",
        "nodes": [{"id": "d", "type": "delay",
                   "params": {"seconds": 30, "skip_in_dryrun": True}}],
        "edges": [],
    })
    result = engine.run(extra={"dryrun": True})
    assert result.success
    assert "跳过" in result.trace[-1].message


def test_fail_flow_run_stops_other_branch_and_stays_failed():
    engine = FlowEngine({
        "start": "p",
        "nodes": [
            {"id": "p", "type": "parallel", "params": {"branches": ["slow", "bad"]}},
            {"id": "slow", "type": "delay", "params": {"seconds": 30}},
            {"id": "bad", "type": "fail_flow", "label": "分拣失败",
             "params": {"message": "分拣零件失败", "scope": "run"}},
            {"id": "after", "type": "set_variable", "params": {"var": "ran", "value": 1}},
        ],
        "edges": [
            {"source": "slow", "target": "after", "when": "default"},
        ],
    })
    result = engine.run()
    assert result.status == "failed"
    assert result.message == "分拣零件失败"
    assert "after" not in {item.node_id for item in result.trace}


def test_fail_flow_run_inside_subflow_is_not_caught_by_parent():
    sub = {
        "start": "bad",
        "nodes": [{"id": "bad", "type": "fail_flow", "label": "中止",
                   "params": {"message": "重装未通过", "scope": "run"}}],
        "edges": [],
    }
    graph = {
        "start": "call",
        "nodes": [
            {"id": "call", "type": "sub_flow", "params": {"flow": "sub"}},
            {"id": "rescue", "type": "set_variable", "params": {"var": "rescued", "value": 1}},
        ],
        "edges": [{"source": "call", "target": "rescue", "when": "failure"}],
    }
    result = FlowEngine(graph, flow_loader=lambda fid: sub if fid == "sub" else None).run()
    assert result.status == "failed"
    assert "重装未通过" in result.message
    assert result.context.get("rescued") is None


def test_fail_flow_graph_scope_can_still_be_caught():
    sub = {
        "start": "bad",
        "nodes": [{"id": "bad", "type": "fail_flow",
                   "params": {"message": "本段失败", "scope": "graph"}}],
        "edges": [],
    }
    graph = {
        "start": "call",
        "nodes": [
            {"id": "call", "type": "sub_flow", "params": {"flow": "sub"}},
            {"id": "rescue", "type": "set_variable", "params": {"var": "rescued", "value": 1}},
        ],
        "edges": [{"source": "call", "target": "rescue", "when": "failure"}],
    }
    result = FlowEngine(graph, flow_loader=lambda fid: sub if fid == "sub" else None).run()
    assert result.success
    assert result.context["rescued"] == 1


def test_parse_box_subflow_matches_old_handler():
    from programs.CONST_FLOW.node_handlers import build_handler_registry
    from core.flow_engine import FlowNode

    handlers = build_handler_registry({}, None)
    old = FlowContext({"last_return_params": {"hasBox": True, "gaugeCount": 4,
                                               "remaining": 9, "installed_stations": [1]}})
    assert handlers["const_parse_box"](FlowNode("n", "const_parse_box", params={}), old)

    graph = {
        "start": "call",
        "nodes": [{"id": "call", "type": "sub_flow", "params": {"flow": "const_parse_box_steps"}}],
        "edges": [],
    }

    def load(fid):
        if fid != "const_parse_box_steps":
            return None
        import json
        from pathlib import Path
        path = Path(__file__).resolve().parents[1] / "programs/CONST_FLOW/flows/const_parse_box_steps.json"
        return json.loads(path.read_text(encoding="utf-8"))

    result = FlowEngine(graph, flow_loader=load).run(initial_context={
        "last_return_params": {"hasBox": True, "gaugeCount": 4},
        "remaining": 9, "installed_stations": [1], "placed_this_round": 3,
    })
    assert result.success, result.message
    for key in ("has_box", "gauge_count", "remaining", "installed_stations", "placed_this_round"):
        assert result.context[key] == old.get(key), key


def test_list_get_matches_find_slot_and_bind_and_next_piece():
    from programs.WRC_FLOW.node_handlers import build_handler_registry as wrc_registry
    from programs.ZHONGLIANG.node_handlers import build_handler_registry as zl_registry
    from programs.KAIAO.KAIAO import KAIAOHandler
    from programs.KAIAO_FLOW.node_handlers import build_handler_registry as kaiao_registry

    wrc = wrc_registry({}, None)
    old = FlowContext({"P3_1_state": "FULL", "P3_2_state": "EMPTY"})
    assert wrc["find_slot"](FlowNode("a", "find_slot", params={
        "slots": ["P3_1", "P3_2"], "want_state": "EMPTY", "output_var": "p3_n",
    }), old)
    new = FlowContext({"P3_1_state": "FULL", "P3_2_state": "EMPTY"})
    assert list_get(new, {
        "list": ["P3_1", "P3_2"], "match_var": "{{item}}_state", "match_value": "EMPTY",
        "into": "p3_n", "found_var": "", "missing": "failure",
    })[0]
    assert new.get("p3_n") == old.get("p3_n") == "P3_2"

    bottles = [
        {"bottle_id": "a", "volume_ml": 100, "placed": True, "slot": "s0"},
        {"bottle_id": "c", "volume_ml": 100, "placed": False, "slot": "s1"},
    ]
    params = {"list": "rear_bottles", "filter_field": "volume_ml",
              "filter_value": "100", "skip_placed": True}
    old = FlowContext({"rear_bottles": [dict(item) for item in bottles]})
    assert zl_registry({}, None)["bind_item"](FlowNode("bind", "bind_item", params=params), old)
    new = FlowContext({"rear_bottles": [dict(item) for item in bottles]})
    assert list_get(new, {
        "list": "rear_bottles", "filter_field": "volume_ml", "filter_value": "100",
        "exclude_field": "placed", "exclude_value": True, "expand": True,
        "found_var": "has_item", "assign": [{"from": "bottle_id", "to": "bound_bottle_id"}],
    })[0]
    for key in ("has_item", "bound_bottle_id", "bottle_id", "slot", "volume_ml"):
        assert new.get(key) == old.get(key), key

    item = {"pick_nav": "A", "put_nav": "B", "box_num": 3, "comp_type": "x",
            "put_shelf_level": 1, "dst_coords": [1, 2], "unit_kg": 0.2}
    kaiao = kaiao_registry(KAIAOHandler({}))["kaiao_next_component"]
    node = FlowNode("next", "kaiao_next_component", params={
        "queue_var": "component_queue", "index_var": "piece_index", "has_piece_var": "has_piece",
    })
    old = FlowContext({"component_queue": [dict(item)], "piece_index": 0})
    assert kaiao(node, old)
    new = FlowContext({"component_queue": [dict(item)], "piece_index": 0})
    list_get(new, {
        "list": "component_queue", "index": "piece_index", "increment": True, "expand": True,
        "found_var": "has_piece", "total_var": "piece_total", "index_alias": "piece_idx",
    })
    keys = ("piece_index", "has_piece", "pick_nav", "put_nav", "box_num", "comp_type",
            "put_shelf_level", "dst_coords", "unit_kg", "piece_idx", "piece_total")
    for key in keys:
        assert new.get(key) == old.get(key), key


def test_mark_and_consume_match_old_handlers():
    from programs.CONST_FLOW.node_handlers import build_handler_registry
    handlers = build_handler_registry({}, None)
    old = FlowContext({"station_seq": 2, "remaining": 3, "installed_stations": [1], "placed_this_round": 4})
    assert handlers["const_mark_installed"](FlowNode("mark", "const_mark_installed", params={}), old)
    assert handlers["const_consume_gauge"](FlowNode("consume", "const_consume_gauge", params={}), old)
    engine = FlowEngine({
        "start": "mark",
        "nodes": [
            {"id": "mark", "type": "list_update", "params": {
                "list": "installed_stations", "action": "append_unique", "value": "{{station_seq}}",
            }},
            {"id": "placed", "type": "set_variable", "params": {
                "var": "placed_this_round", "op": "add", "value": 1,
            }},
            {"id": "consume", "type": "set_variable", "params": {
                "var": "remaining", "op": "sub", "value": 1, "min": 0,
            }},
        ],
        "edges": [
            {"source": "mark", "target": "placed", "when": "default"},
            {"source": "placed", "target": "consume", "when": "default"},
        ],
    })
    result = engine.run(initial_context={
        "station_seq": 2, "remaining": 3, "installed_stations": [1], "placed_this_round": 4,
    })
    assert result.success, result.message
    for key in ("installed_stations", "placed_this_round", "remaining"):
        assert result.context[key] == old.get(key), key
