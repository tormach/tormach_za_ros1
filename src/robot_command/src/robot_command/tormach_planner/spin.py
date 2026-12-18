"""tormach_planner: spin optimisation for 5-axis pose paths, and the pose-path planning entry.

A 5-axis path fixes the TCP position and the tool axis; the rotation about the axis (the spin)
is free. optimise_spin picks a smooth spin profile along the path by dynamic programming:
nodes every node_du along u, a grid of n_spin spin angles per node, and at each node and
angle every IK configuration inside the joint limits (closed-form ZA6 IK, all branches and
J6 turns). The cost of a state is its distance from the joint limits (free within the inner
part of each range, rising to the limit, infinite beyond the margin) and its closeness to the
wrist, elbow and shoulder singularities; the cost of a step is the joint motion, scaled by the
joint speed limits (a proxy for time), plus the spin change, and infinite for a jump (a branch
change). The best chain of states (Viterbi) is then refined continuously (golden section on
each node's spin, seeded IK) and splined (natural cubic, C2) into the spin profile. The
result is deterministic: the same path, limits and start pose give the same profile.

plan_pose_path plans a pose path as one move from rest to rest through single.plan_single.
"""

import math
import time

import numpy as np
import PyKDL as kdl

from .pose_path import PosePath  # noqa: F401  (re-exported for callers)
from .single import PlanError, plan_single

N_SPIN = 36  # spin angles per node (10 deg)
NODE_DU = 0.005  # node spacing along u (m)
MIN_NODES, MAX_NODES = 8, 240
LIMIT_MARGIN_RAD = math.radians(
    3.0
)  # states closer than this to a joint limit are infeasible
LIMIT_FREE = (
    0.7  # fraction of the half range (inside the margin) that costs nothing
)
W_LIMIT = 4.0  # cost at the margin of a joint limit
W_SING = 3.0  # cost at a singularity
SING_WRIST_RAD, SING_ELBOW_RAD, SING_SHOULDER_M = (
    0.35,
    0.35,
    0.12,
)  # where the cost sets in
W_SPIN = 0.5  # cost of a spin change of 1 rad between nodes
W_START = (
    0.2  # cost of 1 (scaled) rad between the first node and the start joints
)
JUMP_MAX_RAD = 0.6  # a joint moving more than this between nodes: a branch change, not allowed
REFINE_SWEEPS = 2
REFRESH_EVERY = 12  # nodes between full enumerations of the IK configurations
TRACK_DEPTH = (
    3  # bisections of a node step when a joint moves more than JUMP_MAX_RAD
)
GOLDEN_ITERS = 12


def _wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


def state_costs(chain, Q, lower, upper):
    """Per row of Q (m, 6): the joint-limit and singularity costs (m,), inf where a joint is
    within LIMIT_MARGIN_RAD of a limit."""
    Q = np.asarray(Q, float).reshape(-1, 6)
    lo, hi = lower + LIMIT_MARGIN_RAD, upper - LIMIT_MARGIN_RAD
    mid, half = 0.5 * (lo + hi), 0.5 * (hi - lo)
    x = np.abs(Q - mid) / half
    lim = W_LIMIT * np.sum(
        np.maximum(0.0, (x - LIMIT_FREE) / (1 - LIMIT_FREE)) ** 2, axis=1
    )
    lim = np.where(np.any(x > 1.0, axis=1), np.inf, lim)
    sing = np.maximum(0.0, 1 - np.abs(Q[:, 4]) / SING_WRIST_RAD) ** 2
    dph, arm = getattr(chain, 'dph', None), getattr(chain, '_arm', None)
    if dph is not None and arm is not None:
        el = np.abs(_wrap(Q[:, 2] - dph))
        sing = sing + np.maximum(0.0, 1 - el / SING_ELBOW_RAD) ** 2
        reach = np.empty(len(Q))
        for i, q in enumerate(Q):
            P, _ = arm(float(q[0]), float(q[1]), float(q[2]))
            reach[i] = abs(math.cos(q[0]) * P[0] + math.sin(q[0]) * P[1])
        sing = sing + np.maximum(0.0, 1 - reach / SING_SHOULDER_M) ** 2
    return lim + W_SING * sing


