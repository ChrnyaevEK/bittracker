"""Unit tests for Kalman filtering, motion filtering, scoring, and multi-target association."""

from __future__ import annotations

import math
import unittest

from bittracker.core.config import TrackerConfig
from bittracker.tracking.association import TrackManager
from bittracker.tracking.filters.kalman import Kalman2D
from bittracker.tracking.filters.motion import MotionFilter2D
from bittracker.tracking.scoring import (
    Candidate,
    area_bounds,
    compute_aspect_ratio,
    compute_circularity,
    compute_extent,
    compute_mm_metrics,
    compute_solidity,
    deduplicate_candidates,
    equivalent_diameter,
    select_best_candidate,
)


def _cand(cx: float, cy: float, d: float = 10.0, score: float = 0.85, polarity: str = "bright") -> Candidate:
    return Candidate(
        cx=cx,
        cy=cy,
        diameter=d,
        width=int(round(d)),
        height=int(round(d)),
        area=math.pi * (d * 0.5) ** 2,
        circularity=0.88,
        aspect_ratio=0.98,
        extent=0.78,
        solidity=0.97,
        contrast=60.0,
        polarity=polarity,
        score=score,
    )


class TestKalman(unittest.TestCase):
    def test_tracks_constant_velocity_motion(self) -> None:
        kf = Kalman2D(process_noise=50.0, measurement_noise=0.5)
        dt = 1.0 / 30.0
        for i in range(40):
            true_x = 100.0 + 90.0 * (i * dt)
            true_y = 200.0 - 45.0 * (i * dt)
            if kf.initialized:
                kf.predict(dt)
            fx, fy = kf.update(true_x, true_y)

        px, py = kf.predict(dt)
        expected_x = 100.0 + 90.0 * (40 * dt)
        expected_y = 200.0 - 45.0 * (40 * dt)
        self.assertLess(abs(px - expected_x), 1.5)
        self.assertLess(abs(py - expected_y), 1.5)
        self.assertLess(abs(fx - (expected_x - 90.0 * dt)), 1.0)
        self.assertLess(abs(fy - (expected_y + 45.0 * dt)), 1.0)


class TestMotionFilter(unittest.TestCase):
    def test_off_passthrough(self) -> None:
        mf = MotionFilter2D()
        self.assertEqual(mf.apply(123.4, 567.8, 0.016, "off", 0.5, 5.0), (123.4, 567.8))

    def test_lowpass_suppresses_high_frequency_jitter(self) -> None:
        mf = MotionFilter2D()
        dt = 1.0 / 60.0
        amp_in = 10.0
        outs = []
        for i in range(180):
            t = i * dt
            x = 200.0 + amp_in * math.sin(2.0 * math.pi * 15.0 * t)
            ox, _ = mf.apply(x, 100.0, dt, "lowpass", 0.5, 1.5)
            if i >= 60:
                outs.append(ox - 200.0)
        peak_out = max(abs(v) for v in outs)
        self.assertLess(peak_out, amp_in * 0.25)

    def test_highpass_removes_slow_drift_and_stays_anchored(self) -> None:
        mf = MotionFilter2D()
        dt = 1.0 / 60.0
        outs_slow = []
        for i in range(240):
            x = 300.0 + 0.5 * i  # steady slow ramp
            ox, _ = mf.apply(x, 100.0, dt, "highpass", 2.0, 20.0)
            if i >= 120:
                outs_slow.append(ox - 300.0)
        # Should stay centered near anchor (300) instead of drifting up to 420.
        self.assertLess(max(abs(v) for v in outs_slow), 10.0)

    def test_bandpass_keeps_passband_and_attenuates_noise(self) -> None:
        mf_pass = MotionFilter2D()
        mf_noise = MotionFilter2D()
        dt = 1.0 / 100.0
        pass_vals = []
        noise_vals = []
        for i in range(300):
            t = i * dt
            op, _ = mf_pass.apply(100.0 + 10.0 * math.sin(2.0 * math.pi * 5.0 * t), 50.0, dt, "bandpass", 2.0, 12.0)
            on, _ = mf_noise.apply(100.0 + 10.0 * math.sin(2.0 * math.pi * 40.0 * t), 50.0, dt, "bandpass", 2.0, 12.0)
            if i >= 100:
                pass_vals.append(op - 100.0)
                noise_vals.append(on - 100.0)
        self.assertGreater(max(abs(v) for v in pass_vals), max(abs(v) for v in noise_vals) * 2.0)


