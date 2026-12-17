"""Z1 无界面物理回归与命令取消测试。"""

import asyncio
import threading
import unittest
from dataclasses import replace
from unittest.mock import patch

import numpy as np

from simulation.mujoco import MujocoRuntime, load_environment_config
from simulation.mujoco.backend import MujocoBackend
from simulation.mujoco.controller import Z1Controller
from simulation.mujoco.errors import MujocoCancelledError, MujocoIKError
from simulation.mujoco.evaluation import Z1PickPlaceEvaluator


class Z1ControllerTests(unittest.TestCase):
    def setUp(self):
        config = load_environment_config()
        self.backend = MujocoBackend(config)
        self.addCleanup(self.backend.close)
        self.controller = Z1Controller(self.backend, config.controller)
        self.rotation = np.asarray(config.controller.default_down_rotation).reshape(3, 3)

    def test_failed_solve_preserves_scene_and_next_solution(self):
        backend = self.backend
        target = np.array([0.06, -0.13, 0.88])
        initial = backend.data.qpos.copy()
        expected = self.controller.solve_ik(target, self.rotation).copy()
        with self.assertRaises(MujocoIKError):
            self.controller.solve_ik(np.array([5.0, 0.0, 0.0]), self.rotation)
        actual = self.controller.solve_ik(target, self.rotation)
        np.testing.assert_allclose(actual, expected, atol=1e-12, rtol=0)
        np.testing.assert_array_equal(backend.data.qpos, initial)
        self.assertEqual(backend.sim_time, 0.0)

    def test_cancel_during_ik_stops_before_motion(self):
        cancel = threading.Event()
        with patch.object(cancel, "is_set", side_effect=[False, True]):
            with self.assertRaises(MujocoCancelledError):
                self.controller.solve_ik(
                    np.array([0.06, -0.13, 0.88]), self.rotation, cancel=cancel
                )
        self.assertEqual(self.backend.sim_time, 0.0)

    def test_three_cubes_stay_in_container_after_sequence(self):
        evaluator = Z1PickPlaceEvaluator(self.backend, self.controller)
        evaluator.run_sequence()
        for color in evaluator.COLORS:
            with self.subTest(color=color):
                self.assertTrue(evaluator.in_container(color))


class Z1RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.runtime = MujocoRuntime(load_environment_config(), viewer_enabled=False)
        self.addCleanup(self.runtime.close)

    async def test_cancel_running_motion_keeps_worker_available(self):
        started = threading.Event()
        stopped = threading.Event()

        def wait_for_cancel(position, rotation, *, cancel):
            started.set()
            if cancel.wait(5):
                stopped.set()
                raise MujocoCancelledError("动作已取消")
            raise AssertionError("求解器未收到取消信号")

        runtime = self.runtime
        with patch.object(runtime._controller, "solve_ik", wait_for_cancel):
            motion = asyncio.create_task(
                runtime.move_ee(frame="world", position=[0.06, -0.13, 0.88])
            )
            self.assertTrue(await asyncio.to_thread(started.wait, 5))
            motion.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await motion
            description = await runtime.describe()
            self.assertTrue(stopped.is_set())
            self.assertEqual(description["environment_id"], runtime.config.environment_id)

    def test_queued_reset_does_not_execute_after_timeout(self):
        runtime = self.runtime
        config = runtime.config
        before = runtime.call("observe", {"render": False})
        release = threading.Event()
        short_timeout = replace(config.runtime, command_timeout_seconds=0.05)
        # 阻塞队首，使 reset 在队列中超时，再通过 observe 等待队列排空。
        with patch.object(runtime, "_describe", lambda: release.wait(5)):
            first = runtime._enqueue("describe", {})
            try:
                with patch.object(
                    runtime, "config", replace(config, runtime=short_timeout)
                ):
                    with self.assertRaises(TimeoutError):
                        runtime.call("reset", {})
            finally:
                release.set()
            first.future.result(timeout=5)
        after = runtime.call("observe", {"render": False})
        self.assertEqual(after.state, before.state)
