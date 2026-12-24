"""tormach_planner: plan one move along a path (paths.py) with the run_gcode core timing.

plan_single(path, chain, q0, vlim, alim, cart, vs, acc, opts) -> dict or raises PlanError.
Same rules as plan_operation: IK samples continuous from q0, topp + jerk-limited retime,
retry with windowed slow-downs until the controller's quintic interpolation stays within
95 % of the joint limits; then verify the executed pose (FK between samples too) against the path.
"""

import math
import time

import numpy as np

from ..gcode import planner as PL
from ..gcode.kinematics import joint_limit_message
from . import feed as FD
from .paths import rot_angle_batch

RETRY = 15
TOPP_MARGIN = 0.93
MAX_EXTRA_SAMPLES = 4000  # bisection work per move before giving up
SPLINE_TOL_M = 5e-7  # TCP error allowed between IK samples (the joint spline retime interpolates)
SPLINE_TOL_RAD = 5e-6
REFINE_PASSES = 8
BRANCH_TOL_RAD = 1e-4
LIMIT_TOL_RAD = 1e-6  # the output may pass a joint position limit by this much (float noise)
LIMIT_ROUNDS = 4  # rounds of refinement where the output passes a joint limit between samples


class ToolChain:
    """A Chain whose tip is the TCP: tool0 * tool (tool = TCP pose in tool0, kdl.Frame). Paths, IK
    targets, FK verification and the Cartesian speed/acceleration then all refer to the TCP, so a
    movel moves the tool tip in a straight line (not tool0)."""

    def __init__(self, chain, tool):
        self._c, self.tool, self._inv = chain, tool, tool.Inverse()
        if hasattr(chain, 'all_solutions'):  # a closed-form IK (FastChain)
            self.all_solutions = self._all_solutions

    def __getattr__(self, name):
        return getattr(self._c, name)

    def fk(self, q):
        return self._c.fk(q) * self.tool

    def fk_batch(self, Q):
        # defined here, not passed through __getattr__: the tool offset must be applied
        R, p = self._c.fk_batch(Q)
        Mt = np.array([[self.tool.M[r, c] for c in range(3)] for r in range(3)])
        return R @ Mt, p + R @ np.array(list(self.tool.p))

    def fk_xyz(self, Q):
        return self.fk_batch(Q)[1]

    def ik(self, frame, seed, max_step=0.2):
        return self._c.ik(frame * self._inv, seed, max_step=max_step)

    def ik_raw(self, frame, seed):
        return self._c.ik_raw(frame * self._inv, seed)

    def diagnose(self, frame, seed, max_step):
        return self._c.diagnose(frame * self._inv, seed, max_step)

    def configurations(self, frame, seed, *a, **kw):
        return self._c.configurations(frame * self._inv, seed, *a, **kw)

    def _all_solutions(self, frame, *a, **kw):
        return self._c.all_solutions(frame * self._inv, *a, **kw)


class PlanError(RuntimeError):
    def __init__(self, kind, msg, **kw):
        super().__init__(msg)
        self.kind, self.info = kind, kw


def _out_of_reach(chain, frame):
    """True if no joint position reaches frame (the closed-form IK has no solution), None if the
    chain cannot tell (no closed form)."""
    if not hasattr(chain, 'all_solutions'):
        return None
    return not chain.all_solutions(frame)


NEED_STEP_M = 1e-3  # largest path step when following a joint past its limit (_joint_need)
NEED_JOINT_STEP = (
    0.02  # rad: largest joint change per step; longer steps are halved
)
NEED_MIN_STEP = (
    1e-9  # path step below which a joint change that does not shrink is a jump
)
NEED_MAX_STEPS = 20000


