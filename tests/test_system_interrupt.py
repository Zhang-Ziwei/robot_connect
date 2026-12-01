"""RESET_SYSTEM 的系统级中断：在途的设备调用都要立刻让路，且不依赖项目代码配合。

起因：展厅动作执行中点「重置系统」，返回「展厅动作尚未退出」。send_action 的轮询
只认结果 / 超时（1200 秒）/ 断线，而 TJSH 的重置要先等展厅线程退出才断开机器人，
两边互相等。KAIAO 能中途重置，只是因为它的重置直接断连接，让阻塞的调用失败退出。
"""

import concurrent.futures
import threading
import time
import unittest
from unittest.mock import patch

from core.flow_engine import FlowContext, FlowEngine, FlowNode
from core.http_nodes import build_http_handlers
from core.plc_nodes import build_plc_handlers
from hardware.action_utils import ActionSpec, send_action
from hardware.robot_controller import _await_future
from infrastructure import system_interrupt
from plc_controller.common_plc import MemoryPlcClient

SPEC = ActionSpec.from_action_info("/robot_task", "navi_types", "RobotAction")
FAST = 1.0  # 中断后多久内必须返回（秒）


def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("等待条件超时")
        time.sleep(0.01)


class FakeRobot:
    """只实现 send_action 用到的那几样；reply=True 时立刻回一个成功结果。"""

    robot_name = "fake"

    def __init__(self, reply=False, log=None):
        self.connected = True
        self.reply = reply
        self.topic_messages = {}
        self.published = []
        self.log = log if log is not None else []

    def is_connected(self):
        return self.connected

    def connect(self):
        return False

    def subscribe_topic(self, **_kwargs):
        return True

    def publish_topic(self, topic_name, msg_type, msg_data):
        self.published.append((topic_name, msg_data))
        self.log.append(("publish", topic_name))
        if self.reply and topic_name == SPEC.goal_topic:
            gid = msg_data["goal_id"]["id"]
            self.topic_messages[SPEC.result_topic] = {
                "status": {"goal_id": {"id": gid}, "status": 3}, "result": {},
            }
        return True

    def stop_reconnect(self):
        self.log.append(("stop_reconnect", None))

    def close(self):
        self.connected = False
        self.log.append(("close", None))

    def goals(self):
        return [m for t, m in self.published if t == SPEC.goal_topic]

    def cancels(self):
        return [m for t, m in self.published if t == SPEC.cancel_topic]


def _run_in_thread(fn, *args, **kwargs):
    box = {}

    def target():
        box["result"] = fn(*args, **kwargs)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


class TestToken(unittest.TestCase):
    def test_reset_marks_earlier_tokens_only(self):
        before = system_interrupt.token()
        self.assertFalse(before.is_set())
        system_interrupt.trigger("test")
        self.assertTrue(before.is_set())
        # 重置之后开始的调用不受影响，所以不需要也没有「清除中断」这一步。
        self.assertFalse(system_interrupt.token().is_set())

    def test_wait_wakes_up_promptly(self):
        token = system_interrupt.token()
        threading.Timer(0.1, system_interrupt.trigger, args=("test",)).start()
        started = time.monotonic()
        self.assertTrue(token.wait(10))
        self.assertLess(time.monotonic() - started, FAST)

    def test_stop_signal_also_honours_project_event(self):
        project = threading.Event()
        stop = system_interrupt.stop_signal(project)
        self.assertFalse(stop.is_set())
        project.set()
        self.assertTrue(stop.is_set())

        stop = system_interrupt.stop_signal(threading.Event())
        threading.Timer(0.1, system_interrupt.trigger, args=("test",)).start()
        started = time.monotonic()
        self.assertTrue(stop.wait(10))
        self.assertLess(time.monotonic() - started, FAST)

    def test_wait_idle_reports_calls_still_running(self):
        release = threading.Event()

        def hold():
            with system_interrupt.busy("slow call"):
                release.wait(5)

        thread = threading.Thread(target=hold, daemon=True)
        thread.start()
        _wait_until(lambda: system_interrupt.wait_idle(0) == ["slow call"])
        release.set()
        thread.join(2)
        self.assertEqual(system_interrupt.wait_idle(1), [])


