"""Path geometry for run_gcode: smoothing within pieces and corner blending between them (G64 P).

A piece is a run of programmed points of one segment type and feed (see planner.pieces_from_segments).
Each piece becomes a PieceCurve: a C2 spline through its points when that stays within the smoothing
tolerance of the programmed polyline, else the polyline itself. Consecutive pieces are joined according
to the path mode of the move that ends at their junction:

  stop   the tool comes to rest (G61.1 always; G61 at a corner; any mode at a reversal),
  join   tangent junction: the curves are simply concatenated, no stop,
  blend  corner rounded by a quintic Bezier from a point on the incoming curve to a point on the outgoing
         one, at the largest trim length whose deviation from the programmed path is within the blend
         tolerance (and at most half of either piece). Its first three and last three control points are
         collinear with the end tangents, so curvature is zero where it meets a straight line (no
         acceleration step there); peak curvature is within a few percent of a circular fillet with the
         same deviation.

The deviation reported for a blend is the larger of (a) the farthest programmed point it skips from the
blend and (b) the farthest blend point from the programmed path: (a) is the corner cut, the quantity
LinuxCNC's G64 P bounds.
"""

import math
from math import comb

import numpy as np
from scipy.interpolate import CubicSpline

TANGENT_DEG = 0.5  # junctions turning less than this are tangent: joined without blend or stop
REVERSAL_DEG = 170.0  # junctions turning more than this always stop (a blend there would be a cusp)
MIN_BLEND_M = (
    5e-6  # a corner that can only be blended with a shorter trim stops instead
)
_LAMBDA = (
    [0.0, 30.0, 90.0, 150.0, 180.0],
    [0.37, 0.36, 0.31, 0.17, 0.10],
)  # control-point spacing
# / trim, lowest peak curvature


def unit(v):
    n = np.linalg.norm(v)
    return v / n if n > 0 else v


def turn_deg(u, w):
    u, w = unit(np.asarray(u, float)), unit(np.asarray(w, float))
    return math.degrees(math.acos(float(np.clip(u @ w, -1.0, 1.0))))


def polyline_distance(X, P):
    """Distance from each point of X (m,3) to the polyline P (k,3)."""
    X, P = np.atleast_2d(X), np.atleast_2d(P)
    if len(P) == 1:
        return np.linalg.norm(X - P[0], axis=1)
    A, B = P[:-1], P[1:]
    AB = B - A
    nn = np.einsum('ij,ij->i', AB, AB)
    t = np.einsum('mkj,kj->mk', X[:, None, :] - A[None], AB) / np.where(
        nn > 0, nn, 1.0
    )
    t = np.clip(t, 0.0, 1.0)
    C = A[None] + t[..., None] * AB[None]
    return np.min(np.linalg.norm(X[:, None, :] - C, axis=2), axis=1)


def near_polyline_distance(X, u, P, cum, reach=3):
    """Distance from points X to the polyline P, checking only the `reach` segments either side of the one
    at arc-length parameter u (X[i] lies near arc length u[i] of P). An upper bound on the true distance,
    linear in len(X) - for checking a curve fitted to P against P."""
    j = np.clip(np.searchsorted(cum, u) - 1, 0, len(P) - 2)
    best = np.full(len(X), np.inf)
    for o in range(-reach, reach + 1):
        k = np.clip(j + o, 0, len(P) - 2)
        a, ab = P[k], P[k + 1] - P[k]
        t = np.clip(
            np.einsum('ij,ij->i', X - a, ab)
            / np.maximum(np.einsum('ij,ij->i', ab, ab), 1e-30),
            0,
            1,
        )
        best = np.minimum(best, np.linalg.norm(X - a - t[:, None] * ab, axis=1))
    return best


def _cum(P):
    return np.concatenate(
        [[0.0], np.cumsum(np.linalg.norm(np.diff(P, axis=0), axis=1))]
    )


def sub_polyline(P, cum, s0, s1, step):
    """Points of the polyline P between arc lengths s0 and s1, at most `step` apart."""
    n = max(2, int(math.ceil((s1 - s0) / max(step, 1e-12))) + 1)
    s = np.linspace(s0, s1, n)
    return np.column_stack([np.interp(s, cum, P[:, k]) for k in range(3)])