def _joint_need(path, chain, u_fail, seed, u_end, d):
    """A joint-limit diagnosis (the IK stops at the sample where the joint reaches its limit) with
    the value the rest of the path would take the joint to: the IK followed without the joint
    limits to the end of the path (or until it leaves the reach or changes branch).
    """
    j = list(chain.joint_names).index(d['joint'])
    det = dict(d.get('detail') or {})
    # the side from the chain's limits: at the failing sample the value is the limit itself
    up = det.get('side', 'upper') == 'upper'
    lim = float(chain.upper[j] if up else chain.lower[j])
    q = np.asarray(seed, float)
    peak = lim
    # steps in the path parameter, halved wherever some joint would change by more than
    # NEED_JOINT_STEP (a large rotation on a short move, J4 / J6 swinging near the wrist
    # singularity), so that the continuous solution is followed
    u, du = u_fail, NEED_STEP_M
    for _ in range(NEED_MAX_STEPS):
        if u >= u_end:
            break
        un = min(u + du, u_end)
        f = path.frames(np.array([un]))[0]
        if hasattr(chain, 'all_solutions'):
            cands = chain.all_solutions(f)  # exact, every branch
        else:
            qr, _, err = chain.ik_raw(f, q)
            cands = [qr] if chain.is_accurate(err) else []
        if not len(cands):
            break
        # each solution as the 2*pi equivalent nearest the previous sample (no limits): the
        # continuous one is the nearest of them
        near = [
            q + (np.asarray(c, float) - q + math.pi) % (2 * math.pi) - math.pi
            for c in cands
        ]
        qr = min(near, key=lambda c: float(np.max(np.abs(c - q))))
        if np.max(np.abs(qr - q)) > NEED_JOINT_STEP:
            if du <= NEED_MIN_STEP:
                break  # a jump that does not shrink with the step: a branch change
            du *= 0.5
            continue
        q, u = qr, un
        peak = max(peak, q[j]) if up else min(peak, q[j])
        du = min(2.0 * du, NEED_STEP_M)
    det['value_deg'] = round(math.degrees(peak), 2)
    msg = joint_limit_message(
        d['joint'], peak, lim, det.get('near_singularity'), up_to=True
    )
    return dict(d, detail=det, message=msg)


def _diagnose(path, chain, frame, seed, max_step, u_end, u_fail):
    """chain.diagnose of an IK failure at frame (progress u_fail) on the path, a joint limit with
    the value the path needs (_joint_need), unless the path's target is out of reach: that is then
    the cause, also when the path runs into a joint limit on the way (what happens where the IK
    stops is kept as 'at_sample')."""
    d = chain.diagnose(frame, seed, max_step)
    if _out_of_reach(chain, path.frames(np.array([u_end]))[0]):
        return dict(
            kind='unreachable',
            joint=None,
            detail={},
            message='the target pose is out of reach (no IK solution)',
            target_out_of_reach=True,
            at_sample=d,
        )
    if d.get('kind') == 'joint_limit' and d.get('joint') in chain.joint_names:
        # close to a singularity some joints swing fast (SINGULAR_JOINTS): that is what takes
        # them to their limit
        which = singularity_at(chain, seed)
        j = list(chain.joint_names).index(d['joint'])
        if which and j in SINGULAR_JOINTS[which]:
            d = dict(
                d, detail=dict(d.get('detail') or {}, near_singularity=which)
            )
        d = _joint_need(path, chain, u_fail, seed, u_end, d)
    return d


def _ik_samples(path, chain, q0, max_step, depth=12, refine=True, info=None):
    """Continuous IK along the path. Where consecutive samples are more than max_step apart in
    some joint (near a singularity), the interval is bisected (up to 2**depth extra samples per
    interval), so the timing sees the real joint motion and slows down there; a jump that does not
    shrink with the step is a branch change and fails. Then (refine) _refine adds samples where the
    joint spline between them leaves the path. info (dict): _refine's 'branch' record, if the IK
    changed branch within a step."""
    u0 = path.sample_u()
    budget = [MAX_EXTRA_SAMPLES]
    f0 = path.frames(u0[:1])[0]
    try:
        q_start = chain.ik(f0, q0, max_step=1e-3)
    except RuntimeError as e:
        # the path's start pose is the robot's current pose; IK can still fail there right at a
        # singularity: report it as a planning error, not a crash
        d = _diagnose(path, chain, f0, q0, 1e-3, u0[-1], u0[0])
        raise PlanError(
            'ik',
            d.get('message') or f'no IK at the start of the path ({e})',
            at_u=0.0,
            diag=d,
        )
    us, Qs = [u0[0]], [np.asarray(q_start)]

    def step(ua, qa, ub, lvl):
        fb = path.frames(np.array([ub]))[0]
        try:
            qb = chain.ik(fb, qa, max_step=max_step)
            return [(ub, qb)]
        except RuntimeError:
            budget[0] -= 1
            if lvl >= depth or budget[0] < 0:
                d = _diagnose(path, chain, fb, qa, max_step, u0[-1], float(ub))
                raise PlanError(
                    'ik', d.get('message', 'no IK'), at_u=float(ub), diag=d
                )
            um = 0.5 * (ua + ub)
            left = step(ua, qa, um, lvl + 1)
            return left + step(left[-1][0], left[-1][1], ub, lvl + 1)

    for ub in u0[1:]:
        for uu, qq in step(us[-1], Qs[-1], ub, 0):
            us.append(uu)
            Qs.append(qq)
    us, Qs = np.array(us), np.array(Qs)
    if not refine:
        return us, Qs
    return _refine(path, chain, us, Qs, max_step, budget, info)