class TestActionInterrupt(unittest.TestCase):
    def test_inflight_action_is_cancelled_on_reset(self):
        """原故障场景：操作已发给机器人、在等 1200 秒的结果时重置。"""
        robot = FakeRobot()
        thread, box = _run_in_thread(
            send_action, robot, SPEC, {"task": "pure_water"},
            timeout=1200, subscribe_settle=0.01,
        )
        _wait_until(lambda: robot.goals())
        started = time.monotonic()
        system_interrupt.trigger("RESET_SYSTEM")
        thread.join(FAST)

        self.assertFalse(thread.is_alive(), "重置后 send_action 仍在等结果")
        self.assertLess(time.monotonic() - started, FAST)
        result = box["result"]
        self.assertFalse(result.succeeded)
        self.assertTrue(result.interrupted)
        goal_id = robot.goals()[0]["goal_id"]["id"]
        self.assertEqual([c["id"] for c in robot.cancels()], [goal_id],
                         "必须向机器人取消的正是这次发出去的 goal")

    def test_reset_during_subscribe_never_publishes_goal(self):
        robot = FakeRobot()
        thread, box = _run_in_thread(
            send_action, robot, SPEC, {"task": "pure_water"},
            timeout=1200, subscribe_settle=5,
        )
        time.sleep(0.1)
        system_interrupt.trigger("RESET_SYSTEM")
        thread.join(FAST)
        self.assertFalse(thread.is_alive())
        self.assertTrue(box["result"].interrupted)
        self.assertEqual(robot.goals(), [], "重置已发生就不能再把动作发给机器人")

    def test_action_after_reset_runs_normally(self):
        system_interrupt.trigger("RESET_SYSTEM")
        robot = FakeRobot(reply=True)
        result = send_action(robot, SPEC, {"task": "pure_water"}, timeout=5, subscribe_settle=0)
        self.assertTrue(result.succeeded)
        self.assertFalse(result.interrupted)
        self.assertEqual(robot.cancels(), [])


class TestServiceWait(unittest.TestCase):
    """service 调用持有 robot.mutex 等响应，close() 也要这把锁，所以必须能放弃等待。"""

    def test_pending_future_is_abandoned_on_reset(self):
        future = concurrent.futures.Future()
        threading.Timer(0.1, system_interrupt.trigger, args=("RESET_SYSTEM",)).start()
        started = time.monotonic()
        with self.assertRaises(system_interrupt.SystemInterrupted):
            _await_future(future, 600, "service")
        self.assertLess(time.monotonic() - started, FAST)
        self.assertTrue(future.cancelled())

    def test_completed_future_returns_value(self):
        future = concurrent.futures.Future()
        future.set_result(True)
        self.assertTrue(_await_future(future, 5, "service"))

    def test_future_failed_with_timeout_is_raised_at_once(self):
        """协程自己超时结束时不能被当成「还在等」，一直轮询到 deadline。"""
        future = concurrent.futures.Future()
        future.set_exception(concurrent.futures.TimeoutError())
        started = time.monotonic()
        with self.assertRaises(concurrent.futures.TimeoutError):
            _await_future(future, 30, "service")
        self.assertLess(time.monotonic() - started, 0.5)

    def test_deadline_raises_same_timeout_as_before(self):
        with self.assertRaises(concurrent.futures.TimeoutError):
            _await_future(concurrent.futures.Future(), 0.3, "service")


