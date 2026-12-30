"""Pure-Python unit tests (no OpenCV required) for bittracker core logic."""

from __future__ import annotations

import io
import json
import math
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from bittracker.association import TrackManager
from bittracker.config import (
    LiveConfig,
    TrackerConfig,
    compute_output_size,
    compute_scaler_crop,
    delete_config_profile,
    list_config_profiles,
    load_active_config_name,
    load_config_profile,
    load_saved_settings,
    sanitize_config_name,
    save_config_profile,
    save_settings,
    select_sensor_mode,
)
from bittracker.filters import MotionFilter2D
from bittracker.kalman import Kalman2D
from bittracker.media import (
    delete_media_file,
    ensure_media_dirs,
    list_media,
    resolve_media_path,
    sanitize_filename,
    save_uploaded_file,
)
from bittracker.scoring import (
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
from bittracker.server import create_server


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


class TestConfig(unittest.TestCase):
    def test_clamps_bounds_and_odd_block_size(self) -> None:
        cfg = TrackerConfig(
            port=99999,
            adaptive_block_size=30,
            min_diameter=0.5,
            max_diameter=1.2,
            blur_ksize=4,
            detect_scale=0.1,
            max_targets=500,
            polarity="invalid",
            af_mode="invalid",
            af_range="invalid",
            lens_position=99.0,
            trace_width=25,
            trace_scroll_px=99,
            motion_filter_mode="bandpass",
            motion_filter_low_hz=10.0,
            motion_filter_high_hz=5.0,
            zoom=99.0,
            pan_x=-2.0,
            pan_y=3.0,
            view_mode="invalid",
            morph_kernel=4,
            morph_order="invalid",
            erode_iters=-2,
            dilate_iters=99,
        ).clamped()
        self.assertEqual(cfg.port, 65535)
        self.assertEqual(cfg.adaptive_block_size % 2, 1)
        self.assertEqual(cfg.min_diameter, 1.0)
        self.assertGreater(cfg.max_diameter, cfg.min_diameter)
        self.assertEqual(cfg.blur_ksize, 5)
        self.assertEqual(cfg.morph_kernel, 5)
        self.assertEqual(cfg.morph_order, "erode_dilate")
        self.assertEqual(cfg.erode_iters, 0)
        self.assertEqual(cfg.dilate_iters, 10)
        self.assertEqual(cfg.detect_scale, 0.25)
        self.assertEqual(cfg.max_targets, 64)
        self.assertEqual(cfg.polarity, "bright")
        self.assertEqual(cfg.af_mode, "continuous")
        self.assertEqual(cfg.af_range, "full")
        self.assertEqual(cfg.view_mode, "raw")
        self.assertEqual(cfg.lens_position, 15.0)
        self.assertEqual(cfg.trace_width, 10)
        self.assertEqual(cfg.trace_scroll_px, 20)
        self.assertEqual(cfg.motion_filter_mode, "bandpass")
        self.assertEqual(cfg.motion_filter_low_hz, 10.0)
        self.assertGreater(cfg.motion_filter_high_hz, cfg.motion_filter_low_hz)
        self.assertEqual(cfg.zoom, 8.0)
        self.assertEqual(cfg.pan_x, 0.0)
        self.assertEqual(cfg.pan_y, 1.0)
        self.assertEqual(TrackerConfig().max_jump_px, 150.0)

    def test_compute_output_size(self) -> None:
        self.assertEqual(compute_output_size(640, 480, 1.0), (640, 480))
        self.assertEqual(compute_output_size(640, 480, 2.0), (320, 240))
        w, h = compute_output_size(640, 480, 3.0)
        self.assertEqual((w % 2, h % 2), (0, 0))
        w, h = compute_output_size(640, 480, 20.0)
        self.assertGreaterEqual(w, 64)
        self.assertGreaterEqual(h, 48)
        self.assertEqual((w % 2, h % 2), (0, 0))

    def test_compute_scaler_crop(self) -> None:
        imx708 = (0, 0, 4608, 2592)
        self.assertEqual(compute_scaler_crop(imx708, 1.0), imx708)
        self.assertEqual(compute_scaler_crop(imx708, 2.0, 0.5, 0.5), (1152, 648, 2304, 1296))
        self.assertEqual(compute_scaler_crop(imx708, 2.0, 0.0, 0.0), (0, 0, 2304, 1296))
        self.assertEqual(compute_scaler_crop(imx708, 2.0, 1.0, 1.0), (2304, 1296, 2304, 1296))

        # Respects offset 4:3 base crop and even alignment
        offset_base = (576, 0, 3456, 2592)
        x, y, w, h = compute_scaler_crop(offset_base, 3.0, 0.25, 0.75, min_size=(128, 96))
        self.assertEqual((x % 2, y % 2, w % 2, h % 2), (0, 0, 0, 0))
        self.assertGreaterEqual(x, offset_base[0])
        self.assertGreaterEqual(y, offset_base[1])
        self.assertLessEqual(x + w, offset_base[0] + offset_base[2])
        self.assertLessEqual(y + h, offset_base[1] + offset_base[3])

        # Clamps to min_size at extreme zoom
        _, _, cw, ch = compute_scaler_crop(imx708, 100.0, 0.5, 0.5, min_size=(640, 480))
        self.assertGreaterEqual(cw, 640)
        self.assertGreaterEqual(ch, 480)

    def test_live_config_update_ignores_unknown_keys(self) -> None:
        live = LiveConfig(TrackerConfig())
        updated = live.update(
            {
                "polarity": "dark",
                "port": 1234,
                "max_targets": 8,
                "detect_scale": 0.5,
                "af_mode": "manual",
                "af_range": "macro",
                "lens_position": 4.5,
                "zoom": 2.5,
                "pan_x": 0.25,
                "pan_y": 0.75,
                "video_enabled": False,
                "view_mode": "processed",
                "morph_kernel": 7,
                "morph_order": "dilate_erode",
                "erode_iters": 2,
                "dilate_iters": 3,
                "trace_scroll": True,
                "trace_scroll_px": 4,
                "show_target_symbol": False,
                "fps": 120,
            }
        )
        self.assertEqual(updated.polarity, "dark")
        self.assertEqual(updated.max_targets, 8)
        self.assertEqual(updated.detect_scale, 0.5)
        self.assertEqual(updated.af_mode, "manual")
        self.assertEqual(updated.af_range, "macro")
        self.assertEqual(updated.lens_position, 4.5)
        self.assertEqual(updated.zoom, 2.5)
        self.assertEqual(updated.pan_x, 0.25)
        self.assertEqual(updated.pan_y, 0.75)
        self.assertFalse(updated.video_enabled)
        self.assertEqual(updated.view_mode, "processed")
        self.assertEqual(updated.morph_kernel, 7)
        self.assertEqual(updated.morph_order, "dilate_erode")
        self.assertEqual(updated.erode_iters, 2)
        self.assertEqual(updated.dilate_iters, 3)
        self.assertTrue(updated.trace_scroll)
        self.assertEqual(updated.trace_scroll_px, 4)
        self.assertFalse(updated.show_target_symbol)
        self.assertEqual(updated.fps, 120)
        self.assertEqual(updated.port, 8080)

    def test_select_sensor_mode_imx708(self) -> None:
        imx708_modes = [
            {"size": (1536, 864), "fps": 120.13, "bit_depth": 10},
            {"size": (2304, 1296), "fps": 56.03, "bit_depth": 10},
            {"size": (4608, 2592), "fps": 14.35, "bit_depth": 10},
        ]
        # 30 fps picks 2304x1296 (highest res able to sustain 30 fps)
        self.assertEqual(select_sensor_mode(imx708_modes, 30, 640, 480)["size"], (2304, 1296))
        # 60 fps and 120 fps switch to the fast 1536x864 readout mode
        self.assertEqual(select_sensor_mode(imx708_modes, 60, 640, 480)["size"], (1536, 864))
        self.assertEqual(select_sensor_mode(imx708_modes, 120, 640, 480)["size"], (1536, 864))
        # Above hardware max still picks the fastest mode
        self.assertEqual(select_sensor_mode(imx708_modes, 240, 640, 480)["size"], (1536, 864))
        self.assertIsNone(select_sensor_mode([], 60))

    def test_save_and_load_settings_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            cfg = TrackerConfig(
                zoom=3.5,
                polarity="dark",
                video_enabled=False,
                view_mode="processed",
                morph_kernel=5,
                morph_order="dilate_erode",
                erode_iters=1,
                dilate_iters=2,
                show_target_symbol=False,
                trace_width=1,
                trace_scroll=True,
                trace_scroll_px=3,
                motion_filter_mode="lowpass",
                motion_filter_low_hz=0.8,
                motion_filter_high_hz=3.5,
                target_diameter_mm=12.5,
                port=9999,
            ).clamped()
            save_settings(path, cfg)
            loaded = load_saved_settings(path)
            self.assertEqual(loaded["zoom"], 3.5)
            self.assertEqual(loaded["polarity"], "dark")
            self.assertFalse(loaded["video_enabled"])
            self.assertEqual(loaded["view_mode"], "processed")
            self.assertEqual(loaded["morph_kernel"], 5)
            self.assertEqual(loaded["morph_order"], "dilate_erode")
            self.assertEqual(loaded["erode_iters"], 1)
            self.assertEqual(loaded["dilate_iters"], 2)
            self.assertFalse(loaded["show_target_symbol"])
            self.assertEqual(loaded["trace_width"], 1)
            self.assertTrue(loaded["trace_scroll"])
            self.assertEqual(loaded["trace_scroll_px"], 3)
            self.assertEqual(loaded["motion_filter_mode"], "lowpass")
            self.assertEqual(loaded["motion_filter_low_hz"], 0.8)
            self.assertEqual(loaded["motion_filter_high_hz"], 3.5)
            self.assertEqual(loaded["target_diameter_mm"], 12.5)
            self.assertNotIn("port", loaded)
            self.assertEqual(load_saved_settings(Path(tmp) / "missing.json"), {})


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

    def test_trace_scroll_emits_segments_for_stationary_target(self) -> None:
        cfg = TrackerConfig(
            kalman_enabled=False,
            min_confirm_frames=1,
            trace_min_step_px=5.0,
            trace_scroll=True,
            trace_scroll_px=2,
        ).clamped()
        mgr = TrackManager()
        ev1 = mgr.update([_cand(100.0, 120.0)], 0.0, cfg)
        ev2 = mgr.update([_cand(100.0, 120.0)], 0.033, cfg)
        self.assertEqual(len(ev1.new_segments), 1)
        self.assertEqual(len(ev2.new_segments), 1)


class _DummyEngine:
    def __init__(self, videos_dir: Path | None = None, configs_dir: Path | None = None) -> None:
        self.live_config = LiveConfig(TrackerConfig())
        self.videos_dir = videos_dir
        self.configs_dir = configs_dir
        self.active_config = None
        self.clear_calls = 0
        self.last_reset_tracks = None
        self.reset_calls = 0
        self.apply_focus_calls = 0
        self.trigger_af_calls = 0
        self.save_calls = 0
        self.notify_calls = 0
        self.sse_clients = 0
        self.jpeg_seq = 7
        self.jpeg_bytes = b"\xff\xd8\xff\xd9"
        self.webrtc_available = False
        self.webrtc_offers = 0
        self.source_mode = "live"
        self.selected_video = None
        self.recording = False
        self.analyzing = False

    def is_stopped(self) -> bool:
        return True

    def handle_webrtc_offer(self, sdp: str, sdp_type: str = "offer"):
        self.webrtc_offers += 1
        return {"sdp": "v=0\r\nanswer\r\n", "type": "answer"}

    def notify_stream_state(self) -> None:
        self.notify_calls += 1

    def add_sse_client(self) -> None:
        self.sse_clients += 1

    def remove_sse_client(self) -> None:
        self.sse_clients = max(0, self.sse_clients - 1)

    def wait_for_jpeg_http(self, after_seq=-1, timeout=0.5):
        if after_seq >= 0 and after_seq == self.jpeg_seq:
            return (None, self.jpeg_seq)
        return (self.jpeg_bytes, self.jpeg_seq)

    def save_settings(self):
        self.save_calls += 1
        return (True, "settings.json", self.live_config.snapshot().to_public_dict())

    def wait_for_status(self, last_seq, last_clear_seq, timeout=0.5):
        return (self.get_status(), last_seq + 1, last_clear_seq, [[1, "#6ef05f", 10.0, 10.0, 12.3, 45.6]], False)

    def get_status(self):
        return {
            "state": "TRACKING",
            "active_count": 2,
            "total_tracks": 2,
            "targets": [
                {"id": 1, "color": "#6ef05f", "state": "LOCKED", "x": 12.3, "y": 45.6, "diameter": 9.8},
                {"id": 2, "color": "#28d2ff", "state": "LOCKED", "x": 200.0, "y": 150.0, "diameter": 13.2},
            ],
            "trace_count": 2,
        }

    def list_configs(self):
        assert self.configs_dir is not None
        return {"profiles": list_config_profiles(self.configs_dir), "active": self.active_config}

    def save_config_profile(self, name):
        assert self.configs_dir is not None
        cfg = self.live_config.snapshot()
        safe = save_config_profile(name, cfg, configs_dir=self.configs_dir)
        self.active_config = safe
        return {"ok": True, "active": safe, "profiles": list_config_profiles(self.configs_dir), "config": cfg.to_public_dict()}

    def switch_config_profile(self, name):
        assert self.configs_dir is not None
        safe, data = load_config_profile(name, configs_dir=self.configs_dir)
        updated = self.live_config.update(data)
        self.active_config = safe
        return {"ok": True, "active": safe, "profiles": list_config_profiles(self.configs_dir), "config": updated.to_public_dict()}

    def delete_config_profile(self, name):
        assert self.configs_dir is not None
        safe, deleted = delete_config_profile(name, configs_dir=self.configs_dir)
        if deleted and self.active_config == safe:
            self.active_config = None
        return {"ok": deleted, "deleted": safe, "active": self.active_config, "profiles": list_config_profiles(self.configs_dir)}

    def clear_trace(self, reset_tracks=False):
        self.clear_calls += 1
        self.last_reset_tracks = reset_tracks

    def reset_tracks(self):
        self.reset_calls += 1

    def apply_focus(self):
        self.apply_focus_calls += 1
        return True

    def trigger_autofocus(self):
        self.trigger_af_calls += 1
        return True

    def set_focus_lock(self, locked):
        self.focus_locked = bool(locked)
        if locked:
            cfg = self.live_config.update({"af_mode": "manual", "lens_position": 4.2})
        else:
            cfg = self.live_config.update({"af_mode": "continuous"})
        return (True, self.focus_locked, cfg.to_public_dict())

    def list_videos(self):
        assert self.videos_dir is not None
        data = list_media(self.videos_dir)
        data.update(
            {
                "source_mode": self.source_mode,
                "selected_video": self.selected_video,
                "recording": self.recording,
                "rec_file": "rec_test.mp4" if self.recording else None,
                "rec_frames": 12 if self.recording else 0,
                "analysis": {"running": self.analyzing, "frame": 0, "total": 0, "percent": 0.0, "done": False},
            }
        )
        return data

    def upload_video(self, filename, stream, content_length):
        assert self.videos_dir is not None
        return save_uploaded_file(filename, stream, content_length, videos_dir=self.videos_dir)

    def get_video_path(self, name, kind="source"):
        assert self.videos_dir is not None
        p = resolve_media_path(name, kind=kind, videos_dir=self.videos_dir)
        if not p.is_file():
            raise FileNotFoundError(name)
        return p

    def delete_video(self, name, kind="source"):
        assert self.videos_dir is not None
        return delete_media_file(name, kind=kind, videos_dir=self.videos_dir)

    def select_source(self, mode, filename=None):
        if mode not in ("live", "file"):
            raise ValueError("invalid mode")
        self.source_mode = mode
        if mode == "file" and filename is not None:
            self.get_video_path(filename, kind="source")
            self.selected_video = filename
        return {"source_mode": self.source_mode, "selected_video": self.selected_video}

    def start_recording(self):
        if self.source_mode != "live":
            raise ValueError("only live")
        self.recording = True
        return {"ok": True, "name": "rec_test.mp4", "recording": True}

    def stop_recording(self):
        self.recording = False
        return {"name": "rec_test.mp4", "frames": 12, "duration_s": 0.4, "size_bytes": 42, "kind": "source"}

    def start_analysis(self, filename=None):
        name = filename or self.selected_video
        if not name:
            raise ValueError("no file")
        self.get_video_path(name, kind="source")
        self.source_mode = "file"
        self.selected_video = name
        self.analyzing = True
        return {"ok": True, "source_mode": self.source_mode, "selected_video": name}

    def stop_analysis(self):
        self.analyzing = False
        return {"ok": True, "analysis": {"running": False}}


class TestConfigProfiles(unittest.TestCase):
    def test_sanitize_and_crud_profiles(self) -> None:
        self.assertEqual(sanitize_config_name(" Bright 10px!.json "), "Bright_10px")
        with self.assertRaises(ValueError):
            sanitize_config_name("...")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "configs"
            settings_file = Path(tmp) / "settings.json"
            c1 = TrackerConfig(polarity="dark", max_targets=4).clamped()
            c2 = TrackerConfig(polarity="bright", max_targets=12).clamped()

            n1 = save_config_profile("dark_test", c1, configs_dir=cfg_dir)
            n2 = save_config_profile("bright_fast", c2, configs_dir=cfg_dir)
            self.assertEqual(list_config_profiles(cfg_dir), [n2, n1])

            save_settings(settings_file, c1, active_config=n1)
            self.assertEqual(load_active_config_name(settings_file), n1)

            loaded_name, loaded_data = load_config_profile("dark_test", configs_dir=cfg_dir)
            self.assertEqual(loaded_name, n1)
            self.assertEqual(loaded_data["polarity"], "dark")
            self.assertEqual(loaded_data["max_targets"], 4)

            with self.assertRaises(FileNotFoundError):
                load_config_profile("missing", configs_dir=cfg_dir)

            _, deleted = delete_config_profile("dark_test", configs_dir=cfg_dir)
            self.assertTrue(deleted)
            self.assertEqual(list_config_profiles(cfg_dir), [n2])


class TestMedia(unittest.TestCase):
    def test_sanitize_and_traversal_protection(self) -> None:
        self.assertEqual(sanitize_filename("../../my clip!!.mp4"), "my_clip_.mp4")
        self.assertEqual(sanitize_filename("rawfile.txt"), "rawfile.mp4")
        self.assertEqual(sanitize_filename("trace.csv"), "trace.mp4")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with self.assertRaises(ValueError):
                resolve_media_path("../secret.mp4", videos_dir=base)
            with self.assertRaises(ValueError):
                resolve_media_path("sub/dir.mp4", videos_dir=base)
            with self.assertRaises(ValueError):
                resolve_media_path("", videos_dir=base)

    def test_upload_list_and_delete_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _, res_dir = ensure_media_dirs(base)
            payload = b"fake-video-bytes"
            item1 = save_uploaded_file("sample.mp4", io.BytesIO(payload), len(payload), videos_dir=base)
            self.assertEqual(item1["name"], "sample.mp4")
            self.assertEqual(item1["size_bytes"], len(payload))

            # Duplicate filename gets timestamp suffix rather than overwriting.
            item2 = save_uploaded_file("sample.mp4", io.BytesIO(b"abc"), 3, videos_dir=base)
            self.assertNotEqual(item2["name"], "sample.mp4")
            self.assertTrue(item2["name"].startswith("sample_"))

            with self.assertRaises(ValueError):
                save_uploaded_file("empty.mp4", io.BytesIO(b""), 0, videos_dir=base)

            (res_dir / "sample_analyzed.mp4").write_bytes(b"vid")
            (res_dir / "ignored.csv").write_text("a,b\n1,2\n", encoding="utf-8")

            listing = list_media(base)
            self.assertEqual(len(listing["sources"]), 2)
            self.assertEqual([r["name"] for r in listing["results"]], ["sample_analyzed.mp4"])

            self.assertTrue(delete_media_file("sample.mp4", kind="source", videos_dir=base))
            self.assertFalse(delete_media_file("sample.mp4", kind="source", videos_dir=base))
            self.assertTrue(delete_media_file("sample_analyzed.mp4", kind="result", videos_dir=base))


class TestHTTPServer(unittest.TestCase):
    def test_page_load_clears_trails_and_serves_offline_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = _DummyEngine(videos_dir=Path(tmp) / "videos", configs_dir=Path(tmp) / "configs")
            server = create_server("127.0.0.1", 0, engine)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            thread.start()
            try:
                with urlopen(f"http://127.0.0.1:{port}/") as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("/frame.jpg", html)
                    self.assertIn("/api/webrtc/offer", html)
                    self.assertIn("webrtc-video", html)
                    self.assertIn("stream-canvas", html)
                    self.assertIn("createImageBitmap", html)
                    self.assertNotIn('src="/stream.mjpg"', html)
                    self.assertNotIn("/api/trace.csv", html)
                    self.assertIn("c-config-select", html)
                    self.assertIn("c-config-name", html)
                    self.assertIn("btn-cfg-add", html)
                    self.assertIn("btn-cfg-del", html)
                    self.assertIn("c-show-target-symbol", html)
                    self.assertIn("c-trace-scroll", html)
                    self.assertIn("c-trace-scroll-px", html)
                    self.assertIn("c-mf-mode", html)
                    self.assertIn("c-mf-low", html)
                    self.assertIn("c-mf-high", html)
                    self.assertIn("c-view-mode", html)
                    self.assertIn("c-morph-order", html)
                    self.assertIn("c-morph-kernel", html)
                    self.assertIn("c-erode", html)
                    self.assertIn("c-dilate", html)
                    self.assertIn("c-source-mode", html)
                    self.assertIn("c-video-select", html)
                    self.assertIn("c-result-select", html)
                    self.assertIn("btn-rec", html)
                    self.assertIn("btn-analyze", html)
                    self.assertIn("btn-upload", html)
                    self.assertIn("image-rendering: pixelated", html)
                    self.assertIn("c-zoom", html)
                    self.assertNotIn("targets-list", html)
                    self.assertNotIn("https://", html)
                self.assertEqual(engine.clear_calls, 1)
                self.assertTrue(engine.last_reset_tracks)

                with urlopen(f"http://127.0.0.1:{port}/frame.jpg") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "image/jpeg")
                    self.assertEqual(resp.headers.get("X-Frame-Seq"), "7")
                    self.assertEqual(resp.read(), engine.jpeg_bytes)

                with urlopen(f"http://127.0.0.1:{port}/frame.jpg?after=7") as resp:
                    self.assertEqual(resp.status, 204)

                with urlopen(f"http://127.0.0.1:{port}/api/status") as resp:
                    status = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(status["state"], "TRACKING")
                    self.assertEqual(status["active_count"], 2)

                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"http://127.0.0.1:{port}/api/trace.csv")
                self.assertEqual(ctx.exception.code, 404)

                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"http://127.0.0.1:{port}/api/trace")
                self.assertEqual(ctx.exception.code, 404)

                # Named config profiles save / list / switch / delete
                save_cfg_req = Request(
                    f"http://127.0.0.1:{port}/api/configs/save",
                    data=json.dumps({"name": "profile_a"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(save_cfg_req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["active"], "profile_a")
                    self.assertEqual(body["profiles"], ["profile_a"])

                with urlopen(f"http://127.0.0.1:{port}/api/configs") as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["profiles"], ["profile_a"])
                    self.assertEqual(body["active"], "profile_a")

                sel_cfg_req = Request(
                    f"http://127.0.0.1:{port}/api/configs/select",
                    data=json.dumps({"name": "profile_a"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(sel_cfg_req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["active"], "profile_a")

                del_cfg_req = Request(
                    f"http://127.0.0.1:{port}/api/configs/delete",
                    data=json.dumps({"name": "profile_a"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(del_cfg_req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["profiles"], [])

                req = Request(
                    f"http://127.0.0.1:{port}/api/config",
                    data=json.dumps({"polarity": "dark", "max_targets": 12, "af_range": "macro"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req) as resp:
                    updated = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(updated["polarity"], "dark")
                    self.assertEqual(updated["max_targets"], 12)
                    self.assertEqual(updated["af_range"], "macro")
                self.assertEqual(engine.apply_focus_calls, 1)

                with urlopen(Request(f"http://127.0.0.1:{port}/api/autofocus", method="POST")) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(engine.trigger_af_calls, 1)

                lock_req = Request(
                    f"http://127.0.0.1:{port}/api/focus-lock",
                    data=json.dumps({"locked": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(lock_req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertTrue(body["focus_locked"])
                    self.assertEqual(body["config"]["af_mode"], "manual")
                    self.assertEqual(body["config"]["lens_position"], 4.2)

                unlock_req = Request(
                    f"http://127.0.0.1:{port}/api/focus-lock",
                    data=json.dumps({"locked": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(unlock_req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertFalse(body["focus_locked"])
                    self.assertEqual(body["config"]["af_mode"], "continuous")

                with urlopen(Request(f"http://127.0.0.1:{port}/api/clear-trace", method="POST")) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(engine.clear_calls, 2)

                with urlopen(Request(f"http://127.0.0.1:{port}/api/reset-tracks", method="POST")) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(engine.reset_calls, 1)

                with urlopen(Request(f"http://127.0.0.1:{port}/api/save-settings", method="POST")) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(engine.save_calls, 1)

                # Video upload / list / download / source / record / analyze / delete flow
                up_bytes = b"dummy-mp4-data"
                up_req = Request(
                    f"http://127.0.0.1:{port}/api/videos/upload?name=clip.mp4",
                    data=up_bytes,
                    headers={"Content-Type": "video/mp4", "Content-Length": str(len(up_bytes))},
                    method="POST",
                )
                with urlopen(up_req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["file"]["name"], "clip.mp4")

                with urlopen(f"http://127.0.0.1:{port}/api/videos") as resp:
                    listing = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual([s["name"] for s in listing["sources"]], ["clip.mp4"])

                with urlopen(f"http://127.0.0.1:{port}/api/videos/download?kind=source&name=clip.mp4") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn('filename="clip.mp4"', resp.headers.get("Content-Disposition", ""))
                    self.assertEqual(resp.read(), up_bytes)

                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"http://127.0.0.1:{port}/api/videos/download?kind=source&name=../etc/passwd")
                self.assertEqual(ctx.exception.code, 400)

                with urlopen(Request(f"http://127.0.0.1:{port}/api/record/start", method="POST")) as resp:
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["recording"])
                with urlopen(Request(f"http://127.0.0.1:{port}/api/record/stop", method="POST")) as resp:
                    self.assertEqual(json.loads(resp.read().decode("utf-8"))["saved"]["name"], "rec_test.mp4")

                src_req = Request(
                    f"http://127.0.0.1:{port}/api/source",
                    data=json.dumps({"mode": "file", "name": "clip.mp4"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(src_req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["source_mode"], "file")
                    self.assertEqual(body["selected_video"], "clip.mp4")

                ana_req = Request(
                    f"http://127.0.0.1:{port}/api/analyze/start",
                    data=json.dumps({"name": "clip.mp4"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(ana_req) as resp:
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])
                    self.assertTrue(engine.analyzing)
                with urlopen(Request(f"http://127.0.0.1:{port}/api/analyze/stop", method="POST")) as resp:
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])
                    self.assertFalse(engine.analyzing)

                del_req = Request(
                    f"http://127.0.0.1:{port}/api/videos/delete",
                    data=json.dumps({"name": "clip.mp4", "kind": "source"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(del_req) as resp:
                    self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

                with urlopen(f"http://127.0.0.1:{port}/api/health") as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(health["ok"])
                    self.assertFalse(health["webrtc"])

                offer_req = Request(
                    f"http://127.0.0.1:{port}/api/webrtc/offer",
                    data=json.dumps({"sdp": "v=0\r\n", "type": "offer"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(Exception) as ctx:
                    urlopen(offer_req)
                self.assertEqual(getattr(ctx.exception, "code", None), 503)

                engine.webrtc_available = True
                with urlopen(offer_req) as resp:
                    self.assertEqual(resp.status, 200)
                    ans = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(ans["type"], "answer")
                    self.assertEqual(engine.webrtc_offers, 1)

                vid_req = Request(
                    f"http://127.0.0.1:{port}/api/config",
                    data=json.dumps({"video_enabled": False}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(vid_req) as resp:
                    updated = json.loads(resp.read().decode("utf-8"))
                    self.assertFalse(updated["video_enabled"])
                self.assertEqual(engine.notify_calls, 1)
                with urlopen(offer_req) as resp:
                    self.assertEqual(resp.status, 204)
                with urlopen(f"http://127.0.0.1:{port}/frame.jpg") as resp:
                    self.assertEqual(resp.status, 204)
                with urlopen(f"http://127.0.0.1:{port}/stream.mjpg") as resp:
                    self.assertEqual(resp.status, 204)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