def _poses(path, u):
    """Path positions (m, 3) and rotations (m, 3, 3) at u: batched where the path (or, for seq's
    sample grids, the path whose frames it samples) has xyz and rot_batch, else from frames().
    """
    src = getattr(path.frames, '__self__', path)
    if hasattr(src, 'xyz') and hasattr(src, 'rot_batch'):
        return src.xyz(u), src.rot_batch(u)
    F = path.frames(u)
    X = np.array([list(f.p) for f in F])
    R = np.array([[[f.M[r, c] for c in range(3)] for r in range(3)] for f in F])
    return X, R


def _refine(path, chain, u, Q, max_step, budget, info=None):
    """retime moves the joints along a cubic spline through the IK samples. Near a singularity the
    joints are far from polynomial in u and that spline leaves the path between samples (tens of um
    near a stretched elbow). Where its midpoint is off the path, add the IK solution there.
    info (dict): gets 'branch' = dict(u, q) at the first interval within which the IK changes
    branch (see below), for a warning.
    """
    for _ in range(REFINE_PASSES):
        if len(u) < 3:
            break
        um = 0.5 * (u[:-1] + u[1:])
        R, P = chain.fk_batch(PL.CubicSpline(u, Q, axis=0)(um))
        X, Rp = _poses(path, um)
        bad = np.where(
            (np.linalg.norm(P - X, axis=1) > SPLINE_TOL_M)
            | (rot_angle_batch(R, Rp) > SPLINE_TOL_RAD)
        )[0]
        if not len(bad) or budget[0] < len(bad):
            break
        budget[0] -= len(bad)
        add_u, add_q = [], []
        F = path.frames(um[bad])
        for k, i in enumerate(bad):
            try:
                qa = chain.ik(F[k], Q[i], max_step=max_step)
                qb = chain.ik(F[k], Q[i + 1], max_step=max_step)
            except RuntimeError:
                if info is not None and 'branch' not in info:
                    info['branch'] = dict(u=float(u[i]), q=Q[i], kind='fail')
                continue
            # seeded from either end the midpoint must be the same solution; if not, the IK
            # changes branch inside the interval (near a singularity) and a sample there would
            # only move the jump: leave it to the checks of the jump itself
            if np.max(np.abs(np.asarray(qa) - np.asarray(qb))) < BRANCH_TOL_RAD:
                add_q.append(qa)
                add_u.append(um[i])
            elif info is not None and 'branch' not in info:
                info['branch'] = dict(u=float(u[i]), q=Q[i], kind='disagree')
        if not add_u:
            break
        order = np.argsort(np.concatenate([u, add_u]), kind='stable')
        u = np.concatenate([u, add_u])[order]
        Q = np.concatenate([Q, np.array(add_q)])[order]
    return u, Q


def limit_excess(t, q, qd, qdd, lower, upper, n_interior=8):
    """Per sample interval: how far (rad, 0 if not at all) the controller's quintic interpolation
    between the samples (PL._quintic), the samples included, passes a joint position limit, and
    the joint. Returns (excess (m-1,), joint index (m-1,))."""
    h = np.diff(t)[:, None]
    p0, p1 = q[:-1], q[1:]
    v0, v1 = qd[:-1] * h, qd[1:] * h
    a0, a1 = qdd[:-1] * h**2, qdd[1:] * h**2
    c3 = 10 * (p1 - p0) - 6 * v0 - 4 * v1 - 1.5 * a0 + 0.5 * a1
    c4 = -15 * (p1 - p0) + 8 * v0 + 7 * v1 + 1.5 * a0 - a1
    c5 = 6 * (p1 - p0) - 3 * v0 - 3 * v1 - 0.5 * a0 + 0.5 * a1
    lo, hi = np.asarray(lower, float), np.asarray(upper, float)
    ex = np.maximum(np.maximum(lo - p0, p0 - hi), np.maximum(lo - p1, p1 - hi))
    for x in np.linspace(0, 1, n_interior + 2)[1:-1]:
        p = p0 + x * (v0 + x * (0.5 * a0 + x * (c3 + x * (c4 + x * c5))))
        ex = np.maximum(ex, np.maximum(lo - p, p - hi))
    j = np.argmax(ex, axis=1)
    return np.maximum(ex[np.arange(len(j)), j], 0.0), j


