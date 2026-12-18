"""run_gcode: 5-axis operations (moves with tool vectors, parser: G0/G1 X Y Z I J K).

An operation in which any move carries a tool vector is planned with tormach_planner's pose paths
instead of the 3-axis pipeline of planner.py: its moves become ONE dense list of points (the end
of every move, arcs sampled, lines with a turning tool subdivided), each with its tool vector
(a move without one: the tool points straight down), cut into groups where the tool must stop
(G61.1 after every move, G61 or a corner sharper than opts.corner_deg: a smooth path cannot turn
a corner) and each group planned as one smooth path through its points
(tormach_planner.pose_path.PosePath, the G64 P tolerance bounding its departure from the
straight lines between the points) with the spin (the rotation of the tool about its axis) by
opts.spin_mode: 'fixed' holds the spin at opts.spin_deg (counted from the user frame's X axis,
transported along the path without twist) and 'auto' lets the planner choose it within
opts.spin_range_deg (tormach_planner.spin). Where the previous operation ends at the operation's
first pose (seed), the path continues from the spin the robot has there, so that the operation
starts without a joint move (as the later groups continue from the previous group); when it
cannot, or there is no such seed, the operation starts at the configuration the planner chose
(a warning when it is a change) and run_gcode moves the robot there with a joint move, as for
every operation. The feed of each move is held where the joints allow it; where they do not,
the drop is a warning (OperationPlan.warnings, with the line and the point).
"""

import math

import numpy as np
import PyKDL as kdl

from ..tormach_planner import ros_glue
from ..tormach_planner.pose_path import PosePath
from ..tormach_planner.single import PlanError, ToolChain
from ..tormach_planner.spin import plan_pose_path
from .parser import arc_points
from .planner import (
    OperationPlan,
    PlanOptions,
    REFERENCE_SEED,
    interpolated_peaks,
)

DOWN = (
    0.0,
    0.0,
    1.0,
)  # a move without a tool vector: the tool points straight down
LINE_STEP_DEG = 1.0  # a line whose tool vector turns more than this is subdivided per degree
LINE_STEP_M = 0.01  # ... and at least every LINE_STEP_M along it
POSE_TOL_MIN = 1e-4  # the smooth path may depart at least this much (m) from the straight lines
WRIST_NEAR_RAD = 0.35  # |J5| below this at a speed drop: 'near the wrist singularity' is added
FLIP_J5_RAD = math.radians(2.0)  # J5 counts as bent to one side beyond this
FLIP_J4_RAD = math.radians(
    90.0
)  # a J4 turn larger than this swings the bent wrist around
STRETCH_TEXT = 'the robot holds its position while the tool turns (the point is where the previous one is)'


def is_pose_operation(moves):
    """True if any move of the operation carries a tool vector."""
    return any(m.vec is not None or m.vec_start is not None for m in moves)


def _points(moves, unit_m, opts):
    """The operation as dense points: [dict(p (m, user frame), v (unit), feed (m/s), line,
    pt, stop_after)], the start of the first move included (feed None). pt: the programmed
    point a dense point belongs to (the end of the operation's pt-th move, 0 its start): the
    one operator messages name."""
    pts = []
    m0 = moves[0]
    v0 = m0.vec_start or m0.vec or DOWN
    pts.append(
        dict(
            p=np.array(m0.start, float) * unit_m,
            v=np.array(v0, float),
            feed=None,
            line=m0.line,
            pt=0,
            stop=False,
        )
    )
    for i, m in enumerate(moves, 1):
        feed = (
            opts.rapid_mps
            if m.kind == 'rapid'
            else m.feed * opts.feed_scale * unit_m / 60.0
        )
        va = np.array(m.vec_start or m.vec or DOWN, float)
        vb = np.array(m.vec or DOWN, float)
        p0, p1 = np.array(m.start, float), np.array(m.end, float)
        if m.kind == 'arc':
            qs = [
                np.array(q, float)
                for q in arc_points(m, opts.chord_tol / unit_m)
            ]
        else:
            L = float(np.linalg.norm(p1 - p0)) * unit_m
            ang = math.degrees(
                math.acos(
                    float(
                        np.clip(
                            va @ vb / (np.linalg.norm(va) * np.linalg.norm(vb)),
                            -1,
                            1,
                        )
                    )
                )
            )
            n = max(
                1,
                int(math.ceil(ang / LINE_STEP_DEG)),
                int(math.ceil(L / LINE_STEP_M)),
            )
            qs = [p0 + (p1 - p0) * k / n for k in range(1, n + 1)]
        n = len(qs)
        for k, q in enumerate(qs, 1):
            # the tool vector turns evenly along the move (slerp between the end vectors)
            t = k / n
            dot = float(np.clip(va @ vb, -1, 1))
            th = math.acos(dot)
            if th < 1e-9:
                v = vb
            else:
                v = (
                    math.sin((1 - t) * th) * va + math.sin(t * th) * vb
                ) / math.sin(th)
            pts.append(
                dict(
                    p=q * unit_m,
                    v=v / np.linalg.norm(v),
                    feed=feed,
                    rapid=m.kind == 'rapid',
                    line=m.line,
                    pt=i,
                    stop=False,
                )
            )
        pm = getattr(m, 'path_mode', ('blend', None))
        pts[-1]['stop'] = pm[0] == 'exact_stop'
        pts[-1]['tol'] = (
            pm[1] * unit_m if pm[0] == 'blend' and pm[1] else opts.blend_tol
        )
        pts[-1]['exact_path'] = pm[0] == 'exact_path'
    return pts


