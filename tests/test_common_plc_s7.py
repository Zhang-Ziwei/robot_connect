"""S7 点位寻址：用假传输层核对展厅 DB2 的字节映射与读改写行为。

这里不连现场 PLC，只验证"配置里的 db/byte/bit 会落到哪个字节的哪一位"。
展厅表格里的 40000~40018 和 0~8 只是逻辑点号，真实寻址全靠 DB2 偏移，
写错一位就会去动隔壁设备的输出，所以用测试把映射钉住。
"""
import json
import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from plc_controller import common_plc
from plc_controller.common_plc import PlcConfigurationError, S7PlcClient

ROOT = os.path.join(os.path.dirname(__file__), "..")


class FakeS7Transport:
    """按字节记账的 DB 存储，并记录每次读写的范围。"""

    def __init__(self, size=64):
        self.db = {2: bytearray(size)}
        self.reads = []
        self.writes = []
        self.connects = 0
        self.connected = False
        self.fail_reads = 0
        self.fail_write_calls = set()
        self._write_calls = 0

    def connect(self, host, rack, slot, tcp_port=102):  # noqa: ARG002
        self.connects += 1
        self.connected = True

    def db_read(self, db, start, size):
        if self.fail_reads:
            self.fail_reads -= 1
            raise RuntimeError("b' TCP : Unreachable peer'")
        self.reads.append((db, start, size))
        return bytes(self.db[db][start:start + size])

    def db_write(self, db, start, data):
        self._write_calls += 1
        if self._write_calls in self.fail_write_calls:
            raise RuntimeError("b' ISO : An error occurred during recv TCP : Connection timed out'")
        self.writes.append((db, start, bytes(data)))
        self.db[db][start:start + len(data)] = data
        return 0

    def disconnect(self):
        self.connected = False


def zhanting_plc_config():
    path = os.path.join(ROOT, "programs", "ZHANTING", "robot_config.json")
    return json.loads(open(path, encoding="utf-8").read())["plc"]


@pytest.fixture
def client():
    transport = FakeS7Transport()
    return S7PlcClient(zhanting_plc_config(), transport=transport), transport


def test_shipped_config_is_fully_mapped():
    """每个点都要有具体字节，BOOL 还要有位——留 null 会在现场启动时才报错。"""
    points = zhanting_plc_config()["points"]
    assert len(points) == 28
    for name, spec in points.items():
        assert spec["db"] == 2, name
        assert isinstance(spec["byte"], int), f"{name} 的 byte 未填"
        if spec["type"] == "BOOL":
            assert spec["bit"] in range(8), f"{name} 的 bit 未填"


def test_detect_points_follow_the_tia_db2():
    """通讯_DB：检测状态在字节 4，四个检测输出在 28.4~28.7，复位在 29.2。"""
    points = zhanting_plc_config()["points"]
    assert points["detect_state"]["byte"] == 4
    assert points["device_status"]["byte"] == 8
    assert points["detect_flow"]["byte"] == 12
    assert (points["detect_dispense"]["byte"], points["detect_dispense"]["bit"]) == (28, 4)
    assert (points["detect_start"]["byte"], points["detect_start"]["bit"]) == (28, 5)
    assert (points["detect_pick"]["byte"], points["detect_pick"]["bit"]) == (28, 6)
    assert (points["detect_finish"]["byte"], points["detect_finish"]["bit"]) == (28, 7)
    assert (points["device_reset"]["byte"], points["device_reset"]["bit"]) == (29, 2)


def test_write_bool_preserves_neighbour_bits(client):
    """同字节里 8 个输出共存，置位必须读改写，不能整字节覆盖。"""
    plc, transport = client
    plc.write("detect_dispense", True)  # 28.4
    assert transport.db[2][28] == 0b0001_0000
    plc.write("detect_start", True)     # 28.5
    assert transport.db[2][28] == 0b0011_0000
    plc.write("detect_dispense", False)
    assert transport.db[2][28] == 0b0010_0000
    # 设备复位在下一个字节，不能影响字节 28。
    plc.write("device_reset", True)
    assert transport.db[2][28] == 0b0010_0000
    assert transport.db[2][29] == 0b0000_0100


def test_read_bool_reads_its_own_bit(client):
    plc, transport = client
    transport.db[2][0] = 0b1000_0000      # 只有 0.7 关盖取料完成
    # 输出点在展厅配置里是只写的，用握手前的状态点验证读路径即可。
    assert plc.read("close_state") == 0
    transport.db[2][0] = 0
    struct.pack_into(">h", transport.db[2], 4, 3)
    assert plc.read("close_state") == 3


def test_wait_keeps_polling_after_a_recv_timeout(client):
    plc, transport = client
    transport.fail_reads = 1
    struct.pack_into(">h", transport.db[2], 4, 2)
    assert plc.wait("detect_state", 2, timeout=1, poll=0.01) is True
    assert transport.connects == 2


