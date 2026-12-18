"""tormach_planner: sequences with blends.

plan_sequence(items, chain, q0, vlim, alim, cart, opts) -> dict (same shape as single.plan_single,
plus per-item and per-corner records) or raises PlanError.

A sequence becomes, per run of blended items ("group", separated by exact stops), ONE path in a
monotonic progress parameter u and ONE time-optimal speed profile (run_gcode core: topp + S-curve
retime + windowed retries until the controller's quintic interpolation is within 95 % of the joint
limits).

Pieces of a group, in u:
  seg     the part of a programmed move outside the blend spheres (movel line / movec arc in the TCP,
          exact geometry from paths.py; movej: straight line in joint space)
  cblend  corner between two Cartesian moves: quintic Bezier in TCP position (run_gcode blend shape,
          plus curvature matching so it is G2 also against arcs), orientation as a quintic Hermite of
          the rotation vector matching the neighbours' angular rate; inside the blend sphere
  jblend  corner with a movej on either side: quintic Hermite in joint space (own parameter, equal
          TCP end tangents) with a progress map u(tau) so q, dq/du, d2q/du2 match both neighbours;
          checked (FK) to stay inside the blend sphere

Units of u: metres of TCP path on Cartesian pieces (blends: Bezier arc length), r_eq x angle on pure
rotations (as paths.py), R_J x (leading joint angle) on movej pieces.
"""

import math
import time
from dataclasses import dataclass

import numpy as np
import PyKDL as kdl
from scipy.interpolate import CubicSpline

from ..gcode import blending as bl
from ..gcode import planner as PL
from . import feed as FD
from .paths import CircPath, LinePath, max_rot_acc, rot_angle_batch
from .single import (
    BRANCH_START_FRACTION,
    LIMIT_ROUNDS,
    LIMIT_TOL_RAD,
    MAX_EXTRA_SAMPLES,
    REFINE_PASSES,
    RETRY,
    TOPP_MARGIN,
    PlanError,
    _ik_samples,
    branch_change_text,
    check_joint_target,
    limit_error,
    limit_excess,
    limit_intervals,
)

R_J = 0.5  # m per rad of the leading joint: progress metric of movej pieces
DS = 0.001  # path sample spacing (m), as paths.sample_u
DANG = math.radians(0.5)  # orientation sample spacing
JOINT_H = (
    R_J * 0.005
)  # movej sample spacing in u (0.005 rad of the leading joint)
MIN_BLEND_M = (
    1e-4  # an effective radius below this: exact stop instead (warning)
)
COARSE_DS, COARSE_DANG = 0.01, math.radians(
    5.0
)  # per-item IK pass (end configurations only)
BIG = 1e9
SPEED_TOL = 1.005  # TCP speed over its cap allowed after the smoothing
JOINT_TOL_RAD = (
    5e-7  # joint error allowed between samples on movej pieces (_refine_joint)
)

# Why a blend became a stop, for the operator (the technical reason stays in the corner record).
STOP_REVERSES = 'the path reverses direction'
STOP_TOO_SHORT = 'the move is too short'
STOP_NEXT_NO_LENGTH = 'the next move has no length'
STOP_NO_LENGTH = 'this move has no length'
STOP_BLEND_TOO_WIDE = 'the blend curve does not fit within the blend radius'
STOP_JOINT_LIMIT = 'the blend would cross a joint limit'
STOP_SINGULARITY = 'the blend passes too close to a singularity'
STOP_UNREACHABLE = 'the robot cannot reach the blend path'


def blend_stop_text(why):
    """Operator text for a blend that is turned into a stop; why: a short plain phrase (a STOP_*
    phrase, or why a blended run ends there)."""
    return f"the blend can't be used here ({why}), so the robot stops at this point."


@dataclass
class SeqItem:
    kind: str  # 'line' (movel) | 'circ' (movec) | 'joint' (movej)
    target: object  # kdl.Frame of the TCP (line/circ; joint: a frame is solved by IK), or joint values
    interim: object = None  # circ: interim point xyz (m)
    vel: float = (
        1.0  # velocity scale: feed = vel x max_trans_vel (Cartesian), vel x joint limits (joint)
    )
    acc: float = 1.0  # acceleration scale
    blend: float = (
        0.0  # blend radius (m) at the END of this item; 0 = exact stop
    )
    # Cartesian items: scale of the joint velocity / acceleration limits and of the rotation
    # limits (None: vel / acc; 1.0 for an absolute feed, see single.plan_single)
    jvel: float = None
    jacc: float = None

    def joint_scales(self):
        if self.kind == 'joint':
            return self.vel, self.acc
        return (
            self.vel if self.jvel is None else self.jvel,
            self.acc if self.jacc is None else self.jacc,
        )


def _as_item(x):
    return x if isinstance(x, SeqItem) else SeqItem(*x)


# ------------------------------------------------------------------ rotation helpers
def _rotvec(R):
    ang, ax = R.GetRotAngle()
    return ang * np.array([ax[0], ax[1], ax[2]])


def _exp(v):
    th = float(np.linalg.norm(v))
    if th < 1e-15:
        return kdl.Rotation.Identity()
    return kdl.Rotation.Rot(kdl.Vector(*(v / th)), th)


def _exp_batch(V):
    """_exp for rows of rotation vectors: (m, 3) -> (m, 3, 3) (Rodrigues)."""
    V = np.atleast_2d(np.asarray(V, dtype=float))
    th = np.linalg.norm(V, axis=1)
    a = V / np.where(th < 1e-15, 1.0, th)[:, None]
    K = np.zeros((len(V), 3, 3))
    K[:, 0, 1], K[:, 0, 2], K[:, 1, 2] = -a[:, 2], a[:, 1], -a[:, 0]
    K[:, 1, 0], K[:, 2, 0], K[:, 2, 1] = a[:, 2], -a[:, 1], a[:, 0]
    s, c = np.sin(th)[:, None, None], np.cos(th)[:, None, None]
    return np.eye(3) + s * K + (1 - c) * (K @ K)


def _skew(v):
    return np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]])


def _jr(phi):
    """Right Jacobian of SO(3): body angular velocity of exp(phi(t)) = _jr(phi) @ phi'."""
    th, K = float(np.linalg.norm(phi)), _skew(phi)
    if th < 1e-6:
        return np.eye(3) - 0.5 * K + K @ K / 6.0
    return (
        np.eye(3)
        - (1 - math.cos(th)) / th**2 * K
        + (th - math.sin(th)) / th**3 * K @ K
    )


def _rot_angle(Ra, Rb):
    return (Ra.Inverse() * Rb).GetRotAngle()[0]


