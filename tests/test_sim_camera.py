"""Unit tests for the simulated 10x10 circular target camera backend."""

from __future__ import annotations

import math
import unittest

from bittracker.runtime.sim_camera import DEFAULT_TARGET_DIAMETER, SimCameraBackend, SimulatedTarget


class TestSimCamera(unittest.TestCase):
    def test_simulated_target_is_10x10_and_moves_within_bounds(self) -> None:
        target = SimulatedTarget(320, 240, seed=42)
        self.assertEqual(target.diameter, DEFAULT_TARGET_DIAMETER)
        self.assertEqual(target.diameter, 10.0)

        start = (target.x, target.y)
        positions = [start]
        for _ in range(300):
            x, y = target.step(1.0 / 30.0)
            self.assertGreaterEqual(x, target.radius)
            self.assertLessEqual(x, 320.0 - target.radius)
            self.assertGreaterEqual(y, target.radius)
            self.assertLessEqual(y, 240.0 - target.radius)
            positions.append((x, y))

        total_dist = sum(
            math.hypot(positions[i][0] - positions[i - 1][0], positions[i][1] - positions[i - 1][1])
            for i in range(1, len(positions))
        )
        self.assertGreater(total_dist, 100.0)
        xs = [p[0] for p in positions]
        ys = [p[1] for p in positions]
        self.assertGreater(max(xs) - min(xs), 20.0)
        self.assertGreater(max(ys) - min(ys), 20.0)

    def test_sim_backend_interface_and_crop_scaling(self) -> None:
        cam = SimCameraBackend(width=640, height=480, fps=30, seed=7)
        self.assertEqual(cam.name, "simulation")
        self.assertFalse(cam.has_autofocus)
        self.assertTrue(cam.has_scaler_crop)
        self.assertEqual((cam.width, cam.height), (640, 480))

        lx, ly, diam, ow, oh, crop, _ts = cam.step(now=0.0, pace=False)
        self.assertEqual((ow, oh), (640, 480))
        self.assertEqual(crop, (0, 0, 640, 480))
        self.assertAlmostEqual(diam, 10.0, places=4)
        self.assertTrue(0.0 <= lx <= 640.0 and 0.0 <= ly <= 480.0)

        self.assertTrue(cam.set_crop(2.0, 0.5, 0.5))
        self.assertEqual((cam.width, cam.height), (320, 240))
        self.assertEqual(cam.crop, (160, 120, 320, 240))
        _lx2, _ly2, diam2, ow2, oh2, _crop2, _ts2 = cam.step(now=0.033, pace=False)
        self.assertEqual((ow2, oh2), (320, 240))
        self.assertAlmostEqual(diam2, 10.0, places=4)

        self.assertTrue(cam.set_fps(60))
        self.assertFalse(cam.set_focus("manual", 2.0))
        self.assertFalse(cam.trigger_autofocus())
        self.assertIsNone(cam.get_lens_position())
        cam.close()


if __name__ == "__main__":
    unittest.main()
