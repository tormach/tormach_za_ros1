"""Per-operation trajectory planner for run_gcode.

Each G-code operation becomes ONE time-parametrized joint trajectory:
  1. typed segments (rapid / lead_in / cut / lead_out) from the parsed moves; arcs sampled to a chord
     tolerance,
  2. pieces: consecutive segments of the same type and feed, split at sharp corners and where the path
     mode requires (G61 / G61.1); each piece is a C2 spline through its points when that stays within
     the smoothing tolerance, else the polyline,
  3. groups: pieces joined without stopping - tangent junctions concatenated, corners blended within the
     G64 P tolerance (blending.py) - separated only where the tool must stop; each group is sampled by
     arc length (finer in blends) and solved by seeded IK (KDL, exact, continuous),
  4. time-optimal speed profile along each group (forward/backward pass) under: requested feed or rapid
     speed, joint velocity and acceleration limits (x joint_margin), Cartesian normal and tangential
     acceleration; each sample is labelled with the binding constraint,
  5. optional S-curve (two box filters on the speed profile), then s(t) as ONE C2 spline so knot
     positions, velocities and accelerations are mutually consistent (no knot-rate ripple),
  6. verification (limits, FK deviation from the nominal path); motion failures are classified
     (unreachable, joint_limit, singularity, limits_infeasible) with the source line and world location.
"""

import math
from dataclasses import dataclass, field

import numpy as np
from scipy.interpolate import CubicSpline

from . import blending as bl
from .kinematics import frame_from_pose
from .parser import arc_points


@dataclass
class PlanOptions:
    rapid_mps: float = 0.5  # G0 speed cap
    feed_scale: float = 1.0  # multiplies G-code F
    spin_deg: float = (
        0.0  # fixed tool spin about the tool axis (tool points down: rpy 180, 0, spin)
    )
    joint_margin: float = (
        0.8  # fraction of joint velocity/acceleration limits used by the planner
    )
    a_cart: float = (
        2.0  # Cartesian tangential and normal acceleration limit (m/s^2)
    )
    ds: float = 0.00025  # path sample spacing (m)
    corner_deg: float = (
        20.0  # turns sharper than this end a smoothing spline (then: blend or stop)
    )
    smooth_tol: float = (
        2.0e-5  # max departure of the path spline from the programmed polyline (m)
    )
    blend_tol: float = (
        0.002 * 0.0254
    )  # G64 without P: PathPilot's default blend tolerance (m)
    j_cart: float = (
        None  # Cartesian jerk bound in blends (m/s^3); None: a_cart / S-curve window,
    )
    # so a corner is no harsher than the speed profile's own ramps
    jerk_factor: float = (
        8.0  # joint jerk bound: jerk_factor x acceleration limit / S-curve window;
    )
    # exceeded locally -> slower there (blends make jerk ~ speed^3)
    chord_tol: float = 1.0e-6  # arc sampling chord tolerance (m)
    dt_out: float = 0.004  # trajectory sample period (s)
    jerk_window: float = (
        0.02  # S-curve smoothing window (s); never less than MIN_JERK_WINDOW
    )
    # 5-axis operations (moves with tool vectors; pose_ops.py): the spin of the tool about its
    # axis, 'fixed' (spin_deg) or 'auto' (chosen by the planner within spin_range_deg = (lo, hi)
    # or the whole turn), and the Cartesian limits of tormach_planner (ros_glue.cartesian_limits)
    spin_mode: str = 'fixed'
    spin_range_deg: tuple = None
    cart: dict = None

    def as_dict(self):
        return dict(self.__dict__)


# ------------------------------------------------------------------ segments and pieces
def typed_segments(moves, unit_m, chord_tol_m):
    segs = []
    for m in moves:
        p0, p1 = np.array(m.start), np.array(m.end)
        if m.kind == 'rapid':
            t = 'rapid'
        elif (
            m.kind == 'feed'
            and np.linalg.norm(p1[:2] - p0[:2]) < 1e-9
            and abs(p1[2] - p0[2]) > 1e-9
        ):
            t = 'lead_in' if p1[2] < p0[2] else 'lead_out'
        else:
            t = 'cut'
        if m.kind == 'arc':
            prev = p0
            for q in arc_points(m, chord_tol_m / unit_m):
                q = np.array(q)
                segs.append((t, prev, q, m))
                prev = q
        elif np.linalg.norm(p1 - p0) > 1e-12:
            segs.append((t, p0, p1, m))
    return segs


def _mode_tol(m, unit_m, opts):
    """(mode name, blend tolerance in metres or None) of a move's path mode."""
    pm = getattr(m, 'path_mode', ('blend', None))
    if pm[0] != 'blend':
        return pm[0], None
    return 'blend', (pm[1] * unit_m if pm[1] else opts.blend_tol)


