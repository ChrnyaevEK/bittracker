"""Pure-Python multi-target track manager and data association.

Handles:
- Assigning stable numeric IDs and distinct BGR colors to each detected circle.
- Matching new detections to existing Kalman-predicted tracks using gated cost assignment.
- Confirming tentative tracks after `min_confirm_frames` consecutive detections so stray noise
  never pollutes the persistent trace overlay.
- Keeping initial tentative positions so confirmed tracks start cleanly at their birth point.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import List, Optional, Sequence, Tuple

from .config import TrackerConfig
from .filters import MotionFilter2D
from .kalman import Kalman2D
from .scoring import Candidate


# High-contrast, colorblind-friendly BGR palette for OpenCV drawing (and hex equivalents for HUD).
TRACK_COLORS_BGR: Tuple[Tuple[int, int, int], ...] = (
    (95, 240, 110),   # emerald green
    (255, 210, 40),   # cyan-blue
    (60, 185, 255),   # amber-orange
    (220, 110, 255),  # magenta
    (255, 245, 95),   # bright cyan
    (95, 115, 255),   # coral red
    (180, 255, 80),   # lime
    (255, 140, 140),  # soft periwinkle
)


def track_color_bgr(track_id: int) -> Tuple[int, int, int]:
    return TRACK_COLORS_BGR[(track_id - 1) % len(TRACK_COLORS_BGR)]


def track_color_hex(track_id: int) -> str:
    b, g, r = track_color_bgr(track_id)
    return f"#{r:02x}{g:02x}{b:02x}"


@dataclass(slots=True)
class TrailSegment:
    """A single persistent line segment emitted when a confirmed track moves."""

    track_id: int
    color_bgr: Tuple[int, int, int]
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass
class ManagedTrack:
    """Internal state for one tracked circular target."""

    track_id: int
    color_bgr: Tuple[int, int, int]
    kalman: Kalman2D
    diameter: float
    width: int
    height: int
    circularity: float
    contrast: float
    score: float
    polarity: str
    hits: int = 1
    misses: int = 0
    confirmed: bool = False
    last_ts: float = 0.0
    # Positions buffered before confirmation so trail starts where the target appeared.
    pending_points: List[Tuple[float, float, float, float]] = field(default_factory=list)
    last_drawn_xy: Optional[Tuple[float, float]] = None
    motion_filter: MotionFilter2D = field(default_factory=MotionFilter2D)
    filtered_xy: Optional[Tuple[float, float]] = None

    @property
    def state(self) -> str:
        if not self.confirmed:
            return "TENTATIVE"
        return "LOCKED" if self.misses == 0 else "PREDICTING"


@dataclass(slots=True)
class TrackSnapshot:
    """Immutable snapshot of an active track for rendering and telemetry."""

    track_id: int
    color_hex: str
    color_bgr: Tuple[int, int, int]
    state: str  # "LOCKED" | "PREDICTING"
    x: float
    y: float
    vx: float
    vy: float
    diameter: float
    width: int
    height: int
    circularity: float
    contrast: float
    score: float
    polarity: str
    misses: int
    hits: int


@dataclass(slots=True)
class AssociationEvents:
    """Output emitted by TrackManager.update() for a single frame."""

    active_tracks: List[TrackSnapshot]
    new_segments: List[TrailSegment]
    new_trace_points: List[Tuple[int, float, float, float, float]]  # (id, t, x, y, diam)
    confirmed_ids: List[int]
    expired_ids: List[int]


def match_tracks_to_candidates(
    tracks: Sequence[ManagedTrack],
    candidates: Sequence[Candidate],
    max_jump_px: float,
) -> Tuple[List[Tuple[int, int]], List[int], List[int]]:
    """Assign detections to tracks using globally sorted gated cost matching.

    Returns (matches, unmatched_track_indices, unmatched_candidate_indices).
    """
    if not tracks or not candidates:
        return ([], list(range(len(tracks))), list(range(len(candidates))))

    # Build all feasible (cost, track_idx, cand_idx) pairs within the motion gate.
    # Lower cost is better: normalized distance + light diameter-jump penalty.
    pairs: List[Tuple[float, int, int]] = []
    for ti, tr in enumerate(tracks):
        px, py = tr.kalman.position
        gate = max_jump_px * (1.0 + 0.30 * tr.misses)
        for ci, cand in enumerate(candidates):
            dist = math.hypot(cand.cx - px, cand.cy - py)
            if dist > gate:
                continue
            dist_cost = dist / max(1.0, gate)
            size_cost = abs(cand.diameter - tr.diameter) / max(6.0, tr.diameter)
            cost = dist_cost + 0.20 * min(2.0, size_cost)
            pairs.append((cost, ti, ci))

    pairs.sort(key=lambda item: item[0])

    used_tracks: set[int] = set()
    used_cands: set[int] = set()
    matches: List[Tuple[int, int]] = []
    for _cost, ti, ci in pairs:
        if ti in used_tracks or ci in used_cands:
            continue
        used_tracks.add(ti)
        used_cands.add(ci)
        matches.append((ti, ci))

    unmatched_tracks = [i for i in range(len(tracks)) if i not in used_tracks]
    unmatched_cands = [i for i in range(len(candidates)) if i not in used_cands]
    return (matches, unmatched_tracks, unmatched_cands)


class TrackManager:
    """Maintains all concurrent circular target tracks across frames."""

    def __init__(self) -> None:
        self._tracks: List[ManagedTrack] = []
        self._next_id: int = 1
        self._last_ts: Optional[float] = None
        self._total_confirmed: int = 0

    @property
    def total_confirmed(self) -> int:
        return self._total_confirmed

    @property
    def active_count(self) -> int:
        return sum(1 for t in self._tracks if t.confirmed)

    def reset(self) -> None:
        """Drop all active tracks and reset ID numbering to #1."""
        self._tracks.clear()
        self._next_id = 1
        self._last_ts = None
        self._total_confirmed = 0

    def update(
        self,
        candidates: Sequence[Candidate],
        timestamp: float,
        cfg: TrackerConfig,
    ) -> AssociationEvents:
        dt = 0.033 if self._last_ts is None else max(1e-3, min(0.5, timestamp - self._last_ts))
        self._last_ts = timestamp

        # 1. Predict all existing tracks forward (skip smoothing prediction when Kalman disabled)
        if cfg.kalman_enabled:
            for tr in self._tracks:
                tr.kalman.set_noise(cfg.process_noise, cfg.measurement_noise)
                tr.kalman.predict(dt)

        # 2. Match detected circles to existing tracks
        matches, unmatched_tracks, unmatched_cands = match_tracks_to_candidates(
            self._tracks,
            candidates,
            max_jump_px=cfg.max_jump_px,
        )

        new_segments: List[TrailSegment] = []
        new_trace_points: List[Tuple[int, float, float, float, float]] = []
        confirmed_ids: List[int] = []
        expired_ids: List[int] = []

        # 3. Update matched tracks
        for ti, ci in matches:
            tr = self._tracks[ti]
            cand = candidates[ci]
            if cfg.kalman_enabled:
                fx, fy = tr.kalman.update(cand.cx, cand.cy)
            else:
                prev_x, prev_y = tr.kalman.position
                fx, fy = cand.cx, cand.cy
                tr.kalman.reset(fx, fy)
                tr.kalman.vx = (fx - prev_x) / dt
                tr.kalman.vy = (fy - prev_y) / dt
            tr.diameter = cand.diameter
            tr.width = cand.width
            tr.height = cand.height
            tr.circularity = cand.circularity
            tr.contrast = cand.contrast
            tr.score = cand.score
            tr.polarity = cand.polarity
            tr.hits += 1
            tr.misses = 0
            tr.last_ts = timestamp

            out_x, out_y = tr.motion_filter.apply(
                fx,
                fy,
                dt,
                cfg.motion_filter_mode,
                cfg.motion_filter_low_hz,
                cfg.motion_filter_high_hz,
            )
            tr.filtered_xy = (out_x, out_y)

            if not tr.confirmed:
                tr.pending_points.append((timestamp, out_x, out_y, cand.diameter))
                if tr.hits >= cfg.min_confirm_frames:
                    tr.confirmed = True
                    self._total_confirmed += 1
                    confirmed_ids.append(tr.track_id)
                    self._flush_pending_points(tr, new_segments, new_trace_points)
            else:
                min_step = 0.0 if cfg.trace_scroll else cfg.trace_min_step_px
                self._append_confirmed_point(
                    tr, timestamp, out_x, out_y, cand.diameter, min_step, new_segments, new_trace_points
                )

        # 4. Mark unmatched tracks as missed; prune expired tracks
        kept_tracks: List[ManagedTrack] = []
        unmatched_set = set(unmatched_tracks)
        for ti, tr in enumerate(self._tracks):
            if ti in unmatched_set:
                tr.misses += 1
                max_miss = cfg.max_miss_frames if tr.confirmed else 1
                if tr.misses > max_miss:
                    if tr.confirmed:
                        expired_ids.append(tr.track_id)
                    continue
            kept_tracks.append(tr)
        self._tracks = kept_tracks

        # 5. Spawn new tracks for unmatched detections (highest score first, up to max_targets)
        remaining_slots = max(0, cfg.max_targets - len(self._tracks))
        if remaining_slots > 0 and unmatched_cands:
            sorted_new = sorted(
                (candidates[ci] for ci in unmatched_cands),
                key=lambda c: c.score,
                reverse=True,
            )
            for cand in sorted_new[:remaining_slots]:
                tid = self._next_id
                self._next_id += 1
                kf = Kalman2D(cfg.process_noise, cfg.measurement_noise)
                kf.reset(cand.cx, cand.cy)
                tr = ManagedTrack(
                    track_id=tid,
                    color_bgr=track_color_bgr(tid),
                    kalman=kf,
                    diameter=cand.diameter,
                    width=cand.width,
                    height=cand.height,
                    circularity=cand.circularity,
                    contrast=cand.contrast,
                    score=cand.score,
                    polarity=cand.polarity,
                    hits=1,
                    misses=0,
                    confirmed=False,
                    last_ts=timestamp,
                    pending_points=[(timestamp, cand.cx, cand.cy, cand.diameter)],
                )
                if cfg.min_confirm_frames <= 1:
                    tr.confirmed = True
                    self._total_confirmed += 1
                    confirmed_ids.append(tid)
                    self._flush_pending_points(tr, new_segments, new_trace_points)
                self._tracks.append(tr)

        # 6. Build immutable snapshots for confirmed tracks
        snapshots: List[TrackSnapshot] = []
        for tr in self._tracks:
            if not tr.confirmed:
                continue
            if tr.filtered_xy is not None and cfg.motion_filter_mode != "off":
                x, y = tr.filtered_xy
            else:
                x, y = tr.kalman.position
            vx, vy = tr.kalman.velocity
            snapshots.append(
                TrackSnapshot(
                    track_id=tr.track_id,
                    color_hex=track_color_hex(tr.track_id),
                    color_bgr=tr.color_bgr,
                    state=tr.state,
                    x=x,
                    y=y,
                    vx=vx,
                    vy=vy,
                    diameter=tr.diameter,
                    width=tr.width,
                    height=tr.height,
                    circularity=tr.circularity,
                    contrast=tr.contrast,
                    score=tr.score,
                    polarity=tr.polarity,
                    misses=tr.misses,
                    hits=tr.hits,
                )
            )
        snapshots.sort(key=lambda s: s.track_id)

        return AssociationEvents(
            active_tracks=snapshots,
            new_segments=new_segments,
            new_trace_points=new_trace_points,
            confirmed_ids=confirmed_ids,
            expired_ids=expired_ids,
        )

    @staticmethod
    def _flush_pending_points(
        tr: ManagedTrack,
        new_segments: List[TrailSegment],
        new_trace_points: List[Tuple[int, float, float, float, float]],
    ) -> None:
        prev: Optional[Tuple[float, float]] = None
        for t, x, y, d in tr.pending_points:
            new_trace_points.append((tr.track_id, t, x, y, d))
            if prev is None:
                # Draw a 0-length dot segment so even a single-spot confirmed target is visible.
                new_segments.append(TrailSegment(tr.track_id, tr.color_bgr, x, y, x, y))
            else:
                new_segments.append(TrailSegment(tr.track_id, tr.color_bgr, prev[0], prev[1], x, y))
            prev = (x, y)
        tr.last_drawn_xy = prev
        tr.pending_points.clear()

    @staticmethod
    def _append_confirmed_point(
        tr: ManagedTrack,
        t: float,
        x: float,
        y: float,
        d: float,
        min_step_px: float,
        new_segments: List[TrailSegment],
        new_trace_points: List[Tuple[int, float, float, float, float]],
    ) -> None:
        if tr.last_drawn_xy is not None:
            lx, ly = tr.last_drawn_xy
            if math.hypot(x - lx, y - ly) < min_step_px:
                return
            new_segments.append(TrailSegment(tr.track_id, tr.color_bgr, lx, ly, x, y))
        else:
            new_segments.append(TrailSegment(tr.track_id, tr.color_bgr, x, y, x, y))
        tr.last_drawn_xy = (x, y)
        new_trace_points.append((tr.track_id, t, x, y, d))
