"""还没写 hint 的功能块参数，在发给编辑器时补上说明。

已有 hint 的字段不动。这里的句子是给画图的人看的：这个空要填什么、留空会怎样。
"""

from typing import Dict

# 键可以是「节点类型.字段名」，也可以只写字段名。类型上的说明优先。
HINTS: Dict[str, str] = {
    "condition.op": "true 走「是」，false 走「否」。truthy / falsy 只看变量有没有值，比较值可以空着。",
    "condition.value": "和变量比的值。整段写成 {{变量}} 时保留原来的类型。truthy / falsy 不用填。",
    "set_variable.value": "赋给变量的值。整段写成 {{变量}} 时保留原来的类型，不要被转成文字。",
    "delay.seconds": "真机要等的秒数。想演练时不等，勾上「演练时跳过」。",
    "parallel.timeout": "各支路最多等这么多秒。留空表示一直等到支路自己结束。",
    "wait_for_command.timeout": "超过这么多秒还没收到命令，走失败出口。留空则一直等。",
    "get_field.cast": "取出之后转成哪种类型。布尔认 true/false，整数和数字认数字字符串。",
    "get_field.var": "结果写到这个流程变量。后面的条件块和 {{变量}} 都用这个名字。",
    "list_get.filter_field": "只保留对象里这个字段等于「筛选值」的项。留空表示不筛选。",
    "list_get.exclude_field": "对象里这个字段等于「排除值」的项丢掉。例如排除已放置的瓶子。",
    "list_get.exclude_value": "和排除字段一起用。数字和数字字符串视为相等。",
    "list_get.match_value": "和「按变量匹配」一起用。变量名由 {{item}} 换成当前项后再去读。",
    "list_get.increment": "勾上后，取到一项才把序号变量加 1。没取到不改序号。",
    "list_get.into": "把取到的整项写进这个变量。找不到时写成空。",
    "list_get.found_var": "找到写成 true，找不到写成 false。留空则不写这个变量。",
    "list_get.total_var": "只在找到时写入筛完之后的项数。找不到不改原来的值。",
    "list_get.missing": "success：找不到仍算成功，靠「找到与否」往下判。failure：走失败出口。",
    "list_update.list": "要改的流程变量名，值必须是列表。",
    "list_update.match_field": "修改或删除时，用这个字段找第一项匹配的。",
    "list_update.match_value": "和匹配字段一起用。数字和数字字符串视为相等。",
    "list_update.set_field": "update 时要改的字段名。",
    "list_update.set_value": "update 时写进字段的新值，支持 {{变量}}。",
    "list_update.missing": "修改或删除时没有匹配项：failure 走失败出口，success 当作没事。",
    "send_http.url": "完整地址，支持 {{变量}}。演练不会真的访问外网。",
    "send_http.method": "GET 取数据，POST 提交。要和对方接口一致。",
    "send_http.headers": "JSON 对象。没有额外请求头就留空。",
    "send_http.body": "JSON 对象或数组，支持 {{变量}}。GET 一般留空。",
    "send_http.timeout": "超过这么多秒还没收到响应，这块失败。",
    "send_http.response_mode": "用响应里的哪个字段判断成功。选错会把对方的失败当成成功。",
    "send_http.result_var": "整段响应写进这个变量，后面的块用 {{变量}} 取字段。",
    "plc_read.variable": "读到的值写进这个流程变量。",
    "plc_read.dryrun_value": "演练时不连 PLC，用这里的值代替。结构要和真机读到的一样。",
    "plc_wait.value": "点位变成这个值才往下走。数字直接写，不要加引号。",
    "plc_wait.timeout": "超过这么多秒还没变成目标值，这块失败。",
    "plc_wait.poll": "隔这么多秒再读一次。太小会频繁访问 PLC。",
    "plc_handshake.command": "要置位的 BOOL 输出点，名字要在 PLC 点表里。",
    "plc_handshake.state": "用来判断就绪和完成的输入点。没有完成状态就留空，改用脉冲秒数。",
    "plc_handshake.ready_value": "置位之前要先等到的状态。不需要前置条件就留空。",
    "plc_handshake.pulse_seconds": "没有完成状态时，输出保持这么多秒再复位。",
    "plc_handshake.timeout": "等就绪或等完成超过这么多秒，这块失败。",
    "plc_handshake.poll": "隔这么多秒再读一次状态。",
    "navigate.skip_if_at_pose": "勾上后，机器人已经在目标点就不再发导航。",
    "navigate.timeout": "超过这么多秒还没到点，这块失败。失败出口通常接「等人工复位」再回到这块。",
    "send_operation.call_type": "action 走动作接口，service 走服务接口。要和现场机器人的通道一致。",
    "send_operation.task": "动作名，必须是项目里已经配置的任务。留空会在运行时失败。",
    "send_operation.extra_params": "JSON 对象，随动作一起发给机器人。整段 {{变量}} 会保留原来的类型。",
    "send_operation.timeout": "超过这么多秒还没做完，这块失败。失败出口通常接「等人工复位」再重试。",
    "update_step.message": "给上位机看的补充说明。留空只上报步骤名。",
    "bind_item.filter_value": "只取这个容量的瓶子。数字和数字字符串视为相等。",
    "bind_item.skip_placed": "勾上后跳过已经放过的瓶子。",
    "plc_action.action": "传送带正转、反转或停止。",
    "plc_action.wait_done": "勾上后等到动作做完再往下走。不勾就只发命令。",
    "plc_action.timeout": "等待完成超过这么多秒，这块失败。",
    "find_slot.slots": "按顺序找的槽位名，例如 [\"P3_1\", \"P3_2\"]。",
    "find_slot.want_state": "要找的状态。会去读「槽位名_state」这个变量。",
    "find_slot.output_var": "找到的槽位名写到这里。找不到走失败出口，变量写成空。",
    "const_set_live.status": "上报给检定系统的机器人状态，用下拉里的原文。",
    "const_set_live.station_seq": "当前工位。留空则用流程变量 station_seq。",
    "const_wait_calsys.timeout": "等检定系统回复的秒数。0 表示一直等。",
    "const_install_station.station_seq": "留空则用流程变量 station_seq。主图选工位时会写上。",
    "station_pose": "留空则用流程变量 station_pose。点名要在导航点位里。",
    "const_install_station.timeout": "装表动作超过这么多秒还没完成，这块失败。",
    "const_wait_end.timeout": "等检定结束的秒数。0 表示一直等。",
    "const_next_installed.clear_when_done": "勾上后，已装工位都走完就把 installed_stations 清空。",
    "const_reinstall_all.timeout": "重装动作超过这么多秒还没完成，这块失败。",
    "const_uninstall_all.timeout": "拆表动作超过这么多秒还没完成，这块失败。",
    "const_call_human.reason": "呼叫人工时上报的原因。留空则沿用前面已经写下的原因。",
    "kaiao_bind_locations.pick_nav_var": "取箱导航点写入的变量名。后面的导航块用 {{这个名字}}。",
    "kaiao_bind_locations.put_nav_var": "放箱导航点写入的变量名。",
    "kaiao_bind_locations.pick_area_var": "取箱区域写入的变量名。",
    "kaiao_bind_locations.put_area_var": "放箱区域写入的变量名。",
    "kaiao_bind_locations.src_coords_var": "取箱坐标写入的变量名。",
    "kaiao_bind_locations.dst_coords_var": "放箱坐标写入的变量名。",
    "kaiao_bind_locations.pick_level_var": "取箱层写入的变量名。",
    "kaiao_bind_locations.put_level_var": "放箱层写入的变量名。",
    "kaiao_bind_locations.same_level_var": "同层搬箱时写成 true 的变量名。",
    "kaiao_bind_component_jobs.queue_var": "逐件队列写入的变量名。取下一件从这里读。",
    "kaiao_bind_component_jobs.index_var": "当前取到第几件，从 0 开始。",
    "kaiao_bind_component_jobs.total_var": "这一单一共几件。",
    "kaiao_next_component.queue_var": "逐件队列所在的变量。取完后下标加 1。",
    "kaiao_next_component.index_var": "当前下标。队列取尽时不改它，并把「是否还有件」写成 false。",
    "xinxiang_detect.timeout": "等检测完成的秒数。超时这块失败。",
    "timeout": "超过这么多秒还没完成，这块失败。",
}


def hint_for(node_type: str, field: Dict) -> str:
    """返回这个参数该显示的说明。字段自己已经写了 hint 就用原来的。"""
    existing = str(field.get("hint") or "").strip()
    if existing:
        return existing
    name = str(field.get("name") or "")
    return HINTS.get(f"{node_type}.{name}") or HINTS.get(name) or ""


def fill_schema_hints(node_type: str, schema: Dict) -> None:
    for field in schema.get("fields") or []:
        if not isinstance(field, dict):
            continue
        text = hint_for(node_type, field)
        if text and not str(field.get("hint") or "").strip():
            field["hint"] = text
