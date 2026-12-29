"""Pure-Python real-time 2D frequency filters (low-pass, high-pass, band-pass) for target motion."""

from __future__ import annotations

import math
from typing import Tuple


class MotionFilter2D:
    """First-order variable-dt RC frequency filter applied to a track's (x, y) output.

    - ``off``      : passthrough (zero overhead).
    - ``lowpass``  : suppresses jitter/noise above ``high_hz``.
    - ``highpass`` : removes slow drift below ``low_hz`` while keeping output anchored
                     around the track's initial position so oscillations stay in frame.
    - ``bandpass`` : cascades low-pass (``high_hz``) then high-pass (``low_hz``), anchored
                     around the track's initial position.
    """

    def __init__(self) -> None:
        self._initialized: bool = False
        self._last_mode: str = "off"
        self._anchor_x: float = 0.0
        self._anchor_y: float = 0.0
        self._lp_x: float = 0.0
        self._lp_y: float = 0.0
        self._hp_x: float = 0.0
        self._hp_y: float = 0.0
        self._prev_in_x: float = 0.0
        self._prev_in_y: float = 0.0

    def reset(self, x: float = 0.0, y: float = 0.0) -> None:
        self._initialized = False
        self._anchor_x = x
        self._anchor_y = y
        self._lp_x = x
        self._lp_y = y
        self._hp_x = 0.0
        self._hp_y = 0.0
        self._prev_in_x = x
        self._prev_in_y = y

    def apply(
        self,
        x: float,
        y: float,
        dt: float,
        mode: str,
        low_hz: float,
        high_hz: float,
    ) -> Tuple[float, float]:
        if mode == "off" or mode not in ("lowpass", "highpass", "bandpass"):
            self._last_mode = "off"
            self._initialized = False
            return (x, y)

        safe_dt = max(1e-4, min(0.5, float(dt)))
        if not self._initialized or mode != self._last_mode:
            self._last_mode = mode
            self._initialized = True
            self._anchor_x = x
            self._anchor_y = y
            self._lp_x = x
            self._lp_y = y
            self._hp_x = 0.0
            self._hp_y = 0.0
            self._prev_in_x = x
            self._prev_in_y = y
            return (x, y)

        # Low-pass stage (when lowpass or bandpass)
        if mode in ("lowpass", "bandpass"):
            f_hi = max(0.05, float(high_hz))
            rc_lp = 1.0 / (2.0 * math.pi * f_hi)
            alpha_lp = safe_dt / (rc_lp + safe_dt)
            self._lp_x += alpha_lp * (x - self._lp_x)
            self._lp_y += alpha_lp * (y - self._lp_y)
            if mode == "lowpass":
                return (self._lp_x, self._lp_y)
            stage_x, stage_y = self._lp_x, self._lp_y
        else:
            stage_x, stage_y = x, y

        # High-pass stage (when highpass or bandpass), re-centered around anchor point.
        f_lo = max(0.05, float(low_hz))
        rc_hp = 1.0 / (2.0 * math.pi * f_lo)
        alpha_hp = rc_hp / (rc_hp + safe_dt)
        self._hp_x = alpha_hp * (self._hp_x + stage_x - self._prev_in_x)
        self._hp_y = alpha_hp * (self._hp_y + stage_y - self._prev_in_y)
        self._prev_in_x = stage_x
        self._prev_in_y = stage_y
        return (self._anchor_x + self._hp_x, self._anchor_y + self._hp_y)