def _step_costs(Qa, Qb, dphi, vlim):
    """Cost matrix (len(Qa), len(Qb)) of stepping from the states Qa to Qb (joint motion, scaled
    by the speed limits, plus the spin changes dphi, broadcast to the matrix), inf for a jump.
    """
    dq = Qb[None, :, :] - Qa[:, None, :]
    c = np.sum((dq / vlim) ** 2, axis=2) + W_SPIN * np.asarray(dphi, float) ** 2
    return np.where(np.max(np.abs(dq), axis=2) > JUMP_MAX_RAD, np.inf, c)


def _track(chain, path, ua, ub, phi, qa, depth=0):
    """The joints at (ub, phi) continuous from qa at ua: seeded IK, bisecting the step where a
    joint moves more than JUMP_MAX_RAD in one go (a wrist swing near the singularity is
    continuous although large); None where the state leaves the limits or changes branch.
    """
    f = path.frames_with_spin(np.array([ub]), np.array([phi]))[0]
    try:
        return np.asarray(chain.ik(f, qa, max_step=JUMP_MAX_RAD), float)
    except RuntimeError:
        if depth >= TRACK_DEPTH:
            return _wrist_swing(chain, f, qa)
    um = 0.5 * (ua + ub)
    qm = _track(chain, path, ua, um, phi, qa, depth + 1)
    if qm is None:
        return None
    return _track(chain, path, um, ub, phi, qm, depth + 1)


def _wrist_swing(chain, f, qa):
    """The continuation of qa at the frame f through a wrist singularity: the tool axis passes
    the forearm axis and J4 and J6 swing (up to half a turn, in opposite directions) while J5
    stays small and the arm joints move little. Such a step is continuous, however finely it is
    cut, so it is accepted; anything else (a branch change) is not: None."""
    try:
        q = np.asarray(chain.ik(f, qa, max_step=2 * math.pi), float)
    except RuntimeError:
        return None
    dq = q - np.asarray(qa, float)
    if (
        np.max(np.abs(dq[:3])) < JUMP_MAX_RAD
        and max(abs(float(q[4])), abs(float(qa[4]))) < SING_WRIST_RAD
        and abs(float(dq[3] + dq[5])) < JUMP_MAX_RAD
    ):
        return q
    return None


def _no_spin_error(
    path, chain, u, k, lower, upper, phis, spin_range=None, q0=None, prev=None
):
    """PlanError for a node where no spin angle (of phis) has a feasible configuration, saying
    why. The joint named is the one that the solutions on the arm branch being planned leave:
    the branch of the start joints q0, or, when none of the previous node's states prev is on
    it, that of the state nearest q0 (all solutions without q0 or when none is on the branch).
    """
    F = path.frames_with_spin(np.full(len(phis), u), phis)
    tool_inv = getattr(
        chain, '_inv', None
    )  # a ToolChain: the closed-form IK takes tool0 frames
    sols = (
        [
            q
            for f in F
            for q in chain.all_solutions(
                f if tool_inv is None else f * tool_inv
            )
        ]
        if hasattr(chain, 'all_solutions')
        else []
    )
    at = f'at {1e3 * u:.1f} mm along the path (point {k + 1})'
    every = (
        'every spin angle'
        if spin_range is None
        else 'every spin angle in spin_range '
        f'({math.degrees(spin_range[0]):.0f} to {math.degrees(spin_range[1]):.0f} deg)'
    )
    if not sols:
        raise PlanError(
            'spin',
            f'the pose {at} is out of reach for {every}',
            at_u=float(u),
        )
    # the joint that most often cannot be brought inside its limits (with the margin), on the
    # arm branch being planned: the other branches' limits do not stop the robot's
    branch, own = getattr(chain, 'branch_of', None), []
    if q0 is not None and branch is not None:
        arm = branch(q0)[:2]
        prev = [] if prev is None else list(prev)
        if prev and all(branch(q)[:2] != arm for q in prev):
            arm = branch(min(prev, key=lambda q: float(np.sum((q - q0) ** 2))))[
                :2
            ]
        own = [q for q in sols if branch(q)[:2] == arm]
        sols = own or sols
    worst = np.zeros(6, int)
    for q in sols:
        qa = np.asarray(q)
        for j in range(6):
            cand = qa[j] + 2 * math.pi * np.arange(-3, 4)
            if not np.any(
                (cand >= lower[j] + LIMIT_MARGIN_RAD)
                & (cand <= upper[j] - LIMIT_MARGIN_RAD)
            ):
                worst[j] += 1
    j = int(np.argmax(worst))
    raise PlanError(
        'spin',
        f'no spin angle{"" if spin_range is None else " in spin_range"} keeps the path within the '
        f'joint limits {at} (every solution{" on the arm branch planned" if own else ""} leaves the '
        f'limits of {chain.joint_names[j]}, with a {math.degrees(LIMIT_MARGIN_RAD):.0f} deg margin)',
        at_u=float(u),
        joint=chain.joint_names[j],
    )


