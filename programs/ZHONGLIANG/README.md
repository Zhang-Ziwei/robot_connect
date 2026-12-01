# 中粮

单机器人。上位机通过现有命令端口（默认 8090）发 HTTP，调度在放置阶段再通知上位机。

项目编号是 `ZHONGLIANG`。图形编辑器里的显示名是「中粮」。启用时把 `active_project` 设为 `ZHONGLIANG`，或把 `programs/ZHONGLIANG/robot_config.json` 挂到 `/config/robot_config.json`。当前仓库默认项目没有改。

## 怎么跑

1. 启动并连接 `robot_a`（`START_WORKING`）
2. `PROCESS_BEGINS` 打开已激活的 `zhongliang_main`
3. 流程停在「上位机：告知有物料」，等待 `ZL_MATERIAL`
4. A 点有瓶子就取一瓶，然后继续等下一条告知
5. A 点没有物料就走放置轮：有 D 去 D，有 C 去 C，都没有就回 home、等 5 分钟（演练时跳过）、去充电
6. 放置轮结束后仍回到等待。要停整轮，发 `PROCESS_ENDED`

`A`、`D`、`C`、`home`、`charge` 的坐标在配置里是占位，现场用编辑器「点位」改成实测值。

## 上位机发给调度

布尔值用 JSON 的 `true` / `false`，不要写成字符串。

告知有物料，A 点有一瓶：

```json
{"cmd_type": "ZL_MATERIAL", "cmd_id": "m1", "params": {
  "a_has_material": true,
  "bottle_id": "B001",
  "volume_ml": 100,
  "has_color_block": false,
  "mesh": "mesh_1",
  "slot": "slot_1",
  "place_pose": "D"
}}
```

A 点没有物料，开始放置。`has_d` / `has_c` 为真时会去对应点；也可以直接给 `d_points` / `c_points` 非空数组。

```json
{"cmd_type": "ZL_MATERIAL", "cmd_id": "m2", "params": {
  "a_has_material": false,
  "has_d": true,
  "has_c": false
}}
```

扫码结果（D 点 100ml 和 C 点 100ml 会等这条）。可以改 `slot`、`place_pose`，不要改 `bottle_id`。

```json
{"cmd_type": "ZL_SCAN_RESULT", "cmd_id": "s1", "params": {"scan_ok": true, "slot": "slot_1"}}
```

200ml 允许放置：

```json
{"cmd_type": "ZL_CAN_PLACE", "cmd_id": "p1", "params": {"slot": "slot_2"}}
```

## 调度通知上位机

`zhongliang.upper_url` 填上位机地址。下面两条都是 POST，对方要等处理完再回 `{"success": true}`。

- `{"event": "end_command"}`：A 点无料，放置开始
- `{"event": "c_bin_full", "pose": "C"}`：到达 C 点

## 机器人动作名

图上的 `task` 还需要对现场动作表：

| task | 含义 |
| --- | --- |
| `grab_to_rear` | 抓取指定瓶子到后部暂存区 |
| `pick_rear` | 从后部暂存区抓取指定瓶子 |
| `place_mesh` | 放到对应网台 |
| `pick_mesh_place` | 从回网台抓回并放到对应位置 |
| `pick_scan_place` | 从扫码台抓回并放到对应位置 |
| `place_slot` | 200ml 放到对应位置 |

`extra_params` 里带 `bottle_id`、`volume_ml`、`mesh`、`slot`、`place_pose`。

## 图

只激活 `zhongliang_main`。其余是子流程。

- `zhongliang_pick_a`：到 A 点抓瓶。带色块只记「抓取结束」，不进暂存；其他瓶子记入后部暂存
- `zhongliang_place`：结束指令、D/C 分支、回家充电。本轮走完清空暂存
- `zhongliang_d_100` / `zhongliang_d_200` / `zhongliang_c_100`：瓶子循环

有 D 点时，100ml 先在 D 点放完并标记，C 点不会再拿这些瓶子。没有 D 点时，100ml 留到 C 点。200ml 只在 D 点处理，按图不再从暂存区抓取。

后部暂存记在流程上下文里，并同步到处理器。`PROCESS_ENDED` 后再 `PROCESS_BEGINS`，还没放完的瓶子还在。`RESET_SYSTEM` 清空。