def limit_intervals(u, ss, bad):
    """Indices of the sample intervals [u[j], u[j+1]] that the output intervals bad (indices into
    the output progress ss) touch."""
    j0 = np.clip(np.searchsorted(u, ss[bad], 'right') - 1, 0, len(u) - 2)
    j1 = np.clip(np.searchsorted(u, ss[bad + 1], 'left') - 1, 0, len(u) - 2)
    return np.unique(
        np.concatenate([np.arange(a, b + 1) for a, b in zip(j0, j1)])
    )


def limit_error(chain, j):
    return PlanError(
        'limits',
        f'{chain.joint_names[j]} would pass its limit',
        joint=chain.joint_names[j],
        lower_deg=float(np.degrees(chain.lower[j])),
        upper_deg=float(np.degrees(chain.upper[j])),
    )


def _split_for_limits(path, chain, u, Q, ss, bad, j, max_step):
    """IK samples added at the midpoints of the intervals that the output intervals bad (indices
    into ss) touch, where the joint spline between the samples passes joint j's limit; PlanError
    if the path itself does there (no IK solution within the limits)."""
    idx = limit_intervals(u, ss, bad)
    um = 0.5 * (u[idx] + u[idx + 1])
    F = path.frames(um)
    add = []
    for k, i in enumerate(idx):
        try:
            add.append(np.asarray(chain.ik(F[k], Q[i], max_step=max_step)))
        except RuntimeError as e:
            raise limit_error(chain, j) from e
    order = np.argsort(np.concatenate([u, um]), kind='stable')
    return (
        np.concatenate([u, um])[order],
        np.concatenate([Q, np.array(add)])[order],
    )


# how close to a singularity a pose counts as "at" it, for the branch-change warning
SING_WRIST_RAD, SING_ELBOW_RAD, SING_SHOULDER_M = 0.1, 0.1, 0.05
BRANCH_START_FRACTION = (
    0.05  # a branch change within this part of the move: "starts with"
)


# the joints that swing fast close to each singularity (indices)
SINGULAR_JOINTS = dict(wrist=(3, 5), shoulder=(0, 3, 5), elbow=(1, 2))


def singularity_at(chain, q):
    """Which singularity the pose q is near: 'wrist' (J5 near 0), 'elbow' (stretched), 'shoulder'
    (the wrist point above the base axis), or None. Needs the closed-form chain's geometry
    (ik_za6.FastChain, also behind a ToolChain); None for other chains."""
    q = np.asarray(q, float)
    dph, arm = getattr(chain, 'dph', None), getattr(chain, '_arm', None)
    near = {'wrist': abs(float(q[4])) / SING_WRIST_RAD}
    if dph is not None and arm is not None:
        near['elbow'] = abs(_wrap(float(q[2]) - dph)) / SING_ELBOW_RAD
        P, _ = arm(float(q[0]), float(q[1]), float(q[2]))
        near['shoulder'] = (
            abs(math.cos(q[0]) * P[0] + math.sin(q[0]) * P[1]) / SING_SHOULDER_M
        )
    which = min(near, key=near.get)
    return which if near[which] < 1.0 else None


def _wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


_BRANCH_POSE = {
    'wrist': ('the wrist almost straight (J5 near 0)', 'flip the wrist'),
    'elbow': ('the elbow almost fully stretched', 'bend the elbow'),
    'shoulder': ('the wrist right above the base axis', 'swing the base'),
    None: ('the arm in a singular pose', 'change its configuration'),
}


def branch_change_text(chain, q, at_start):
    """Warning text for a branch change at the pose q (_refine's info['branch']): the arm can
    turn either way there, so the move may run differently from run to run; in robot terms.
    at_start: the pose is at the start of the move (else somewhere along it)."""
    pose, verb = _BRANCH_POSE[singularity_at(chain, q)]
    if at_start:
        return (
            f'the move starts with {pose}, where the arm can turn either way; it may '
            f'{verb} differently from run to run. Start this move from a point away from '
            'that pose.'
        )
    return (
        f'the move passes through a pose with {pose}, where the arm can turn either way; it '
        f'may {verb} differently from run to run. Add a waypoint to go around that pose.'
    )