def _groups(pts, opts):
    """The points cut into groups at stops: after an exact-stop move, and at corners sharper than
    opts.corner_deg (every corner in G61). Each group repeats the previous group's last point
    as its first."""
    groups, g = [], [pts[0]]
    for k in range(1, len(pts)):
        g.append(pts[k])
        if k == len(pts) - 1:
            break
        a, b = pts[k]['p'] - pts[k - 1]['p'], pts[k + 1]['p'] - pts[k]['p']
        na, nb = np.linalg.norm(a), np.linalg.norm(b)
        turn = (
            math.degrees(math.acos(float(np.clip(a @ b / (na * nb), -1, 1))))
            if na > 1e-12 and nb > 1e-12
            else 0.0
        )
        if (
            pts[k]['stop']
            or turn > opts.corner_deg
            or (pts[k].get('exact_path') and turn > 1e-6)
        ):
            groups.append(g)
            g = [pts[k]]
    if len(g) > 1:
        groups.append(g)
    return groups


def _failure(e, pts, group, world_p, src_file, k_hint=None):
    """OperationPlan.failure for a PlanError / ValueError of a pose path: the kind, the operator
    text (ros_glue.error_text) and the source line of the point concerned."""
    kind = getattr(e, 'kind', None) or 'path'
    info = getattr(e, 'info', {})
    cause, action = ros_glue.error_text(e)
    k = k_hint if k_hint is not None else 0
    at = info.get('at_u')
    if at is not None and 'path' in info:
        k = info['path'].knot_at(at)
    pt = group[
        min(k, len(group) - 1)
    ]  # a dense point: name its programmed point
    kinds = {
        'spin': 'spin',
        'ik': (info.get('diag') or {}).get('kind', 'unreachable'),
        'limits': 'limits_infeasible',
    }
    return dict(
        kind=kinds.get(kind, kind),
        joint=info.get('joint'),
        detail=dict(planner=str(e)),
        message=f'point {pt["pt"]} of the operation: {cause}. {action}',
        source=dict(
            file=src_file,
            line=pt['line'],
            line_range=[pt['line'], pt['line']],
            occurrence=1,
        ),
        segment_type='pose',
        location_world_xyz=[float(x) for x in world_p(pt['p'])],
        at_s_m=0.0,
    )


AT_POSE_M = (
    5e-4  # the robot counts as at a path's first pose within this (m) ...
)
AT_POSE_RAD = math.radians(0.5)  # ... and this angle of the tool axis


def _at_start(chain, q, path):
    """True if the joints q put the TCP at the first pose of path (position and tool axis)."""
    f = chain.fk(q)
    B0 = path.base_rot_batch(np.zeros(1))[0]
    p = np.array(list(f.p))
    z = np.array([f.M[i, 2] for i in range(3)])
    return bool(
        np.linalg.norm(p - path.xyz(np.zeros(1))[0]) < AT_POSE_M
        and z @ B0[:, 2] > math.cos(AT_POSE_RAD)
    )


def _spin_of(chain, q, path, u=0.0):
    """The spin (rad) the TCP has in the joints q, relative to the reference frame of path at u
    (the tool x axis against the transported reference x axis, about the tool axis).
    """
    f = chain.fk(q)
    B = path.base_rot_batch(np.array([u]))[0]
    x = np.array([f.M[i, 0] for i in range(3)])
    return math.atan2(float(B[:, 1] @ x), float(B[:, 0] @ x))


