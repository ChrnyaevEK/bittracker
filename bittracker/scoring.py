"""Pure-Python geometric metrics and candidate scoring for circular blobs."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Iterable, List, Optional, Tuple


@dataclass(slots=True)
class Candidate:
    """A candidate circular target detected in a frame."""

    cx: float
    cy: float
    diameter: float
    width: int
    height: int
    area: float
    circularity: float
    aspect_ratio: float
    extent: float
    solidity: float
    contrast: float
    polarity: str
    score: float = 0.0


def area_bounds(min_diameter: float, max_diameter: float) -> Tuple[float, float]:
    """Compute generous contour-area gates for rasterized circles of varying size."""
    r_min = max(1.0, min_diameter * 0.5)
    r_max = max(r_min + 1.0, max_diameter * 0.5)
    # Quantized small circles (e.g. 6-12px) lose area to pixel rounding; allow margin.
    min_area = max(4.0, math.pi * r_min * r_min * 0.50)
    max_area = math.pi * r_max * r_max * 1.45
    return (min_area, max_area)


def equivalent_diameter(area: float) -> float:
    """Diameter of a circle with the given pixel area."""
    if area <= 0.0:
        return 0.0
    return 2.0 * math.sqrt(area / math.pi)


def compute_circularity(area: float, perimeter: float) -> float:
    """4*pi*area / perimeter^2 clamped to [0, 1]. Perfect circle = 1.0."""
    if area <= 0.0 or perimeter <= 0.0:
        return 0.0
    value = (4.0 * math.pi * area) / (perimeter * perimeter)
    return min(1.0, max(0.0, value))


def compute_aspect_ratio(width: float, height: float) -> float:
    """min(w, h) / max(w, h) in [0, 1]. Perfect circle/square = 1.0."""
    if width <= 0.0 or height <= 0.0:
        return 0.0
    return min(width, height) / max(width, height)


def compute_extent(area: float, width: float, height: float) -> float:
    """area / (w * h). Perfect circle = pi/4 (~0.785)."""
    box = width * height
    if box <= 0.0:
        return 0.0
    return min(1.0, max(0.0, area / box))


def compute_solidity(area: float, hull_area: float) -> float:
    """area / convex_hull_area. Convex circle = 1.0."""
    if hull_area <= 0.0:
        return 0.0
    return min(1.0, max(0.0, area / hull_area))


def score_candidate(
    cand: Candidate,
    *,
    predicted: Optional[Tuple[float, float]] = None,
    last_diameter: Optional[float] = None,
    max_jump_px: float = 65.0,
) -> float:
    """Score a circular candidate combining shape quality, contrast, and continuity.

    Higher is better (roughly 0..1). Returns -1.0 if rejected by motion gating.
    """
    shape_score = (
        0.45 * cand.circularity
        + 0.25 * cand.solidity
        + 0.20 * cand.aspect_ratio
        + 0.10 * max(0.0, 1.0 - abs(cand.extent - 0.785) / 0.45)
    )
    contrast_score = min(1.0, max(0.0, cand.contrast / 70.0))
    base = 0.68 * shape_score + 0.32 * contrast_score

    if predicted is None:
        return base

    dist = math.hypot(cand.cx - predicted[0], cand.cy - predicted[1])
    if dist > max_jump_px:
        return -1.0

    dist_norm = dist / max(1.0, max_jump_px)
    motion_score = math.exp(-2.2 * dist_norm * dist_norm)

    if last_diameter and last_diameter > 0.0:
        size_ratio = abs(cand.diameter - last_diameter) / max(4.0, last_diameter)
        size_score = math.exp(-1.2 * size_ratio * size_ratio)
    else:
        size_score = 1.0

    return 0.50 * base + 0.35 * motion_score + 0.15 * size_score


def deduplicate_candidates(
    candidates: Iterable[Candidate],
    min_separation_ratio: float = 0.6,
) -> List[Candidate]:
    """Suppress duplicate detections (e.g. from polarity='auto') overlapping the same target."""
    ranked = sorted(candidates, key=lambda c: c.score if c.score > 0 else score_candidate(c), reverse=True)
    kept: List[Candidate] = []
    for cand in ranked:
        if cand.score <= 0:
            cand.score = score_candidate(cand)
        duplicate = False
        for existing in kept:
            dist = math.hypot(cand.cx - existing.cx, cand.cy - existing.cy)
            min_sep = max(4.0, max(cand.diameter, existing.diameter) * min_separation_ratio)
            if dist < min_sep:
                duplicate = True
                break
        if not duplicate:
            kept.append(cand)
    return kept


def select_best_candidate(
    candidates: Iterable[Candidate],
    *,
    predicted: Optional[Tuple[float, float]] = None,
    last_diameter: Optional[float] = None,
    max_jump_px: float = 65.0,
) -> Optional[Candidate]:
    """Return the highest-scoring candidate passing motion gating, or None."""
    best: Optional[Candidate] = None
    best_score = -1.0
    for cand in candidates:
        s = score_candidate(
            cand,
            predicted=predicted,
            last_diameter=last_diameter,
            max_jump_px=max_jump_px,
        )
        cand.score = s
        if s > best_score:
            best_score = s
            best = cand
    return best