class PieceCurve:
    """Geometry of one piece, parametrized by arc length (metres, user frame)."""

    def __init__(self, P, smooth_tol, ds):
        keep = [0] + [
            i
            for i in range(1, len(P))
            if np.linalg.norm(P[i] - P[i - 1]) > 1e-9
        ]
        self.P = P = np.asarray(P, float)[keep]
        self.cum_p = _cum(P)
        self.smooth = False
        n = max(9, int(round(self.cum_p[-1] / ds)) + 1)
        if len(P) >= 4 and smooth_tol > 0:
            sp = CubicSpline(self.cum_p, P, axis=0, bc_type='natural')
            u = np.linspace(0, self.cum_p[-1], 20 * n)
            Q = sp(u)
            d = _cum(Q)
            uR = np.interp(np.linspace(0, d[-1], n), d, u)

            def dev(X, uu):
                return float(near_polyline_distance(X, uu, P, self.cum_p).max())

            if dev(sp(uR), uR) <= smooth_tol and dev(Q, u) <= smooth_tol * 1.5:
                self.smooth, self._sp, self._u, self._d = True, sp, u, d
        self.L = float(self._d[-1]) if self.smooth else float(self.cum_p[-1])

    def points(self, s):
        s = np.clip(np.atleast_1d(np.asarray(s, float)), 0.0, self.L)
        if self.smooth:
            return self._sp(np.interp(s, self._d, self._u))
        return np.column_stack(
            [np.interp(s, self.cum_p, self.P[:, k]) for k in range(3)]
        )

    def tangent(self, s):
        """Unit tangent at arc length s (one-sided at polyline vertices: towards the inside)."""
        s = float(np.clip(s, 0.0, self.L))
        if self.smooth:
            return unit(self._sp(np.interp(s, self._d, self._u), 1))
        i = int(
            np.clip(
                np.searchsorted(self.cum_p, s, side='right') - 1,
                0,
                len(self.P) - 2,
            )
        )
        if s >= self.L - 1e-12:
            i = len(self.P) - 2
        return unit(self.P[i + 1] - self.P[i])

    def sample(self, s0, s1, ds):
        n = max(2, int(math.ceil((s1 - s0) / ds)) + 1)
        return self.points(np.linspace(s0, s1, n))

    def end_dir(self):
        return unit(self.P[-1] - self.P[-2])

    def start_dir(self):
        return unit(self.P[1] - self.P[0])


def graded(s0, s1, h0, h1, hmax, growth=0.5):
    """Arc-length positions from s0 to s1: spacing h0 at s0, h1 at s1, at most hmax, growing by at most
    `growth` x the distance in between (adjacent spacings differ by ~1.5x at most). A cubic spline through
    samples whose spacing jumps (coarse next to a fine blend) overshoots between them.
    """
    L = s1 - s0
    if L <= 0:
        return np.array([s0, s1])
    h0, h1 = min(h0, hmax), min(h1, hmax)
    xs, x = [0.0], 0.0
    while x < L:
        h = min(hmax, h0 + growth * x, h1 + growth * max(L - x, 0.0))
        x += max(h, 1e-9)
        xs.append(x)
    xs = np.array(xs)
    if len(xs) > 2 and xs[-1] - L > 0.5 * (xs[-1] - xs[-2]):
        xs = xs[
            :-1
        ]  # last step overshot by more than half: drop it, stretch the rest
    xs *= L / xs[-1]
    return s0 + xs


def bezier(C, t):
    n = len(C) - 1
    t = np.asarray(t, float)
    return sum(
        comb(n, i) * ((1 - t) ** (n - i) * t**i)[:, None] * C[i]
        for i in range(n + 1)
    )


def bezier_curvature(C, t):
    """Curvature of the Bezier curve with control points C at parameters t."""
    n = len(C) - 1
    D1 = n * np.diff(C, axis=0)
    D2 = (n - 1) * np.diff(D1, axis=0)
    d1, d2 = bezier(D1, t), bezier(D2, t)
    return np.linalg.norm(np.cross(d1, d2), axis=1) / np.maximum(
        np.linalg.norm(d1, axis=1) ** 3, 1e-30
    )


