"""tormach_planner: a dense path of TCP poses (5-axis tool vectors or full orientations).

PosePath takes a list of knots (positions P, and either tool vectors V in the CNC convention,
from the tool tip toward the flange, so the TCP z axis is -V, or full rotations R) and gives the same interface as LinePath/CircPath (paths.py):
xyz(u), frames(u), rot_batch(u), sample_u(), speed_cap(), accel_cap(), deviation(), s_tcp(),
u_report(), so that single.plan_single times and verifies it unchanged.

Geometry: the position is a natural cubic spline through the knots (C2), parametrised by true
arc length; the tool direction (or the orientation quaternion) is splined componentwise over u
and normalised, so it moves smoothly on the sphere. u is the arc length; consecutive knots at
the same position with a different direction form a pure re-orientation stretch of length
r_eq * angle (the pure-rotation rule of LinePath), on which the position holds.

5-axis input leaves the rotation about the tool axis (the spin) free. The orientation is
R(u) = B(u) Rz(phi(u)): B is a rotation-minimising reference frame along the direction curve
(its x axis starts along a reference vector and is transported along d(u) without twist), and
phi(u) the spin. Modes: a constant spin (phi = angle), 'path' (the TCP x axis follows the
direction of travel, plus an offset) and a smooth profile set by spin.optimise_spin ('auto').
"""

import math

import numpy as np
import PyKDL as kdl

from ..gcode import planner as PL
from .paths import (
    PURE_ROT_EPS_M,
    max_rot_acc,
    quat_to_rot_batch,
    rot_angle_batch,
)

FINE_DU = 2.5e-4  # spacing of the fine grid the frames, the angular rate and the deviation use
FINE_MAX = 40000
TANGENT_MIN = 0.05  # 'path' spin: |tangent component across d| below this: keep the transported x


def _unit(V):
    V = np.asarray(V, float)
    n = np.linalg.norm(V, axis=-1, keepdims=True)
    return V / np.maximum(n, 1e-15)


def _angles_between(A, B):
    """Angle (rad) between the unit vector rows of A and B."""
    d = np.clip(np.sum(A * B, axis=1), -1.0, 1.0)
    return np.arccos(d)


def transport(D, e0):
    """Rotation-minimising transport of the vector e0 (perpendicular to D[0]) along the unit
    direction rows D: e_i = R(D[i-1] -> D[i]) e_{i-1} with R the minimal rotation.
    """
    E = np.empty_like(D)
    e = np.asarray(e0, float)
    E[0] = e
    for i in range(1, len(D)):
        a, b = D[i - 1], D[i]
        c = 1.0 + float(a @ b)
        if c < 1e-9:  # direction reverses: no minimal rotation, keep the vector
            E[i] = e - (e @ b) * b
        else:
            e = e - (float(e @ b) / c) * (a + b)
        e = e - float(e @ b) * b
        e /= np.linalg.norm(e)
        E[i] = e
    return E


def _frames(P, R):
    """kdl.Frames from positions (m, 3) and rotation matrices (m, 3, 3)."""
    return [
        kdl.Frame(kdl.Rotation(*R[i].ravel()), kdl.Vector(*P[i]))
        for i in range(len(P))
    ]


def _rz(phi):
    """(m, 3, 3) rotations about z by the angles phi (m,)."""
    c, s = np.cos(phi), np.sin(phi)
    z, o = np.zeros_like(c), np.ones_like(c)
    return np.stack(
        [
            np.stack([c, -s, z], 1),
            np.stack([s, c, z], 1),
            np.stack([z, z, o], 1),
        ],
        1,
    )