def fast_chain(chain):
    """The closed-form IK of ZA6-style arms for the pose paths (KDL for other robots)."""
    from .ik_za6 import FastChain, GeometryError

    try:
        return FastChain(chain)
    except GeometryError:
        return chain


def plan_pose_operation(
    op, moves, unit_m, chain, frames, seed, vlim, alim, opts, src_file, end=None
):
    """Plan a 5-axis operation (see the module docstring). frames: (W, Ti): W places the user
    frame in the world, Ti is the inverse of the active tool frame (tool0 = TCP * Ti), both
    kdl.Frame. seed: the start joints (the previous operation's end, or None). end: joints the
    operation must end in (at its last pose; spin 'auto' only), so that the next operation
    continues from there (plan_program). Returns OperationPlan (failure set when a group cannot
    be planned; the planned groups kept).
    """
    W, Ti = frames
    cart = opts.cart
    tool = Ti.Inverse()
    ch = (
        chain
        if (tool.p.Norm() < 1e-12 and tool.M.GetRotAngle()[0] < 1e-12)
        else ToolChain(chain, tool)
    )
    res = OperationPlan(op)
    res.warnings = []
    pts = _points(moves, unit_m, opts)
    groups = _groups(pts, opts)
    R = np.array([[W.M[i, j] for j in range(3)] for i in range(3)])

    def world_p(p):
        return np.array(list(W * kdl.Vector(*p)))

    ref_user = R @ np.array([1.0, 0.0, 0.0])
    q = np.asarray(seed if seed is not None else REFERENCE_SEED, float)
    T, Q_, QD_, QDD_ = [], [], [], []
    t0 = 0.0
    worst = dict(dev=0.0, rot=0.0, rv=0.0, ra=0.0, rj=0.0)
    auto = opts.spin_mode == 'auto'
    spin_abs = -math.radians(
        opts.spin_deg
    )  # the fixed spin, relative to the user frame's X
    rng = (
        tuple(math.radians(x) for x in opts.spin_range_deg)
        if auto and opts.spin_range_deg
        else None
    )
    plan_opts = PlanOptions(jerk_window=opts.jerk_window, dt_out=opts.dt_out)
    retried = False
    for gi, g in enumerate(groups):
        P = np.array([world_p(x['p']) for x in g])
        V = np.array([R @ x['v'] for x in g])
        feeds = np.array([x['feed'] or 0.0 for x in g])
        vmax = float(feeds[1:].max())
        vs = min(1.0, vmax / cart['max_trans_vel'])
        feed = np.concatenate([[1.0], feeds[1:] / vmax])
        tol = max(
            POSE_TOL_MIN,
            min(x.get('tol', opts.blend_tol) for x in g[1:]),
        )
        try:
            path = PosePath(
                P,
                V,
                cart=cart,
                tol=tol,
                ref=ref_user,
                feed=feed,
                rapid=[x.get('rapid', False) for x in g],
            )
        except ValueError as e:
            res.failure = _failure(e, pts, g, world_p, src_file)
            res.remainder_world = [
                world_p(x['p']).tolist() for gg in groups[gi:] for x in gg
            ]
            break
        # the robot is at the group's first pose (a later group; the first when the previous
        # operation ends there): the path continues from its spin, so that it starts without a
        # joint move. The first group of an operation may start elsewhere (the planner chooses
        # the start spin; the joint move before the operation goes there) when the path cannot
        # continue from the previous operation.
        at_pose = gi > 0 or (seed is not None and _at_start(ch, q, path))
        phi_robot = _spin_of(ch, q, path) if at_pose else None
        starts = [phi_robot] + ([None] if gi == 0 and at_pose and auto else [])
        pin = (
            (_spin_of(ch, end, path, path.U), np.asarray(end, float))
            if end is not None and auto and gi == len(groups) - 1
            else None
        )
        for n_try, phi_start in enumerate(starts):
            try:
                r = plan_pose_path(
                    path,
                    ch,
                    q,
                    vlim,
                    alim,
                    cart,
                    vs,
                    1.0,
                    plan_opts,
                    spin='auto' if auto else spin_abs,
                    spin_offset=spin_abs if auto else 0.0,
                    spin_range=rng,
                    jvel=1.0,
                    jacc=1.0,
                    phi_start=phi_start,
                    end=pin,
                )
                break
            except (PlanError, ValueError) as e:
                if hasattr(e, 'info'):
                    e.info['path'] = path
                if n_try < len(starts) - 1:
                    cause = ros_glue.error_text(e)[0]
                    res.warnings.append(
                        dict(
                            line=g[0]['line'],
                            text='point 0 of the operation: the path cannot continue from where '
                            f'the previous operation ends ({cause}); the robot turns the tool '
                            'about its axis before the operation, before the outputs switched '
                            'between the operations',
                        )
                    )
                    retried = True
                    continue
                res.failure = _failure(e, pts, g, world_p, src_file)
                res.remainder_world = [
                    world_p(x['p']).tolist() for gg in groups[gi:] for x in gg
                ]
                r = None
        if r is None:
            break
        if gi > 0 and not r['at_start']:
            res.failure = dict(
                kind='configuration_change',
                joint=None,
                detail={},
                message='the path cannot continue from where the previous part stops',
                source=dict(
                    file=src_file,
                    line=g[0]['line'],
                    line_range=[g[0]['line']] * 2,
                    occurrence=1,
                ),
                segment_type='pose',
                location_world_xyz=P[0].tolist(),
                at_s_m=0.0,
            )
            break
        drop = r.get('feed_drop')
        if drop:
            k = path.knot_at(drop.get('u', 0.0))
            i = int(np.searchsorted(r['u'], drop.get('u', 0.0)))
            q5 = float(r['q'][min(i, len(r['q']) - 1)][4])
            cause = drop['cause'] + (
                ', near the wrist singularity (J5 close to 0 deg)'
                if abs(q5) < WRIST_NEAR_RAD
                else ''
            )
            unit = 'mm' if abs(unit_m - 0.001) < 1e-9 else 'inch'
            res.warnings.append(
                dict(
                    line=g[k]['line'],
                    text='point {} of the operation: the speed {} {:.0f} {}/min (programmed {:.0f} {}/min) '
                    'because {}'.format(
                        g[k]['pt'],
                        'reaches only' if drop.get('peak') else 'drops to',
                        drop['speed'] * 60 / unit_m,
                        unit,
                        drop['feed'] * 60 / unit_m,
                        unit,
                        cause,
                    ),
                )
            )
        held = {
            g[path.knot_index[k + 1]]['pt']: g[path.knot_index[k + 1]]['line']
            for k in np.flatnonzero(path.stretch)
        }  # per programmed point (a turning move has several dense stretches)
        for n, line in sorted(held.items()):
            res.warnings.append(
                dict(
                    line=line,
                    text=f'point {n} of the operation: {STRETCH_TEXT}',
                )
            )
        k0 = 1 if T else 0
        T.append(r['t'][k0:] + t0)
        Q_.append(r['q'][k0:])
        QD_.append(r['qd'][k0:])
        QDD_.append(r['qdd'][k0:])
        u_knots = path.u_knots
        tt = t0 + np.interp(
            u_knots, r['u'] + np.arange(len(r['u'])) * 1e-15, r['t']
        )
        res.segments.append(
            dict(
                t0=float(t0),
                t1=float(t0 + r['t'][-1]),
                type='pose',
                sources=[
                    dict(
                        file=src_file,
                        line=min(x['line'] for x in g),
                        line_range=[
                            min(x['line'] for x in g),
                            max(x['line'] for x in g),
                        ],
                        occurrence=1,
                    )
                ],
                length_m=float(path.L),
                requested_speed_mps=float(vmax),
                speed_cap_mps=float(vmax * r.get('speed_scale_min', 1.0)),
                cap_reduced=bool(r.get('speed_scale_min', 1.0) < 1.0),
                accel_scale=float(r.get('accel_scale_min', 1.0)),
                kappa_max_per_m=0.0,
                tcp_speed_max_mps=float(r['tcp_speed_max']),
                fk_deviation_max_m=float(r['pos_dev_m']),
                smoothed=True,
                spin=r['spin'].get('mode'),
                points=len(g),
                point_times=[float(x) for x in tt],
                end=dict(rule='stop'),
            )
        )
        worst.update(
            dev=max(worst['dev'], r['pos_dev_m']),
            rot=max(worst['rot'], r['rot_dev_rad']),
            rv=max(worst['rv'], r['ratios'][0]),
            ra=max(worst['ra'], r['ratios'][1]),
            rj=max(worst['rj'], r['ratios'][2]),
        )
        t0 += float(r['t'][-1])
        q = r['q'][-1]
    if T:
        res.t, res.q, res.qd, res.qdd = (
            np.concatenate(x) for x in (T, Q_, QD_, QDD_)
        )
        pv, pa = interpolated_peaks(res.t, res.q, res.qd, res.qdd)
        res.verification = dict(
            duration_s=float(res.t[-1]),
            max_joint_vel_frac=float(np.max(pv / np.asarray(vlim))),
            max_joint_acc_frac=float(np.max(pa / np.asarray(alim))),
            fk_deviation_max_m=float(worst['dev']),
            rot_deviation_max_rad=float(worst['rot']),
            max_joint_jerk_frac=float(worst['rj']),
            stops=len(groups) - 1,
            blends=0,
            blend_deviation_max_m=0.0,
            five_axis=True,
            spin=opts.spin_mode,
        )
        if retried:
            res.verification['start_configuration_retry'] = True
        if end is not None and auto:
            res.verification['end_fixed'] = True
    return res