def _rot_rates(R, u):
    """Angular rates per unit u at the samples (m,) of rotations R (m, 3, 3) along u: |omega| (the
    larger of the two adjacent intervals), omega (m, 3; body frame, the mean of the adjacent
    intervals) and d omega / du (m, 3; central differences of the interval rates).
    """
    M = np.swapaxes(R[:-1], 1, 2) @ R[1:]
    w = 0.5 * np.stack(
        [
            M[:, 2, 1] - M[:, 1, 2],
            M[:, 0, 2] - M[:, 2, 0],
            M[:, 1, 0] - M[:, 0, 1],
        ],
        1,
    )
    sin = np.linalg.norm(w, axis=1)
    ang = np.arctan2(sin, 0.5 * (np.trace(M, axis1=1, axis2=2) - 1))
    du = np.diff(u)
    om = (
        w * (ang / np.where(sin > 1e-15, sin, 1.0) + (sin <= 1e-15))[:, None]
    ) / du[:, None]
    n = np.linalg.norm(om, axis=1)
    rate = np.maximum(np.concatenate([[n[0]], n]), np.concatenate([n, [n[-1]]]))
    W = np.concatenate([om[:1], 0.5 * (om[:-1] + om[1:]), om[-1:]])
    d = np.diff(om, axis=0) / (0.5 * (du[:-1] + du[1:]))[:, None]
    return rate, W, np.concatenate([d[:1], d, d[-1:]])


def _hermite5(p0, v0, a0, p1, v1, a1, L, x):
    """Quintic Hermite on [0, L] (position, first and second derivative at both ends), at x (m,)."""
    t = (np.asarray(x, float) / L)[:, None]
    t2, t3, t4, t5 = t * t, t**3, t**4, t**5
    h0 = 1 - 10 * t3 + 15 * t4 - 6 * t5
    h1 = t - 6 * t3 + 8 * t4 - 3 * t5
    h2 = 0.5 * t2 - 1.5 * t3 + 1.5 * t4 - 0.5 * t5
    h3 = 0.5 * t3 - t4 + 0.5 * t5
    h4 = -4 * t3 + 7 * t4 - 3 * t5
    h5 = 10 * t3 - 15 * t4 + 6 * t5
    return (
        h0 * p0
        + h1 * v0 * L
        + h2 * a0 * L * L
        + h3 * a1 * L * L
        + h4 * v1 * L
        + h5 * p1
    )


def _smooth(t):
    t = np.clip(t, 0.0, 1.0)
    return t**3 * (10 - 15 * t + 6 * t * t)


# ------------------------------------------------------------------ item geometry
def _geom(path, u):
    """Position, unit tangent and curvature vector (d2x/du2) of a Cartesian path at u."""
    if isinstance(path, CircPath):
        a = u / path.r
        e = math.cos(a) * path.e1 + math.sin(a) * path.e2
        return (
            path.c + path.r * e,
            -math.sin(a) * path.e1 + math.cos(a) * path.e2,
            -e / path.r,
        )
    d = (path.p1 - path.p0) / path.L
    return path.p0 + (u / path.U) * (path.p1 - path.p0), d, np.zeros(3)


def _body_rate(path):
    """Body angular velocity per unit u of a slerped path (constant along it)."""
    R0, R1 = path.frames(np.array([0.0, path.U]))
    return _rotvec(R0.M.Inverse() * R1.M) / path.U


def _pos_dev(path, P):
    if isinstance(path, CircPath):
        off = (P - path.c) @ path.n
        inpl = P - path.c - np.outer(off, path.n)
        return np.hypot(np.linalg.norm(inpl, axis=1) - path.r, off)
    if path.pure_rot:
        return np.linalg.norm(P - path.p0, axis=1)
    d = path.p1 - path.p0
    t = np.clip((P - path.p0) @ d / path.L**2, 0, 1)
    return np.linalg.norm(P - (path.p0 + t[:, None] * d), axis=1)


def _cart_trim(path, P, r, at_end):
    """Path length from the corner P (path end if at_end, else start) to where the path leaves the
    sphere of radius r around P (chord = r). Lines: r; arcs: by bisection (chord is monotonic up to
    half the arc, which the clamp guarantees)."""
    if not isinstance(path, CircPath):
        return r

    def dist(s):
        x = path.xyz(np.array([path.U - s if at_end else s]))[0]
        return float(np.linalg.norm(x - P))

    lo, hi = 0.0, 0.5 * path.U
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        lo, hi = (mid, hi) if dist(mid) < r else (lo, mid)
    return 0.5 * (lo + hi)


class JointSeg:
    """movej: straight line in joint space, u in [0, U], U = R_J x leading joint travel."""

    kind = 'joint'

    def __init__(self, q0, q1):
        self.q0, self.q1 = np.asarray(q0, float), np.asarray(q1, float)
        self.d = self.q1 - self.q0
        self.span = float(np.max(np.abs(self.d)))
        self.U = R_J * self.span

    def q(self, u):
        return self.q0 + (np.asarray(u, float) / self.U)[:, None] * self.d

    def dq(self):
        return self.d / self.U


class CartBlend:
    """Corner between two Cartesian moves, inside the sphere of radius r around P."""

    kind = 'cblend'

    def __init__(self, pin, pout, P, r):
        self.P, self.r = np.asarray(P, float), r
        self.trim_in = _cart_trim(pin, self.P, r, True)
        self.trim_out = _cart_trim(pout, self.P, r, False)
        uA, uB = pin.U - self.trim_in, self.trim_out
        A, ta, ka = _geom(pin, uA)
        B, tb, kb = _geom(pout, uB)
        self.angle_deg = bl.turn_deg(ta, tb)
        a = (
            float(np.interp(self.angle_deg, *bl._LAMBDA))
            * 0.5
            * (self.trim_in + self.trim_out)
        )
        tau = np.linspace(0.0, 1.0, 2001)
        for _ in range(40):
            # run_gcode's quintic blend (bl.blend_controls) with the inner control points moved so
            # that the curvature at the ends equals the neighbour's (0 on lines, 1/R on arcs): G2
            C = np.array(
                [
                    A,
                    A + a * ta,
                    A + 2 * a * ta + 1.25 * a * a * ka,
                    B - 2 * a * tb + 1.25 * a * a * kb,
                    B - a * tb,
                    B,
                ]
            )
            X = bl.bezier(C, tau)
            if np.max(np.linalg.norm(X - self.P, axis=1)) <= r * (1 + 1e-9):
                break
            a *= 0.9
        else:
            raise PlanError('blend', 'blend curve does not fit in its sphere')
        self.C, self.a = C, a
        self._tau = tau
        self._ell = bl._cum(X)
        self.U = float(self._ell[-1])
        self.kappa_max = float(np.max(bl.bezier_curvature(C, tau)))
        self.max_dist = float(np.max(np.linalg.norm(X - self.P, axis=1)))
        # orientation: R(tau) = RA exp(phi(tau)), phi quintic Hermite in tau; end rates match the
        # neighbours' constant body rates (|B'| = 5a at both ends), zero angular acceleration
        fA, fB = pin.frames(np.array([uA]))[0], pout.frames(np.array([uB]))[0]
        self.RA = fA.M
        phi1 = _rotvec(fA.M.Inverse() * fB.M)
        dA = _body_rate(pin) * 5 * a if not pin.pure_rot else np.zeros(3)
        dB = np.linalg.solve(_jr(phi1), _body_rate(pout) * 5 * a)
        z = np.zeros(3)
        self._phi = (z, dA, z, phi1, dB, z)

    def _tau_of(self, u):
        return np.interp(np.asarray(u, float), self._ell, self._tau)

    def xyz(self, u):
        return bl.bezier(self.C, self._tau_of(u))

    def frames(self, u):
        tau = self._tau_of(u)
        X = bl.bezier(self.C, tau)
        PH = _hermite5(*self._phi, 1.0, tau)
        return [
            kdl.Frame(self.RA * _exp(ph), kdl.Vector(*x))
            for x, ph in zip(X, PH)
        ]

    def rot_batch(self, u):
        """The rotations of frames(u) as (m, 3, 3) matrices."""
        PH = _hermite5(*self._phi, 1.0, self._tau_of(u))
        RA = np.array([[self.RA[r, c] for c in range(3)] for r in range(3)])
        return RA @ _exp_batch(PH)