def _rot_to_quat_batch(R):
    """(m, 3, 3) rotation matrices -> (m, 4) unit quaternions (w, x, y, z), sign-continuous."""
    m = len(R)
    Q = np.empty((m, 4))
    for i in range(m):
        M = R[i]
        t = np.trace(M)
        if t > 0:
            s = math.sqrt(t + 1.0) * 2
            q = [
                0.25 * s,
                (M[2, 1] - M[1, 2]) / s,
                (M[0, 2] - M[2, 0]) / s,
                (M[1, 0] - M[0, 1]) / s,
            ]
        elif M[0, 0] > M[1, 1] and M[0, 0] > M[2, 2]:
            s = math.sqrt(1.0 + M[0, 0] - M[1, 1] - M[2, 2]) * 2
            q = [
                (M[2, 1] - M[1, 2]) / s,
                0.25 * s,
                (M[0, 1] + M[1, 0]) / s,
                (M[0, 2] + M[2, 0]) / s,
            ]
        elif M[1, 1] > M[2, 2]:
            s = math.sqrt(1.0 + M[1, 1] - M[0, 0] - M[2, 2]) * 2
            q = [
                (M[0, 2] - M[2, 0]) / s,
                (M[0, 1] + M[1, 0]) / s,
                0.25 * s,
                (M[1, 2] + M[2, 1]) / s,
            ]
        else:
            s = math.sqrt(1.0 + M[2, 2] - M[0, 0] - M[1, 1]) * 2
            q = [
                (M[1, 0] - M[0, 1]) / s,
                (M[0, 2] + M[2, 0]) / s,
                (M[1, 2] + M[2, 1]) / s,
                0.25 * s,
            ]
        q = np.array(q)
        if i and q @ Q[i - 1] < 0:
            q = -q
        Q[i] = q / np.linalg.norm(q)
    return Q