def pieces_from_segments(segs, unit_m, opts):
    """-> [dict(type, feed, P (n,3) m in the user frame, lines, ends, end_mode, smooth_tol)]: runs of
    segments of one type and feed, split at corners sharper than opts.corner_deg and where the path mode
    requires. end_mode: (mode, tolerance) of the junction after the piece, from the move that ends it.
    """
    runs = []
    for t, p0, p1, m in segs:
        if runs and runs[-1]['type'] == t and runs[-1]['feed'] == m.feed:
            runs[-1]['P'].append(p1 * unit_m)
            runs[-1]['M'].append(m)
        else:
            runs.append(
                dict(
                    type=t,
                    feed=m.feed,
                    P=[p0 * unit_m, p1 * unit_m],
                    M=[None, m],
                )
            )
    out = []
    for r in runs:
        P, M = (
            np.array(r['P']),
            r['M'],
        )  # M[i]: the move whose segment ends at point i
        cuts = [0]
        for i in range(1, len(P) - 1):
            u, w = P[i] - P[i - 1], P[i + 1] - P[i]
            if np.linalg.norm(u) == 0 or np.linalg.norm(w) == 0:
                continue
            ang = bl.turn_deg(u, w)
            move_end = M[i + 1] is not M[i]
            mode, _ = _mode_tol(M[i], unit_m, opts)
            if (
                ang > opts.corner_deg
                or (move_end and mode == 'exact_stop')
                or (move_end and mode == 'exact_path' and ang > bl.TANGENT_DEG)
            ):
                cuts.append(i)
        cuts.append(len(P) - 1)
        for a, b in zip(cuts[:-1], cuts[1:]):
            pc = P[a : b + 1]
            if (
                np.sum(np.linalg.norm(np.diff(pc, axis=0), axis=1)) <= 1e-9
            ):  # skip zero-length pieces
                continue
            moves = [m for m in M[a + 1 : b + 1] if m is not None]
            mt = [_mode_tol(m, unit_m, opts) for m in moves]
            exact = any(mode != 'blend' for mode, _ in mt)
            tol = min([t for _, t in mt if t] or [opts.smooth_tol])
            ends = np.array(
                [P[i] for i in range(a + 1, b) if M[i + 1] is not M[i]]
            ).reshape(-1, 3)
            out.append(
                dict(
                    type=r['type'],
                    feed=r['feed'],
                    P=pc,
                    lines=sorted({m.line for m in moves}),
                    ends=ends,
                    end_mode=_mode_tol(M[b], unit_m, opts),
                    smooth_tol=0.0 if exact else min(opts.smooth_tol, tol),
                )
            )
    return out


# ------------------------------------------------------------------ groups (continuous motion)
def _split_kinks(pc, curve, opts):
    """A blend-mode piece whose spline was rejected is a polyline: split it at the corners between its
    moves (not at the chord vertices inside arcs) so those get blended too. Returns [(piece, curve)].
    """
    ends = pc['ends']
    if (
        curve.smooth
        or pc['smooth_tol'] <= 0
        or len(curve.P) < 3
        or not len(ends)
    ):
        return [(pc, curve)]
    P = curve.P
    end_set = set(
        map(tuple, ends)
    )  # move ends are exact copies of piece points
    cuts = (
        [0]
        + [
            i
            for i in range(1, len(P) - 1)
            if tuple(P[i]) in end_set
            and bl.turn_deg(P[i] - P[i - 1], P[i + 1] - P[i]) > bl.TANGENT_DEG
        ]
        + [len(P) - 1]
    )
    if len(cuts) == 2:
        return [(pc, curve)]
    out = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        sub = dict(pc, P=P[a : b + 1])
        # end_mode is copied: an internal vertex ends a move in the same blend mode as the piece end
        out.append((sub, bl.PieceCurve(P[a : b + 1], 0.0, opts.ds)))
    return out