class JointBlend:
    """Corner with a movej on at least one side: quintic Hermite in joint space, q(tau) on tau in
    [0, 1], with its own progress map u(tau) on [0, U].

    The neighbours' progress units differ a lot in TCP terms (|dx/du| = 1 on Cartesian pieces,
    often 0.1 or less on a movej, where u = R_J x leading joint angle). A Hermite directly in u
    (end derivatives dq/du) then has TCP end tangents in that same ratio and bulges out of the
    sphere whatever the radius. Instead, the end tangents in tau are dq/du x lam, with lam_a, lam_b
    chosen so that the TCP tangent |dx/dtau| is the same at both ends; u(tau) has du/dtau = lam and
    d2u/dtau2 = 0 at the ends (u' = lam_a + (lam_b - lam_a) smoothstep(tau), monotonic), so q, dq/du
    and d2q/du2 still equal the neighbours' at both junctions (C2 in u)."""

    kind = 'jblend'

    def __init__(
        self, qa, da, dda, qb, db, ddb, lam_a, lam_b, P, r, trim_in, trim_out
    ):
        self._h = (
            qa,
            da,
            dda,
            qb,
            db,
            ddb,
        )  # neighbours' q, dq/du, d2q/du2 at the junctions
        self._ht = (
            qa,
            da * lam_a,
            dda * lam_a**2,
            qb,
            db * lam_b,
            ddb * lam_b**2,
        )  # same in tau
        self.lam = (float(lam_a), float(lam_b))
        self.U, self.P, self.r = 0.5 * (lam_a + lam_b), np.asarray(P, float), r
        self.trim_in, self.trim_out = trim_in, trim_out

    def u_of_tau(self, tau):
        la, lb = self.lam
        tau = np.asarray(tau, float)
        return la * tau + (lb - la) * (tau**3 - 0.5 * tau**4)

    def tau_of(self, u):
        """Inverse of u_of_tau (Newton; u is convex or concave in tau, du/dtau >= min(lam) > 0)."""
        la, lb = self.lam
        u = np.clip(np.asarray(u, float), 0.0, self.U)
        tau = u / self.U
        for _ in range(60):
            f = self.u_of_tau(tau) - u
            tau = np.clip(
                tau - f / (la + (lb - la) * tau * tau * (3 - 2 * tau)), 0.0, 1.0
            )
            if np.max(np.abs(f), initial=0.0) < 1e-15 * max(1.0, self.U):
                break
        return tau

    def q(self, u):
        return self.q_tau(self.tau_of(u))

    def q_tau(self, tau):
        return _hermite5(*self._ht, 1.0, tau)


def _time_group(
    Q, u, xyz, cap0, jsv, jsa, a_cart, g, vlim, alim, opts, a_tan=None, rot=None
):
    """plan_single's retry loop with per-sample limits (identical to it for one Cartesian move).
    a_cart: Cartesian acceleration (normal; and tangential unless a_tan is given); rot: topp's
    angular acceleration bound."""
    n = len(u)
    jlim = opts.jerk_factor * alim / max(opts.jerk_window, PL.MIN_JERK_WINDOW)
    vsc, asc = np.ones(n), np.ones(n)
    info = {}
    for it in range(RETRY):
        jm = TOPP_MARGIN * (float(vsc.min()) if it >= 4 else 1.0)
        sdot, lbl, kappa = PL.topp(
            Q,
            u,
            xyz,
            cap0 * vsc,
            vlim * jsv[:, None] * jm,
            (alim * TOPP_MARGIN) * (jsa * asc)[:, None],
            a_cart * asc,
            1.0,
            g,
            smooth_arc=True,
            a_tan=None if a_tan is None else a_tan * asc,
            rot=rot,
            info=info,
        )
        tt, qs, qd, qdd, ss = PL.retime(Q, sdot, u, opts)
        rv, ra, rj = PL.interpolated_ratios(tt, qs, qd, qdd, vlim, alim, jlim)
        # TCP speed against its cap (feed, rotation, blend mix) after the smoothing, which spreads
        # a fast stretch into a slower one after it (a feed drop at a blend): retry slower there
        X = np.stack([np.interp(ss, u, xyz[:, j]) for j in range(3)], 1)
        v_tcp = np.linalg.norm(np.diff(X, axis=0), axis=1) / np.diff(tt)
        v_cap = np.interp(ss, u, cap0 * g)
        rs = v_tcp / np.minimum(v_cap[:-1], v_cap[1:])
        if (
            max(rv.max(), ra.max()) <= 0.95
            and (rj.max() <= 1.0 or it >= 10)
            and (rs.max() <= SPEED_TOL or it >= 10)
        ):
            break
        for r, sc, lim, expo in (
            (rv, vsc, 0.95, 1.0),
            (ra, asc, 0.95, 1.0),
            (rj, vsc, 1.0, 1 / 3),
            (rs, vsc, SPEED_TOL, 1.0),
        ):
            bad = np.where(r > lim)[0]
            if not len(bad):
                continue
            fct = max(0.5, min(0.9, (0.98 * lim / r.max()) ** expo))
            lo = np.interp(tt[bad] - PL.RETRY_WINDOW_S, tt, ss)
            hi = np.interp(tt[bad + 1] + PL.RETRY_WINDOW_S, tt, ss)
            cover = np.zeros(n + 1)
            np.add.at(cover, np.searchsorted(u, lo, 'left'), 1)
            np.add.at(cover, np.searchsorted(u, hi, 'right'), -1)
            sc[np.cumsum(cover)[:n] > 0] *= fct
    else:
        raise PlanError(
            'limits',
            'cannot follow the path within the joint limits',
            worst=float(max(rv.max(), ra.max())),
        )
    return dict(
        tt=tt,
        qs=qs,
        qd=qd,
        qdd=qdd,
        ss=ss,
        ratios=(rv, ra, rj),
        iters=it,
        lbl=lbl,
        vsc=float(vsc.min()),
        asc=float(asc.min()),
        info=info,
    )


class _Grid:
    """Adapter: _ik_samples(path) on a given u grid and frames function."""

    def __init__(self, grid, frames):
        self._g, self.frames = np.asarray(grid, float), frames

    def sample_u(self):
        return self._g


def _coarse_grid(path):
    n = max(
        4,
        int(math.ceil(path.L / COARSE_DS)),
        int(math.ceil(path.theta / COARSE_DANG)),
    )
    if isinstance(path, CircPath):
        n = max(n, int(math.ceil(path.phi / math.radians(10.0))))
    return np.linspace(0.0, path.U, n + 1)


def _seg_hmax(path, ds):
    h = ds
    if path.theta > 1e-9:
        h = min(h, path.U * DANG / path.theta)
    if isinstance(path, CircPath):
        h = min(h, path.r * math.radians(1.0))
    return h


