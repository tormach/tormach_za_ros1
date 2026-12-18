"""Spline semantics matching ros_control's QuinticSplineSegment.

This models the supplied trajectory, not controller trajectory replacement,
joint wrapping or the implicit approach to its first point. Duplicate times
are rejected rather than attempting to display an instantaneous joint jump.
"""

from bisect import bisect_right
from dataclasses import dataclass
from math import isfinite
from numbers import Real
from typing import Optional, Tuple


def finite_number(value, label):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f'{label} must be a finite number')
    if not isfinite(value):
        raise ValueError(f'{label} must be a finite number')
    return float(value)


def vector(values, label):
    return tuple(finite_number(v, label) for v in values)


@dataclass(frozen=True)
class JointState:
    positions: Tuple[float, ...]
    velocities: Tuple[float, ...]
    accelerations: Tuple[float, ...]


@dataclass(frozen=True)
class TrajectoryPoint:
    time_s: float
    positions: Tuple[float, ...]
    velocities: Optional[Tuple[float, ...]] = None
    accelerations: Optional[Tuple[float, ...]] = None

    def __post_init__(self):
        object.__setattr__(self, 'time_s', finite_number(self.time_s, 'time_s'))
        if self.time_s < 0:
            raise ValueError('time_s must be nonnegative')
        object.__setattr__(
            self, 'positions', vector(self.positions, 'positions')
        )
        if not self.positions:
            raise ValueError('positions must not be empty')
        for name in ('velocities', 'accelerations'):
            values = getattr(self, name)
            if values is not None:
                values = vector(values, name)
                if len(values) != len(self.positions):
                    raise ValueError(f'{name} must match positions length')
                object.__setattr__(self, name, values)


class SplineSegment:
    def __init__(self, start, end):
        if len(start.positions) != len(end.positions):
            raise ValueError('endpoint dimensions must match')
        if end.time_s <= start.time_s:
            raise ValueError('trajectory times must be strictly increasing')
        self.start = start
        self.end = end
        self.duration = end.time_s - start.time_s
        self.order = 1
        if start.velocities is not None and end.velocities is not None:
            self.order = 3
            if (
                start.accelerations is not None
                and end.accelerations is not None
            ):
                self.order = 5
        self._coefficients = tuple(
            self._axis_coefficients(i) for i in range(len(start.positions))
        )

    def _axis_coefficients(self, i):
        # Coefficients in normalized time u=(t-start)/duration improve scaling.
        a, b, dt = self.start, self.end, self.duration
        p, delta = a.positions[i], b.positions[i] - a.positions[i]
        if self.order == 1:
            return (p, delta, 0.0, 0.0, 0.0, 0.0)
        v0, v1 = a.velocities[i] * dt, b.velocities[i] * dt
        if self.order == 3:
            return (
                p,
                v0,
                3 * delta - 2 * v0 - v1,
                -2 * delta + v0 + v1,
                0.0,
                0.0,
            )
        a0, a1 = a.accelerations[i] * dt * dt, b.accelerations[i] * dt * dt
        r, v, acc = delta - v0 - a0 / 2, v1 - v0 - a0, a1 - a0
        return (
            p,
            v0,
            a0 / 2,
            10 * r - 4 * v + acc / 2,
            -15 * r + 7 * v - acc,
            6 * r - 3 * v + acc / 2,
        )

    def sample(self, time_s):
        time_s = finite_number(time_s, 'sample time')
        u = min(1.0, max(0.0, (time_s - self.start.time_s) / self.duration))
        outside = time_s < self.start.time_s or time_s > self.end.time_s
        positions, velocities, accelerations = [], [], []
        for c in self._coefficients:
            positions.append(
                c[0]
                + u * (c[1] + u * (c[2] + u * (c[3] + u * (c[4] + u * c[5]))))
            )
            velocities.append(
                0.0
                if outside
                else (
                    c[1]
                    + u
                    * (
                        2 * c[2]
                        + u * (3 * c[3] + u * (4 * c[4] + u * 5 * c[5]))
                    )
                )
                / self.duration
            )
            accelerations.append(
                0.0
                if outside
                else (
                    2 * c[2] + u * (6 * c[3] + u * (12 * c[4] + u * 20 * c[5]))
                )
                / self.duration**2
            )
        return JointState(
            tuple(positions), tuple(velocities), tuple(accelerations)
        )


class JointTrajectory:
    def __init__(self, joint_names, points):
        self.joint_names = tuple(joint_names)
        self.points = tuple(points)
        if (
            not self.joint_names
            or any(not isinstance(n, str) or not n for n in self.joint_names)
            or len(set(self.joint_names)) != len(self.joint_names)
        ):
            raise ValueError('joint_names must be nonempty, unique strings')
        if len(self.points) < 2:
            raise ValueError('at least two trajectory points are required')
        if any(len(p.positions) != len(self.joint_names) for p in self.points):
            raise ValueError('point dimensions must match joint_names')
        self.segments = tuple(
            SplineSegment(a, b) for a, b in zip(self.points, self.points[1:])
        )
        self._times = tuple(p.time_s for p in self.points)

    def sample(self, time_s):
        time_s = finite_number(time_s, 'sample time')
        index = min(
            len(self.segments) - 1,
            max(0, bisect_right(self._times, time_s) - 1),
        )
        return self.segments[index].sample(time_s)