def build_groups(pieces, opts):
    """Pieces -> groups of continuous motion. Each group: dict(X (n,3) samples m user frame, s (n,),
    cap_owner (n,) piece index, blend (n,) bool, pieces [indices], junctions [dict]).
    """
    items = []
    for pc in pieces:
        c = bl.PieceCurve(pc['P'], pc['smooth_tol'], opts.ds)
        items += _split_kinks(pc, c, opts)
    pcs = [it[0] for it in items]
    cur = [it[1] for it in items]
    junc = []
    for k in range(len(items) - 1):
        ang = bl.turn_deg(cur[k].end_dir(), cur[k + 1].start_dir())
        mode, tol = pcs[k]['end_mode']
        rule = bl.junction(mode, tol, ang)
        blend = None
        if rule == 'blend':
            blend = bl.make_blend(
                cur[k], cur[k + 1], tol, 0.5 * cur[k].L, 0.5 * cur[k + 1].L
            )
            if blend is not None:
                # a blend so tight that crossing it at its jerk-limited speed takes longer than stopping
                # (decelerate over half its length, accelerate over the other half, plus one S-curve
                # window) is not worth it: stop instead
                window = max(opts.jerk_window, MIN_JERK_WINDOW)
                jc = opts.j_cart or opts.a_cart / window
                L = blend['length']
                v_b = (jc * L / (2 * max(blend['kappa_max'], 1e-9))) ** (1 / 3)
                if L / v_b > 2 * math.sqrt(L / opts.a_cart) + window:
                    blend = None
            if blend is None:
                rule = 'stop'
        junc.append(
            dict(rule=rule, angle_deg=ang, tolerance_m=tol, blend=blend)
        )
    groups, g = [], [0]
    for k, j in enumerate(junc):
        if j['rule'] == 'stop':
            groups.append(g)
            g = []
        g.append(k + 1)
    groups.append(g)
    # sample spacing in each blend (uniform in the Bezier parameter, ~uniform in arc length)
    for j in junc:
        if j['blend']:
            b = j['blend']
            j['n'] = max(
                9,
                int(math.ceil(b['length'] / min(opts.ds, b['length'] / 16)))
                + 1,
            )
            j['h'] = b['length'] / (j['n'] - 1)
    out = []
    for g in groups:
        X, owner, isb, corner = [], [], [], []
        for idx, k in enumerate(g):
            jin = junc[k - 1] if k > 0 and idx > 0 else None
            jout = junc[k] if k < len(junc) and idx < len(g) - 1 else None
            s0 = jin['blend']['trim_out'] if jin and jin['blend'] else 0.0
            s1 = cur[k].L - (
                jout['blend']['trim_in'] if jout and jout['blend'] else 0.0
            )
            h0 = jin['h'] if jin and jin['blend'] else opts.ds
            h1 = jout['h'] if jout and jout['blend'] else opts.ds
            pts = cur[k].points(bl.graded(s0, s1, h0, h1, opts.ds))
            if X:
                pts = pts[1:]
            X.append(pts)
            owner += [k] * len(pts)
            isb += [False] * len(pts)
            corner += [-1] * len(pts)
            if jout and jout['blend']:
                Y = bl.bezier(
                    jout['blend']['controls'], np.linspace(0, 1, jout['n'])
                )[1:]
                X.append(Y)
                owner += [k] * (len(Y) // 2) + [k + 1] * (len(Y) - len(Y) // 2)
                isb += [True] * len(Y)
                corner += [k] * len(Y)
        X = np.vstack(X)
        owner, isb, corner = np.array(owner), np.array(isb), np.array(corner)
        keep = np.concatenate(
            [[True], np.linalg.norm(np.diff(X, axis=0), axis=1) > 1e-10]
        )
        X, owner, isb, corner = X[keep], owner[keep], isb[keep], corner[keep]
        s = bl._cum(X)
        if len(X) < 9:  # tiny group: densify along the chord polyline
            s2 = np.linspace(0, s[-1], 9)
            X = np.column_stack([np.interp(s2, s, X[:, k]) for k in range(3)])
            ix = np.clip(np.searchsorted(s, s2), 0, len(s) - 1)
            owner, isb, corner = owner[ix], isb[ix], corner[ix]
            s = s2
        out.append(
            dict(
                X=X,
                s=s,
                owner=owner,
                blend=isb,
                corner=corner,
                pieces=g,
                junctions=[junc[k] for k in g[:-1]],
            )
        )
    return pcs, cur, junc, out


# ------------------------------------------------------------------ timing
def topp(
    Q,
    s,
    xyz,
    vcap,
    vmax,
    amax,
    a_cart,
    ascale=1.0,
    g=None,
    smooth_arc=False,
    a_tan=None,
    rot=None,
    info=None,
):
    """Time-optimal speed along the path, start/end at rest; returns (sdot, binding labels, curvature).
    s: arc length of the samples (or a scalar uniform spacing); vcap: speed cap, scalar or per sample.
    vmax/amax: joint limits, per joint (J,) or per sample (n, J); a_cart: Cartesian acceleration,
    scalar or per sample; g: TCP speed per unit of s, |dx/ds| (n,), where s is not TCP arc length
    (default: s is TCP arc length). smooth_arc: the final smoothing averages over a window of path
    length instead of a number of samples (for non-uniform grids, e.g. dense samples in small blends,
    where a window of samples would spread a blend's slow-down far along the path). a_tan: bound on
    the tangential acceleration, scalar or per sample, where it differs from a_cart (which then
    bounds the normal acceleration only). rot: (W, dW, a_rot), the tool's angular velocity per unit
    of s and its derivative along s (n, 3 each, body frame) and a bound (n,) on the angular
    acceleration |dW sdot^2 + W sddot|, tangential and normal parts together. info: a dict that
    receives the velocity limit curve before the acceleration passes ('xmax', sdot squared) and its
    binding labels ('xmax_lbl').
    """
    n = len(Q)
    vmax = np.broadcast_to(np.asarray(vmax, float), (n, Q.shape[1]))
    amax = np.broadcast_to(np.asarray(amax, float), (n, Q.shape[1]))
    a_cart = np.broadcast_to(np.asarray(a_cart, float), (n,))
    a_tan = (
        a_cart
        if a_tan is None
        else np.broadcast_to(np.asarray(a_tan, float), (n,))
    )
    if g is not None:
        g = np.maximum(np.asarray(g, float), 1e-9)
    sg = np.arange(n) * s if np.isscalar(s) else np.asarray(s, float)
    h = np.diff(sg)
    vcap = np.broadcast_to(np.asarray(vcap, float), (n,))
    asc = np.broadcast_to(
        np.asarray(ascale, float), (n,)
    )  # per-sample factor on the accelerations
    qs, ps = CubicSpline(sg, Q, axis=0), CubicSpline(sg, xyz, axis=0)
    dq, ddq, dp, ddp = qs(sg, 1), qs(sg, 2), ps(sg, 1), ps(sg, 2)
    kappa = np.linalg.norm(np.cross(dp, ddp), axis=1) / np.maximum(
        np.linalg.norm(dp, axis=1) ** 3, 1e-12
    )
    cands = {
        'speed_cap': vcap**2,
        'cart_accel_normal': asc
        * a_cart
        / np.maximum(kappa if g is None else kappa * g * g, 1e-12),
    }
    if rot is not None:
        W, dW, a_rot = (np.asarray(x, float) for x in rot)
        a_rot = np.broadcast_to(a_rot, (n,))
        wn = np.linalg.norm(W, axis=1)
        e = W / np.maximum(wn, 1e-12)[:, None]
        # the part of dW that a tangential acceleration cannot cancel
        dW_n = (
            dW - np.where(wn > 1e-12, np.sum(dW * e, axis=1), 0.0)[:, None] * e
        )
        cands['rot_accel_normal'] = (
            asc * a_rot / np.maximum(np.linalg.norm(dW_n, axis=1), 1e-12)
        )
    for j in range(Q.shape[1]):
        cands[f'joint_{j + 1}_vel'] = (
            vmax[:, j] / np.maximum(np.abs(dq[:, j]), 1e-12)
        ) ** 2
        cands[f'joint_{j + 1}_acc'] = (
            asc * amax[:, j] / np.maximum(np.abs(ddq[:, j]), 1e-12)
        )
    names = list(cands)
    stack = np.vstack([cands[k] for k in names])
    xmax = stack.min(axis=0)
    lbl = [names[i] for i in stack.argmin(axis=0)]
    if info is not None:
        info['xmax'], info['xmax_lbl'] = xmax.copy(), list(lbl)
    xmax[0] = xmax[-1] = 0.0

    def u_range(i, x):
        ac = asc[i] * a_tan[i]
        if g is not None:
            ac = ac / g[i]
        lo, hi, llo, lhi = (
            -ac,
            ac,
            'cart_accel_tangential',
            'cart_accel_tangential',
        )
        for j in range(Q.shape[1]):
            a, b = dq[i, j], ddq[i, j] * x
            if abs(a) < 1e-9:
                continue
            am = asc[i] * amax[i, j]
            l1, h1 = (-am - b) / a, (am - b) / a
            if a < 0:
                l1, h1 = h1, l1
            if l1 > lo:
                lo, llo = l1, f'joint_{j + 1}_acc'
            if h1 < hi:
                hi, lhi = h1, f'joint_{j + 1}_acc'
        if rot is not None:
            # |dW x + W u| <= a_rot: a quadratic in the tangential acceleration u
            a, b = W[i], dW[i] * x
            aa = float(a @ a)
            if aa > 1e-18:
                ab = float(a @ b)
                d = math.sqrt(
                    max(0.0, ab * ab - aa * (b @ b - (asc[i] * a_rot[i]) ** 2))
                )
                l1, h1 = (-ab - d) / aa, (-ab + d) / aa
                if l1 > lo:
                    lo, llo = l1, 'rot_accel'
                if h1 < hi:
                    hi, lhi = h1, 'rot_accel'
        return lo, hi, llo, lhi

    x = xmax.copy()
    for i in range(n - 1):
        lo, hi, llo, lhi = u_range(i, x[i])
        nx = max(0.0, x[i] + 2 * h[i] * max(hi, 0.0))
        if nx < x[i + 1]:
            x[i + 1] = nx
            lbl[i + 1] = 'accel:' + lhi
    for i in range(n - 1, 0, -1):
        lo, hi, llo, lhi = u_range(i, x[i])
        nx = max(0.0, x[i] - 2 * h[i - 1] * min(lo, 0.0))
        if nx < x[i - 1]:
            x[i - 1] = nx
            lbl[i - 1] = 'decel:' + llo
    if smooth_arc and np.ptp(h) > 1e-9 * h.max():
        x = _smooth_arc(x, sg)
    else:
        k = min(21, max(1, (n // 4) * 2 + 1))
        for _ in range(3):
            xs = np.convolve(
                np.pad(x, k // 2, mode='edge'), np.ones(k) / k, mode='valid'
            )
            x = np.minimum(x, xs)
    lbl[0] = lbl[-1] = 'rest'
    return np.sqrt(np.maximum(x, 0.0)), lbl, kappa


def _smooth_arc(x, sg):
    """topp's final smoothing on a non-uniform grid sg: the same window as on a uniform grid with
    the largest spacing of sg, as a length of path, averaging x as a step function of path length
    (each sample weighted by its share of the path; the end values extend past the ends, as
    np.pad(mode='edge') does)."""
    hr = float(np.diff(sg).max())
    n_eq = int(round(sg[-1] / hr)) + 1
    k = min(21, max(1, (n_eq // 4) * 2 + 1))
    if k == 1:
        return x
    half = 0.5 * k * hr
    b = np.concatenate([[sg[0]], 0.5 * (sg[:-1] + sg[1:]), [sg[-1]]])

    def integral(z, C):
        # integral of the step function from b[0] to z, extended by the end values
        return (
            np.interp(z, b, C)
            + np.minimum(z - b[0], 0.0) * x[0]
            + np.maximum(z - b[-1], 0.0) * x[-1]
        )

    for _ in range(3):
        C = np.concatenate([[0.0], np.cumsum(x * np.diff(b))])
        xs = (integral(sg + half, C) - integral(sg - half, C)) / (2 * half)
        x = np.minimum(x, xs)
    return x


RETRY_WINDOW_S = 0.05  # a limit excess lowers speed/acceleration within this much motion time around it
MIN_JERK_WINDOW = 0.008  # two output samples: without it, acceleration steps make the controller's
# quintic interpolation overshoot the limits between samples by a fixed ratio


def retime(Q, sdot, s, opts, duration=0.0):
    """Speed profile -> trajectory samples (t, q, qd, qdd, s) with consistent derivatives.
    s: arc length of the samples (or a scalar uniform spacing). The samples are on an exact
    opts.dt_out grid: the time axis of the profile is stretched by less than one sample period so
    that the last sample lands on the grid, or to duration (s) when that is longer.
    """
    n = len(Q)
    s = np.arange(n) * s if np.isscalar(s) else np.asarray(s, float)
    L = s[-1]
    # floor relative to the profile: an absolute one dominates paths measured in very small units
    v = np.maximum(sdot, 1e-6 * min(1.0, max(float(np.max(sdot)), 1e-6)))
    t = np.concatenate([[0], np.cumsum(2 * np.diff(s) / (v[:-1] + v[1:]))])
    window = max(opts.jerk_window, MIN_JERK_WINDOW)
    dt = 0.001
    tg = np.arange(0, t[-1] + dt, dt)
    sd = np.interp(np.interp(tg, t, s), s, sdot)
    if not np.any(sd > 0):
        # the whole move is shorter than the 1 ms grid (no sample between start and end): one
        # impulse instead (its area is scaled to L below), spread by the smoothing like any profile
        sd = np.array([0.0, 1.0, 0.0])
    w = max(1, int(round(window / dt)))
    kern = np.ones(w) / w
    sd = np.convolve(np.convolve(sd, kern, mode='full'), kern, mode='full')
    sd[0] = 0.0
    sgrid = np.concatenate([[0], np.cumsum((sd[:-1] + sd[1:]) / 2 * dt)])
    sgrid *= L / max(sgrid[-1], 1e-15)
    tknots, sknots = np.arange(len(sgrid)) * dt, sgrid
    st = CubicSpline(
        tknots, sknots, bc_type=((1, 0.0), (1, 0.0))
    )  # at rest at both ends
    T = tknots[-1]
    m = max(
        2,
        int(math.ceil(max(T, float(duration or 0.0)) / opts.dt_out - 1e-9)) + 1,
    )
    tt = np.arange(m) * opts.dt_out
    k = tt[-1] / T  # time stretch (>= 1): the same curve, slower
    ss = np.clip(st(tt / k), 0, L)
    sd, sdd = st(tt / k, 1) / k, st(tt / k, 2) / k**2
    qsp = CubicSpline(s, Q, axis=0)
    q = qsp(ss)
    qd = qsp(ss, 1) * sd[:, None]
    qdd = qsp(ss, 2) * (sd**2)[:, None] + qsp(ss, 1) * sdd[:, None]
    qd[0] = qd[-1] = 0.0
    qdd[0] = qdd[-1] = 0.0
    return tt, q, qd, qdd, ss


def _quintic(t, q, qd, qdd):
    """The trajectory controller joins samples that carry positions, velocities and accelerations with
    quintic Hermite segments, which can overshoot the sample values. Returns a function of u in [0, 1]
    giving (velocity, acceleration, jerk) at that point of every segment, shape (m-1, joints) each.
    """
    h = np.diff(t)[:, None]  # (m-1, 1)
    p0, p1, v0, v1, a0, a1 = (
        q[:-1],
        q[1:],
        qd[:-1] * h,
        qd[1:] * h,
        qdd[:-1] * h**2,
        qdd[1:] * h**2,
    )
    c1, c2 = v0, 0.5 * a0
    c3 = 10 * (p1 - p0) - 6 * v0 - 4 * v1 - 1.5 * a0 + 0.5 * a1
    c4 = -15 * (p1 - p0) + 8 * v0 + 7 * v1 + 1.5 * a0 - a1
    c5 = 6 * (p1 - p0) - 3 * v0 - 3 * v1 - 0.5 * a0 + 0.5 * a1

    def at(u):
        v = (
            c1 + 2 * c2 * u + 3 * c3 * u**2 + 4 * c4 * u**3 + 5 * c5 * u**4
        ) / h
        a = (2 * c2 + 6 * c3 * u + 12 * c4 * u**2 + 20 * c5 * u**3) / h**2
        j = (6 * c3 + 24 * c4 * u + 60 * c5 * u**2) / h**3
        return v, a, j

    return at


def interpolated_peaks(t, q, qd, qdd, n_interior=8):
    """Peak |velocity| and |acceleration| per joint, at the samples and BETWEEN them as the controller
    interpolates (_quintic)."""
    at = _quintic(t, q, qd, qdd)
    vmax = np.max(np.abs(qd), axis=0)
    amax = np.max(np.abs(qdd), axis=0)
    for u in np.linspace(0, 1, n_interior + 2)[1:-1]:
        v, a, _ = at(u)
        vmax = np.maximum(vmax, np.max(np.abs(v), axis=0))
        amax = np.maximum(amax, np.max(np.abs(a), axis=0))
    return vmax, amax


def interpolated_ratios(t, q, qd, qdd, vlim, alim, jlim, n_interior=8):
    """Per sample interval: peak |velocity| / limit, |acceleration| / limit and |jerk| / limit over the
    joints, of the controller's interpolation (_quintic)."""
    at = _quintic(t, q, qd, qdd)
    vl, al, jl = np.asarray(vlim), np.asarray(alim), np.asarray(jlim)
    rv = np.maximum(np.abs(qd[:-1]), np.abs(qd[1:])) / vl
    ra = np.maximum(np.abs(qdd[:-1]), np.abs(qdd[1:])) / al
    rj = np.zeros_like(rv)
    for u in np.linspace(0, 1, n_interior + 2):
        v, a, j = at(u)
        rv, ra, rj = (
            np.maximum(rv, np.abs(v) / vl),
            np.maximum(ra, np.abs(a) / al),
            np.maximum(rj, np.abs(j) / jl),
        )
    return rv.max(axis=1), ra.max(axis=1), rj.max(axis=1)


# ------------------------------------------------------------------ one operation
@dataclass
class OperationPlan:
    op: int
    t: np.ndarray = None
    q: np.ndarray = None
    qd: np.ndarray = None
    qdd: np.ndarray = None
    segments: list = field(default_factory=list)
    binding: list = field(default_factory=list)
    checkpoints: list = field(default_factory=list)
    failure: dict = None
    remainder_world: list = field(default_factory=list)
    verification: dict = field(default_factory=dict)
    warnings: list = field(
        default_factory=list
    )  # [dict(line, text)] for the operator


def _intervals(times, labels):
    out, start = [], 0
    for i in range(1, len(labels) + 1):
        if i == len(labels) or labels[i] != labels[start]:
            t1 = times[i] if i < len(times) else times[-1]
            out.append(
                dict(t0=float(times[start]), t1=float(t1), value=labels[start])
            )
            start = i
    return out


def operation_geometry(moves, unit_m, opts):
    """The path of one operation, independent of the arm configuration: (pieces, curves, junctions,
    groups) from build_groups, or None for an operation without motion."""
    pieces = pieces_from_segments(
        typed_segments(moves, unit_m, opts.chord_tol), unit_m, opts
    )
    return build_groups(pieces, opts) if pieces else None


def plan_operation(
    op,
    moves,
    unit_m,
    chain,
    to_world,
    seed,
    vlim,
    alim,
    opts,
    src_file,
    geometry=None,
):
    """Plan the moves of one operation. to_world(kdl.Frame in user frame) -> world tool0 frame.
    vlim/alim: joint limits (rad/s, rad/s^2) before margin. geometry: operation_geometry() of the moves,
    if already computed. Returns OperationPlan (failure set on a motion failure: planned prefix kept,
    unplannable remainder in world coordinates)."""
    vmax, amax = opts.joint_margin * np.asarray(
        vlim
    ), opts.joint_margin * np.asarray(alim)
    abc = np.radians([180.0, 0.0, opts.spin_deg])
    if geometry is None:
        geometry = operation_geometry(moves, unit_m, opts)
    res = OperationPlan(op)
    T, Q_, QD_, QDD_, bt, blab = [], [], [], [], [], []
    t0, q = 0.0, np.asarray(seed, dtype=float)
    first = True
    worst_dev, worst_jerk = 0.0, 0.0
    if geometry is None:
        return res
    pcs, curves, junc, groups = geometry

    def world(p):
        return to_world(frame_from_pose(*p, *abc))

    def src_of(k):
        lines = pcs[k]['lines'] or [0]
        return dict(
            file=src_file,
            line=min(lines),
            line_range=[min(lines), max(lines)],
            occurrence=1,
        )

    def cap_of(k):
        pc = pcs[k]
        return (
            opts.rapid_mps
            if pc['type'] == 'rapid'
            else pc['feed'] * opts.feed_scale * unit_m / 60.0
        )

    for gi, g in enumerate(groups):
        X, s_, owner = g['X'], g['s'], g['owner']
        n = len(X)
        Q = np.zeros((n, len(seed)))
        for i, p in enumerate(X):
            f = world(p)
            ms = (
                10.0 if (first and i == 0) else 0.05
            )  # operation start: any configuration jump
            try:
                q = chain.ik(f, q, max_step=ms)
            except RuntimeError:
                k = int(owner[i])
                dgn = chain.diagnose(f, q, ms)
                res.failure = dict(
                    dgn,
                    source=src_of(k),
                    segment_type=pcs[k]['type'],
                    location_world_xyz=[float(v) for v in f.p],
                    at_s_m=float(s_[i]),
                )
                res.remainder_world = [list(world(pp).p) for pp in X[i:]]
                for g2 in groups[gi + 1 :]:
                    res.remainder_world += [list(world(pp).p) for pp in g2['X']]
                break
            Q[i] = q
        if res.failure:
            break
        first = False
        # speed cap per sample. A blend takes the slower of the two pieces it joins, and is limited so
        # that its lateral acceleration v^2 kappa, which rises from 0 to its peak over half the blend's
        # length L, does so with a jerk 2 v^3 kappa / L of at most j_cart
        jc = opts.j_cart or opts.a_cart / max(opts.jerk_window, MIN_JERK_WINDOW)

        def blend_cap(c):
            b = junc[c]['blend']
            return min(
                cap_of(c),
                cap_of(c + 1),
                (jc * b['length'] / (2 * max(b['kappa_max'], 1e-9))) ** (1 / 3),
            )

        cap0 = np.array(
            [
                cap_of(int(k)) if c < 0 else blend_cap(int(c))
                for k, c in zip(owner, g['corner'])
            ]
        )
        # retry until what the controller will produce (incl. between samples) is within 95 % of the
        # limits. Where it is not, lower the speed (velocity limit) or the accelerations (acceleration
        # limit: the S-curve filter can raise short acceleration pulses, e.g. in a tight blend, above
        # the profile's limits) in a window of +-RETRY_WINDOW_S (0.05 s) of motion around the excess, not along the whole
        # group
        # The joint jerk bound is soft: lowered speed where exceeded, never a failure.
        jlim = (
            opts.jerk_factor
            * np.asarray(alim)
            / max(opts.jerk_window, MIN_JERK_WINDOW)
        )
        vsc, asc = np.ones(n), np.ones(n)
        for it in range(15):
            sdot, lbl, kappa = topp(
                Q, s_, X, cap0 * vsc, vmax, amax, opts.a_cart, asc
            )
            tt, qs, qd, qdd, ss = retime(Q, sdot, s_, opts)
            rv, ra, rj = interpolated_ratios(
                tt, qs, qd, qdd, vlim, alim, jlim
            )  # what the controller produces
            worst = max(rv.max(), ra.max())
            if worst <= 0.95 and (rj.max() <= 1.0 or it >= 10):
                break
            for r, sc, lim, expo in (
                (rv, vsc, 0.95, 1.0),
                (ra, asc, 0.95, 1.0),
                (rj, vsc, 1.0, 1 / 3),
            ):
                bad = np.where(r > lim)[0]
                if not len(bad):
                    continue
                f = max(0.5, min(0.9, (0.98 * lim / r.max()) ** expo))
                lo = np.interp(
                    tt[bad] - RETRY_WINDOW_S, tt, ss
                )  # path windows around the excess
                hi = np.interp(tt[bad + 1] + RETRY_WINDOW_S, tt, ss)
                cover = np.zeros(n + 1)  # union of the windows, linear time
                np.add.at(cover, np.searchsorted(s_, lo, 'left'), 1)
                np.add.at(cover, np.searchsorted(s_, hi, 'right'), -1)
                sc[np.cumsum(cover)[:n] > 0] *= f
        else:
            r = np.maximum(rv, ra)
            iw = int(
                np.clip(np.searchsorted(s_, ss[int(np.argmax(r))]), 0, n - 1)
            )  # where it is worst
            k = int(owner[iw])
            res.failure = dict(
                kind='limits_infeasible',
                joint=None,
                detail=dict(worst_fraction=float(worst)),
                message='cannot follow this path within the joint limits even when slowed down',
                source=src_of(k),
                segment_type=pcs[k]['type'],
                location_world_xyz=[float(v) for v in chain.fk(Q[iw]).p],
                at_s_m=float(s_[iw]),
            )
            res.remainder_world = chain.fk_xyz(Q).tolist()
            break
        scale, ascale = float(vsc.min()), float(asc.min())
        worst_jerk = max(worst_jerk, float(rj.max()))
        # verify: FK of the samples against the nominal (smoothed and blended) path
        xyz = chain.fk_xyz(qs)
        nominal = np.array(
            [
                list(world(p).p)
                for p in np.column_stack(
                    [np.interp(ss, s_, X[:, k]) for k in range(3)]
                )
            ]
        )
        dev = float(np.max(np.linalg.norm(xyz - nominal, axis=1)))
        worst_dev = max(worst_dev, dev)
        spd = (
            np.linalg.norm(np.gradient(xyz, tt, axis=0), axis=1)
            if len(tt) > 1
            else np.zeros(1)
        )
        k0 = 1 if T else 0
        T.append(tt[k0:] + t0)
        Q_.append(qs[k0:])
        QD_.append(qd[k0:])
        QDD_.append(qdd[k0:])
        idx = np.clip(np.searchsorted(s_, ss), 0, n - 1)
        blab += [lbl[i] for i in idx[k0:]]
        bt += list(tt[k0:] + t0)
        # one segment record per piece: its time span, from the arc length where it owns the samples
        ss_up = (
            ss + np.arange(len(ss)) * 1e-15
        )  # strictly increasing, for interpolation
        for k in g['pieces']:
            i0, i1 = np.searchsorted(owner, k, 'left'), np.searchsorted(
                owner, k, 'right'
            )  # owner is sorted
            if i0 == i1:
                continue
            sa = 0.5 * (s_[i0] + s_[i0 - 1]) if i0 > 0 else s_[i0]
            sb = 0.5 * (s_[i1 - 1] + s_[i1]) if i1 < n else s_[i1 - 1]
            ta, tb = np.interp([sa, sb], ss_up, tt)
            sel = slice(
                np.searchsorted(tt, ta - 1e-12, 'left'),
                np.searchsorted(tt, tb + 1e-12, 'right'),
            )
            jk = junc[k] if k < len(junc) else None
            end = dict(rule='stop' if k == g['pieces'][-1] else jk['rule'])
            if jk is not None and end['rule'] != 'stop':
                end.update(
                    angle_deg=round(jk['angle_deg'], 3),
                    tolerance_m=jk['tolerance_m'],
                )
                if jk['blend']:
                    end.update(
                        deviation_m=jk['blend']['deviation'],
                        trim_m=jk['blend']['trim_in'],
                    )
            c0 = cap_of(k)
            res.segments.append(
                dict(
                    t0=float(t0 + ta),
                    t1=float(t0 + tb),
                    type=pcs[k]['type'],
                    sources=[src_of(k)],
                    length_m=float(curves[k].L),
                    requested_speed_mps=float(c0),
                    speed_cap_mps=float(c0 * scale),
                    cap_reduced=bool(scale < 1.0),
                    accel_scale=float(ascale),
                    kappa_max_per_m=float(np.max(kappa[i0:i1])),
                    tcp_speed_max_mps=float(np.max(spd[sel], initial=0.0)),
                    fk_deviation_max_m=dev,
                    smoothed=bool(curves[k].smooth),
                    end=end,
                )
            )
        last = g['pieces'][-1]
        if pcs[last]['type'] == 'lead_out' or (
            pcs[last]['type'] == 'rapid' and gi == len(groups) - 1
        ):
            res.checkpoints.append(
                dict(
                    t=float(t0 + tt[-1]),
                    kind='retract_top',
                    candidate=True,
                    conditions=dict(
                        at_rest=True,
                        max_speed_tol_mps=1e-9,
                        clearance_z_m=float(X[-1, 2]),
                    ),
                )
            )
        t0 += tt[-1]
    if T:
        res.t, res.q, res.qd, res.qdd = (
            np.concatenate(x) for x in (T, Q_, QD_, QDD_)
        )
        res.binding = _intervals(np.array(bt), blab)
        pv, pa = interpolated_peaks(res.t, res.q, res.qd, res.qdd)
        blends = [j['blend'] for j in junc if j['blend']]
        res.verification = dict(
            duration_s=float(res.t[-1]),
            max_joint_vel_frac=float(
                np.max(pv / np.asarray(vlim))
            ),  # incl. between samples
            max_joint_acc_frac=float(np.max(pa / np.asarray(alim))),
            fk_deviation_max_m=worst_dev,
            max_joint_jerk_frac=worst_jerk,  # of the soft jerk bound (jerk_factor x a_lim / window)
            stops=len(groups) - 1,
            blends=len(blends),
            blend_deviation_max_m=float(
                max([b['deviation'] for b in blends] or [0.0])
            ),
        )
    return res


def _limit_margin(chain, q):
    span = chain.upper - chain.lower
    return float(np.min(np.minimum(q - chain.lower, chain.upper - q) / span))


def _mean_margin(chain, q):
    span = chain.upper - chain.lower
    return float(np.mean(np.minimum(q - chain.lower, chain.upper - q) / span))


REFERENCE_SEED = np.zeros(
    6
)  # fixed seed for the configuration search (determinism)


def plan_operation_any_config(
    op, moves, unit_m, chain, to_world, seed, vlim, alim, opts, src_file
):
    """Plan one operation. seed=None (first operation): the arm configuration is chosen
    deterministically from the configurations of the operation's first point, most joint-limit
    margin first, so the plan depends only on the program, frames and robot model, not on where the
    robot happens to be. seed given (later operations: the previous operation's end): plan from it
    first. On a motion failure the other configurations are tried; returns the first complete plan,
    else the first failure with a note on how many configurations were tried."""
    abc = np.radians([180.0, 0.0, opts.spin_deg])
    geo = operation_geometry(
        moves, unit_m, opts
    )  # the same for every configuration tried

    def attempt(q0):
        return plan_operation(
            op,
            moves,
            unit_m,
            chain,
            to_world,
            q0,
            vlim,
            alim,
            opts,
            src_file,
            geo,
        )

    first = None
    if seed is not None:
        first = attempt(seed)
        if not first.failure or geo is None:
            return first
    f0 = (
        to_world(frame_from_pose(*geo[0][0]['P'][0], *abc))
        if geo is not None
        else None
    )
    configs = chain.configurations(f0, REFERENCE_SEED) if f0 is not None else []
    if first is not None and first.q is not None:
        configs = [c for c in configs if np.max(np.abs(c - first.q[0])) > 1e-3]
    # most margin at the tightest joint, then most average margin (prefers centred angles, e.g. J6 at
    # 116 deg rather than the equivalent -244 deg), then a fixed order for exact ties
    configs.sort(
        key=lambda c: (
            -round(_limit_margin(chain, c), 6),
            -round(_mean_margin(chain, c), 6),
            tuple(np.round(c, 6)),
        )
    )
    for q0 in configs:
        p = attempt(q0)
        if not p.failure:
            if first is not None:
                p.verification['start_configuration_retry'] = True
            return p
        if first is None:
            first = p
    if (
        first is None
    ):  # no configuration reaches the first point at all: plan to get the diagnosis
        return attempt(REFERENCE_SEED)
    tried = len(configs) + (1 if seed is not None else 0)
    f = dict(first.failure)
    f['configurations_tried'] = tried
    if tried > 1 and f['kind'] in (
        'joint_limit',
        'singularity',
        'configuration_change',
    ):
        f['message'] += (
            f' (tried {tried} arm configurations at the start; '
            'none can follow the whole path)'
        )
    first.failure = f
    return first