# ------------------------------------------------------------------ the planner
def plan_sequence(
    items, chain, q0, vlim, alim, cart, opts, ds=DS, max_step=0.05
):
    """items: SeqItem or tuples (kind, target, interim, vel, acc, blend). chain: Chain or ToolChain
    (targets are then TCP frames). q0: start joints (at rest). Returns dict: t, q, qd, qdd, u, s_tcp,
    duration, ratios, pos_dev_m, rot_dev_rad, blend_dist_ratio, items [...], corners [...],
    warnings [...], timing."""
    t_start = time.perf_counter()
    items = [_as_item(x) for x in items]
    if not items:
        raise PlanError('empty', 'empty sequence')
    vlim, alim = np.asarray(vlim, float), np.asarray(alim, float)
    warnings = []

    # 1. each item's own geometry from the previous programmed end (not the blended path);
    #    coarse continuous IK along Cartesian items gives their end configuration
    geo, q_prev, f_prev = (
        [],
        np.asarray(q0, float),
        chain.fk(np.asarray(q0, float)),
    )
    for k, it in enumerate(items):
        try:
            if it.kind == 'joint':
                if isinstance(it.target, kdl.Frame):
                    qt = np.asarray(chain.ik(it.target, q_prev, max_step=10.0))
                else:
                    qt = np.asarray(it.target, float)
                check_joint_target(qt, chain)
                seg = JointSeg(q_prev, qt)
                if seg.span < 1e-9:
                    raise PlanError(
                        'empty', 'target equals the start of the move'
                    )
                geo.append(
                    dict(kind='joint', seg=seg, U=seg.U, q0=q_prev, q1=qt)
                )
                q_prev, f_prev = qt, chain.fk(qt)
            elif it.kind in ('line', 'circ'):
                path = (
                    LinePath(f_prev, it.target, cart)
                    if it.kind == 'line'
                    else CircPath(f_prev, it.interim, it.target, cart)
                )
                if path.U < 1e-9:
                    raise PlanError(
                        'empty', 'target equals the start of the move'
                    )
                us, Qs = _ik_samples(
                    _Grid(_coarse_grid(path), path.frames),
                    chain,
                    q_prev,
                    max_step,
                    refine=False,  # only the end configuration is used
                )
                geo.append(
                    dict(
                        kind=it.kind,
                        path=path,
                        U=path.U,
                        q0=q_prev,
                        q1=Qs[-1],
                        us=us,
                        Qs=Qs,
                    )
                )
                q_prev, f_prev = Qs[-1], it.target
            else:
                raise PlanError('item', f'unknown item kind {it.kind!r}')
        except PlanError as e:
            e.info['item'] = k
            e.args = (f'item {k} ({it.kind}): {e}',)
            raise
        except ValueError as e:  # invalid circle
            raise PlanError(
                'geometry', f'item {k} ({it.kind}): {e}', item=k
            ) from e

    # 2. corners: stop or blend, clamp
    def tcp(q):
        return np.array(list(chain.fk(q).p))

    def half_dist(k, at_end):
        """TCP distance from item k's start/end corner to its midpoint (the clamp)."""
        gk = geo[k]
        P = tcp(gk['q1'] if at_end else gk['q0'])
        if gk['kind'] == 'joint':
            m = tcp(gk['seg'].q(np.array([0.5 * gk['U']]))[0])
        else:
            m = gk['path'].xyz(np.array([0.5 * gk['U']]))[0]
            P = gk['path'].p1 if at_end else gk['path'].p0
        return float(np.linalg.norm(m - P))

    corners = []
    for k in range(len(items) - 1):
        r = float(items[k].blend)
        c = dict(
            item=k,
            r_req=r,
            rule='stop',
            r_eff=0.0,
            clamped=False,
            blend=None,
            reason='',
            why='',
        )
        corners.append(c)
        if r <= 0:
            c['reason'] = 'radius 0'
            continue
        A, B = geo[k], geo[k + 1]
        rot = [x['kind'] != 'joint' and x['path'].pure_rot for x in (A, B)]
        if any(rot):
            c['reason'] = 'pure rotation next to the corner'
            c['why'] = STOP_NO_LENGTH if rot[0] else STOP_NEXT_NO_LENGTH
            warnings.append(f'item {k}: {blend_stop_text(c["why"])}')
            continue
        if A['kind'] != 'joint' and B['kind'] != 'joint':
            ang = bl.turn_deg(
                _geom(A['path'], A['U'])[1], _geom(B['path'], 0.0)[1]
            )
            if ang > bl.REVERSAL_DEG:
                c['reason'] = f'reversal ({ang:.0f} deg)'
                c['why'] = STOP_REVERSES
                warnings.append(f'item {k}: {blend_stop_text(c["why"])}')
                continue
        rmax = min(half_dist(k, True), half_dist(k + 1, False))
        r_eff = min(r, rmax)
        clamp_warning = None
        if r_eff < r:
            c['clamped'] = True
            # a clamp too small to show in the printed radius is not worth a warning; a clamped
            # corner that still becomes a stop gets the stop warning only
            was, now = f'{1e3 * r:.1f} mm', f'{1e3 * r_eff:.1f} mm'
            if was != now:
                clamp_warning = (
                    f'item {k}: blend radius reduced from {was} to {now} '
                    '(it can be at most half of the shorter neighboring move).'
                )
        why = ''
        try:
            blend, r_eff, c['reason'], why = _make_blend(
                chain, A, B, r_eff, max_step
            )
        except PlanError as e:  # the blend curve does not fit in its sphere
            blend, c['reason'], why = None, str(e), STOP_BLEND_TOO_WIDE
        except RuntimeError as e:  # IK at a blend junction
            blend, c['reason'], why = None, str(e), STOP_UNREACHABLE
        if blend is None or r_eff < MIN_BLEND_M:
            c['reason'] = (
                c['reason']
                or f'effective radius {1e3 * r_eff:.3f} mm too small'
            )
            c['why'] = why or STOP_TOO_SHORT
            warnings.append(f'item {k}: {blend_stop_text(c["why"])}')
            continue
        if clamp_warning:
            warnings.append(clamp_warning)
        c.update(rule='blend', r_eff=r_eff, blend=blend, kind=blend.kind)
    if items[-1].blend > 0:
        warnings.append(
            f'item {len(items) - 1}: blend on the last item ignored (end of sequence = stop)'
        )

    # 3. groups of items joined by blends; one path in u and one speed profile per group
    groups, g = [], [0]
    for k, c in enumerate(corners):
        if c['rule'] == 'stop':
            groups.append(g)
            g = []
        g.append(k + 1)
    groups.append(g)

    T, Qo, QDo, QDDo, Uo, So = [], [], [], [], [], []
    item_rec = [dict(kind=it.kind) for it in items]
    t0 = u_off = s_off = 0.0
    q_last = np.asarray(q0, float)
    worst = dict(pos=0.0, rot=0.0, blend=0.0, rv=0.0, ra=0.0, rj=0.0)
    iters, scales, t_ik = [], [], 0.0
    feed_drops = [None] * len(items)
    for gi, g in enumerate(groups):
        t_g = time.perf_counter()
        pcs = _group_pieces(g, items, geo, corners, ds)
        Q, u, xyz, attrs, plist = _sample_group(
            pcs, items, geo, chain, q_last, cart, opts, max_step, ds
        )
        Q, u, xyz, attrs = _refine_joint(
            Q, u, xyz, attrs, plist, chain, [MAX_EXTRA_SAMPLES]
        )
        t_ik += time.perf_counter() - t_g
        # the IK changed branch within a step (a move starting at a singularity): a warning, once
        # per item
        for p in plist:
            if 'branch' in p and not any(
                w.startswith(f'item {p["item"]}: the move ') for w in warnings
            ):
                warnings.append(
                    f'item {p["item"]}: {branch_change_text(chain, *p["branch"])}'
                )

        def in_group(e):
            e.info['items'] = list(g)
            e.args = (f'items {g[0]}-{g[-1]}: {e}',)
            return e

        # the joint spline between the samples can pass a joint position limit where the samples
        # do not (J4/J6 swinging near the wrist singularity): refine there, or fail
        for _ in range(LIMIT_ROUNDS):
            cap0, jsv, jsa, a_cart, a_tan, gg, W, dW, a_rot, fd, cw, on = attrs
            try:
                r = _time_group(
                    Q,
                    u,
                    xyz,
                    cap0,
                    jsv,
                    jsa,
                    a_cart,
                    gg,
                    vlim,
                    alim,
                    opts,
                    a_tan,
                    (W, dW, a_rot),
                )
                ex, jx = limit_excess(
                    r['tt'],
                    r['qs'],
                    r['qd'],
                    r['qdd'],
                    chain.lower,
                    chain.upper,
                )
                bad = np.where(ex > LIMIT_TOL_RAD)[0]
                if not len(bad):
                    break
                j = int(jx[bad[np.argmax(ex[bad])]])
                Q, u, xyz, attrs = _split_for_limits(
                    Q, u, xyz, attrs, plist, chain, r['ss'], bad, j, max_step
                )
            except PlanError as e:
                raise in_group(e)
        else:
            raise in_group(limit_error(chain, j))
        tt, qs, ss = r['tt'], r['qs'], r['ss']
        rv, ra, rj = r['ratios']
        worst.update(
            rv=max(worst['rv'], rv.max()),
            ra=max(worst['ra'], ra.max()),
            rj=max(worst['rj'], rj.max()),
        )
        iters.append(r['iters'])
        scales.append((r['vsc'], r['asc']))
        dev = _verify(chain, tt, qs, ss, plist)
        # the feed: where the planned speed drops below it, by item (a blend: the item it ends);
        # the reference that translation alone reaches runs as planned (du/dt) where there is no
        # feed (movej pieces, pure rotations)
        P = chain.fk_xyz(qs)
        sdot_plan = np.interp(
            u,
            0.5 * (ss[:-1] + ss[1:]),
            np.diff(ss) / np.maximum(np.diff(tt), 1e-12),
        )
        cap_ref = np.where(
            np.isfinite(fd),
            np.where(cw == FD.CAP_CORNER, cap0, fd),
            np.maximum(sdot_plan, 1e-3 * sdot_plan.max()),
        )
        spans = [_item_span(plist, k, g) for k in g]
        for d in FD.drops(
            tt,
            P,
            ss,
            u,
            fd,
            gg,
            r['info']['xmax'],
            r['info']['xmax_lbl'],
            cw,
            on,
            v_ref=FD.reference(
                u, xyz, cap_ref, a_cart, gg, opts, smooth_arc=True
            ),
            spans=spans,
            rot_acc=a_tan < a_cart * (1 - 1e-9),
        ):
            k = next(
                (
                    p['item']
                    for p in plist
                    if p['u0'] - 1e-12 <= d['u'] <= p['u1'] + 1e-12
                ),
                g[-1],
            )
            old = feed_drops[k]
            if (
                old is None
                or d['speed'] / d['feed'] < old['speed'] / old['feed']
            ):
                feed_drops[k] = {
                    x: d[x]
                    for x in ('speed', 'feed', 'cause', 'peak')
                    if x in d
                }
        worst.update(
            pos=max(worst['pos'], dev['pos']),
            rot=max(worst['rot'], dev['rot']),
            blend=max(worst['blend'], dev['blend']),
        )
        # s_tcp: translational TCP distance (cumulative chord of the path samples)
        s_tab = np.concatenate(
            [[0.0], np.cumsum(np.linalg.norm(np.diff(xyz, axis=0), axis=1))]
        )
        s_t = np.interp(ss, u, s_tab)
        ss_up = ss + np.arange(len(ss)) * 1e-15

        def t_of(x):
            if x >= u[-1]:
                return float(t0 + tt[-1])
            return float(t0 + np.interp(x, ss_up, tt)) if x > 0 else float(t0)

        for p in plist:
            if p['kind'] in ('cblend', 'jblend'):
                c = corners[p['corner']]
                c.update(
                    u0=u_off + p['u0'],
                    u1=u_off + p['u1'],
                    t0=t_of(p['u0']),
                    t1=t_of(p['u1']),
                )
        for k, (ua, ub) in zip(g, spans):
            item_rec[k].update(
                u0=u_off + ua,
                u1=u_off + ub,
                t0=t_of(ua),
                t1=t_of(ub),
                stop_after=(k == g[-1]),
            )
        k0 = 1 if T else 0
        T.append(tt[k0:] + t0)
        Qo.append(qs[k0:])
        QDo.append(r['qd'][k0:])
        QDDo.append(r['qdd'][k0:])
        Uo.append(ss[k0:] + u_off)
        So.append(s_t[k0:] + s_off)
        t0 += tt[-1]
        u_off += u[-1]
        s_off += s_tab[-1]
        q_last = qs[-1]
    t_all = np.concatenate(T)
    q_all = np.concatenate(Qo)
    qd_all, qdd_all = np.concatenate(QDo), np.concatenate(QDDo)
    # TCP speed from FK of the output samples
    P = chain.fk_xyz(q_all)
    v_tcp = np.linalg.norm(np.diff(P, axis=0), axis=1) / np.maximum(
        np.diff(t_all), 1e-12
    )
    return dict(
        t=t_all,
        q=q_all,
        qd=qd_all,
        qdd=qdd_all,
        u=np.concatenate(Uo),
        u_report=1e3 * np.concatenate(Uo),
        s_tcp=np.concatenate(So),
        duration=float(t_all[-1]),
        iters=iters,
        n_groups=len(groups),
        ratios=(float(worst['rv']), float(worst['ra']), float(worst['rj'])),
        pos_dev_m=float(worst['pos']),
        rot_dev_rad=float(worst['rot']),
        blend_dist_ratio=float(worst['blend']),
        tcp_speed_max=float(v_tcp.max()),
        speed_scale_min=float(min(s[0] for s in scales)),
        accel_scale_min=float(min(s[1] for s in scales)),
        items=item_rec,
        corners=[{k: v for k, v in c.items() if k != 'blend'} for c in corners],
        warnings=warnings,
        feed_drops=feed_drops,
        t_ik=t_ik,
        t_total=time.perf_counter() - t_start,
        end_err_rad=float(np.max(np.abs(q_all[-1] - q_prev))),
    )


