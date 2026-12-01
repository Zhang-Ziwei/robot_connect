# PLC 设备控制与参数清单

按设备分类。同一套「PLC 读取 / 写入 / 等待状态 / 指令握手」给下面每台设备用，节点上的「PLC 设备」决定连哪一台。留空表示该项目配置里的默认 `plc`。

演练不访问这些设备。读取节点填了「演练返回值」时，演练用那个值。

| 设备 | 应用项目 | 用在哪些流程 | 图上填写 | 配置 |
|---|---|---|---|---|
| 展厅右侧机台 | ZHANTING | `zhanting_main`；`zhanting_dual` 的右侧子流程 `zhanting_right` | 留空 | `programs/ZHANTING/robot_config.json` 的 `plc` |
| 全自动定容仪 | ZHANTING | `zhanting_dual` 左侧：`zhanting_iso_start`、`zhanting_iso_reset`、`zhanting_unload_ready` | `iso` | 同文件 `plc_devices.iso` |
| 颜色滴定仪 | ZHANTING | `zhanting_dual` 左侧：`zhanting_titration_start`、`zhanting_titration_reset`、`zhanting_unload_ready` | `titration` | 同文件 `plc_devices.titration` |
| 新乡检测模块 | XINXIANG | `xinxiang_main` | 留空 | `programs/XINXIANG/robot_config.json` 的 `plc` |
| 检定系统可选寄存器 | CONST_FLOW | 未作为图形 PLC 点表使用。检定指令走 MQTT | 留空 | `programs/CONST_FLOW/robot_config.json` 的 `plc`，当前 `enabled` 为 false |

点名只在该设备自己的 `points` 里找。S7 的真实位置是 `db` / `byte` / `bit`，点表里的 40000、0 不参与寻址。Modbus 的 `address` 就是寄存器号。

## 展厅右侧机台

- 应用项目：ZHANTING
- 协议：西门子 S7，调度是客户端
- 地址：`192.168.0.40:102`，DB2，`rack=0`，`slot=1`
- 本设备用到的功能块：PLC 读取（二维码）、PLC 指令握手（开盖、关盖、检测）

DB2 两段：机器人写给 PLC 的 9 个 BOOL 在 0.0～1.0；PLC 给机器人的 19 个 INT 从字节 2 起，每个点两个字节。9 个输出挤在两个字节里，置位只改自己那一位。

二维码 `qr_1`～`qr_10` 必须用一次「PLC 读取」、连续点数 10，存进 `qr_codes`。逐点读会拼出新旧混合的码。

握手的「置位前等待状态」和「完成状态」写在节点上，不写进点表。

| 握手 | 输出点 | 状态点 | 置位前 | 完成后 |
|---|---|---|---:|---:|
| 开盖启动 | `open_start` | `open_state` | 1 | 3 |
| 开盖取料完成 | `open_finish` | `open_state` | 3 | 未定义，默认脉冲 0.2 秒后复位 |
| 关盖启动 | `close_start` | `close_state` | 1 | 3 |
| 关盖取料完成 | `close_finish` | `close_state` | 3 | 未定义，默认脉冲 0.2 秒后复位 |
| 检测放料移位 | `detect_dispense` | `detect_state` | 1 | 2 |
| 检测启动 | `detect_start` | `detect_state` | 2 | 4 |
| 检测取料移位 | `detect_pick` | `detect_state` | 4 | 5 |
| 检测取料完成 | `detect_finish` | `detect_state` | 5 | 1 |

`device_reset` 只作为可选写入点，开始和结束都不会自动发。

## 全自动定容仪

- 应用项目：ZHANTING（只在双机台流程的左侧）
- 协议：仪器是 Modbus 服务器，调度是客户端，不在本机占 502 端口
- 地址：`192.168.0.100:502`，单元号 1
- 本设备用到的功能块：PLC 写入（下发参数和启动、复位）、PLC 读取（等完成）
- 调度不发初始化。开始前位号 0 须已经是 1。初始化（位号 60 写 2，等到 7 再写 0）由现场事先完成

### 位号 0：设备单元状态（点名 `status`，只读）

| 值 | 含义 |
|---:|---|
| 0 | 未初始化 |
| 1 | 就绪 |
| 2 | 运行中 |
| 3 | 完成。此时可以取瓶，取走后再复位 |
| 4 | 急停 |
| 5 | 报警后转急停 |
| 6 | 初始化中 |
| 7 | 初始化完成 |
| 8 | 换液清洗中 |
| 9 | 换液清洗完成 |

流程只把 3 当成完成。4 和 5 会一直等到超时，不会当成成功。

### 位号 60：设备运行信号（点名 `command`，只写）