class TestScoring(unittest.TestCase):
    def test_perfect_circle_metrics(self) -> None:
        r = 5.0
        area = math.pi * r * r
        perim = 2.0 * math.pi * r
        self.assertAlmostEqual(compute_circularity(area, perim), 1.0, places=5)
        self.assertAlmostEqual(equivalent_diameter(area), 10.0, places=5)
        self.assertAlmostEqual(compute_aspect_ratio(10.0, 10.0), 1.0, places=5)
        self.assertAlmostEqual(compute_extent(area, 10.0, 10.0), math.pi / 4.0, places=4)
        self.assertAlmostEqual(compute_solidity(area, area), 1.0, places=5)

    def test_area_bounds_cover_10px_and_scaled_targets(self) -> None:
        lo, hi = area_bounds(4.0, 80.0)
        self.assertLess(lo, math.pi * 2.5 * 2.5)
        self.assertLess(math.pi * 5.0 * 5.0, hi)
        self.assertLess(math.pi * 20.0 * 20.0, hi)
        # Pixel-level targets (1x1px) must pass min_area when min_diameter <= 2.5
        lo_px, _ = area_bounds(1.0, 20.0)
        self.assertEqual(lo_px, 1.0)

    def test_deduplicates_overlapping_candidates(self) -> None:
        a = _cand(100.0, 100.0, d=10.0, score=0.90, polarity="bright")
        b = _cand(102.0, 101.0, d=10.0, score=0.70, polarity="dark")
        c = _cand(220.0, 140.0, d=12.0, score=0.80, polarity="bright")
        kept = deduplicate_candidates([a, b, c])
        self.assertEqual(len(kept), 2)
        self.assertEqual(kept[0].cx, 100.0)
        self.assertEqual(kept[1].cx, 220.0)

    def test_motion_gating_prefers_predicted_target(self) -> None:
        near = _cand(102.0, 101.0, d=10.0)
        far_bright = _cand(280.0, 280.0, d=10.0, score=0.95)
        best = select_best_candidate(
            [far_bright, near],
            predicted=(100.0, 100.0),
            last_diameter=10.0,
            max_jump_px=40.0,
        )
        self.assertIsNotNone(best)
        self.assertEqual(best.cx, 102.0)

    def test_compute_mm_metrics(self) -> None:
        self.assertEqual(compute_mm_metrics(0.0, [10.0]), (None, None, None))
        self.assertEqual(compute_mm_metrics(10.0, []), (None, None, None))
        mm_per_px, precision_mm, med_d = compute_mm_metrics(5.0, [10.0])
        self.assertAlmostEqual(mm_per_px, 0.5, places=6)
        self.assertAlmostEqual(precision_mm, 0.25, places=6)
        self.assertAlmostEqual(med_d, 10.0, places=6)
        # Median resists outlier blob diameters
        mm_per_px, precision_mm, med_d = compute_mm_metrics(10.0, [19.0, 20.0, 100.0])
        self.assertAlmostEqual(med_d, 20.0, places=6)
        self.assertAlmostEqual(mm_per_px, 0.5, places=6)
        self.assertAlmostEqual(precision_mm, 0.25, places=6)


