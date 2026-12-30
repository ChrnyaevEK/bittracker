"""Multi-target circular tracker composing CircleDetector, TrackManager, and OverlayRenderer."""

from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import List

from .association import TrackManager, TrackSnapshot, TrailSegment
from .config import TrackerConfig
from .detector import CircleDetector
from .renderer import OverlayRenderer


@dataclass(slots=True)
class FrameResult:
    timestamp: float
    tracks: List[TrackSnapshot]
    detections_count: int
    confirmed_ids: List[int]
    expired_ids: List[int]
    process_ms: float
    trace_count: int
    new_segments: List[TrailSegment]
    mask: object = None


class MultiTargetTracker:
    """Tracks every matching circular target simultaneously and keeps drawn trails until cleared."""

    def __init__(self) -> None:
        self._detector = CircleDetector()
        self._manager = TrackManager()
        self._renderer = OverlayRenderer()
        self._lock = threading.Lock()
        self._total_points_drawn: int = 0

    def process(self, gray, timestamp: float, cfg: TrackerConfig, capture_mask: bool = False) -> FrameResult:
        """Detect all circles in `gray`, update multi-target tracks, and draw persistent trails."""
        t0 = time.perf_counter()
        if capture_mask:
            candidates, mask = self._detector.detect(gray, cfg, capture_mask=True)
        else:
            candidates = self._detector.detect(gray, cfg)
            mask = None
        fh, fw = gray.shape[:2]

        with self._lock:
            events = self._manager.update(candidates, timestamp, cfg)

            scroll_dy = int(cfg.trace_scroll_px) if (cfg.trace_scroll and cfg.show_trace) else 0
            if scroll_dy > 0:
                self._renderer.scroll_trails(fh, fw, scroll_dy)

            if events.new_segments:
                self._renderer.add_segments(fh, fw, events.new_segments, cfg.trace_width, y0_offset=scroll_dy)
                self._total_points_drawn += len(events.new_segments)

            trace_count = self._total_points_drawn

        process_ms = (time.perf_counter() - t0) * 1000.0
        return FrameResult(
            timestamp=timestamp,
            tracks=events.active_tracks,
            detections_count=len(candidates),
            confirmed_ids=events.confirmed_ids,
            expired_ids=events.expired_ids,
            process_ms=process_ms,
            trace_count=trace_count,
            new_segments=events.new_segments,
            mask=mask,
        )

    def render_frame(self, gray, color, result: FrameResult, cfg: TrackerConfig):
        """Render persistent trail layer plus active target markers onto a BGR preview frame."""
        with self._lock:
            return self._renderer.render(gray, color, result.tracks, cfg)

    def clear_trails(self, reset_tracks: bool = False) -> None:
        """Clear all persistent tracks drawn on the stream."""
        with self._lock:
            self._renderer.clear_trails()
            self._total_points_drawn = 0
            if reset_tracks:
                self._manager.reset()

    def reset_tracks(self) -> None:
        """Reset active track IDs and Kalman states without deleting already-drawn trails."""
        with self._lock:
            self._manager.reset()

    @property
    def trace_count(self) -> int:
        with self._lock:
            return self._total_points_drawn

    @property
    def total_confirmed_tracks(self) -> int:
        with self._lock:
            return self._manager.total_confirmed
