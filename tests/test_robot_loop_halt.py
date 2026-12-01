"""断开机器人时要先取消事件循环里的任务，再关闭循环。"""
import asyncio
import threading
import unittest
import warnings

from hardware.robot_controller import RobotController


class TestHaltEventLoop(unittest.TestCase):
    def test_pending_task_is_cancelled_before_loop_closes(self):
        robot = RobotController.__new__(RobotController)
        robot.robot_name = "fake"
        loop = asyncio.new_event_loop()
        started = threading.Event()

        async def hang():
            started.set()
            await asyncio.sleep(30)

        def run():
            asyncio.set_event_loop(loop)
            loop.create_task(hang())
            loop.run_forever()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(started.wait(2))

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            robot._halt_event_loop(loop, thread, None)

        self.assertFalse(thread.is_alive())
        self.assertTrue(loop.is_closed())
        messages = " ".join(str(item.message) for item in caught)
        self.assertNotIn("Task was destroyed but it is pending", messages)
        self.assertNotIn("Event loop is closed", messages)


if __name__ == "__main__":
    unittest.main()
