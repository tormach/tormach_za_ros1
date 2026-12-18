"""tormach_planner: single-move paths behind one small interface.

A path maps a monotonic progress parameter u in [0, U] to a tool0 pose in world. The
timing code only sees the samples (poses -> IK -> Q), the translational TCP position
(for curvature / Cartesian acceleration) and a per-sample speed cap on du/dt, so
movel, movec and later blends/5-axis add a path class, not conditionals in the timer.

Units of u (internal): metres for any move with translation (u = s_tcp), and
"equivalent metres" r_eq * angle for pure rotations (r_eq = max_trans_vel / max_rot_vel),
so one speed cap (feed) and one tangential acceleration apply to both. Reported u for
pure rotations is converted to degrees.

The orientation is slerped proportionally to u, so the angular velocity is (theta / U) du/dt and
the angular acceleration (theta / U) d2u/dt2: the rotation limits (velocity_scale * max_rot_vel,
accel_scale * max_rot_acc; the full limits for an absolute velocity= / accel=) become a speed cap
and a tangential acceleration bound on u, for a pure rotation and a move with translation alike (no
jump at PURE_ROT_EPS_M).
"""

import math

import numpy as np
import PyKDL as kdl

PURE_ROT_EPS_M = 1e-5  # translation below this: the move is a pure rotation


def max_rot_acc(cart):
    """The angular acceleration limit (rad/s^2): cart['max_rot_acc'] or, for Cartesian limits
    without it, max_trans_acc / r_eq (what a pure rotation in r_eq units has with max_trans_acc).
    """
    if cart.get('max_rot_acc'):
        return float(cart['max_rot_acc'])
    return cart['max_trans_acc'] * cart['max_rot_vel'] / cart['max_trans_vel']


def _quat(f):
    x, y, z, w = f.M.GetQuaternion()
    return np.array([w, x, y, z])


def _slerp(q0, q1, t):
    d = float(np.dot(q0, q1))
    if d < 0:
        q1, d = -q1, -d
    if d > 0.9995:
        q = q0 + t * (q1 - q0)
        return q / np.linalg.norm(q)
    th = math.acos(d)
    return (math.sin((1 - t) * th) * q0 + math.sin(t * th) * q1) / math.sin(th)


def slerp_batch(q0, q1, t):
    """_slerp for an array of t: (m, 4) quaternions (w, x, y, z)."""
    t = np.asarray(t, dtype=float)[:, None]
    d = float(np.dot(q0, q1))
    if d < 0:
        q1, d = -q1, -d
    if d > 0.9995:
        q = q0 + t * (q1 - q0)
        return q / np.linalg.norm(q, axis=1)[:, None]
    th = math.acos(d)
    return (np.sin((1 - t) * th) * q0 + np.sin(t * th) * q1) / math.sin(th)


def quat_to_rot_batch(Q):
    """(m, 4) unit quaternions (w, x, y, z) -> (m, 3, 3) rotation matrices."""
    w, x, y, z = Q[:, 0], Q[:, 1], Q[:, 2], Q[:, 3]
    rows = [
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ]
    return np.stack([np.stack(r, 1) for r in rows], 1)


def rot_angle_batch(Ra, Rb):
    """Angle (rad, 0..pi) of Ra^T Rb for stacks of rotation matrices, accurate for small angles
    too (atan2 of the skew and symmetric parts instead of acos of the trace)."""
    M = np.swapaxes(Ra, 1, 2) @ Rb
    v = np.stack(
        [
            M[:, 2, 1] - M[:, 1, 2],
            M[:, 0, 2] - M[:, 2, 0],
            M[:, 1, 0] - M[:, 0, 1],
        ],
        1,
    )
    sin = 0.5 * np.linalg.norm(v, axis=1)
    return np.arctan2(sin, 0.5 * (np.trace(M, axis1=1, axis2=2) - 1))


def _frame(p, q):
    w, x, y, z = q
    return kdl.Frame(kdl.Rotation.Quaternion(x, y, z, w), kdl.Vector(*p))


