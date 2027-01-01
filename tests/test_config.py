"""Unit tests for configuration clamping, sensor selection, settings, and profiles."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from bittracker.core.config import (
    DEFAULT_PROFILE_NAME,
    LiveConfig,
    TrackerConfig,
    compute_output_size,
    compute_scaler_crop,
    delete_config_profile,
    ensure_default_profile,
    list_config_profiles,
    load_active_config_name,
    load_config_profile,
    load_saved_settings,
    sanitize_config_name,
    save_config_profile,
    save_settings,
    select_sensor_mode,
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
            lens_position=99.0,
            trace_width=25,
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
        self.assertEqual(cfg.view_mode, "raw")
        self.assertEqual(cfg.lens_position, 15.0)
        self.assertEqual(cfg.trace_width, 10)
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
                "show_target_symbol": False,
                "fps": 120,
            }
        )
        self.assertEqual(updated.polarity, "dark")
        self.assertEqual(updated.max_targets, 8)
        self.assertEqual(updated.detect_scale, 0.5)
        self.assertEqual(updated.af_mode, "manual")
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
            self.assertEqual(loaded["motion_filter_mode"], "lowpass")
            self.assertEqual(loaded["motion_filter_low_hz"], 0.8)
            self.assertEqual(loaded["motion_filter_high_hz"], 3.5)
            self.assertEqual(loaded["target_diameter_mm"], 12.5)
            self.assertNotIn("port", loaded)
            self.assertEqual(load_saved_settings(Path(tmp) / "missing.json"), {})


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

            self.assertEqual(ensure_default_profile(c1, configs_dir=cfg_dir), DEFAULT_PROFILE_NAME)
            n1 = save_config_profile("dark_test", c1, configs_dir=cfg_dir)
            n2 = save_config_profile("bright_fast", c2, configs_dir=cfg_dir)
            self.assertEqual(list_config_profiles(cfg_dir), [DEFAULT_PROFILE_NAME, n2, n1])

            with self.assertRaises(ValueError):
                delete_config_profile(DEFAULT_PROFILE_NAME, configs_dir=cfg_dir)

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
            self.assertEqual(list_config_profiles(cfg_dir), [DEFAULT_PROFILE_NAME, n2])


if __name__ == "__main__":
    unittest.main()