def spin_grid(n_spin=N_SPIN, spin_offset=0.0, spin_range=None):
    """The spin angles the optimiser tries at each node: the full turn in n_spin steps, or,
    with spin_range=(lo, hi) (rad, relative to spin_offset), that interval at the same or a
    finer spacing, ends included. Returns (angles, full_turn)."""
    if spin_range is None:
        return (
            spin_offset + np.linspace(0, 2 * math.pi, n_spin, endpoint=False),
            True,
        )
    lo, hi = (float(x) for x in spin_range)
    if not lo <= hi or hi - lo >= 2 * math.pi:
        raise ValueError(
            'spin_range must be (low, high) with low <= high and less than a full turn apart'
        )
    n = max(1, int(math.ceil((hi - lo) / (2 * math.pi / n_spin)))) + 1
    return spin_offset + np.linspace(lo, hi, n), False


def optimise_spin(
    path,
    chain,
    q0,
    vlim,
    n_spin=N_SPIN,
    node_du=NODE_DU,
    refine=True,
    spin_offset=0.0,
    spin_range=None,
    phi_start=None,
    end=None,
):
    """A smooth spin profile for the pose path (see the module docstring). Returns
    dict(u_nodes, phi_nodes, Q_nodes, cost, t_spin, n_states); the profile is set on the path.
    q0: the start joints (the first node prefers configurations near it). phi_start (rad): the
    robot is at the path's first pose with this spin, in the configuration q0: the profile starts
    there (the first node has that one state) and is optimised from there; phi_start must lie in
    spin_range if one is given. end=(phi_end, q_end): the path must end at its last pose with
    this spin in this configuration (the last node has that one state), so that what follows
    continues from there without a move; phi_end must lie in spin_range too. Raises PlanError
    ('spin') when no continuous spin keeps the path inside the joint limits, or none reaches the
    end given."""
    t0 = time.perf_counter()
    q0, vlim = np.asarray(q0, float), np.asarray(vlim, float)
    lower, upper = np.asarray(chain.lower, float), np.asarray(
        chain.upper, float
    )
    n_nodes = int(np.clip(round(path.U / node_du) + 1, MIN_NODES, MAX_NODES))
    u_nodes = np.linspace(0.0, path.U, n_nodes)
    phis, full_turn = spin_grid(n_spin, spin_offset, spin_range)
    n_spin = len(phis)
    if phi_start is not None:
        phi_start = float(phi_start)
        if not full_turn and not (
            phis[0] - 1e-9 <= phi_start <= phis[-1] + 1e-9
        ):
            raise PlanError(
                'spin',
                'the spin at the start of the path ({:.0f} deg) is outside spin_range '
                '({:.0f} to {:.0f} deg)'.format(
                    math.degrees(phi_start - spin_offset),
                    math.degrees(spin_range[0]),
                    math.degrees(spin_range[1]),
                ),
                at_u=0.0,
                start_outside_range=True,
            )
    j_end = None
    if end is not None:
        phi_end, q_end = float(end[0]), np.asarray(end[1], float)
        if not full_turn and not (phis[0] - 1e-9 <= phi_end <= phis[-1] + 1e-9):
            raise PlanError(
                'spin',
                'the spin at the end of the path ({:.0f} deg) is outside spin_range '
                '({:.0f} to {:.0f} deg)'.format(
                    math.degrees(phi_end - spin_offset),
                    math.degrees(spin_range[0]),
                    math.degrees(spin_range[1]),
                ),
                at_u=float(path.U),
                start_outside_range=True,
            )
        j_end = int(np.argmin(np.abs(_wrap(phis - phi_end))))
    # states per node: (spin angle, joints, cost, spin index). The first node and every
    # REFRESH_EVERY-th take every in-limit configuration (closed-form IK, all branches); the
    # others continue the previous node's states of the same spin angle with seeded IK (the
    # planner's own continuation), which is much cheaper and keeps each state on its branch
    states = []
    n_states = 0
    for k, u in enumerate(u_nodes):
        if k == 0 and phi_start is not None:
            # the robot is at the first pose with this spin: the one state of the first node
            # (accepted even within the limit margin: it is where the robot is); it carries the
            # index of the nearest grid angle so that the second node tracks from it
            j0 = int(np.argmin(np.abs(_wrap(phis - phi_start))))
            c0 = state_costs(chain, q0[None, :], lower, upper)
            states.append(
                (
                    np.array([phi_start]),
                    q0[None, :].copy(),
                    np.where(np.isfinite(c0), c0, W_LIMIT),
                    np.array([j0]),
                    np.array([-1]),
                )
            )
            n_states += 1
            continue
        if k == n_nodes - 1 and j_end is not None:
            # the path ends in q_end with the spin phi_end: the one state of the last node, its
            # parent the previous node's state that tracks to it (else linked by the step cost)
            prev = states[-1]
            nb = [j_end - 1, j_end, j_end + 1]
            nb = (
                [i % n_spin for i in nb]
                if full_turn
                else [i for i in nb if 0 <= i < n_spin]
            )
            parent = -1
            for i in np.flatnonzero(np.isin(prev[3], nb)):
                q = _track(chain, path, u_nodes[k - 1], u, phi_end, prev[1][i])
                if q is not None and np.max(np.abs(q - q_end)) < 1e-3:
                    parent = int(i)
                    break
            c_end = state_costs(chain, q_end[None, :], lower, upper)
            states.append(
                (
                    np.array([phi_end]),
                    q_end[None, :].copy(),
                    np.where(np.isfinite(c_end), c_end, W_LIMIT),
                    np.array([j_end]),
                    np.array([parent]),
                )
            )
            n_states += 1
            continue
        F = path.frames_with_spin(np.full(n_spin, u), phis)
        prev = states[-1] if states else None
        tracked = [
            [] for _ in F
        ]  # per spin: (joints, index of the previous node's state)
        if prev is not None:
            for j, f in enumerate(F):
                seeds = np.flatnonzero(prev[3] == j)
                if not len(seeds):
                    nb = [j - 1, j + 1]
                    nb = (
                        [i % n_spin for i in nb]
                        if full_turn
                        else [i for i in nb if 0 <= i < n_spin]
                    )
                    seeds = np.flatnonzero(np.isin(prev[3], nb))
                for i in seeds:
                    q = _track(
                        chain, path, u_nodes[k - 1], u, phis[j], prev[1][i]
                    )
                    if q is not None:
                        tracked[j].append((q, int(i)))

        def collect(full):
            """The node's states: the tracked ones and, full, every in-limit configuration;
            those outside the limit margin dropped."""
            ph, Q, jj, par = [], [], [], []
            for j, f in enumerate(F):
                sols = tracked[j]
                if full:
                    sols = sols + [
                        (np.asarray(q, float), -1)
                        for q in chain.configurations(f, q0)
                    ]
                kept = []
                for q, i in sols:
                    if not any(np.max(np.abs(q - o)) < 1e-3 for o in kept):
                        kept.append(q)
                        ph.append(phis[j])
                        Q.append(q)
                        jj.append(j)
                        par.append(i)
            if not Q:
                return (
                    np.zeros(0),
                    np.zeros((0, 6)),
                    np.zeros(0),
                    np.zeros(0, int),
                    np.zeros(0, int),
                )
            Q = np.array(Q)
            c = state_costs(chain, Q, lower, upper)
            ok = np.isfinite(c)
            return (
                np.array(ph)[ok],
                Q[ok],
                c[ok],
                np.array(jj)[ok],
                np.array(par)[ok],
            )

        # a full enumeration at the first node, periodically, and when every tracked state
        # ended (the DP then reports the break in continuity, not a reach failure)
        full = k % REFRESH_EVERY == 0
        ph, Q, c, jj, par = collect(full)
        if not len(Q) and not full:
            ph, Q, c, jj, par = collect(True)
        if not len(Q):
            _no_spin_error(
                path,
                chain,
                u,
                k,
                lower,
                upper,
                phis,
                None if full_turn else spin_range,
                q0=q0,
                prev=states[-1][1] if states else None,
            )
        states.append((ph, Q, c, jj, par))
        n_states += len(Q)
    # Viterbi
    ph, Q, c, _, _ = states[0]
    total = c + W_START * np.sum(((Q - q0) / vlim) ** 2, axis=1)
    back = []
    for k in range(1, n_nodes):
        ph1, Q1, c1, _, par1 = states[k]
        dphi = _wrap(ph1[None, :] - ph[:, None])
        step = _step_costs(Q, Q1, dphi, vlim)
        # a tracked state is continuous from its parent even where a joint moves a lot (a
        # wrist swing near the singularity): that link is allowed, at its motion cost
        link = np.flatnonzero(par1 >= 0)
        if len(link):
            pa = par1[link]
            step[pa, link] = (
                np.sum(((Q1[link] - Q[pa]) / vlim) ** 2, axis=1)
                + W_SPIN * dphi[pa, link] ** 2
            )
        cand = total[:, None] + step
        arg = np.argmin(cand, axis=0)
        total = cand[arg, np.arange(len(Q1))] + c1
        back.append(arg)
        ph, Q = ph1, Q1
        if not np.isfinite(total).any():
            raise PlanError(
                'spin',
                'no continuous spin keeps the path within the joint limits: between '
                f'{1e3 * u_nodes[k - 1]:.1f} and {1e3 * u_nodes[k]:.1f} mm along the path (points '
                f'{k} and {k + 1}) every configuration leaves the limits or changes branch'
                + (
                    ', or reaches the configuration the path must end in'
                    if k == n_nodes - 1 and j_end is not None
                    else ''
                )
                + '. Start the path from a different configuration, or split it there.',
                at_u=float(u_nodes[k]),
            )
    i = int(np.argmin(total))
    idx = [i]
    for arg in reversed(back):
        i = int(arg[i])
        idx.append(i)
    idx.reverse()
    phi_nodes = np.array([states[k][0][i] for k, i in enumerate(idx)])
    Q_nodes = np.array([states[k][1][i] for k, i in enumerate(idx)])
    cost = float(total[idx[-1]])
    phi_nodes = np.unwrap(phi_nodes)
    if refine:
        phi_nodes, Q_nodes = _refine_spin(
            path,
            chain,
            u_nodes,
            phi_nodes,
            Q_nodes,
            vlim,
            lower,
            upper,
            2 * math.pi / N_SPIN,
            q0,
            bounds=None if full_turn else (phis[0], phis[-1]),
            first=1 if phi_start is not None else 0,
            last=1 if j_end is not None else 0,
        )
    path.set_spin_profile(u_nodes, phi_nodes)
    return dict(
        u_nodes=u_nodes,
        phi_nodes=phi_nodes,
        Q_nodes=Q_nodes,
        cost=cost,
        t_spin=time.perf_counter() - t0,
        n_states=n_states,
    )