STATIONARY_S = (
    0.01  # duration of the trajectory for a move to where the robot already is
)


def _stationary(q0, t_start, **extra):
    """A move whose target is the current position: a two-point trajectory that holds q0 (Pilz also
    returns a trivial plan here, so robot programs that loop back to their start point keep running).
    """
    q = np.vstack([q0, q0])
    z = np.zeros_like(q)
    d = dict(
        t=np.array([0.0, STATIONARY_S]),
        q=q,
        qd=z,
        qdd=z,
        u=np.zeros(2),
        duration=STATIONARY_S,
        iters=0,
        n_samples=2,
        ratios=(0.0, 0.0, 0.0),
        pos_dev_m=0.0,
        rot_dev_rad=0.0,
        t_total=time.perf_counter() - t_start,
        end_err_rad=0.0,
        stationary=True,
    )
    d.update(extra)
    return d


def plan_single(
    path,
    chain,
    q0,
    vlim,
    alim,
    cart,
    vs,
    acc,
    opts,
    max_step=0.05,
    jvel=None,
    jacc=None,
    duration=0.0,
):
    """vs, acc: velocity and acceleration scale of the Cartesian limits. jvel, jacc: scale of the
    joint velocity and acceleration limits and of the rotation limits (None: vs, acc, so that the
    scales slow the move proportionally also where the joint limits or the rotation limits bind;
    1.0 for an absolute feed, which is then held wherever the joint limits allow it).
    duration (s, duration= on a move): a move planned faster than this is stretched uniformly in
    time to take that long (rounded up to the sample grid): the path is unchanged, velocities
    scale by 1/k, accelerations by 1/k^2 and jerk by 1/k^3 (k = 'stretch' in the result), so the
    limits still hold. A move that cannot be that fast keeps its planned duration ('fastest'), as
    with Pilz. A move to the current position stays a no-op.
    """
    t_start = time.perf_counter()
    if path.U < 1e-9:
        q0 = np.asarray(q0, float)
        return _stationary(
            q0,
            t_start,
            u_report=np.zeros(2),
            s_tcp=np.zeros(2),
            tcp_speed_max=0.0,
            t_ik=0.0,
            t_plan=0.0,
            speed_scale_min=1.0,
            accel_scale_min=1.0,
        )
    vlim, alim = np.asarray(vlim, float), np.asarray(alim, float)
    jv, ja = vs if jvel is None else jvel, acc if jacc is None else jacc
    ik_info = {}
    u, Q = _ik_samples(
        path, chain, np.asarray(q0, float), max_step, info=ik_info
    )
    t_ik = time.perf_counter() - t_start
    # tangential: translation and rotation limits; normal (arcs): the translation limit
    per_u = hasattr(
        path, 'omega'
    )  # pose paths: the rotation rate varies along the path
    a_tan_all = path.accel_cap(acc, cart, ja)
    a_nrm = acc * cart['max_trans_acc']
    jlim = opts.jerk_factor * alim / max(opts.jerk_window, PL.MIN_JERK_WINDOW)

    def timed(u, Q):
        """topp + retime of the samples (u, Q), retried with windowed slow-downs."""
        xyz = path.xyz(u)
        cap0 = path.speed_cap(u, vs, cart, jv)
        n = len(u)
        a_tan = path.accel_cap(acc, cart, ja, u=u) if per_u else a_tan_all
        vsc, asc = np.ones(n), np.ones(n)
        info = {}
        for it in range(RETRY):
            # the scalings apply to the Cartesian limits and (jv, ja) to the joint limits; the 95 %
            # interpolation check is against the full joint limits
            # topp works to TOPP_MARGIN of the joint limits (the check is at 95 %); where a joint
            # velocity limit binds (e.g. J4/J6 crossing the wrist singularity) the speed cap cannot
            # lower it, so after a few retries the joint bounds themselves come down with the worst
            # slow-down
            jm = TOPP_MARGIN * (float(vsc.min()) if it >= 4 else 1.0)
            sdot, lbl, _ = PL.topp(
                Q,
                u,
                xyz,
                cap0 * vsc,
                vlim * jm * jv,
                alim * TOPP_MARGIN * ja,
                a_nrm,
                asc,
                a_tan=a_tan,
                info=info,
            )
            tt, qs, qd, qdd, ss = PL.retime(Q, sdot, u, opts)
            rv, ra, rj = PL.interpolated_ratios(
                tt, qs, qd, qdd, vlim, alim, jlim
            )
            if max(rv.max(), ra.max()) <= 0.95 and (
                rj.max() <= 1.0 or it >= 10
            ):
                break
            for r, sc, lim, expo in (
                (rv, vsc, 0.95, 1.0),
                (ra, asc, 0.95, 1.0),
                (rj, vsc, 1.0, 1 / 3),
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
            it=it,
            sdot=sdot,
            cap0=cap0,
            vsc=vsc,
            asc=asc,
            info=info,
            a_tan=a_tan,
        )

    # the joint spline between the IK samples can pass a joint position limit where the samples
    # do not (J4/J6 swinging near the wrist singularity): refine there, or fail
    for _ in range(LIMIT_ROUNDS):
        T = timed(u, Q)
        ex, jx = limit_excess(
            T['tt'], T['qs'], T['qd'], T['qdd'], chain.lower, chain.upper
        )
        bad = np.where(ex > LIMIT_TOL_RAD)[0]
        if not len(bad):
            break
        j = int(jx[bad[np.argmax(ex[bad])]])
        u, Q = _split_for_limits(path, chain, u, Q, T['ss'], bad, j, max_step)
    else:
        raise limit_error(chain, j)
    tt, qs, qd, qdd, ss = (T[k] for k in ('tt', 'qs', 'qd', 'qdd', 'ss'))
    rv, ra, rj = T['ratios']
    it, sdot, cap0, vsc, asc, info, n = (
        T['it'],
        T['sdot'],
        T['cap0'],
        T['vsc'],
        T['asc'],
        T['info'],
        len(u),
    )
    fastest = float(tt[-1])
    stretched = {}
    if duration and duration > fastest:
        tt, qs, qd, qdd, ss = PL.retime(Q, sdot, u, opts, duration=duration)
        rv, ra, rj = PL.interpolated_ratios(tt, qs, qd, qdd, vlim, alim, jlim)
        stretched = dict(stretch=float(tt[-1]) / fastest)
    t_plan = time.perf_counter() - t_start
    # verify: FK at the output samples and between them (cubic in q), vs the path
    qsp = PL.CubicSpline(tt, qs, axis=0)
    tv = np.linspace(0, tt[-1], 4 * len(tt))
    R, P = chain.fk_batch(qsp(tv))
    pos_dev, rot_dev = path.deviation(P, R, np.interp(tv, tt, ss))
    v_tcp = np.linalg.norm(np.diff(P, axis=0), axis=1) / np.diff(tv)
    return dict(
        feed_drop=_feed_drop(
            path,
            chain,
            tt,
            qs,
            ss,
            u,
            cap0,
            vs,
            cart,
            info,
            a_nrm,
            T['a_tan'],
            opts,
        ),
        branch_warning=(
            branch_change_text(
                chain,
                ik_info['branch']['q'],
                ik_info['branch']['u'] <= BRANCH_START_FRACTION * path.U,
            )
            if 'branch' in ik_info
            else None
        ),
        _branch_kind=ik_info.get('branch', {}).get('kind'),
        fastest=fastest,
        **stretched,
        t=tt,
        q=qs,
        qd=qd,
        qdd=qdd,
        u=ss,
        u_report=path.u_report(ss),
        s_tcp=path.s_tcp(ss),
        duration=float(tt[-1]),
        iters=it,
        n_samples=n,
        ratios=(float(rv.max()), float(ra.max()), float(rj.max())),
        pos_dev_m=pos_dev,
        rot_dev_rad=rot_dev,
        tcp_speed_max=float(v_tcp.max()),
        t_ik=t_ik,
        t_plan=t_plan,
        t_total=time.perf_counter() - t_start,
        speed_scale_min=float(vsc.min()),
        accel_scale_min=float(asc.min()),
        end_err_rad=float(np.max(np.abs(qs[-1] - Q[-1]))),
    )