def _item_span(plist, k, g):
    """Item k's part of its group's path (group-local u0, u1; g: the group's items): its segment
    and half of each adjacent blend."""
    ps = [p for p in plist if p['item'] == k]
    ua = (
        ps[0]['u0']
        if ps[0]['kind'] == 'seg'
        else 0.5 * (ps[0]['u0'] + ps[0]['u1'])
    )
    ub = ps[-1]['u1']
    nxt = [p for p in plist if p['kind'] != 'seg' and p['corner'] == k]
    if nxt:
        ub = 0.5 * (nxt[0]['u0'] + nxt[0]['u1'])
    if k != g[0]:
        prv = [p for p in plist if p['kind'] != 'seg' and p['corner'] == k - 1][
            0
        ]
        ua = 0.5 * (prv['u0'] + prv['u1'])
    return ua, ub


def _deriv_cart(chain, gk, u, h):
    """q, dq/du, d2q/du2 of a Cartesian item at u (IK, central differences)."""
    path = gk['path']
    seed = np.array(
        [
            np.interp(u, gk['us'], gk['Qs'][:, j])
            for j in range(gk['Qs'].shape[1])
        ]
    )
    q = np.asarray(chain.ik(path.frames(np.array([u]))[0], seed, max_step=0.2))
    qp = np.asarray(
        chain.ik(path.frames(np.array([u + h]))[0], q, max_step=0.05)
    )
    qm = np.asarray(
        chain.ik(path.frames(np.array([u - h]))[0], q, max_step=0.05)
    )
    return q, (qp - qm) / (2 * h), (qp - 2 * q + qm) / (h * h)