def _refine_spin(
    path,
    chain,
    u_nodes,
    phi,
    Q,
    vlim,
    lower,
    upper,
    span,
    q0,
    bounds=None,
    first=0,
    last=0,
):
    """Gauss-Seidel sweeps over the nodes from node `first` on (0, or 1 when the start is the
    robot's own spin) to the last `last` nodes (1 when the end is given): each node's spin
    minimised continuously within +-span/2 of its value (golden section, seeded IK on the
    node's own branch), neighbours held. Keeps the profile continuous (a jump rejects the
    candidate)."""
    phi, Q = phi.copy(), Q.copy()
    n = len(u_nodes)
    gr = (math.sqrt(5) - 1) / 2
    Pn, Bn = path.xyz(u_nodes), path.base_rot_batch(u_nodes)

    def cost_at(k, p):
        c, s = math.cos(p), math.sin(p)
        R = Bn[k] @ np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])
        f = kdl.Frame(kdl.Rotation(*R.ravel()), kdl.Vector(*Pn[k]))
        try:
            q = np.asarray(chain.ik(f, Q[k], max_step=JUMP_MAX_RAD), float)
        except RuntimeError:
            return math.inf, None
        c = float(state_costs(chain, q[None, :], lower, upper)[0])
        if not math.isfinite(c):
            return math.inf, None
        if k > 0:
            c += float(
                _step_costs(
                    Q[k - 1][None, :],
                    q[None, :],
                    np.array([p - phi[k - 1]]),
                    vlim,
                )[0, 0]
            )
        else:
            c += W_START * float(np.sum(((q - q0) / vlim) ** 2))
        if k < n - 1:
            c += float(
                _step_costs(
                    q[None, :],
                    Q[k + 1][None, :],
                    np.array([phi[k + 1] - p]),
                    vlim,
                )[0, 0]
            )
        return c, q

    for _ in range(REFINE_SWEEPS):
        for k in range(first, n - last):
            a, b = phi[k] - 0.5 * span, phi[k] + 0.5 * span
            if bounds is not None:  # stay inside spin_range
                a, b = max(a, bounds[0]), min(b, bounds[1])
            x1, x2 = b - gr * (b - a), a + gr * (b - a)
            f1, f2 = cost_at(k, x1), cost_at(k, x2)
            for _ in range(GOLDEN_ITERS):
                if f1[0] <= f2[0]:
                    b, x2, f2 = x2, x1, f1
                    x1 = b - gr * (b - a)
                    f1 = cost_at(k, x1)
                else:
                    a, x1, f1 = x1, x2, f2
                    x2 = a + gr * (b - a)
                    f2 = cost_at(k, x2)
            best = min((f1, x1), (f2, x2), key=lambda t: t[0][0])
            cur = cost_at(k, phi[k])
            if best[0][0] < cur[0] and best[0][1] is not None:
                phi[k], Q[k] = best[1], best[0][1]
            elif cur[1] is not None:
                Q[k] = cur[1]
    return phi, Q