def _feed_drop(
    path, chain, tt, qs, ss, u, cap0, vs, cart, info, a_trans, a_tan, opts
):
    """The lowest planned TCP speed below the feed (feed.drops) as dict(speed, feed, cause[, peak]),
    or None if the move holds its feed (or, a pure rotation, has none). a_trans: the translation
    acceleration limit, a_tan: the tangential bound, scalar or per sample (below a_trans where
    the rotation caps it).
    """
    if path.pure_rot:
        return None
    n = len(u)
    feed = np.full(n, vs * cart['max_trans_vel'])
    mask = getattr(path, 'feed_check_mask', None)
    if (
        mask is not None
    ):  # pose paths: no feed on re-orientation stretches and rapids
        feed = np.where(mask(u), feed * path.feed_scale_at(u), np.nan)
    ones = np.ones(n)
    found = FD.drops(
        tt,
        chain.fk_xyz(qs),
        ss,
        u,
        feed,
        ones,
        info['xmax'],
        info['xmax_lbl'],
        np.where(
            cap0 < np.where(np.isfinite(feed), feed, np.inf) * (1 - 1e-9),
            FD.CAP_ROTATION,
            FD.CAP_FEED,
        ),
        np.full(n, FD.ON_ARC if path.kind == 'circ' else FD.ON_LINE),
        v_ref=FD.reference(
            u,
            path.xyz(u),
            np.where(np.isfinite(feed), feed, cap0),
            a_trans,
            ones,
            opts,
        ),
        spans=[(0.0, path.U)],
        rot_acc=np.broadcast_to(np.asarray(a_tan) < a_trans * (1 - 1e-9), (n,)),
    )
    return min(found, key=lambda d: d['speed'] / d['feed'], default=None)