class TestMultiTargetAssociation(unittest.TestCase):
    def test_confirms_multiple_tracks_and_keeps_ids(self) -> None:
        cfg = TrackerConfig(min_confirm_frames=2, max_miss_frames=3, trace_min_step_px=0.5).clamped()
        mgr = TrackManager()

        # Frame 1: two tentative detections — nothing confirmed yet (prevents 1-frame noise trails).
        ev1 = mgr.update([_cand(50.0, 60.0), _cand(300.0, 200.0, d=14.0)], 0.00, cfg)
        self.assertEqual(len(ev1.active_tracks), 0)
        self.assertEqual(len(ev1.new_segments), 0)

        # Frame 2: both detections persist -> both confirmed with distinct IDs and initial trail segments!
        ev2 = mgr.update([_cand(54.0, 61.0), _cand(296.0, 203.0, d=14.5)], 0.033, cfg)
        self.assertEqual(len(ev2.active_tracks), 2)
        self.assertEqual(sorted(ev2.confirmed_ids), [1, 2])
        self.assertGreaterEqual(len(ev2.new_segments), 4)
        self.assertNotEqual(ev2.active_tracks[0].color_hex, ev2.active_tracks[1].color_hex)

        # Frame 3: target 2 disappears -> still predicted for a bit; target 1 continues smoothly.
        ev3 = mgr.update([_cand(58.0, 62.0)], 0.066, cfg)
        states = {t.track_id: t.state for t in ev3.active_tracks}
        self.assertEqual(states[1], "LOCKED")
        self.assertEqual(states[2], "PREDICTING")

        # Advance past max_miss_frames -> target 2 expires cleanly; target 1 keeps ID #1.
        for i in range(4):
            ev = mgr.update([_cand(62.0 + i * 4.0, 63.0)], 0.10 + i * 0.033, cfg)
        ids = [t.track_id for t in ev.active_tracks]
        self.assertEqual(ids, [1])
        self.assertEqual(mgr.total_confirmed, 2)

    def test_respects_max_targets_limit(self) -> None:
        cfg = TrackerConfig(min_confirm_frames=1, max_targets=2).clamped()
        mgr = TrackManager()
        ev = mgr.update(
            [_cand(50.0, 50.0, score=0.6), _cand(150.0, 50.0, score=0.9), _cand(250.0, 50.0, score=0.8)],
            0.0,
            cfg,
        )
        self.assertEqual(len(ev.active_tracks), 2)
        # Highest-scoring two detections were picked
        xs = sorted(round(t.x) for t in ev.active_tracks)
        self.assertEqual(xs, [150, 250])

    def test_ignores_single_frame_noise_spike(self) -> None:
        cfg = TrackerConfig(min_confirm_frames=2).clamped()
        mgr = TrackManager()
        ev1 = mgr.update([_cand(400.0, 300.0)], 0.0, cfg)
        ev2 = mgr.update([], 0.033, cfg)
        ev3 = mgr.update([], 0.066, cfg)
        self.assertEqual(ev1.new_segments, [])
        self.assertEqual(ev2.new_segments, [])
        self.assertEqual(ev3.new_segments, [])
        self.assertEqual(mgr.total_confirmed, 0)

    def test_kalman_disabled_uses_exact_raw_coordinates(self) -> None:
        cfg = TrackerConfig(
            kalman_enabled=False,
            shape_filter=False,
            min_confirm_frames=1,
            trace_min_step_px=0.0,
            min_diameter=1.0,
        ).clamped()
        mgr = TrackManager()
        mgr.update([_cand(100.25, 200.5, d=1.5)], 0.0, cfg)
        ev = mgr.update([_cand(104.75, 199.0, d=1.5)], 0.033, cfg)
        self.assertEqual(len(ev.active_tracks), 1)
        tr = ev.active_tracks[0]
        # Without Kalman smoothing, reported position equals raw detection exactly.
        self.assertEqual(tr.x, 104.75)
        self.assertEqual(tr.y, 199.0)


if __name__ == "__main__":
    unittest.main()