class TestHttpInterrupt(unittest.TestCase):
    def test_reset_stops_waiting_for_arm_reply(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def blocking_request(*_args, **_kwargs):
            entered.set()
            release.wait(10)
            raise AssertionError("迟到的回传不该被处理")

        node = FlowNode("arm", "send_http", params={
            "url": "http://arm.test/run", "method": "POST", "body": {"task": "load"},
            "success_field": "success", "success_value": True, "timeout": 120,
        })
        ctx = FlowContext({})
        handler = build_http_handlers()["send_http"]
        with patch("core.http_nodes.requests.request", side_effect=blocking_request):
            thread, box = _run_in_thread(handler, node, ctx)
            self.assertTrue(entered.wait(2))
            started = time.monotonic()
            system_interrupt.trigger("RESET_SYSTEM")
            thread.join(FAST)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, FAST)
        self.assertFalse(box["result"])
        self.assertIn("系统重置", ctx.get("last_http_error"))


class TestPlcInterrupt(unittest.TestCase):
    def test_reset_stops_plc_wait_without_project_stop_event(self):
        plc = MemoryPlcClient({"enabled": True, "protocol": "memory", "points": {
            "state": {"type": "INT", "access": "read", "initial": 0},
        }})
        handler = build_plc_handlers(client=plc)["plc_wait"]
        node = FlowNode("w", "plc_wait", params={"point": "state", "value": 5, "timeout": 120})
        thread, box = _run_in_thread(handler, node, FlowContext({}))
        time.sleep(0.2)
        system_interrupt.trigger("RESET_SYSTEM")
        thread.join(FAST)
        self.assertFalse(thread.is_alive())
        self.assertFalse(box["result"])


class TestEngineInterrupt(unittest.TestCase):
    def test_engine_stops_even_if_project_never_sets_stop_event(self):
        graph = {"start": "d", "nodes": [
            {"id": "d", "type": "delay", "params": {"seconds": 60}},
            {"id": "after", "type": "touch"},
        ], "edges": [{"source": "d", "target": "after"}]}
        touched = []
        engine = FlowEngine(graph, handlers={"touch": lambda n, c: touched.append(n.id) or True})
        thread, box = _run_in_thread(engine.run)
        time.sleep(0.2)
        system_interrupt.trigger("RESET_SYSTEM")
        thread.join(FAST)
        self.assertFalse(thread.is_alive())
        self.assertEqual(box["result"].status, "stopped")
        self.assertEqual(touched, [], "重置后不能再执行下一个节点")

    def test_engine_created_before_reset_runs_fresh_afterwards(self):
        graph = {"start": "a", "nodes": [{"id": "a", "type": "noop"}], "edges": []}
        engine = FlowEngine(graph)
        system_interrupt.trigger("RESET_SYSTEM")
        self.assertTrue(engine.run().success)


