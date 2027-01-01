"""Lightweight pure-Python 2D constant-velocity Kalman filter.

State vector:  [x, y, vx, vy]
Measurement:   [x, y]

Zero external dependencies (no NumPy/SciPy required) and executes in ~0.01ms.
"""

from __future__ import annotations

from typing import Tuple


class Kalman2D:
    """Constant-velocity 2D Kalman filter for smooth sub-pixel target tracking."""

    def __init__(self, process_noise: float = 140.0, measurement_noise: float = 1.5) -> None:
        self.process_noise = float(process_noise)
        self.measurement_noise = float(measurement_noise)
        self.initialized = False

        # State [x, y, vx, vy]
        self.x = 0.0
        self.y = 0.0
        self.vx = 0.0
        self.vy = 0.0

        # 4x4 covariance matrix stored as flat nested lists
        self.P = [
            [25.0, 0.0, 0.0, 0.0],
            [0.0, 25.0, 0.0, 0.0],
            [0.0, 0.0, 400.0, 0.0],
            [0.0, 0.0, 0.0, 400.0],
        ]

    def reset(self, x: float | None = None, y: float | None = None) -> None:
        if x is None or y is None:
            self.initialized = False
            self.x = self.y = self.vx = self.vy = 0.0
            return
        self.initialized = True
        self.x = float(x)
        self.y = float(y)
        self.vx = 0.0
        self.vy = 0.0
        self.P = [
            [16.0, 0.0, 0.0, 0.0],
            [0.0, 16.0, 0.0, 0.0],
            [0.0, 0.0, 250.0, 0.0],
            [0.0, 0.0, 0.0, 250.0],
        ]

    def set_noise(self, process_noise: float, measurement_noise: float) -> None:
        self.process_noise = max(1e-3, float(process_noise))
        self.measurement_noise = max(1e-3, float(measurement_noise))

    def predict(self, dt: float) -> Tuple[float, float]:
        """Advance state by dt seconds and return predicted (x, y)."""
        if not self.initialized:
            return (0.0, 0.0)

        dt = max(1e-4, min(0.5, float(dt)))

        # x = F @ x
        self.x += self.vx * dt
        self.y += self.vy * dt

        # P = F @ P @ F.T + Q (unrolled for 4x4 speed)
        p = self.P
        p00, p01, p02, p03 = p[0]
        p10, p11, p12, p13 = p[1]
        p20, p21, p22, p23 = p[2]
        p30, p31, p32, p33 = p[3]

        dt2 = dt * dt
        dt3 = dt2 * dt
        dt4 = dt2 * dt2
        q = self.process_noise

        q_pos = 0.25 * dt4 * q
        q_pv = 0.5 * dt3 * q
        q_vel = dt2 * q

        np02 = p02 + dt * p22
        np03 = p03 + dt * p23
        np12 = p12 + dt * p32
        np13 = p13 + dt * p33

        self.P = [
            [
                p00 + dt * (p20 + p02) + dt2 * p22 + q_pos,
                p01 + dt * (p21 + p03) + dt2 * p23,
                np02 + q_pv,
                np03,
            ],
            [
                p10 + dt * (p30 + p12) + dt2 * p32,
                p11 + dt * (p31 + p13) + dt2 * p33 + q_pos,
                np12,
                np13 + q_pv,
            ],
            [
                p20 + dt * p22 + q_pv,
                p21 + dt * p23,
                p22 + q_vel,
                p23,
            ],
            [
                p30 + dt * p32,
                p31 + dt * p33 + q_pv,
                p32,
                p33 + q_vel,
            ],
        ]

        return (self.x, self.y)

    def update(self, mx: float, my: float) -> Tuple[float, float]:
        """Incorporate measured (mx, my) and return filtered (x, y)."""
        if not self.initialized:
            self.reset(mx, my)
            return (self.x, self.y)

        p = self.P
        r = self.measurement_noise

        # Innovation y = z - Hx (H extracts x, y)
        yx = float(mx) - self.x
        yy = float(my) - self.y

        # Innovation covariance S = P[0:2, 0:2] + R*I
        s00 = p[0][0] + r
        s01 = p[0][1]
        s10 = p[1][0]
        s11 = p[1][1] + r

        det = s00 * s11 - s01 * s10
        if abs(det) < 1e-12:
            return (self.x, self.y)

        inv00 = s11 / det
        inv01 = -s01 / det
        inv10 = -s10 / det
        inv11 = s00 / det

        # Kalman gain K = P[:, 0:2] @ S^-1  (4x2)
        k00 = p[0][0] * inv00 + p[0][1] * inv10
        k01 = p[0][0] * inv01 + p[0][1] * inv11
        k10 = p[1][0] * inv00 + p[1][1] * inv10
        k11 = p[1][0] * inv01 + p[1][1] * inv11
        k20 = p[2][0] * inv00 + p[2][1] * inv10
        k21 = p[2][0] * inv01 + p[2][1] * inv11
        k30 = p[3][0] * inv00 + p[3][1] * inv10
        k31 = p[3][0] * inv01 + p[3][1] * inv11

        # State update
        self.x += k00 * yx + k01 * yy
        self.y += k10 * yx + k11 * yy
        self.vx += k20 * yx + k21 * yy
        self.vy += k30 * yx + k31 * yy

        # Covariance update: P = (I - K H) P
        p0, p1 = p[0], p[1]
        k = ((k00, k01), (k10, k11), (k20, k21), (k30, k31))
        new_p = []
        for i in range(4):
            ki0, ki1 = k[i]
            pi = p[i]
            new_p.append(
                [
                    pi[j] - (ki0 * p0[j] + ki1 * p1[j])
                    for j in range(4)
                ]
            )
        self.P = new_p
        return (self.x, self.y)

    @property
    def position(self) -> Tuple[float, float]:
        return (self.x, self.y)

    @property
    def velocity(self) -> Tuple[float, float]:
        return (self.vx, self.vy)