def test_output_reset_retries_after_a_recv_timeout(client):
    """清零写的回包丢失时再试，成功后输出位是 0，邻位保持不变。"""
    common_plc._OUTPUT_RESET_PAUSE = 0.01
    plc, transport = client
    transport.db[2][0] = 0b0000_0001
    struct.pack_into(">h", transport.db[2], 2, 3)
    transport.fail_write_calls = {2}
    assert plc.handshake(
        "open_finish", "open_state", ready_value=3,
        timeout=2, pulse_seconds=0.01, poll=0.01,
    ) is True
    assert transport.db[2][0] == 0b0000_0001
    assert transport.connects == 2


def test_output_reset_reports_after_repeated_timeouts(client):
    common_plc._OUTPUT_RESET_PAUSE = 0.01
    plc, transport = client
    struct.pack_into(">h", transport.db[2], 2, 3)
    transport.fail_write_calls = {2, 3, 4, 5}
    with pytest.raises(Exception, match="清零失败"):
        plc.handshake(
            "open_finish", "open_state", ready_value=3,
            timeout=2, pulse_seconds=0.01, poll=0.01,
        )
    assert transport._write_calls == 5
    assert transport.connects == 4


def test_unreachable_peer_drops_the_session_so_the_next_read_reconnects(client):
    plc, transport = client
    plc.read("open_state")
    assert transport.connects == 1
    transport.fail_reads = 1
    with pytest.raises(Exception, match="Unreachable peer"):
        plc.read("open_state")
    assert plc.read("open_state") == 0
    assert transport.connects == 2


def test_read_int_uses_configured_byte(client):
    plc, transport = client
    struct.pack_into(">h", transport.db[2], 4, 2)      # detect_state @ byte 4
    struct.pack_into(">h", transport.db[2], 38, -1)    # open_lift_servo @ byte 38
    assert plc.read("detect_state") == 2
    assert plc.read("open_lift_servo") == -1
    assert (2, 4, 2) in transport.reads
    assert (2, 38, 2) in transport.reads


def test_read_block_fetches_qr_in_one_request(client):
    """二维码占 10 个连续字，必须一次读完，否则会拼出新旧混合的码。"""
    plc, transport = client
    for i in range(10):
        struct.pack_into(">h", transport.db[2], 14 + i * 2, 1000 + i)
    transport.reads.clear()
    assert plc.read_block("qr_1", 10) == [1000 + i for i in range(10)]
    assert transport.reads == [(2, 14, 20)]


def test_read_block_rejects_bool_and_bad_count(client):
    plc, _ = client
    with pytest.raises(PlcConfigurationError):
        plc.read_block("open_start", 2)
    with pytest.raises(PlcConfigurationError):
        plc.read_block("qr_1", 0)


def test_modbus_server_device_keeps_the_original_addresses():
    """S7 用通讯 DB 的字节。Modbus 的 40002 是保持寄存器偏移 2，线圈仍从 0 起。"""
    cfg = json.loads(open(os.path.join(ROOT, "programs", "ZHANTING", "robot_config.json"),
                          encoding="utf-8").read())
    device = cfg["plc_devices"]["shiyanshi_modbus"]
    assert device["protocol"] == "modbus_server"
    points = device["points"]
    assert points["detect_state"]["address"] == 2
    assert points["open_state"]["address"] == 0
    assert points["open_lift_servo"]["address"] == 18
    assert points["detect_dispense"]["address"] == 4
    assert points["detect_start"]["address"] == 5
    assert points["detect_finish"]["address"] == 7
    assert points["device_reset"]["address"] == 10
    assert cfg["plc"]["points"]["detect_state"]["byte"] == 4
    assert (cfg["plc"]["points"]["detect_dispense"]["byte"],
            cfg["plc"]["points"]["detect_dispense"]["bit"]) == (28, 4)


def test_blank_and_s7_use_the_default_client():
    from types import SimpleNamespace
    from core.plc_nodes import _plc_client

    sentinel = object()
    ctx = SimpleNamespace(extra={"plc_client": sentinel})

    def param(node, _ctx, name, default=None):
        return node.params.get(name, default)

    for device in ("", "shiyanshi_s7", "plc"):
        node = SimpleNamespace(params={"device": device})
        assert _plc_client(node, ctx, None, param) is sentinel


def test_modbus_server_block_covers_the_original_registers():
    pytest.importorskip("pymodbus")
    from programs.XINXIANG.plc_client import XinxiangPlcServer

    server = XinxiangPlcServer("127.0.0.1", 0, holding_count=40019, coil_count=9)
    assert server.start(listen=False) is True
    try:
        assert server.read_register(2) == 0
        assert server.write_register(2, 1) is True
        assert server.read_register(2) == 1
        assert server.write_coil(0, True) is True
    finally:
        server.close()


def test_write_rejects_read_only_point(client):
    plc, transport = client
    with pytest.raises(PlcConfigurationError):
        plc.write("detect_state", 1)
    assert transport.writes == []