def plan_pose_path(
    path,
    chain,
    q0,
    vlim,
    alim,
    cart,
    vs,
    acc,
    opts,
    spin='auto',
    spin_offset=0.0,
    spin_range=None,
    max_step=0.05,
    jvel=None,
    jacc=None,
    duration=0.0,
    n_spin=N_SPIN,
    node_du=NODE_DU,
    phi_start=None,
    suggest=True,
    end=None,
):
    """Plan the pose path as one move from rest to rest (single.plan_single). spin: 'auto'
    (optimise_spin), 'path', or a constant angle (rad); ignored for 6-axis input. With 'auto',
    spin_range=(lo, hi) (rad) keeps the spin within lo..hi of spin_offset (e.g. a hose kept on
    one side); without it the whole turn is open. The move starts
    at the path's first pose in the configuration q_start: the robot's current joints q0 if they
    are there, else (the spin is free, or the robot is elsewhere) the in-limit configuration
    nearest to q0, and the caller moves the robot there first (result 'q_start' and
    'at_start'). phi_start (rad): the robot is at the first pose, in q0, with this spin (a robot
    program's path starts where the robot is): 'auto' optimises from it, 'path' and a constant
    spin blend into their spin over the first programmed move (PosePath.set_lead_in). When
    'auto' fails with a pinned start or a spin_range, suggest (default) searches once more
    without them; a start spin or range that works is given with the error as
    info['suggest'] = dict(start=rad relative to phi_start, or range=(lo, hi) rad relative to
    spin_offset). end=(phi_end, q_end), 'auto' only: the path ends at its last pose with this
    spin in this configuration (optimise_spin), so that what follows continues from there
    without a move. Result: plan_single's dict plus q_start, at_start, spin (dict) and
    spline_dev_m."""
    t0 = time.perf_counter()
    q0 = np.asarray(q0, float)
    spin_info = dict(mode='fixed' if path.has_orientation else spin)
    if spin_range is not None and spin != 'auto':
        raise ValueError("spin_range applies to spin='auto' only")
    if not path.has_orientation:
        if spin == 'auto':
            kw = dict(n_spin=n_spin, node_du=node_du, spin_offset=spin_offset)
            try:
                spin_info.update(
                    optimise_spin(
                        path,
                        chain,
                        q0,
                        vlim,
                        spin_range=spin_range,
                        phi_start=phi_start,
                        end=end,
                        **kw,
                    )
                )
            except PlanError as e:
                if e.kind == 'spin' and suggest and end is None:
                    e.info['suggest'] = _suggest(
                        path, chain, q0, vlim, spin_range, phi_start, kw
                    )
                raise
            q_start = spin_info.pop('Q_nodes')[0]
        else:
            path.set_spin(spin, spin_offset)
            if phi_start is not None:
                path.set_lead_in(phi_start)
            q_start = _start_joints(path, chain, q0)
    else:
        q_start = _start_joints(path, chain, q0)
    at_start = bool(np.max(np.abs(q_start - q0)) < 1e-3)
    if at_start:
        q_start = q0
    res = plan_single(
        path,
        chain,
        q_start,
        vlim,
        alim,
        cart,
        vs,
        acc,
        opts,
        max_step=max_step,
        jvel=jvel,
        jacc=jacc,
        duration=duration,
    )
    res.update(
        q_start=q_start,
        at_start=at_start,
        spin=spin_info,
        spline_dev_m=getattr(path, 'spline_dev_m', 0.0),
        t_total=time.perf_counter() - t0,
    )
    return res