def wrist_flip_warning(q_end, q_start, line):
    """Warning dict for the joint move from q_end (where an operation ends) to q_start (where
    the next one starts) if the wrist flips in it (J5 bent to the other side, or J4 turning
    more than FLIP_J4_RAD): that move is a straight line in joint space, and in a flip the tool
    swings around even though both ends hold it at nearly the same point. Only the collision
    scene can tell whether there is room for that, so this is a warning, not a failure. None if
    the wrist does not flip. line: the next operation's first line."""
    q0, q1 = np.asarray(q_end, float), np.asarray(q_start, float)
    j5 = q0[4] * q1[4] < 0 and min(abs(q0[4]), abs(q1[4])) > FLIP_J5_RAD
    j4 = abs(q1[3] - q0[3]) > FLIP_J4_RAD
    if not (j5 or j4):
        return None
    how = (
        'J5 bends to the other side'
        if j5
        else f'J4 turns {math.degrees(abs(q1[3] - q0[3])):.0f} deg'
    )
    return dict(
        line=line,
        text='point 0 of the operation: the joint move from the end of the previous operation '
        f'flips the wrist ({how}), so the tool swings around on the way. Check the clearance '
        '(only tools and fixtures in the collision scene are checked), or split the file here '
        'with a safe move between the parts',
    )