def _make_blend(
    chain, A, B, r, max_step, tries=8, shrink=(1.0, 0.8, 0.64, 0.5)
):
    """Blend object for the corner between item geometries A and B with radius r (shrunk until it
    passes its checks). Returns (blend, r_eff, reason, why): blend None if no radius down to
    MIN_BLEND_M passes; reason then says why the last radius tried (r_eff) failed, and why says it
    for the operator (a STOP_* phrase)."""
    if A['kind'] != 'joint' and B['kind'] != 'joint':
        return CartBlend(A['path'], B['path'], A['path'].p1, r), r, '', ''
    P = np.array(list(chain.fk(A['q1']).p))

    def joint_trim(seg, at_end, rr):
        """u distance from the corner along a movej to where the TCP leaves the sphere."""

        def dist(s):
            q = seg.q(np.array([seg.U - s if at_end else s]))[0]
            return float(np.linalg.norm(np.array(list(chain.fk(q).p)) - P))

        ss = np.linspace(0.0, 0.5 * seg.U, 65)
        prev = 0.0
        for s in ss[1:]:
            if dist(s) >= rr:
                lo, hi = prev, s
                for _ in range(40):
                    mid = 0.5 * (lo + hi)
                    lo, hi = (mid, hi) if dist(mid) < rr else (lo, mid)
                return 0.5 * (lo + hi)
            prev = s
        return 0.5 * seg.U

    def tcp_rate(q, dq):
        """|dx/du| at q along dq/du (central difference)."""
        h = 1e-6 / max(float(np.max(np.abs(dq))), 1e-12)
        X = chain.fk_xyz(np.array([q - h * dq, q + h * dq]))
        return float(np.linalg.norm(X[1] - X[0])) / (2 * h)

    reason, why, r_try = '', '', r
    for _ in range(tries):
        r_try = r
        if A['kind'] == 'joint':
            tin = joint_trim(A['seg'], True, r)
            qa = A['seg'].q(np.array([A['U'] - tin]))[0]
            da, dda = A['seg'].dq(), np.zeros_like(qa)
        else:
            tin = _cart_trim(A['path'], P, r, True)
            qa, da, dda = _deriv_cart(
                chain, A, A['U'] - tin, min(1e-3, tin / 4)
            )
        if B['kind'] == 'joint':
            tout = joint_trim(B['seg'], False, r)
            qb = B['seg'].q(np.array([tout]))[0]
            db, ddb = B['seg'].dq(), np.zeros_like(qb)
        else:
            tout = _cart_trim(B['path'], P, r, False)
            qb, db, ddb = _deriv_cart(chain, B, tout, min(1e-3, tout / 4))
        # equal TCP end tangents (the TCP distances of both junctions from the corner, summed: as
        # the u length tin + tout of a blend between two Cartesian pieces)
        X = chain.fk_xyz(np.array([qa, qb]))
        T = float(np.linalg.norm(X[0] - P) + np.linalg.norm(X[1] - P))
        ga, gb = max(tcp_rate(qa, da), 1e-9), max(tcp_rate(qb, db), 1e-9)
        for k in shrink:
            jb = JointBlend(
                qa,
                da,
                dda,
                qb,
                db,
                ddb,
                k * T / ga,
                k * T / gb,
                P,
                r,
                tin,
                tout,
            )
            Qb = jb.q_tau(np.linspace(0, 1, 201))
            d = np.linalg.norm(chain.fk_xyz(Qb) - P, axis=1)
            ok_lim = np.all(Qb >= chain.lower - 1e-9) and np.all(
                Qb <= chain.upper + 1e-9
            )
            ok_step = np.max(np.abs(np.diff(Qb, axis=0))) < max_step
            if d.max() <= r * (1 + 1e-6) and ok_lim and ok_step:
                jb.max_dist = float(d.max())
                return jb, r, '', ''
            if d.max() > r * (1 + 1e-6):
                reason = (
                    f'joint-space blend leaves its {1e3 * r:.3f} mm sphere: '
                    f'{d.max() / r:.2f} x radius'
                )
                why = STOP_BLEND_TOO_WIDE
            elif not ok_lim:
                reason = f'joint-space blend at {1e3 * r:.3f} mm crosses a joint limit'
                why = STOP_JOINT_LIMIT
            else:
                reason = f'joint-space blend at {1e3 * r:.3f} mm jumps in joint space'
                why = STOP_SINGULARITY
                break
        r *= 0.7
        if r < MIN_BLEND_M:
            break
    return None, r_try, reason, why


def _group_pieces(g, items, geo, corners, ds):
    """Ordered pieces of a group: dict(kind seg|cblend|jblend, item, corner, s0, s1, h0, h1)."""
    out = []
    for idx, k in enumerate(g):
        cin = corners[k - 1]['blend'] if idx > 0 else None
        cout = corners[k]['blend'] if idx < len(g) - 1 else None
        U = geo[k]['U']
        s0 = cin.trim_out if cin is not None else 0.0
        s1 = U - (cout.trim_in if cout is not None else 0.0)
        if s1 - s0 > 1e-9:
            out.append(
                dict(
                    kind='seg',
                    item=k,
                    corner=None,
                    s0=s0,
                    s1=s1,
                    cin=cin,
                    cout=cout,
                )
            )
        if cout is not None:
            out.append(dict(kind=cout.kind, item=k, corner=k, obj=cout))
    return out


def _mix(a, b, w):
    if a >= BIG or b >= BIG:
        return 1.0 / ((1 - w) / a + w / b)
    return (1 - w) * a + w * b


def _blend_h(obj, ds):
    if obj.kind == 'cblend':
        h = min(ds, obj.U / 16)
        ang = float(np.linalg.norm(obj._phi[3]))
        if ang > 1e-9:
            h = min(h, obj.U * DANG / ang)
        return h
    return min(JOINT_H, obj.U / 16)