class LinePath:
    """movel: straight TCP line, orientation slerped proportionally to the line parameter."""

    kind = 'line'

    def __init__(self, f0, f1, cart):
        self.p0, self.p1 = np.array(list(f0.p)), np.array(list(f1.p))
        self.q0, self.q1 = _quat(f0), _quat(f1)
        self.L = float(np.linalg.norm(self.p1 - self.p0))
        d = abs(float(np.dot(self.q0, self.q1)))
        self.theta = 2 * math.acos(min(1.0, d))  # rotation angle (rad)
        self.r_eq = cart['max_trans_vel'] / cart['max_rot_vel']
        self.pure_rot = self.L < PURE_ROT_EPS_M
        self.U = self.r_eq * self.theta if self.pure_rot else self.L

    def sample_u(self, ds=0.001, dang=math.radians(0.5), nmin=20, nmax=3000):
        n = (
            max(
                nmin,
                int(math.ceil(self.L / ds)),
                int(math.ceil(self.theta / dang)),
            )
            + 1
        )
        return np.linspace(0.0, self.U, min(n, nmax))

    def frames(self, u):
        t = u / max(self.U, 1e-15)
        return [
            _frame(
                self.p0 + ti * (self.p1 - self.p0), _slerp(self.q0, self.q1, ti)
            )
            for ti in t
        ]

    def xyz(self, u):
        t = (u / max(self.U, 1e-15))[:, None]
        return self.p0 + t * (self.p1 - self.p0)

    def s_tcp(self, u):
        return np.zeros_like(u) if self.pure_rot else u

    def u_report(self, u):
        """u as reported in the trajectory: mm, or degrees for pure rotations."""
        return np.degrees(u / self.r_eq) if self.pure_rot else 1e3 * u

    def speed_cap(self, u, vs, cart, rs=None):
        """Cap on du/dt: the feed vs * max_trans_vel along u, and the rotation at most
        rs * max_rot_vel (rs: scale of the rotation limit; None: vs, so that velocity_scale slows
        the rotation as well; 1.0 for an absolute velocity=, held within the full rotation limit).
        A pure rotation runs at rs * max_rot_vel (in r_eq units): it has no feed, so its speed is the
        rotation limit's, and the speed does not jump at PURE_ROT_EPS_M of translation, whether
        the move is scaled or has an absolute feed."""
        rs = vs if rs is None else rs
        if self.pure_rot:
            return np.full(len(u), rs * cart['max_rot_vel'] * self.r_eq)
        cap = vs * cart['max_trans_vel']
        if self.theta > 1e-9:
            cap = min(cap, rs * cart['max_rot_vel'] * self.L / self.theta)
        return np.full(len(u), cap)

    def accel_cap(self, acc, cart, ra=None):
        """Bound on d2u/dt2 (tangential): the translation within acc * max_trans_acc and the
        rotation within ra * max_rot_acc (ra: scale of the rotation limit; None: acc; 1.0 for an
        absolute accel=). A pure rotation has only the rotation bound (in r_eq units, at ra), the
        limit of a move with translation as that goes to 0."""
        ra = acc if ra is None else ra
        if self.pure_rot:
            return ra * max_rot_acc(cart) * self.r_eq
        a = acc * cart['max_trans_acc']
        if self.theta > 1e-9:
            a = min(a, ra * max_rot_acc(cart) * self.U / self.theta)
        return a

    def deviation(self, P, R, u):
        """Max position (m) and orientation (rad) deviation of FK poses from the path. Positions:
        distance to the segment (or to the fixed point of a pure rotation). Orientations: against
        the path orientation at the pose's own progress u (from the timing), which also catches an
        orientation that lags or leads the position."""
        d = self.p1 - self.p0
        if self.pure_rot:
            pos = np.linalg.norm(P - self.p0, axis=1)
        else:
            t = np.clip((P - self.p0) @ d / self.L**2, 0, 1)
            pos = np.linalg.norm(P - (self.p0 + t[:, None] * d), axis=1)
        rot = rot_angle_batch(R, self.rot_batch(u, clip=True))
        return float(pos.max()), float(rot.max())

    def rot_batch(self, u, clip=False):
        """Path orientations at u as (m, 3, 3) rotation matrices (the rotations of frames(u))."""
        t = np.asarray(u, dtype=float) / max(self.U, 1e-15)
        if clip:
            t = np.clip(t, 0, 1)
        return quat_to_rot_batch(slerp_batch(self.q0, self.q1, t))


class CircPath(LinePath):
    """movec: circular arc from the start through an interim point to the goal (Pilz CIRC 'interim'
    form). u = arc length; orientation slerped proportionally to the arc parameter.
    """

    kind = 'circ'

    def __init__(self, f0, p_mid, f1, cart):
        a, m, b = (
            np.array(list(f0.p)),
            np.asarray(p_mid, float),
            np.array(list(f1.p)),
        )
        n = np.cross(m - a, b - a)
        if np.linalg.norm(n) < 1e-12:
            raise ValueError('arc points are collinear')
        n /= np.linalg.norm(n)
        A = np.array([m - a, b - a, n])
        rhs = np.array(
            [
                np.dot(m - a, (m + a) / 2),
                np.dot(b - a, (b + a) / 2),
                np.dot(n, a),
            ]
        )
        self.c = np.linalg.solve(A, rhs)
        self.r = float(np.linalg.norm(a - self.c))
        self.n = n
        self.e1 = (a - self.c) / self.r
        self.e2 = np.cross(n, self.e1)

        def ang(p):
            v = p - self.c
            return math.atan2(np.dot(v, self.e2), np.dot(v, self.e1)) % (
                2 * math.pi
            )

        # n = (m-a) x (b-a) orients the plane so that a -> m -> b runs counter-clockwise about n
        self.phi = ang(b) or 2 * math.pi
        self.p0, self.p1 = a, b
        self.q0, self.q1 = _quat(f0), _quat(f1)
        d = abs(float(np.dot(self.q0, self.q1)))
        self.theta = 2 * math.acos(min(1.0, d))
        self.r_eq = cart['max_trans_vel'] / cart['max_rot_vel']
        self.L = self.r * self.phi
        self.pure_rot = False
        self.U = self.L

    def sample_u(self, ds=0.001, dang=math.radians(0.5), nmin=20, nmax=3000):
        n = (
            max(
                nmin,
                int(math.ceil(self.L / ds)),
                int(math.ceil(self.theta / dang)),
                int(math.ceil(self.phi / math.radians(1.0))),
            )
            + 1
        )
        return np.linspace(0.0, self.U, min(n, nmax))

    def xyz(self, u):
        a = np.asarray(u) / self.r
        return self.c + self.r * (
            np.cos(a)[:, None] * self.e1 + np.sin(a)[:, None] * self.e2
        )

    def frames(self, u):
        P = self.xyz(np.asarray(u))
        t = np.asarray(u) / max(self.U, 1e-15)
        return [
            _frame(P[i], _slerp(self.q0, self.q1, t[i])) for i in range(len(t))
        ]

    def deviation(self, P, R, u):
        off = (P - self.c) @ self.n
        inpl = P - self.c - np.outer(off, self.n)
        pos = np.hypot(np.linalg.norm(inpl, axis=1) - self.r, off)
        rot = rot_angle_batch(R, self.rot_batch(u, clip=True))
        return float(pos.max()), float(rot.max())
