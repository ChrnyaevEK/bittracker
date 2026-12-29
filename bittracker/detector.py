"""OpenCV classical machine vision detector returning all matching circular targets."""

from __future__ import annotations

from typing import List

from .config import TrackerConfig
from .scoring import (
    Candidate,
    area_bounds,
    compute_aspect_ratio,
    compute_circularity,
    compute_extent,
    compute_solidity,
    deduplicate_candidates,
    equivalent_diameter,
    score_candidate,
)


class CircleDetector:
    """Finds all circular blobs matching size, shape, and local-contrast gates."""

    def __init__(self) -> None:
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        self._cv2 = cv2
        self._np = np

    def detect(self, gray, cfg: TrackerConfig) -> List[Candidate]:
        """Run detection on a grayscale frame and return deduplicated candidates in full-res coords."""
        cv2 = self._cv2
        fh, fw = gray.shape[:2]

        scale = cfg.detect_scale
        if scale < 0.99:
            dw = max(64, int(round(fw * scale)))
            dh = max(48, int(round(fh * scale)))
            work = cv2.resize(gray, (dw, dh), interpolation=cv2.INTER_AREA)
            inv_scale_x = fw / float(dw)
            inv_scale_y = fh / float(dh)
            size_scale = 0.5 * (scale + scale)
        else:
            work = gray
            inv_scale_x = 1.0
            inv_scale_y = 1.0
            size_scale = 1.0

        if cfg.blur_ksize >= 3:
            blurred = cv2.GaussianBlur(work, (cfg.blur_ksize, cfg.blur_ksize), 0)
        else:
            blurred = work

        polarities = ("bright", "dark") if cfg.polarity == "auto" else (cfg.polarity,)
        all_candidates: List[Candidate] = []
        for pol in polarities:
            all_candidates.extend(
                self._detect_polarity(blurred, pol, cfg, inv_scale_x, inv_scale_y, size_scale)
            )

        if not all_candidates:
            return []

        return deduplicate_candidates(all_candidates)

    def _detect_polarity(
        self,
        blurred,
        polarity: str,
        cfg: TrackerConfig,
        inv_scale_x: float,
        inv_scale_y: float,
        size_scale: float,
    ) -> List[Candidate]:
        cv2 = self._cv2
        np = self._np

        ph, pw = blurred.shape[:2]
        if ph < 8 or pw < 8:
            return []

        if cfg.thresh_mode == "fixed":
            t_type = cv2.THRESH_BINARY if polarity == "bright" else cv2.THRESH_BINARY_INV
            _, mask = cv2.threshold(blurred, cfg.fixed_threshold, 255, t_type)
        else:
            max_block = min(ph, pw)
            if max_block % 2 == 0:
                max_block -= 1
            scaled_block = int(round(cfg.adaptive_block_size * size_scale))
            if scaled_block % 2 == 0:
                scaled_block += 1
            block = max(5, min(scaled_block, max_block))
            if polarity == "bright":
                # pixel > local_mean + C  => adaptiveThreshold offset = -abs(C)
                mask = cv2.adaptiveThreshold(
                    blurred,
                    255,
                    cv2.ADAPTIVE_THRESH_MEAN_C,
                    cv2.THRESH_BINARY,
                    block,
                    -cfg.adaptive_c,
                )
            else:
                # pixel < local_mean - C  => adaptiveThreshold offset = +abs(C)
                mask = cv2.adaptiveThreshold(
                    blurred,
                    255,
                    cv2.ADAPTIVE_THRESH_MEAN_C,
                    cv2.THRESH_BINARY_INV,
                    block,
                    cfg.adaptive_c,
                )

        res = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contours = res[0] if len(res) == 2 else res[1]
        if not contours:
            return []

        min_d = max(1.0, cfg.min_diameter * size_scale)
        max_d = max(min_d + 1.0, cfg.max_diameter * size_scale)
        min_area, max_area = area_bounds(min_d, max_d)
        inv_size = 1.0 / max(1e-3, size_scale)
        use_shape_filter = cfg.shape_filter

        candidates: List[Candidate] = []
        for cnt in contours:
            bx, by, bw, bh = cv2.boundingRect(cnt)
            area = cv2.contourArea(cnt)
            # OpenCV's Green's-theorem contourArea returns 0 for 1x1/2x1 and 1 for 2x2 blobs.
            # Use exact foreground pixel count for tiny targets so pixel-level tracking works.
            if area < 9.0:
                area = float(cv2.countNonZero(mask[by : by + bh, bx : bx + bw]))
            if area < min_area or area > max_area:
                continue

            aspect = compute_aspect_ratio(bw, bh)
            extent = compute_extent(area, bw, bh)
            if use_shape_filter:
                if aspect < cfg.min_aspect_ratio:
                    continue
                if extent < cfg.min_extent:
                    continue
                perim = cv2.arcLength(cnt, True)
                circularity = compute_circularity(area, perim)
                if circularity < cfg.min_circularity:
                    continue
                hull = cv2.convexHull(cnt)
                hull_area = cv2.contourArea(hull)
                solidity = compute_solidity(area, hull_area) if hull_area > 0.0 else 1.0
                if solidity < cfg.min_solidity:
                    continue
            else:
                circularity = 1.0
                solidity = 1.0

            eq_diam_work = equivalent_diameter(area)
            eq_diam = eq_diam_work * inv_size
            if eq_diam < cfg.min_diameter or eq_diam > cfg.max_diameter:
                continue

            pad = max(1, int(round(max(bw, bh) * 0.35)))
            rx1 = max(0, bx - pad)
            ry1 = max(0, by - pad)
            rx2 = min(pw, bx + bw + pad)
            ry2 = min(ph, by + bh + pad)

            sub_img = blurred[ry1:ry2, rx1:rx2]
            sub_mask_bool = mask[ry1:ry2, rx1:rx2] != 0

            fg_pixels = sub_img[sub_mask_bool]
            bg_pixels = sub_img[~sub_mask_bool]
            if fg_pixels.size == 0 or bg_pixels.size == 0:
                continue

            fg_mean = float(fg_pixels.mean())
            bg_mean = float(bg_pixels.mean())
            contrast = (fg_mean - bg_mean) if polarity == "bright" else (bg_mean - fg_mean)
            if contrast < cfg.min_contrast:
                continue

            sub_f = sub_img.astype(np.float32)
            if polarity == "bright":
                weights = np.clip(sub_f - bg_mean, 0.0, None)
            else:
                weights = np.clip(bg_mean - sub_f, 0.0, None)
            weights *= sub_mask_bool
            w_sum = float(weights.sum())

            if w_sum > 1e-3:
                sy, sx = weights.shape
                ys = np.arange(sy, dtype=np.float32)[:, None]
                xs = np.arange(sx, dtype=np.float32)[None, :]
                cx_local = rx1 + float((weights * xs).sum()) / w_sum
                cy_local = ry1 + float((weights * ys).sum()) / w_sum
            else:
                m = cv2.moments(cnt)
                if m["m00"] <= 1e-6:
                    continue
                cx_local = m["m10"] / m["m00"]
                cy_local = m["m01"] / m["m00"]

            cand = Candidate(
                cx=cx_local * inv_scale_x,
                cy=cy_local * inv_scale_y,
                diameter=eq_diam,
                width=int(round(bw * inv_scale_x)),
                height=int(round(bh * inv_scale_y)),
                area=float(area * inv_scale_x * inv_scale_y),
                circularity=circularity,
                aspect_ratio=aspect,
                extent=extent,
                solidity=solidity,
                contrast=contrast,
                polarity=polarity,
            )
            cand.score = score_candidate(cand)
            candidates.append(cand)

        return candidates