def _sample_group(pcs, items, geo, chain, q_last, cart, opts, max_step, ds):
    """IK / joint samples of all pieces, joined at shared end points. Returns Q, u, xyz, per-sample
    attributes (cap on du/dt, joint velocity/acceleration scale, Cartesian acceleration (normal),
    tangential acceleration bound, |dx/du|) and the piece list with group-local u ranges.
    """
    Qs, us, xs, caps, jv, ja, ac, at, gs, ws, dws, ars, plist = (
        [] for _ in range(13)
    )
    fds, cws, ons = [], [], []
    u_base = 0.0
    q = q_last
    tmax, tacc = cart['max_trans_vel'], cart['max_trans_acc']

    def side(k):
        """(TCP speed cap, joint vel scale, joint acc scale, Cartesian acc) of item k: the
        translation's; a blend bounds its rotation itself."""
        it = items[k]
        if geo[k]['kind'] == 'joint':
            return BIG, it.vel, it.acc, BIG
        return (it.vel * tmax, *it.joint_scales(), it.acc * tacc)

    for p in pcs:
        k = p['item']
        gk = geo[k]
        if p['kind'] == 'seg':
            alone = p['cin'] is None and p['cout'] is None
            if gk['kind'] == 'joint':
                seg = gk['seg']
                hm = min(JOINT_H, seg.U / 20)
                h0 = _blend_h(p['cin'], ds) if p['cin'] is not None else hm
                h1 = _blend_h(p['cout'], ds) if p['cout'] is not None else hm
                grid = bl.graded(p['s0'], p['s1'], h0, h1, hm)
                Q = seg.q(grid)
                X = chain.fk_xyz(Q)
                n = len(grid)
                cap = np.full(n, BIG)
                jsv, jsa, a_c = (
                    np.full(n, items[k].vel),
                    np.full(n, items[k].acc),
                    np.full(n, BIG),
                )
                a_t = a_c
                W = dW = np.zeros((n, 3))  # rotation: within the joint limits
                a_rot = np.full(n, BIG)
                fd, cw, on = np.full(n, np.nan), np.zeros(n), np.zeros(n)
                gg = np.linalg.norm(np.gradient(X, grid, axis=0), axis=1)
            else:
                path = gk['path']
                if alone:
                    grid = (
                        path.sample_u()
                    )  # one move alone: exactly plan_single's samples
                else:
                    hm = _seg_hmax(path, ds)
                    h0 = _blend_h(p['cin'], ds) if p['cin'] is not None else hm
                    h1 = (
                        _blend_h(p['cout'], ds) if p['cout'] is not None else hm
                    )
                    grid = bl.graded(p['s0'], p['s1'], h0, h1, hm)
                ik_info = {}
                grid, Q = _ik_samples(
                    _Grid(grid, path.frames), chain, q, max_step, info=ik_info
                )
                X = path.xyz(grid)
                n = len(grid)
                sv, sa = items[k].joint_scales()
                cap = path.speed_cap(grid, items[k].vel, cart, sv)
                jsv, jsa = np.full(n, sv), np.full(n, sa)
                a_c = np.full(n, items[k].acc * tacc)
                a_t = np.full(n, path.accel_cap(items[k].acc, cart, sa))
                # constant rate: the rotation limits are in the speed cap and a_t
                W = dW = np.zeros((n, 3))
                a_rot = np.full(n, BIG)
                # the feed (none on a pure rotation) and what caps the speed
                fd = np.full(
                    n, np.nan if path.pure_rot else items[k].vel * tmax
                )
                cw = np.where(
                    cap < items[k].vel * tmax * (1 - 1e-9),
                    FD.CAP_ROTATION,
                    FD.CAP_FEED,
                )
                on = np.full(
                    n, FD.ON_ARC if gk['kind'] == 'circ' else FD.ON_LINE
                )
                gg = np.ones(n)
            loc = grid - grid[0]
            plist.append(
                dict(
                    kind='seg',
                    item=k,
                    u0=u_base,
                    u1=u_base + loc[-1],
                    s0=grid[0],
                    path=gk.get('path'),
                    geo=gk,
                )
            )
            if gk['kind'] != 'joint' and 'branch' in ik_info:
                b = ik_info['branch']
                plist[-1]['branch'] = (
                    b['q'],
                    b['u'] <= BRANCH_START_FRACTION * gk['path'].U,
                )
        else:
            obj = p['obj']
            h = _blend_h(obj, ds)
            nb = max(9, int(math.ceil(obj.U / h)) + 1)
            grid = np.linspace(0.0, obj.U, nb)
            ik_info = {}
            if obj.kind == 'cblend':
                grid, Q = _ik_samples(
                    _Grid(grid, obj.frames), chain, q, max_step, info=ik_info
                )
                X = obj.xyz(grid)
                gg = np.ones(len(grid))
            else:
                Q = obj.q(grid)
                X = chain.fk_xyz(Q)
                gg = np.linalg.norm(np.gradient(X, grid, axis=0), axis=1)
            n = len(grid)
            w = _smooth(grid / obj.U)
            cl, vl, al, acl = side(k)
            cr, vr, ar, acr = side(k + 1)
            # feed and Cartesian acceleration change smoothly across the blend from the incoming to
            # the outgoing item's value (linear in w; harmonic where a movej side has no TCP cap)
            cap = _mix(cl, cr, w) / np.maximum(gg, 1e-9)
            a_c = _mix(acl, acr, w)
            a_t = a_c
            W = dW = np.zeros((n, 3))
            a_rot = np.full(n, BIG)
            fd, cw, on = np.full(n, np.nan), np.zeros(n), np.zeros(n)
            jsv, jsa = (1 - w) * vl + w * vr, (1 - w) * al + w * ar
            if obj.kind == 'cblend':
                # rotation: speed within the items' rotation scales (the joint scales: the velocity
                # scale, or 1.0 for an absolute feed; mixed across the blend, as the feed) times
                # max_rot_vel; angular acceleration (topp's rot) within the acceleration scales
                # times max_rot_acc; lateral jerk: run_gcode's blend cap
                rate, W, dW = _rot_rates(obj.rot_batch(grid), grid)
                a_rot = jsa * max_rot_acc(cart)
                fd = cap.copy()  # the feed, mixed across the blend
                rcap = jsv * cart['max_rot_vel'] / np.maximum(rate, 1e-12)
                jc = opts.j_cart or float(a_c.min()) / max(
                    opts.jerk_window, PL.MIN_JERK_WINDOW
                )
                ccap = (jc * obj.U / (2 * max(obj.kappa_max, 1e-9))) ** (1 / 3)
                cap = np.minimum(np.minimum(cap, rcap), ccap)
                cw = np.where(
                    ccap < np.minimum(fd, rcap),
                    FD.CAP_CORNER,
                    np.where(rcap < fd, FD.CAP_ROTATION, FD.CAP_FEED),
                )
                on = np.full(n, FD.ON_BLEND)
            plist.append(
                dict(
                    kind=obj.kind,
                    item=k,
                    corner=k,
                    u0=u_base,
                    u1=u_base + obj.U,
                    obj=obj,
                )
            )
            if 'branch' in ik_info:
                plist[-1]['branch'] = (ik_info['branch']['q'], False)
        grid = np.asarray(grid, float)
        uu = u_base + (grid - grid[0])
        sl = slice(1, None) if us else slice(None)
        for lst, v in (
            (Qs, Q),
            (us, uu),
            (xs, X),
            (caps, cap),
            (jv, jsv),
            (ja, jsa),
            (ac, a_c),
            (at, a_t),
            (gs, gg),
            (ws, W),
            (dws, dW),
            (ars, a_rot),
            (fds, fd),
            (cws, cw),
            (ons, on),
        ):
            lst.append(np.asarray(v)[sl])
        u_base = uu[-1]
        q = np.asarray(Q)[-1]
    Q, u, X = np.vstack(Qs), np.concatenate(us), np.vstack(xs)
    attrs = [
        np.concatenate(a)
        for a in (caps, jv, ja, ac, at, gs, ws, dws, ars, fds, cws, ons)
    ]
    keep = np.concatenate([[True], np.diff(u) > 1e-12])
    Q, u, X = Q[keep], u[keep], X[keep]
    attrs = [a[keep] for a in attrs]
    if len(u) < 4:
        raise PlanError('empty', 'group too short to plan')
    return Q, u, X, attrs, plist