class TestResetCannotBeVetoed(unittest.TestCase):
    def _dispatcher(self, shutdown):
        from handlers import dispatcher_base

        class Dispatcher(dispatcher_base.BaseCmdDispatcher):
            def _shutdown_projects(self):
                shutdown()

        for name, value in (("reload_config", None), ("display_config_info", None),
                            ("get_battery_monitor", None), ("get_websocket_client", None)):
            patcher = patch.object(dispatcher_base, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return Dispatcher

    def test_reset_completes_while_action_in_flight_and_project_misbehaves(self):
        log = []
        robot = FakeRobot(log=log)

        def broken_shutdown():
            raise RuntimeError("项目清理出错")

        dispatcher = self._dispatcher(broken_shutdown)({"robot_a": robot})
        thread, box = _run_in_thread(
            send_action, robot, SPEC, {"task": "pure_water"},
            timeout=1200, subscribe_settle=0.01,
        )
        _wait_until(lambda: robot.goals())

        started = time.monotonic()
        response = dispatcher.handle_reset_system({"cmd_type": "RESET_SYSTEM"})

        self.assertTrue(response["success"], response)
        self.assertLess(time.monotonic() - started, FAST + 1)
        thread.join(FAST)
        self.assertTrue(box["result"].interrupted)
        self.assertTrue(dispatcher.reset_system_event.is_set())
        self.assertEqual(dispatcher.robots, {})
        cancel_at = log.index(("publish", SPEC.cancel_topic))
        close_at = log.index(("close", None))
        self.assertLess(cancel_at, close_at, "cancel 必须在断开连接之前发出")

    def test_subclass_cannot_override_reset(self):
        from handlers.dispatcher_base import BaseCmdDispatcher
        with self.assertRaises(TypeError):
            class _Bad(BaseCmdDispatcher):  # noqa: F841
                def handle_reset_system(self, cmd_data):
                    return {"success": False}


class TestZhantingShutdownDuringAction(unittest.TestCase):
    """用户现场的完整路径：展厅流程卡在机器人操作上，重置时 shutdown 要能在等待时间内返回。"""

    def test_shutdown_succeeds_once_reset_interrupts_action(self):
        import copy
        from types import SimpleNamespace
        project = __import__("programs.ZHANTING.ZHANTING", fromlist=["ZhantingHandler"])
        robot = FakeRobot()

        def operation(_node, _ctx):
            return bool(send_action(robot, SPEC, {"task": "pure_water"},
                                    timeout=1200, subscribe_settle=0.01))

        graph = {"flow_id": "t", "start": "op",
                 "nodes": [{"id": "op", "type": "op"}], "edges": []}
        patches = [
            patch.object(project, "_prepare_run",
                         return_value=({"robot_id": "robot_a"}, SimpleNamespace(close=lambda: None))),
            patch.object(project, "get_require_process_begins", return_value=True),
            patch.object(project, "require_one_enabled",
                         side_effect=lambda *_: ("t", copy.deepcopy(graph), None)),
            patch.object(project, "build_handler_registry",
                         side_effect=lambda *a, **k: {"op": operation}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        handler = project.ZhantingHandler({"robot_a": object()})
        self.assertTrue(handler.handle_process_begins({"cmd_id": "c"})["success"])
        _wait_until(lambda: robot.goals())

        system_interrupt.trigger("RESET_SYSTEM")
        self.assertTrue(handler.shutdown(), "动作已被中断，引擎线程应在等待时间内退出")
        self.assertEqual(len(robot.cancels()), 1)


class TestConstShutdownDuringAction(unittest.TestCase):
    """CONST 卡在机器人动作时重置：旧线程必须退出，否则立刻 PROCESS_BEGINS 会误报已在运行。"""

    def test_shutdown_joins_loop_so_process_begins_can_restart(self):
        import copy
        project = __import__("programs.CONST_FLOW.CONST_FLOW", fromlist=["CONSTFlowHandler"])
        robot = FakeRobot()
        entered = threading.Event()

        def operation(_node, _ctx):
            entered.set()
            return bool(send_action(
                robot, SPEC, {"task": "uninstall_gauge"},
                timeout=1200, subscribe_settle=0.01,
            ))

        graph = {
            "flow_id": "t", "start": "op", "role": "entry", "enabled": True,
            "nodes": [{"id": "op", "type": "op", "label": "op"}], "edges": [],
        }
        patches = [
            patch.object(project, "get_require_process_begins", return_value=True),
            patch.object(
                project, "require_one_enabled",
                side_effect=lambda *_: ("t", copy.deepcopy(graph), None),
            ),
            patch.object(
                project, "build_handler_registry",
                side_effect=lambda *a, **k: {"op": operation},
            ),
            patch.object(project, "start_wait_event", return_value=None),
            patch.object(project.ConSTMqttAdapter, "connect", return_value=True),
            patch.object(project.ConSTMqttAdapter, "disconnect", return_value=None),
            patch.object(project.ConSTMqttAdapter, "human_handled", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        handler = project.CONSTFlowHandler({"robot_a": robot})
        self.assertTrue(handler.handle_process_begins({"cmd_id": "c1"})["success"])
        _wait_until(entered.is_set)
        _wait_until(lambda: bool(robot.goals()))

        system_interrupt.trigger("RESET_SYSTEM")
        self.assertTrue(handler.shutdown())
        self.assertIsNone(handler._loop_thread)
        self.assertEqual(len(robot.cancels()), 1)

        again = handler.handle_process_begins({"cmd_id": "c2"})
        self.assertTrue(again["success"], again)
        self.addCleanup(handler.shutdown)


if __name__ == "__main__":
    unittest.main()