def check_joint_target(q, chain):
    """PlanError if the joint target q lies outside the chain's joint limits (Pilz rejects such a
    goal as well; the collision check does not look at the joint bounds)."""
    for name, x, lo, hi in zip(chain.joint_names, q, chain.lower, chain.upper):
        if x < lo - 1e-9 or x > hi + 1e-9:
            raise PlanError(
                'limits',
                '{} target {:.1f} deg outside the joint limits ({:.1f} to {:.1f} deg)'.format(
                    name, np.degrees(x), np.degrees(lo), np.degrees(hi)
                ),
                joint=name,
                value_deg=float(np.degrees(x)),
                lower_deg=float(np.degrees(lo)),
                upper_deg=float(np.degrees(hi)),
            )


def plan_joint(q0, q1, vlim, alim, vs, acc, opts, n=400):
    """movej to a joint target: straight line in joint space (what Pilz PTP produces), velocity and
    acceleration scaled as a fraction of the joint limits (movej semantics), same timing and 95 %
    interpolation check as plan_single."""
    t_start = time.perf_counter()
    q0, q1 = np.asarray(q0, float), np.asarray(q1, float)
    vlim, alim = np.asarray(vlim, float), np.asarray(alim, float)
    span = float(np.max(np.abs(q1 - q0)))
    if span < 1e-9:
        return _stationary(q0, t_start)
    u = np.linspace(0.0, 1.0, n)
    Q = q0 + u[:, None] * (q1 - q0)
    xyz = np.zeros((n, 3))
    vv, aa = vlim * vs, alim * acc
    jlim = opts.jerk_factor * alim / max(opts.jerk_window, PL.MIN_JERK_WINDOW)
    sc_v = sc_a = TOPP_MARGIN
    for it in range(RETRY):
        sdot, _, _ = PL.topp(Q, u, xyz, 1e9, vv * sc_v, aa * sc_a, 1e9)
        tt, qs, qd, qdd, ss = PL.retime(Q, sdot, u, opts)
        rv, ra, rj = PL.interpolated_ratios(tt, qs, qd, qdd, vv, aa, jlim)
        if max(rv.max(), ra.max()) <= 0.95:
            break
        if rv.max() > 0.95:
            sc_v *= 0.95 / rv.max()
        if ra.max() > 0.95:
            sc_a *= 0.95 / ra.max()
    else:
        raise PlanError(
            'limits', 'cannot time the joint move within the limits'
        )
    return dict(
        t=tt,
        q=qs,
        qd=qd,
        qdd=qdd,
        u=ss,
        duration=float(tt[-1]),
        iters=it,
        n_samples=n,
        ratios=(float(rv.max()), float(ra.max()), float(rj.max())),
        pos_dev_m=0.0,
        rot_dev_rad=0.0,
        t_total=time.perf_counter() - t_start,
        end_err_rad=float(np.max(np.abs(qs[-1] - q1))),
    )