| 值 | 含义 | 调度是否发送 |
|---:|---|---|
| 0 | 关闭 / 复位到就绪 | 启动前清一次；取瓶之后再写一次 |
| 1 | 就绪状态下启动 | 参数写完后发送 |
| 2 | 初始化 | 不发送 |
| 3 | 换液清洗 | 不发送 |
| 32 | 急停 | 不发送 |
| 33 | 内部急停并报警 | 不发送 |
| 99 | 删除照片 | 不发送 |

### 启动参数

子流程 `zhanting_iso_start` 按这个顺序写。默认值在该子流程的 `context_vars`，调用前上下文里已有同名变量就用上下文的。

| 点名 | 位号 | 默认 | 含义 |
|---|---:|---:|---|
| `sample_no` | 61 | `iso_sample` = 1 | 样品编号。相同编号会覆盖照片和日志 |
| `bottle_color` | 62 | `iso_color` = 1 | 1 棕色，2 透明。展会只用棕色 |
| `bottle_size` | 63 | `iso_size` = 100 | 50 / 100 / 250。展会只用 100ml |
| `mix_count` | 64 | `iso_mix_count` = 0 | 混匀次数。和时长都写时只做次数 |
| `mix_seconds` | 65 | `iso_mix_seconds` = 0 | 混匀时长，单位秒 |
| `local_touch` | 66 | 0 | 0 表示外部操作。不要写成 1 |

顺序：60 写 0，再写 61～66，最后 60 写 1。

### 只读、图上暂未使用

| 点名 | 位号 | 含义 |
|---|---:|---|
| `task_state` | 5 | 0 等待启动，1 定容进行中，2 混匀进行中，3 已完成 |
| `reagent` | 6 | 0 试剂不足，1 充足 |
| `waste` | 7 | 0 废液已满，1 未满 |
| `sample_echo` | 11 | 本次样品编号回读 |
| `duration` | 12 | 全过程耗时，秒 |
| `result` | 13 | 1 成功，2 失败 |
| `fail_reason` | 14 | 失败原因 1～20，见仪器说明 |

取瓶在 `zhanting_unload_ready`：读到 `status` = 3 后，机器人执行 `pick_beaker`，再由 `zhanting_iso_reset` 把 `command` 写成 0。和滴定仪一起等时，谁先到 3 就先取谁。大约 2 小时还没取齐，该子流程失败（条件比较值 3600，每圈 2 秒）。

## 颜色滴定仪

- 应用项目：ZHANTING（只在双机台流程的左侧）
- 协议：仪器是 Modbus 服务器，调度是客户端
- 地址：`192.168.0.101:502`，单元号 1
- 本设备用到的功能块：PLC 写入、PLC 读取
- 不发初始化。开始前位号 0 须为 1。状态值与定容仪的位号 0 相同。完成是 3，取走滴定瓶后再把位号 60 写成 0

### 位号 60（点名 `command`）

| 值 | 含义 | 调度是否发送 |
|---:|---|---|
| 0 | 关闭 / 复位 | 启动前清一次；取瓶之后再写一次 |
| 1 | 启动 | 配方和批次写完后发送 |
| 2 | 初始化 | 不发送 |
| 3 | 管路清洗 | 不发送 |
| 32 | 急停 | 不发送 |
| 99 | 删除历史数据 | 不发送 |

### 启动参数

子流程 `zhanting_titration_start`。

| 点名 | 位号 | 默认 | 含义 |
|---|---:|---:|---|
| `recipe` | 61 | `titration_recipe` = 0 | 展会只能发 0 |
| `batch` | 62 | `titration_batch` = 0 | 展会默认 0 |

### 只读、图上暂未使用

| 点名 | 位号 | 含义 |
|---|---:|---|
| `recipe_echo` | 11 | 本次配方回读 |
| `batch_echo` | 12 | 本次批次回读 |
| `duration` | 13 | 全过程耗时 |
| `result` | 14 | 0 默认，1 成功，2 失败 |
| `fail_reason` | 15 | 0 成功，1～6 为失败原因 |
| `volume_hi` / `volume_lo` | 16 / 17 | 消耗量（毫升）拆成的两个 16 位字，图上未读取 |

取瓶动作名是 `pick_titrator`，复位子流程是 `zhanting_titration_reset`。

## 新乡检测模块

- 应用项目：XINXIANG
- 协议：本机是 Modbus TCP 服务器，检测模块作为客户端连进来
- 地址：监听 `0.0.0.0:502`，单元号 1。对方应连本机 IP 和这个端口，不要填成对方的 IP
- 配置里 `enabled` 为 false 时，握手节点直接视为成功
- 点位不在展厅这份 `plc_devices` 里。图上「PLC 设备」留空，用的是新乡自己的 `plc`

## 检定系统可选寄存器

- 应用项目：CONST_FLOW
- 检定指令走 MQTT 8870，不走这里
- `plc.enabled` 当前为 false。只有改成 true 才会另连 Modbus TCP 读寄存器；无独立 PLC 时节点直接视为就绪
- 不使用展厅的 `iso` / `titration` 设备名