def blend_controls(A, ta, B, tb, trim, angle_deg):
    a = float(np.interp(angle_deg, *_LAMBDA)) * trim
    return np.array(
        [A, A + a * ta, A + 2 * a * ta, B - 2 * a * tb, B - a * tb, B]
    )


def make_blend(cin, cout, tol, cap_in, cap_out):
    """Blend the end of PieceCurve cin into the start of cout. Returns dict(controls, trim_in, trim_out,
    deviation, length) or None when the corner cannot be blended (stop there). The trim is searched with
    a coarse deviation estimate, then the result is verified finely (and shrunk until it passes).
    """
    angle = turn_deg(cin.end_dir(), cout.start_dir())

    def build(trim, fine=False):
        n_eval, per = (200, 50) if fine else (40, 10)
        t = np.linspace(0.0, 1.0, n_eval)
        di, do = min(trim, cap_in), min(trim, cap_out)
        A, B = cin.points(cin.L - di)[0], cout.points(do)[0]
        C = blend_controls(
            A,
            cin.tangent(cin.L - di),
            B,
            cout.tangent(do),
            (di + do) / 2,
            angle,
        )
        X = bezier(C, t)
        # programmed path around the corner: the skipped ends of both pieces (programmed polylines)
        si, so = max(di / per, 1e-7), max(do / per, 1e-7)
        skip = np.vstack(
            [
                sub_polyline(
                    cin.P,
                    cin.cum_p,
                    max(0.0, cin.cum_p[-1] - di),
                    cin.cum_p[-1],
                    si,
                ),
                sub_polyline(
                    cout.P, cout.cum_p, 0.0, min(do, cout.cum_p[-1]), so
                ),
            ]
        )
        local = np.vstack(
            [
                sub_polyline(
                    cin.P,
                    cin.cum_p,
                    max(0.0, cin.cum_p[-1] - 2 * di),
                    cin.cum_p[-1],
                    si,
                ),
                sub_polyline(
                    cout.P, cout.cum_p, 0.0, min(2 * do, cout.cum_p[-1]), so
                ),
            ]
        )
        dev = max(
            float(np.max(polyline_distance(skip, X))),
            float(np.max(polyline_distance(X, local))),
        )
        return dict(
            controls=C,
            trim_in=di,
            trim_out=do,
            deviation=dev,
            angle_deg=angle,
            length=float(_cum(X)[-1]),
            kappa_max=float(np.max(bezier_curvature(C, t))),
        )

    hi = max(cap_in, cap_out)
    if min(cap_in, cap_out) < MIN_BLEND_M:
        return None
    # the deviation grows about linearly with the trim: proportional steps, then bisection if needed
    trim, dev = hi, build(hi)['deviation']
    ok = trim if dev <= tol else None
    for _ in range(6):
        if dev <= tol and (trim >= hi or dev >= 0.97 * tol):
            break
        trim = min(hi, trim * 0.985 * tol / max(dev, 1e-15))
        dev = build(trim)['deviation']
        if dev <= tol and (ok is None or trim > ok):
            ok = trim
    if ok is None:
        lo, hi2 = 0.0, trim
        for _ in range(40):
            mid = 0.5 * (lo + hi2)
            if build(mid)['deviation'] <= tol:
                lo, ok = mid, mid
            else:
                hi2 = mid
            if hi2 - lo < max(1e-8, 2e-3 * hi2):
                break
    if ok is None:
        return None
    trim = ok
    for _ in range(30):
        b = build(trim, fine=True)
        if b['deviation'] <= tol:
            break
        trim *= 0.98
    else:
        return None
    if min(b['trim_in'], b['trim_out']) < MIN_BLEND_M:
        return None
    return b


def junction(mode, tol_m, angle_deg):
    """-> 'stop' | 'join' | 'blend' for a junction after a move in `mode` turning by angle_deg."""
    if mode == 'exact_stop':
        return 'stop'
    if angle_deg <= TANGENT_DEG:
        return 'join'
    if (
        mode == 'exact_path'
        or angle_deg > REVERSAL_DEG
        or not tol_m
        or tol_m <= 0
    ):
        return 'stop'
    return 'blend'