class PosePath:
    """A dense path of TCP poses. P: (N, 3) positions (m). Either V: (N, 3) tool vectors
    (5-axis input: the spin is free) or R: (N, 3, 3) rotations (6-axis input). A tool vector
    follows the CNC/CAM convention (G-code I J K, APT GOTO/x,y,z,i,j,k): it points from the tool
    tip back toward the spindle, here the flange, so a tool pointing straight down is (0, 0, 1).
    The TCP z axis points the other way, into the work: z = -V.
    cart: Cartesian limits (for r_eq). tol: the position spline may depart from the input
    polyline by at most this (m), else ValueError. ref: world vector the reference frame's x
    axis starts along (projected across D[0]); spin: a constant angle (rad), 'path', or 'auto'
    (a profile set later by set_spin_profile; until then the constant 0); spin_offset (rad):
    added to the 'path' spin. feed: per knot, the feed scale (relative to the feed the path is
    timed with) of the move that ARRIVES at the knot (feed[0] is unused): the speed cap and the
    feed check use it on the interval before the knot (None: 1 everywhere). rapid: per knot,
    True where the move arriving at the knot is a rapid (G0): its speed is capped like a feed
    but not a programmed feed, so the feed check skips it (None: no rapids)."""

    kind = 'pose'

    def __init__(
        self,
        P,
        V=None,
        R=None,
        cart=None,
        tol=1e-4,
        ref=(1.0, 0.0, 0.0),
        spin='auto',
        spin_offset=0.0,
        feed=None,
        rapid=None,
    ):
        P = np.asarray(P, float).reshape(-1, 3)
        if V is None and R is None:
            raise ValueError('a pose path needs tool vectors or rotations')
        if len(P) < 2:
            raise ValueError('a pose path needs at least two poses')
        if feed is not None and len(feed) != len(P):
            raise ValueError('feed scales and poses differ in length')
        self.has_orientation = R is not None
        self.r_eq = cart['max_trans_vel'] / cart['max_rot_vel']
        if self.has_orientation:
            R = np.asarray(R, float).reshape(-1, 3, 3)
            D = R[:, :, 2].copy()
            Qk = _rot_to_quat_batch(R)
        else:
            # the TCP z axis (into the work) is the opposite of the CNC tool vector
            D = -_unit(np.asarray(V, float).reshape(-1, 3))
        if len(D) != len(P):
            raise ValueError('positions and directions differ in length')
        # knot parameter c: arc length of the translation between knots, r_eq * angle where the
        # position holds (a pure re-orientation stretch); knots with neither are duplicates
        ds = np.linalg.norm(np.diff(P, axis=0), axis=1)
        if self.has_orientation:
            dth = rot_angle_batch(R[:-1], R[1:])
        else:
            dth = _angles_between(D[:-1], D[1:])
        keep = [0]
        for k in range(1, len(P)):
            if ds[k - 1] >= PURE_ROT_EPS_M or dth[k - 1] > 1e-9:
                keep.append(k)
        P, D = P[keep], D[keep]
        if self.has_orientation:
            Qk = Qk[keep]
        ds = np.linalg.norm(np.diff(P, axis=0), axis=1)
        self.n_knots = len(P)
        self.knot_index = np.array(keep)  # input index of each kept knot
        self.P_in = P
        self.feed = None if feed is None else np.asarray(feed, float)[keep]
        self.rapid = None if rapid is None else np.asarray(rapid, bool)[keep]
        self._lead = None
        self.stretch = (
            ds < PURE_ROT_EPS_M
        )  # per knot interval: pure re-orientation
        # position spline over the chord length of the distinct positions
        pos_idx = [0] + [k for k in range(1, len(P)) if not self.stretch[k - 1]]
        Pu = P[pos_idx]
        self.pure_rot = len(Pu) < 2
        if self.pure_rot:
            self.L = 0.0
            s_knots_true = np.zeros(len(P))
        else:
            cs = np.concatenate(
                [[0.0], np.cumsum(np.linalg.norm(np.diff(Pu, axis=0), axis=1))]
            )
            self._pos = PL.CubicSpline(cs, Pu, axis=0, bc_type='natural')
            # true arc length along the spline, on a fine chord grid
            m = int(
                min(
                    FINE_MAX,
                    max(len(cs) * 8, math.ceil(cs[-1] / (0.5 * FINE_DU))),
                )
            )
            cf = np.linspace(0.0, cs[-1], m)
            dp = self._pos(cf, 1)
            seg = (
                0.5
                * (
                    np.linalg.norm(dp[:-1], axis=1)
                    + np.linalg.norm(dp[1:], axis=1)
                )
                * np.diff(cf)
            )
            sf = np.concatenate([[0.0], np.cumsum(seg)])
            self._cf, self._sf = cf, sf
            self.L = float(sf[-1])
            s_at_pos = np.interp(cs, cf, sf)
            s_knots_true = np.empty(len(P))
            j = 0
            for k in range(len(P)):
                if k in pos_idx:
                    s_knots_true[k] = s_at_pos[j]
                    j += 1
                else:
                    s_knots_true[k] = s_knots_true[k - 1]
            self.spline_dev_m = self._polyline_departure(Pu, cs)
            if self.spline_dev_m > tol:
                raise ValueError(
                    'the path spline departs {:.3f} mm from the programmed points (at most {:.3f} mm '
                    'allowed): the points are too sparse or uneven for a smooth path'.format(
                        1e3 * self.spline_dev_m, 1e3 * tol
                    )
                )
        # u knots: arc length plus the re-orientation stretches (the angles between the kept
        # knots: the dropped ones were exact duplicates)
        if self.has_orientation:
            dth_k = rot_angle_batch(
                quat_to_rot_batch(Qk[:-1]), quat_to_rot_batch(Qk[1:])
            )
        else:
            dth_k = _angles_between(D[:-1], D[1:])
        du = np.where(self.stretch, self.r_eq * dth_k, np.diff(s_knots_true))
        self.u_knots = np.concatenate([[0.0], np.cumsum(du)])
        self.s_knots = s_knots_true
        self.U = float(self.u_knots[-1])
        self.theta = float(np.sum(dth_k))
        if self.U < 1e-12:
            raise ValueError('the pose path does not move')
        # direction / orientation over u, componentwise natural spline then normalised
        if self.has_orientation:
            self._quat = PL.CubicSpline(
                self.u_knots, Qk, axis=0, bc_type='natural'
            )
        else:
            self._dir = PL.CubicSpline(
                self.u_knots, D, axis=0, bc_type='natural'
            )
        # fine grid: positions, directions, reference frame
        m = int(min(FINE_MAX, max(500, math.ceil(self.U / FINE_DU)))) + 1
        self.uf = np.linspace(0.0, self.U, m)
        self.Pf = self._pos_at(self.uf)
        self.Df = self._dir_at(self.uf)
        self._tf = self._tangent_at(self.uf)
        if not self.has_orientation:
            ref = np.asarray(ref, float)
            e0 = ref - (ref @ self.Df[0]) * self.Df[0]
            if np.linalg.norm(e0) < 1e-6:
                ref = np.array([0.0, 1.0, 0.0])
                e0 = ref - (ref @ self.Df[0]) * self.Df[0]
            self.Ef = transport(self.Df, e0 / np.linalg.norm(e0))
            # the reference x axis as a smooth function of u: a spline through the transported
            # values (linear interpolation between them would kink the frame's angular rate at
            # every grid point, which the joint timing sees as acceleration and jerk)
            self._ref = PL.CubicSpline(
                self.uf, self.Ef, axis=0, bc_type='natural'
            )
            self._spin_phase = None
            self.set_spin(spin, spin_offset)
        self._omega = None

    # ------------------------------------------------------------------ geometry
    def _polyline_departure(self, Pu, cs):
        """Max distance (m) of the position spline from the polyline through its knots."""
        worst = 0.0
        for k in range(len(cs) - 1):
            c = np.linspace(cs[k], cs[k + 1], 9)[1:-1]
            X = self._pos(c)
            a, b = Pu[k], Pu[k + 1]
            d = b - a
            t = np.clip((X - a) @ d / max(d @ d, 1e-30), 0, 1)
            worst = max(
                worst,
                float(np.linalg.norm(X - (a + t[:, None] * d), axis=1).max()),
            )
        return worst

    def s_tcp(self, u):
        """TCP arc length at u (flat across re-orientation stretches)."""
        return np.interp(np.asarray(u, float), self.u_knots, self.s_knots)

    def _pos_at(self, u):
        if self.pure_rot:
            return np.repeat(self.P_in[:1], len(u), axis=0)
        c = np.interp(self.s_tcp(u), self._sf, self._cf)
        return self._pos(c)

    def _tangent_at(self, u):
        """Unit direction of travel at u (the last one across re-orientation stretches)."""
        if self.pure_rot:
            return np.zeros((len(u), 3))
        c = np.interp(self.s_tcp(u), self._sf, self._cf)
        return _unit(self._pos(c, 1))

    def _dir_at(self, u):
        if self.has_orientation:
            return self.rot_batch(u)[:, :, 2]
        return _unit(self._dir(np.clip(u, 0, self.U)))

    def set_spin(self, spin, spin_offset=0.0):
        """Spin mode: a constant angle (rad) relative to the transported reference frame,
        'path' (TCP x axis along the direction of travel, plus spin_offset), or 'auto' (constant
        0 until set_spin_profile)."""
        if self.has_orientation:
            return
        self.spin_mode = spin
        if spin == 'path':
            E = np.empty_like(self.Ef)
            prev = self.Ef[0]
            for i in range(len(E)):
                t = self._tf[i] - (self._tf[i] @ self.Df[i]) * self.Df[i]
                if np.linalg.norm(t) < TANGENT_MIN:
                    t = prev - (prev @ self.Df[i]) * self.Df[i]
                prev = t / np.linalg.norm(t)
                E[i] = prev
            # phase of the path frame relative to the transported one, splined over u
            c = np.sum(E * self.Ef, axis=1)
            s = np.sum(E * np.cross(self.Df, self.Ef), axis=1)
            self._spin_phase = PL.CubicSpline(
                self.uf,
                np.unwrap(np.arctan2(s, c)) + spin_offset,
                bc_type='natural',
            )
            self._phi = None
        elif spin == 'auto':
            self._spin_phase = None
            self._phi = None
        else:
            self._spin_phase = None
            self._phi = float(spin)
        self._omega = None

    def set_spin_profile(self, u_nodes, phi_nodes):
        """A smooth spin profile phi(u) (natural cubic spline through the nodes, rad)."""
        if self.has_orientation:
            return
        self.spin_mode = 'auto'
        self._spin_phase = None
        self._phi = PL.CubicSpline(
            np.asarray(u_nodes, float),
            np.asarray(phi_nodes, float),
            bc_type='natural',
        )
        self._omega = None

    def set_lead_in(self, phi_start, u_end=None):
        """Start the spin at phi_start (rad; the spin the robot has at the path's first pose) and
        blend smoothly into the 'path' or constant spin by u_end (default: the second knot, the
        end of the first programmed move), as a movel to a full pose re-orients over the move.
        No effect on an 'auto' profile (set_spin_profile) or 6-axis input."""
        if self.has_orientation:
            return
        if u_end is None:
            u_end = float(self.u_knots[min(1, len(self.u_knots) - 1)])
        self._lead = (float(phi_start), max(float(u_end), 1e-9))
        self._omega = None

    def spin_at(self, u):
        """The spin angle (rad) at u, relative to the transported reference frame."""
        u = np.clip(np.asarray(u, float), 0, self.U)
        if self._spin_phase is not None:
            phi = self._spin_phase(u)
        elif self._phi is None:
            phi = np.zeros(len(u))
        elif np.isscalar(self._phi):
            phi = np.full(len(u), self._phi)
        else:
            return self._phi(u)  # an optimised profile starts where it should
        if self._lead is not None:
            phi0, u_end = self._lead
            x = np.clip(u / u_end, 0.0, 1.0)
            w = 1.0 - x * x * x * (10.0 - 15.0 * x + 6.0 * x * x)  # 1 -> 0, C2
            phi = phi + (phi0 - float(self.spin_at_nominal(0.0))) * w
        return phi

    def spin_at_nominal(self, u):
        """The spin of the mode alone (no lead-in) at u."""
        u = np.clip(np.atleast_1d(np.asarray(u, float)), 0, self.U)
        if self._spin_phase is not None:
            return self._spin_phase(u)
        if self._phi is None:
            return np.zeros(len(u))
        if np.isscalar(self._phi):
            return np.full(len(u), self._phi)
        return self._phi(u)

    def knot_at(self, u):
        """The programmed point (input index of the knot) the path is heading for at u: the knot
        at or after u (the first one for u <= 0)."""
        k = int(np.searchsorted(self.u_knots, float(u) - 1e-9, 'left'))
        return int(self.knot_index[min(max(k, 1), self.n_knots - 1)])

    def feed_scale_at(self, u):
        """The feed scale (see feed) per sample."""
        u = np.asarray(u, float)
        if self.feed is None:
            return np.ones(len(u))
        i = np.clip(
            np.searchsorted(self.u_knots, u, 'right'), 1, len(self.u_knots) - 1
        )
        return self.feed[i]

    def base_rot_batch(self, u):
        """The transported reference frames B(u) (m, 3, 3): columns x = transported e, z = d."""
        u = np.clip(np.asarray(u, float), 0, self.U)
        d = self._dir_at(u)
        e = self._ref(u)
        e = _unit(e - np.sum(e * d, axis=1)[:, None] * d)
        return np.stack([e, np.cross(d, e), d], 2)

    def rot_batch(self, u, clip=False):
        u = np.clip(np.asarray(u, float), 0, self.U)
        if self.has_orientation:
            q = self._quat(u)
            return quat_to_rot_batch(q / np.linalg.norm(q, axis=1)[:, None])
        return self.base_rot_batch(u) @ _rz(self.spin_at(u))

    def rot_with_spin(self, u, phi):
        """Rotations at u (m,) with the spin angles phi (m,), for the spin optimiser."""
        return self.base_rot_batch(u) @ _rz(np.asarray(phi, float))

    def xyz(self, u):
        return self._pos_at(np.asarray(u, float))

    def frames(self, u):
        u = np.asarray(u, float)
        return _frames(self.xyz(u), self.rot_batch(u))

    def frames_with_spin(self, u, phi):
        return _frames(
            self.xyz(np.asarray(u, float)), self.rot_with_spin(u, phi)
        )

    def u_report(self, u):
        return 1e3 * np.asarray(u, float)

    def sample_u(self, ds=0.001, dang=math.radians(0.5), nmin=20, nmax=3000):
        n = (
            max(
                nmin,
                int(math.ceil(self.U / ds)),
                int(math.ceil(self.theta / dang)),
                2 * self.n_knots,
            )
            + 1
        )
        return np.linspace(0.0, self.U, min(n, nmax))

    # ------------------------------------------------------------------ limits
    def omega(self, u):
        """Angular rate of the orientation per unit u (rad/m) at u, from the fine grid."""
        if self._omega is None:
            R = self.rot_batch(self.uf)
            w = rot_angle_batch(R[:-1], R[1:]) / np.diff(self.uf)
            self._omega = np.concatenate(
                [w[:1], np.maximum(w[:-1], w[1:]), w[-1:]]
            )
        return np.interp(
            np.clip(np.asarray(u, float), 0, self.U), self.uf, self._omega
        )

    def feed_mask(self, u):
        """Where the feed applies: on translation, not on re-orientation stretches."""
        u = np.asarray(u, float)
        if self.pure_rot:
            return np.zeros(len(u), bool)
        i = np.clip(
            np.searchsorted(self.u_knots, u, 'right') - 1,
            0,
            len(self.u_knots) - 2,
        )
        return ~self.stretch[i]

    def feed_check_mask(self, u):
        """Where the feed check applies: where the feed does (feed_mask), not on rapids."""
        m = self.feed_mask(u)
        if self.rapid is None:
            return m
        i = np.clip(
            np.searchsorted(self.u_knots, np.asarray(u, float), 'right'),
            1,
            len(self.u_knots) - 1,
        )
        return m & ~self.rapid[i]

    def speed_cap(self, u, vs, cart, rs=None):
        """Cap on du/dt: the feed vs * max_trans_vel where the path translates, and everywhere
        the rotation at most rs * max_rot_vel (rs: None -> vs)."""
        rs = vs if rs is None else rs
        u = np.asarray(u, float)
        cap = rs * cart['max_rot_vel'] / np.maximum(self.omega(u), 1e-12)
        return np.where(
            self.feed_mask(u),
            np.minimum(cap, vs * self.feed_scale_at(u) * cart['max_trans_vel']),
            np.minimum(cap, rs * cart['max_rot_vel'] * self.r_eq),
        )

    def accel_cap(self, acc, cart, ra=None, u=None):
        """Bound on d2u/dt2 (tangential): the translation within acc * max_trans_acc, the
        rotation within ra * max_rot_acc; per sample for u (n,), else the tightest over the path.
        """
        ra = acc if ra is None else ra
        uu = self.uf if u is None else np.asarray(u, float)
        a = ra * max_rot_acc(cart) / np.maximum(self.omega(uu), 1e-12)
        a = np.where(
            self.feed_mask(uu),
            np.minimum(a, acc * cart['max_trans_acc']),
            np.minimum(a, ra * max_rot_acc(cart) * self.r_eq),
        )
        return float(a.min()) if u is None else a

    def deviation(self, P, R, u):
        """Max position (m) and orientation (rad) deviation of FK poses from the path: the
        distance to the fine polyline near each pose's progress u, and the angle to the path
        orientation at u."""
        u = np.clip(np.asarray(u, float), 0, self.U)
        i0 = np.clip(np.searchsorted(self.uf, u) - 1, 0, len(self.uf) - 2)
        best = np.full(len(u), np.inf)
        for off in (-2, -1, 0, 1):
            i = np.clip(i0 + off, 0, len(self.uf) - 2)
            a, d = self.Pf[i], self.Pf[i + 1] - self.Pf[i]
            t = np.clip(
                np.sum((P - a) * d, axis=1)
                / np.maximum(np.sum(d * d, axis=1), 1e-30),
                0,
                1,
            )
            best = np.minimum(
                best, np.linalg.norm(P - (a + t[:, None] * d), axis=1)
            )
        rot = rot_angle_batch(R, self.rot_batch(u))
        return float(best.max()), float(rot.max())