def plan_program(
    program,
    unit_m,
    chain,
    to_world,
    frames,
    vlim,
    alim,
    opts,
    src_file,
    progress=None,
):
    """Plan every operation of the program in order, each from the previous one's end
    (planner.plan_operation_any_config for the 3-axis operations, plan_pose_operation for those
    with tool vectors; the first from no seed, so the plan depends on the program only). Where a
    5-axis operation cannot continue from the end of the 5-axis operation before it (the planner
    would turn the tool about its axis before it), the operation before it is planned again to
    end where this one starts (end=) and this one is planned again from there, so that the two
    chain without a move: an output switched between them (M3/M5) stays switched while the
    robot stands still. Where the joint move between two operations flips the wrist, the later
    operation gets a warning (wrist_flip_warning). progress: called with (k, n) before
    operation k of n. Returns the plans up to the first failure."""
    from .planner import plan_operation_any_config

    ops = sorted({m.op for m in program.moves})
    moves = {op: [m for m in program.moves if m.op == op] for op in ops}
    pose = {op: is_pose_operation(moves[op]) for op in ops}
    ch = fast_chain(chain) if any(pose.values()) else None

    def plan(op, seed, end=None):
        if pose[op]:
            return plan_pose_operation(
                op,
                moves[op],
                unit_m,
                ch,
                frames,
                seed,
                vlim,
                alim,
                opts,
                src_file,
                end=end,
            )
        return plan_operation_any_config(
            op,
            moves[op],
            unit_m,
            chain,
            to_world,
            seed,
            vlim,
            alim,
            opts,
            src_file,
        )

    plans, seeds, seed = [], [], None
    for k, op in enumerate(ops):
        if progress is not None:
            progress(k + 1, len(ops))
        p = plan(op, seed)
        if (
            plans
            and pose[op]
            and pose[ops[k - 1]]
            and p.failure is None
            and p.verification.get('start_configuration_retry')
        ):
            prev = plan(ops[k - 1], seeds[-1], end=p.q[0])
            if prev.failure is None and bool(
                prev.verification.get('start_configuration_retry')
            ) == bool(plans[-1].verification.get('start_configuration_retry')):
                p2 = plan(op, prev.q[-1])
                if p2.failure is None and not p2.verification.get(
                    'start_configuration_retry'
                ):
                    plans[-1], p = prev, p2
        if plans and p.failure is None and plans[-1].failure is None:
            w = wrist_flip_warning(plans[-1].q[-1], p.q[0], moves[op][0].line)
            if w is not None:
                p.warnings.append(w)
        plans.append(p)
        seeds.append(seed)
        if p.failure:
            break
        seed = p.q[-1]
    return plans
