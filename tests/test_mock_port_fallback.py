"""mock 只用配置文件里的端口。端口被占用则失败，不自动换 19090，也不改配置。"""

import unittest
from unittest.mock import patch

from network.flow_api_server import (
    _apply_mock_ports_to_dryrun,
    _choose_mock_ports,
    _localhost_robots_from_config,
    _restore_mock_ports_to_dryrun,
    _wanted_mock_ports,
)
import network.flow_api_server as fas


class TestLocalhostRobotsFromConfig(unittest.TestCase):
    def test_reads_enabled_localhost_robots_only(self):
        cfg = {
            "robots": {
                "robot_a": {"host": "127.0.0.1", "port": "9090", "enabled": True},
                "robot_b": {"host": "127.0.0.1", "port": 9091, "enabled": False},
                "robot_d": {"host": "127.0.0.1", "port": "9093", "enabled": True},
                "robot_c": {"host": "172.16.13.9", "port": "9090", "enabled": True},
            }
        }
        with patch("infrastructure.config_loader.load_config", return_value=cfg):
            got = _localhost_robots_from_config()
        self.assertEqual(got, [("robot_a", 9090), ("robot_d", 9093)])

    def test_wanted_falls_back_to_dryrun_mapping(self):
        class Mod:
            MOCK_ROBOTS = {
                "robot_a": ("127.0.0.1", 9090),
                "robot_x": ("10.0.0.1", 9090),
            }

        with patch.object(fas, "_localhost_robots_from_config", return_value=[]):
            got = _wanted_mock_ports(Mod)
        self.assertEqual(got, [("robot_a", 9090)])


class TestChooseMockPorts(unittest.TestCase):
    def test_free_ports_use_config(self):
        wanted = [("robot_a", 9090), ("arm_1", 9100)]
        with patch.object(fas, "_tcp_open", return_value=False):
            ports, err = _choose_mock_ports(wanted)
        self.assertIsNone(err)
        self.assertEqual(ports, wanted)

    def test_occupied_port_fails_without_rewriting(self):
        def tcp(_host, port, timeout=0.4):
            return port == 9090

        with patch.object(fas, "_tcp_open", side_effect=tcp), \
             patch.object(fas, "_port_held_by_our_mock", return_value=False):
            ports, err = _choose_mock_ports([("robot_a", 9090), ("robot_d", 9093)])
        self.assertIsNone(ports)
        self.assertIn("9090", err)
        self.assertIn("robot_a", err)
        self.assertNotIn("19090", err)

    def test_our_mock_on_config_port_is_reused(self):
        def tcp(_host, port, timeout=0.4):
            return port == 9090

        with patch.object(fas, "_tcp_open", side_effect=tcp), \
             patch.object(fas, "_port_held_by_our_mock", return_value=True):
            ports, err = _choose_mock_ports([("robot_a", 9090)])
        self.assertIsNone(err)
        self.assertEqual(ports, [("robot_a", 9090)])

    def test_more_than_three_robots(self):
        wanted = [(f"robot_{i}", 9090 + i) for i in range(5)]
        with patch.object(fas, "_tcp_open", return_value=False):
            ports, err = _choose_mock_ports(wanted)
        self.assertIsNone(err)
        self.assertEqual(ports, wanted)


class TestApplyDryrunPorts(unittest.TestCase):
    def test_replace_mapping_with_config_robots(self):
        class Mod:
            MOCK_ROBOTS = {"robot_a": ("127.0.0.1", 9090)}

        orig = _apply_mock_ports_to_dryrun(Mod, [("robot_a", 9090), ("robot_d", 9093)])
        self.assertEqual(Mod.MOCK_ROBOTS, {
            "robot_a": ("127.0.0.1", 9090),
            "robot_d": ("127.0.0.1", 9093),
        })
        _restore_mock_ports_to_dryrun(Mod, orig)
        self.assertEqual(Mod.MOCK_ROBOTS, {"robot_a": ("127.0.0.1", 9090)})


if __name__ == "__main__":
    unittest.main()
