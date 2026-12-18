"""Bounded, distance-filtered TCP trace history with no ROS dependency."""

from math import sqrt
from threading import Lock


class TraceHistory:
    def __init__(self, *, minimum_distance_m=0.0005, maximum_points=50000):
        if minimum_distance_m <= 0:
            raise ValueError('minimum_distance_m must be positive')
        if maximum_points < 2:
            raise ValueError('maximum_points must be at least two')
        self.minimum_distance_m = float(minimum_distance_m)
        self.maximum_points = int(maximum_points)
        self._strips = []
        self._total_points = 0
        self._lock = Lock()

    @staticmethod
    def _point(point):
        point = tuple(float(value) for value in point)
        if len(point) != 3:
            raise ValueError('trace point must be an XYZ triple')
        return point

    def begin(self, point=None):
        point = None if point is None else self._point(point)
        with self._lock:
            if not self._strips or self._strips[-1]:
                self._strips.append([])
            if point is not None:
                self._strips[-1].append(point)
                self._total_points += 1
            self._trim()

    def add(self, point):
        point = self._point(point)
        with self._lock:
            if not self._strips:
                self._strips.append([])
            strip = self._strips[-1]
            if strip:
                distance = sqrt(
                    sum((a - b) ** 2 for a, b in zip(point, strip[-1]))
                )
                if distance < self.minimum_distance_m:
                    return False
            strip.append(point)
            self._total_points += 1
            self._trim()
            return True

    def clear(self):
        with self._lock:
            self._strips = []
            self._total_points = 0

    def snapshot(self):
        with self._lock:
            return [list(strip) for strip in self._strips if len(strip) >= 2]

    def _trim(self):
        while self._total_points > self.maximum_points and self._strips:
            excess = self._total_points - self.maximum_points
            first = self._strips[0]
            if len(first) <= excess:
                self._total_points -= len(first)
                self._strips.pop(0)
            else:
                del first[:excess]
                self._total_points -= excess
