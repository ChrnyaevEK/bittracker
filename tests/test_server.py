"""Unit tests for the HTTP server, static asset serving, and REST API."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from bittracker.core.config import (
    DEFAULT_PROFILE_NAME,
    LiveConfig,
    TrackerConfig,
    delete_config_profile,
    ensure_default_profile,
    list_config_profiles,
    load_config_profile,
    save_config_profile,
)
from bittracker.core.media import (
    delete_media_file,
    list_media,
    resolve_media_path,
    save_uploaded_file,
)
from bittracker.web.server import create_server


class _DummyEngine:
    def __init__(self, videos_dir: Path | None = None, configs_dir: Path | None = None) -> None:
        self.live_config = LiveConfig(TrackerConfig())
        self.videos_dir = videos_dir
        self.configs_dir = configs_dir
        self.active_config = DEFAULT_PROFILE_NAME
        if self.configs_dir is not None:
            ensure_default_profile(self.live_config.snapshot(), configs_dir=self.configs_dir)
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
        ensure_default_profile(self.live_config.snapshot(), configs_dir=self.configs_dir)
        return {"profiles": list_config_profiles(self.configs_dir), "active": self.active_config}

    def save_config_profile(self, name):
        assert self.configs_dir is not None
        cfg = self.live_config.snapshot()
        safe = save_config_profile(name or self.active_config, cfg, configs_dir=self.configs_dir)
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
        ensure_default_profile(self.live_config.snapshot(), configs_dir=self.configs_dir)
        payload = {"ok": deleted, "deleted": safe, "active": self.active_config, "profiles": list_config_profiles(self.configs_dir)}
        if deleted and self.active_config == safe:
            res = self.switch_config_profile(DEFAULT_PROFILE_NAME)
            payload["active"] = res["active"]
            payload["config"] = res["config"]
        return payload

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
        if mode not in ("live", "sim", "file"):
            raise ValueError("invalid mode")
        self.source_mode = mode
        if mode == "file" and filename is not None:
            self.get_video_path(filename, kind="source")
            self.selected_video = filename
        return {"source_mode": self.source_mode, "selected_video": self.selected_video}

    def start_recording(self):
        if self.source_mode not in ("live", "sim"):
            raise ValueError("only live or sim")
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
                    self.assertIn('/static/styles.css', html)
                    self.assertIn('type="module" src="/static/js/app.js"', html)
                    self.assertIn("topbar", html)
                    self.assertIn("bottombar", html)
                    self.assertIn("webrtc-video", html)
                    self.assertIn("stream-canvas", html)
                    self.assertNotIn('src="/stream.mjpg"', html)
                    self.assertNotIn("/api/trace.csv", html)
                    self.assertIn("c-config-select", html)
                    self.assertIn("c-config-name", html)
                    self.assertIn("btn-cfg-add", html)
                    self.assertIn("btn-cfg-del", html)
                    self.assertIn("draw-canvas", html)
                    self.assertIn("levels-layer", html)
                    self.assertIn("btn-add-x-bar", html)
                    self.assertIn("btn-add-y-bar", html)
                    self.assertIn("rail-top", html)
                    self.assertIn("rail-bottom", html)
                    self.assertIn("rail-left", html)
                    self.assertIn("rail-right", html)
                    self.assertNotIn("c-draw-enabled", html)
                    self.assertIn("btn-clear-draw", html)
                    self.assertIn("btn-pause", html)
                    self.assertIn("c-show-target-symbol", html)
                    self.assertNotIn("c-af-range", html)
                    self.assertNotIn("c-trace-scroll", html)
                    self.assertNotIn("c-trace-scroll-px", html)
                    self.assertIn("c-mf-mode", html)
                    self.assertIn("c-mf-low", html)
                    self.assertIn("c-mf-high", html)
                    self.assertIn("c-view-mode", html)
                    self.assertIn("c-morph-order", html)
                    self.assertIn("c-morph-kernel", html)
                    self.assertIn("c-erode", html)
                    self.assertIn("c-dilate", html)
                    self.assertIn("c-source-mode", html)
                    self.assertIn('value="sim"', html)
                    self.assertIn("c-video-select", html)
                    self.assertIn("c-result-select", html)
                    self.assertIn("btn-rec", html)
                    self.assertIn("btn-analyze", html)
                    self.assertIn("btn-upload", html)
                    self.assertIn("c-zoom", html)
                    self.assertNotIn("targets-list", html)
                    self.assertNotIn("https://", html)
                    # Verify top bar comes before video and bottom bar comes after video
                    self.assertLess(html.index('class="topbar"'), html.index('class="video"'))
                    self.assertLess(html.index('class="video"'), html.index('class="bottombar"'))
                    # Verify drawing controls, pause, and record sit in the bottom bar
                    bottom_html = html[html.index('class="bottombar"'):html.index("</footer>")]
                    self.assertIn("btn-pause", bottom_html)
                    self.assertIn("btn-rec", bottom_html)
                    self.assertIn("c-draw-color", bottom_html)
                    self.assertIn("c-draw-width", bottom_html)
                    self.assertIn("btn-clear-draw", bottom_html)
                    # Verify Save, Clear Tracks, and profile controls sit in the bottom panel footer
                    foot_html = html[html.index('class="panel-foot"'):html.index("</aside>")]
                    self.assertIn("btn-save", foot_html)
                    self.assertIn("btn-clear", foot_html)
                    self.assertIn("c-config-select", foot_html)
                    self.assertIn("c-config-name", foot_html)
                    self.assertIn("btn-cfg-add", foot_html)
                    self.assertIn("btn-cfg-del", foot_html)
                self.assertEqual(engine.clear_calls, 1)
                self.assertTrue(engine.last_reset_tracks)

                # Verify split static assets are served with proper Content-Type
                with urlopen(f"http://127.0.0.1:{port}/static/styles.css") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/css", resp.headers.get("Content-Type", ""))
                    css = resp.read().decode("utf-8")
                    self.assertIn("image-rendering: pixelated", css)
                    self.assertIn("pointer-events: auto", css)

                static_js_contents = {}
                for name in ("state.js", "draw.js", "levels.js", "stream.js", "files.js", "configs.js", "app.js"):
                    with urlopen(f"http://127.0.0.1:{port}/static/js/{name}") as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertIn("javascript", resp.headers.get("Content-Type", ""))
                        static_js_contents[name] = resp.read().decode("utf-8")
                self.assertIn("/frame.jpg", static_js_contents["stream.js"])
                self.assertIn("/api/webrtc/offer", static_js_contents["stream.js"])
                self.assertIn("createImageBitmap", static_js_contents["stream.js"])
                self.assertNotIn("c-draw-enabled", static_js_contents["draw.js"])

                # Path traversal attempts must be rejected
                for bad_path in (
                    "/static/../bittracker/core/config.py",
                    "/static/%2e%2e/bittracker/core/config.py",
                    "/static/js/../../bittracker/web/server.py",
                ):
                    with self.assertRaises(HTTPError) as ctx:
                        urlopen(f"http://127.0.0.1:{port}{bad_path}")
                    self.assertIn(ctx.exception.code, (400, 404))

                with urlopen(f"http://127.0.0.1:{port}/frame.jpg") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "image/jpeg")
                    self.assertEqual(resp.headers.get("X-Frame-Seq"), "7")
                    self.assertEqual(resp.read(), engine.jpeg_bytes)

                orig_bytes = engine.jpeg_bytes
                engine.jpeg_bytes = b"\x89PNG\r\n\x1a\nfake"
                with urlopen(f"http://127.0.0.1:{port}/frame.jpg") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "image/png")
                engine.jpeg_bytes = orig_bytes

                with urlopen(f"http://127.0.0.1:{port}/frame.jpg?after=7") as resp:
                    self.assertEqual(resp.status, 204)

                with urlopen(f"http://127.0.0.1:{port}/api/status") as resp:
                    status = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(status["state"], "TRACKING")
                    self.assertEqual(status["active_count"], 2)

                with urlopen(f"http://127.0.0.1:{port}/api/config") as resp:
                    cfg_json = json.loads(resp.read().decode("utf-8"))
                    self.assertNotIn("trace_scroll", cfg_json)
                    self.assertNotIn("trace_scroll_px", cfg_json)

                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"http://127.0.0.1:{port}/api/trace.csv")
                self.assertEqual(ctx.exception.code, 404)

                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"http://127.0.0.1:{port}/api/trace")
                self.assertEqual(ctx.exception.code, 404)

                # Named config profiles save / list / switch / delete (with built-in default)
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
                    self.assertEqual(body["profiles"], ["default", "profile_a"])

                with urlopen(f"http://127.0.0.1:{port}/api/configs") as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["profiles"], ["default", "profile_a"])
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

                del_default_req = Request(
                    f"http://127.0.0.1:{port}/api/configs/delete",
                    data=json.dumps({"name": "default"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(del_default_req)
                self.assertEqual(ctx.exception.code, 400)

                del_cfg_req = Request(
                    f"http://127.0.0.1:{port}/api/configs/delete",
                    data=json.dumps({"name": "profile_a"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(del_cfg_req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertEqual(body["active"], "default")
                    self.assertEqual(body["profiles"], ["default"])
                    self.assertIn("config", body)

                req = Request(
                    f"http://127.0.0.1:{port}/api/config",
                    data=json.dumps({"polarity": "dark", "max_targets": 12, "af_mode": "auto"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req) as resp:
                    updated = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(updated["polarity"], "dark")
                    self.assertEqual(updated["max_targets"], 12)
                    self.assertEqual(updated["af_mode"], "auto")
                    self.assertNotIn("af_range", updated)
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

                sim_req = Request(
                    f"http://127.0.0.1:{port}/api/source",
                    data=json.dumps({"mode": "sim"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(sim_req) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["source_mode"], "sim")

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