def _insert(Q, u, X, attrs, add_u, add_q, chain):
    """The samples (add_u, add_q) added to a group's (u, Q, xyz, attrs): the per-sample attributes
    are interpolated linearly, the labels (the last two: what caps the speed, where it is) taken
    from the sample before."""
    add_u, add_q = np.asarray(add_u, float), np.asarray(add_q, float)
    order = np.argsort(np.concatenate([u, add_u]), kind='stable')
    left = np.searchsorted(u, add_u, 'right') - 1
    out = []
    for i, a in enumerate(attrs):
        if i >= len(attrs) - 2:
            v = a[left]
        elif a.ndim == 1:
            v = np.interp(add_u, u, a)
        else:
            v = np.stack(
                [np.interp(add_u, u, a[:, j]) for j in range(a.shape[1])], 1
            )
        out.append(np.concatenate([a, v])[order])
    return (
        np.concatenate([Q, add_q])[order],
        np.concatenate([u, add_u])[order],
        np.concatenate([X, chain.fk_xyz(add_q)])[order],
        out,
    )


def _joint_pieces(plist):
    """The pieces of a group with an exact q(u), as (piece, q(u_local)): movej segments and
    joint-space blends (the blend too: pinning the segment alone against a spline that still
    smooths the blend makes a sharp junction that the timing then crawls through).
    """
    out = []
    for p in plist:
        if p['kind'] == 'jblend':
            out.append((p, p['obj'].q))
        elif p['kind'] == 'seg' and p['geo']['kind'] == 'joint':
            seg = p['geo']['seg']
            out.append((p, lambda ul, seg=seg, s0=p['s0']: seg.q(ul + s0)))
    return out


def _piece_q(p, chain, ul, seed, max_step):
    """The exact joints of piece p at its local progress ul: the joint line of a movej segment or
    the joint-space blend's q(u), else IK on the piece's path seeded from seed (raises
    RuntimeError)."""
    if p['kind'] == 'jblend':
        return p['obj'].q(np.array([ul]))[0]
    if p['kind'] == 'seg':
        gk = p['geo']
        if gk['kind'] == 'joint':
            return gk['seg'].q(np.array([ul + p['s0']]))[0]
        f = gk['path'].frames(np.array([ul + p['s0']]))[0]
    else:
        f = p['obj'].frames(np.array([ul]))[0]
    return np.asarray(chain.ik(f, seed, max_step=max_step))


def _split_for_limits(Q, u, X, attrs, plist, chain, ss, bad, j, max_step):
    """single._split_for_limits for a group: samples added at the midpoints of the intervals that
    the output intervals bad (indices into ss) touch, where the joint spline passes joint j's
    limit; PlanError if the path itself does there."""
    idx = limit_intervals(u, ss, bad)
    um = 0.5 * (u[idx] + u[idx + 1])
    add = []
    for i, x in zip(idx, um):
        p = next(p for p in plist if p['u0'] - 1e-12 <= x <= p['u1'] + 1e-12)
        try:
            add.append(_piece_q(p, chain, x - p['u0'], Q[i], max_step))
        except RuntimeError as e:
            raise limit_error(chain, j) from e
    return _insert(Q, u, X, attrs, um, add, chain)


def _refine_joint(Q, u, X, attrs, plist, chain, budget):
    """retime moves the joints along one cubic spline in u through all samples of a group. Next to
    a joint-space blend, whose samples are dense and strongly curved, that spline rings back into
    the coarser movej samples beside it (about 1 mrad off the straight joint line, which the
    Cartesian path checks do not see). Where the spline's midpoint is off the exact q(u) of a movej
    segment or joint blend, add that sample (as single._refine does on the Cartesian path).
    """
    pieces = _joint_pieces(plist)
    if len(plist) < 2 or not pieces:
        return Q, u, X, attrs
    for _ in range(REFINE_PASSES):
        um = 0.5 * (u[:-1] + u[1:])
        exact = np.full_like(Q[:-1], np.nan)
        for p, q_of in pieces:
            i = (um > p['u0']) & (um < p['u1'])
            if i.any():
                exact[i] = q_of(um[i] - p['u0'])
        sel = np.where(np.isfinite(exact[:, 0]))[0]
        if not len(sel):
            break
        Qm = CubicSpline(u, Q, axis=0)(um[sel])
        bad = sel[np.max(np.abs(Qm - exact[sel]), axis=1) > JOINT_TOL_RAD]
        if not len(bad) or budget[0] < len(bad):
            break
        budget[0] -= len(bad)
        Q, u, X, attrs = _insert(Q, u, X, attrs, um[bad], exact[bad], chain)
    return Q, u, X, attrs


def _verify(chain, tt, qs, ss, plist):
    """FK at 4x the output rate (cubic in q between samples) against the pieces: on Cartesian
    segments the distance to the programmed line/arc and the orientation error; in blends the TCP
    distance from the corner relative to the blend radius (<= 1 required); movej pieces: none.
    """
    qsp = CubicSpline(tt, qs, axis=0)
    tv = np.linspace(0, tt[-1], 4 * len(tt))
    uv = np.interp(tv, tt, ss)
    R, P = chain.fk_batch(qsp(tv))
    out = dict(pos=0.0, rot=0.0, blend=0.0)
    for p in plist:
        sel = np.where((uv >= p['u0'] - 1e-12) & (uv <= p['u1'] + 1e-12))[0]
        if not len(sel):
            continue
        if p['kind'] == 'seg' and p['path'] is not None:
            path = p['path']
            out['pos'] = max(out['pos'], float(_pos_dev(path, P[sel]).max()))
            ul = np.clip(uv[sel] - p['u0'] + p['s0'], 0, path.U)
            rot = rot_angle_batch(R[sel], path.rot_batch(ul))
            out['rot'] = max(out['rot'], float(rot.max()))
        elif p['kind'] in ('cblend', 'jblend'):
            obj = p['obj']
            d = np.linalg.norm(P[sel] - obj.P, axis=1)
            out['blend'] = max(out['blend'], float(d.max() / obj.r))
            if p['kind'] == 'cblend':
                Rb = obj.rot_batch(np.clip(uv[sel] - p['u0'], 0, obj.U))
                rot = rot_angle_batch(R[sel], Rb)
                out['rot'] = max(out['rot'], float(rot.max()))
    return out
