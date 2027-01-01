"""Zero-dependency HTTP server serving the offline HTML UI, MJPEG stream, and JSON/SSE API."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import mimetypes
from pathlib import Path
import socket
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

log = logging.getLogger("bittracker.http")

STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "static"
INDEX_HTML_PATH = STATIC_DIR / "index.html"
_STATIC_MIME_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


class BittrackerHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler_class, engine, address_family=socket.AF_INET) -> None:
        self.engine = engine
        self.address_family = address_family
        self._index_bytes = INDEX_HTML_PATH.read_bytes()
        super().__init__(server_address, handler_class)

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6 and hasattr(socket, "IPV6_V6ONLY"):
            # Accept both IPv6 (e.g. raspberrypi.local) and IPv4 (e.g. wlan0 IP) clients.
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class BittrackerRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("%s - %s", self.client_address[0], format % args)

    @property
    def engine(self):
        return self.server.engine  # type: ignore[attr-defined]

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def _send_bytes(self, status: int, content_type: str, data: bytes, extra_headers=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", raw)

    def _read_json_body(self) -> dict[str, Any]:
        length_hdr = self.headers.get("Content-Length", "0")
        try:
            length = min(65536, max(0, int(length_hdr)))
        except ValueError:
            length = 0
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            # Clear persistent trails on page load/reload so tracks stay drawn until reload.
            self.engine.clear_trace(reset_tracks=True)
            self._send_bytes(
                HTTPStatus.OK,
                "text/html; charset=utf-8",
                self.server._index_bytes,  # type: ignore[attr-defined]
            )
            return

        if path.startswith("/static/"):
            self._handle_static(path[len("/static/"):])
            return

        if path == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "webrtc": bool(getattr(self.engine, "webrtc_available", False))},
            )
            return

        if path == "/api/status":
            self._send_json(HTTPStatus.OK, self.engine.get_status())
            return

        if path == "/api/config":
            self._send_json(HTTPStatus.OK, self.engine.live_config.snapshot().to_public_dict())
            return

        if path == "/api/configs":
            self._send_json(HTTPStatus.OK, self.engine.list_configs())
            return

        if path == "/api/events":
            self._handle_sse()
            return

        if path == "/frame.jpg":
            self._handle_single_frame(parse_qs(parsed.query))
            return

        if path == "/api/videos":
            self._send_json(HTTPStatus.OK, self.engine.list_videos())
            return

        if path == "/api/videos/download":
            self._handle_video_download(parse_qs(parsed.query))
            return

        if path == "/stream.mjpg":
            qs = parse_qs(parsed.query)
            if qs.get("reset", ["0"])[0] == "1":
                self.engine.clear_trace(reset_tracks=True)
            self._handle_mjpeg()
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/clear-trace":
            try:
                body = self._read_json_body()
            except Exception:
                body = {}
            reset_tracks = bool(body.get("reset_tracks", True))
            self.engine.clear_trace(reset_tracks=reset_tracks)
            self._send_json(HTTPStatus.OK, {"ok": True, "trace_count": 0})
            return

        if path == "/api/reset-tracks":
            self.engine.reset_tracks()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if path == "/api/autofocus":
            ok = self.engine.trigger_autofocus()
            self._send_json(HTTPStatus.OK, {"ok": ok, "config": self.engine.live_config.snapshot().to_public_dict()})
            return

        if path == "/api/focus-lock":
            try:
                body = self._read_json_body()
                locked = bool(body.get("locked", True))
                ok, is_locked, cfg_dict = self.engine.set_focus_lock(locked)
                self._send_json(HTTPStatus.OK, {"ok": ok, "focus_locked": is_locked, "config": cfg_dict})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/save-settings":
            ok, saved_path, cfg_dict = self.engine.save_settings()
            self._send_json(HTTPStatus.OK, {"ok": ok, "path": saved_path, "config": cfg_dict})
            return

        if path == "/api/configs/save":
            try:
                body = self._read_json_body()
                name = str(body.get("name", "")).strip()
                res = self.engine.save_config_profile(name)
                self._send_json(HTTPStatus.OK, res)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/configs/select":
            try:
                body = self._read_json_body()
                name = str(body.get("name", "")).strip()
                res = self.engine.switch_config_profile(name)
                self._send_json(HTTPStatus.OK, res)
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/configs/delete":
            try:
                body = self._read_json_body()
                name = str(body.get("name", "")).strip()
                res = self.engine.delete_config_profile(name)
                if not res.get("ok"):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Config not found"})
                    return
                self._send_json(HTTPStatus.OK, res)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/webrtc/offer":
            if not self.engine.live_config.snapshot().video_enabled:
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            if not getattr(self.engine, "webrtc_available", False):
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "webrtc unavailable"})
                return
            try:
                body = self._read_json_body()
                sdp = str(body.get("sdp", ""))
                sdp_type = str(body.get("type", "offer"))
                if not sdp:
                    raise ValueError("missing sdp")
                answer = self.engine.handle_webrtc_offer(sdp, sdp_type)
                if answer is None:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "webrtc unavailable"})
                    return
                self._send_json(HTTPStatus.OK, answer)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/config":
            try:
                body = self._read_json_body()
                updated = self.engine.live_config.update(body)
                if any(k in body for k in ("af_mode", "lens_position")):
                    self.engine.apply_focus()
                if "video_enabled" in body:
                    self.engine.notify_stream_state()
                log.info(
                    "Updated config: polarity=%s thresh=%s d=%.0f..%.0fpx circ=%.2f max_targets=%d jump=%.0f af=%s video=%s",
                    updated.polarity,
                    updated.thresh_mode,
                    updated.min_diameter,
                    updated.max_diameter,
                    updated.min_circularity,
                    updated.max_targets,
                    updated.max_jump_px,
                    updated.af_mode,
                    "on" if updated.video_enabled else "off",
                )
                self._send_json(HTTPStatus.OK, updated.to_public_dict())
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/videos/upload":
            self._handle_video_upload(parse_qs(parsed.query))
            return

        if path == "/api/videos/delete":
            try:
                body = self._read_json_body()
                name = str(body.get("name", "")).strip()
                kind = str(body.get("kind", "source")).strip().lower()
                if kind not in ("source", "result"):
                    raise ValueError("kind must be 'source' or 'result'")
                deleted = self.engine.delete_video(name, kind=kind)
                if not deleted:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "File not found"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "deleted": name, "kind": kind})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/source":
            try:
                body = self._read_json_body()
                mode = str(body.get("mode", "live"))
                name = body.get("name")
                res = self.engine.select_source(mode, filename=str(name) if name is not None else None)
                self._send_json(HTTPStatus.OK, {"ok": True, **res})
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/record/start":
            try:
                res = self.engine.start_recording()
                self._send_json(HTTPStatus.OK, res)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/record/stop":
            try:
                info = self.engine.stop_recording()
                self._send_json(HTTPStatus.OK, {"ok": True, "saved": info})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/analyze/start":
            try:
                body = self._read_json_body()
                name = body.get("name")
                res = self.engine.start_analysis(filename=str(name) if name else None)
                self._send_json(HTTPStatus.OK, res)
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/analyze/stop":
            try:
                res = self.engine.stop_analysis()
                self._send_json(HTTPStatus.OK, res)
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def _handle_static(self, rel_path: str) -> None:
        decoded = unquote(rel_path)
        if not decoded or decoded.startswith("/") or "\x00" in decoded or "\\" in decoded:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid static path"})
            return
        parts = decoded.split("/")
        if any(p in ("", ".", "..") for p in parts):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid static path"})
            return
        static_root = STATIC_DIR.resolve()
        candidate = (static_root / decoded).resolve()
        if static_root not in candidate.parents:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid static path"})
            return
        if not candidate.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return
        ext = candidate.suffix.lower()
        ctype = _STATIC_MIME_TYPES.get(ext)
        if not ctype:
            ctype, _ = mimetypes.guess_type(candidate.name)
            ctype = ctype or "application/octet-stream"
        self._send_bytes(HTTPStatus.OK, ctype, candidate.read_bytes())

    def _handle_video_upload(self, qs: dict[str, list[str]]) -> None:
        name = qs.get("name", [""])[0].strip()
        if not name:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing file name"})
            return
        length_hdr = self.headers.get("Content-Length", "")
        try:
            content_length = int(length_hdr)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
            return
        if content_length <= 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Empty upload"})
            return
        try:
            self.connection.settimeout(30.0)
        except OSError:
            pass
        try:
            item = self.engine.upload_video(name, self.rfile, content_length)
            self._send_json(HTTPStatus.OK, {"ok": True, "file": item})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            log.warning("Upload failed for %s: %s", name, exc)
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def _handle_video_download(self, qs: dict[str, list[str]]) -> None:
        name = qs.get("name", [""])[0].strip()
        kind = qs.get("kind", ["source"])[0].strip().lower()
        if kind not in ("source", "result"):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid kind"})
            return
        try:
            path = self.engine.get_video_path(name, kind=kind)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        except FileNotFoundError:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "File not found"})
            return

        size = path.stat().st_size
        ctype, _ = mimetypes.guess_type(path.name)
        if not ctype:
            ctype = "application/octet-stream"
        safe_dl = path.name.replace('"', "")

        try:
            self.connection.settimeout(30.0)
        except OSError:
            pass

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{safe_dl}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            self.close_connection = True

    def _handle_single_frame(self, qs: dict[str, list[str]]) -> None:
        if not self.engine.live_config.snapshot().video_enabled:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return

        after_seq = -1
        if "after" in qs:
            try:
                after_seq = int(qs["after"][0])
            except ValueError:
                after_seq = -1

        jpeg, seq = self.engine.wait_for_jpeg_http(after_seq=after_seq, timeout=0.5)
        if jpeg is None or (after_seq >= 0 and seq == after_seq):
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Seq", str(seq))
            self.end_headers()
            return

        try:
            self.connection.settimeout(4.0)
        except OSError:
            pass
        mime = "image/png" if jpeg.startswith(b"\x89PNG\r\n\x1a\n") else "image/jpeg"
        self._send_bytes(
            HTTPStatus.OK,
            mime,
            jpeg,
            extra_headers={"X-Frame-Seq": str(seq)},
        )

    def _handle_mjpeg(self) -> None:
        if not self.engine.live_config.snapshot().video_enabled:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return

        try:
            self.connection.settimeout(4.0)
        except OSError:
            pass

        boundary = b"frame"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, pre-check=0, post-check=0, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        self.engine.add_stream_client()
        seq = -1
        try:
            while not self.engine.is_stopped():
                if not self.engine.live_config.snapshot().video_enabled:
                    break
                jpeg, new_seq = self.engine.wait_for_jpeg(seq, timeout=1.0)
                if jpeg is None or new_seq == seq:
                    continue
                seq = new_seq
                mime = b"image/png" if jpeg.startswith(b"\x89PNG\r\n\x1a\n") else b"image/jpeg"
                header = (
                    b"--" + boundary + b"\r\n"
                    b"Content-Type: " + mime + b"\r\n"
                    b"Content-Length: " + str(len(jpeg)).encode("ascii") + b"\r\n\r\n"
                )
                self.wfile.write(header)
                self.wfile.write(jpeg)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            self.close_connection = True
            self.engine.remove_stream_client()

    def _handle_sse(self) -> None:
        try:
            self.connection.settimeout(4.0)
        except OSError:
            pass

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        if hasattr(self.engine, "add_sse_client"):
            self.engine.add_sse_client()
        last_seq = -1
        last_clear_seq = -1
        try:
            while not self.engine.is_stopped():
                video_on = self.engine.live_config.snapshot().video_enabled
                if not video_on:
                    # Trace-only mode: push every processed frame immediately at max camera/CV frequency.
                    status, new_seq, new_clear_seq, segments, cleared = self.engine.wait_for_status(
                        last_seq,
                        last_clear_seq,
                        timeout=0.5,
                    )
                    if new_seq == last_seq and new_clear_seq == last_clear_seq:
                        # Lightweight keepalive comment so stalled Wi-Fi sockets are detected promptly.
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        continue
                    last_seq = new_seq
                    last_clear_seq = new_clear_seq
                    status["seg"] = segments
                    if cleared:
                        status["cleared"] = True
                    payload = json.dumps(status, separators=(",", ":"))
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                else:
                    status = self.engine.get_status()
                    payload = json.dumps(status, separators=(",", ":"))
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    time.sleep(0.10)  # ~10 Hz telemetry when video stream is active
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            self.close_connection = True
            if hasattr(self.engine, "remove_sse_client"):
                self.engine.remove_sse_client()


def create_server(host: str, port: int, engine) -> BittrackerHTTPServer:
    bind_host = (host or "0.0.0.0").strip()
    if bind_host in ("0.0.0.0", "::", ""):
        # Try dual-stack IPv6 (:: with IPV6_V6ONLY=0) first so both IPv4 Wi-Fi IPs
        # and IPv6 mDNS names (e.g. raspberrypi.local) work; fall back to IPv4.
        try:
            return BittrackerHTTPServer(("::", port), BittrackerRequestHandler, engine, socket.AF_INET6)
        except OSError:
            return BittrackerHTTPServer(("0.0.0.0", port), BittrackerRequestHandler, engine, socket.AF_INET)
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
    return BittrackerHTTPServer((bind_host, port), BittrackerRequestHandler, engine, family)