def _suggest(path, chain, q0, vlim, spin_range, phi_start, kw):
    """What would make a failed 'auto' path plannable: with the start pinned to phi_start, the
    start spin of a free-start profile (dict(start=rad relative to phi_start)); with a
    spin_range, the span of a profile planned without it (dict(range=(lo, hi) rad relative to
    spin_offset)); the two combined when both were set; None when nothing helps.
    """
    p = path
    try:
        if phi_start is not None:
            r = optimise_spin(p, chain, q0, vlim, spin_range=spin_range, **kw)
            return dict(start=_wrap(float(r['phi_nodes'][0]) - phi_start))
        if spin_range is not None:
            r = optimise_spin(p, chain, q0, vlim, **kw)
            return dict(range=_span(r['phi_nodes'], kw['spin_offset']))
        return None
    except PlanError:
        pass
    if phi_start is not None and spin_range is not None:
        try:
            r = optimise_spin(p, chain, q0, vlim, **kw)
            return dict(
                start=_wrap(float(r['phi_nodes'][0]) - phi_start),
                range=_span(r['phi_nodes'], kw['spin_offset']),
            )
        except PlanError:
            pass
    return None


def _span(phi_nodes, spin_offset):
    """(lo, hi) of a spin profile relative to spin_offset, rounded outward to 5 deg."""
    phi = np.asarray(phi_nodes, float) - spin_offset
    step = math.radians(5)
    lo = math.floor(float(phi.min()) / step) * step
    hi = math.ceil(float(phi.max()) / step) * step
    return (lo, hi)


def _start_joints(path, chain, q0):
    """The in-limit configuration of the path's first pose nearest to q0 (q0 itself if it is
    there), or PlanError."""
    f0 = path.frames(np.zeros(1))[0]
    try:
        return np.asarray(chain.ik(f0, q0, max_step=1e-3), float)
    except RuntimeError:
        pass
    sols = chain.configurations(f0, q0)
    if not sols:
        d = chain.diagnose(f0, q0, 1e-3)
        raise PlanError(
            'ik',
            d.get('message') or 'the start of the path is out of reach',
            at_u=0.0,
            diag=d,
        )
    return np.asarray(sols[0], float)
