"""In-process WebRTC (aiortc) video streaming over UDP with zero-lag latest-frame delivery.

Runs a dedicated asyncio thread isolated from camera capture and HTTP handling.
Uses host-only ICE candidates (no STUN/TURN) so it works completely offline on a LAN.
Gracefully degrades to unavailable when `aiortc` / `av` are not installed (HTTP fallback).
"""

from __future__ import annotations

import asyncio
from fractions import Fraction
import logging
import threading
import time
from typing import Any, Optional

log = logging.getLogger("bittracker.webrtc")

try:
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack  # type: ignore
    from av import VideoFrame  # type: ignore

    WEBRTC_AVAILABLE = True
except Exception:
    RTCConfiguration = None  # type: ignore[assignment]
    RTCPeerConnection = None  # type: ignore[assignment]
    RTCSessionDescription = None  # type: ignore[assignment]
    VideoStreamTrack = object  # type: ignore[misc,assignment]
    VideoFrame = None  # type: ignore[assignment]
    WEBRTC_AVAILABLE = False

_VIDEO_TIME_BASE = Fraction(1, 90000)


class _TrackerVideoTrack(VideoStreamTrack):  # type: ignore[misc]
    """Pulls the newest rendered BGR frame from TrackerEngine with zero backlog."""

    def __init__(self, engine) -> None:
        super().__init__()
        self._engine = engine
        self._t0 = time.monotonic()
        self._last_seq = -1
        self._last_frame = None
        self._last_send_ts = 0.0

    async def recv(self):
        # Pace to stream_fps while waking cleanly if video stops or new frames arrive.
        cfg = self._engine.live_config.snapshot()
        min_interval = 1.0 / float(max(1, cfg.stream_fps))
        now = time.monotonic()
        wait_rem = min_interval - (now - self._last_send_ts)
        if wait_rem > 0.002:
            await asyncio.sleep(min(wait_rem, 0.05))

        # Wait briefly for a fresh frame so we don't spin re-encoding duplicates.
        deadline = time.monotonic() + min(0.25, max(0.03, min_interval * 1.5))
        bgr = None
        seq = self._last_seq
        while not self._engine.is_stopped():
            bgr, seq = self._engine.get_latest_bgr(self._last_seq)
            if bgr is not None and seq != self._last_seq:
                self._last_seq = seq
                break
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.005)

        if bgr is None:
            if self._last_frame is not None:
                arr = self._last_frame
            else:
                # Tiny initial placeholder while the camera finishes first frame.
                import numpy as np  # type: ignore

                arr = np.zeros((240, 320, 3), dtype=np.uint8)
        else:
            arr = bgr
            self._last_frame = bgr

        frame = VideoFrame.from_ndarray(arr, format="bgr24")
        now = time.monotonic()
        self._last_send_ts = now
        frame.pts = max(0, int((now - self._t0) * 90000))
        frame.time_base = _VIDEO_TIME_BASE
        return frame


class WebRTCManager:
    """Manages aiortc peer connections on a dedicated background asyncio loop."""

    def __init__(self, engine) -> None:
        self._engine = engine
        self._available = WEBRTC_AVAILABLE
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._pcs: set[Any] = set()
        self._ready = threading.Event()

    @property
    def available(self) -> bool:
        return self._available

    def start(self) -> None:
        if not self._available or self._thread is not None:
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, name="bittracker-webrtc", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        log.info("WebRTC streaming enabled (aiortc, offline LAN host candidates).")

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            finally:
                loop.close()
                self._loop = None

    def stop(self) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            fut = asyncio.run_coroutine_threadsafe(self._close_all_async(), loop)
            fut.result(timeout=3.0)
        except Exception as exc:
            log.debug("Error closing WebRTC connections: %s", exc)
        loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def close_all(self) -> None:
        """Close all active WebRTC peers (e.g., when video_enabled is toggled off)."""
        loop = self._loop
        if loop is None or not self._pcs:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._close_all_async(), loop)
        except Exception:
            pass

    async def _close_all_async(self) -> None:
        pcs = list(self._pcs)
        if pcs:
            await asyncio.gather(*(pc.close() for pc in pcs), return_exceptions=True)

    def handle_offer(self, sdp: str, sdp_type: str = "offer", timeout: float = 5.0) -> Optional[dict[str, str]]:
        if not self._available or self._loop is None:
            return None
        fut = asyncio.run_coroutine_threadsafe(self._handle_offer_async(sdp, sdp_type), self._loop)
        return fut.result(timeout=timeout)

    async def _handle_offer_async(self, sdp: str, sdp_type: str) -> dict[str, str]:
        # Empty iceServers keeps signaling 100% offline with local LAN host candidates.
        pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
        self._pcs.add(pc)
        self._engine.add_webrtc_client()
        cleaned = False

        async def _cleanup() -> None:
            nonlocal cleaned
            if cleaned:
                return
            cleaned = True
            self._pcs.discard(pc)
            self._engine.remove_webrtc_client()
            try:
                await pc.close()
            except Exception:
                pass

        @pc.on("connectionstatechange")
        async def on_connectionstatechange() -> None:
            state = pc.connectionState
            log.debug("WebRTC connection state: %s", state)
            if state in ("failed", "closed"):
                await _cleanup()

        track = _TrackerVideoTrack(self._engine)
        pc.addTrack(track)

        offer = RTCSessionDescription(sdp=sdp, type=sdp_type)
        await pc.setRemoteDescription(offer)
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        # Wait briefly for host ICE candidates so a single HTTP POST finishes signaling.
        if pc.iceGatheringState != "complete":
            gather_done = asyncio.Event()

            @pc.on("icegatheringstatechange")
            def on_icegatheringstatechange() -> None:
                if pc.iceGatheringState == "complete":
                    gather_done.set()

            try:
                await asyncio.wait_for(gather_done.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass

        return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
