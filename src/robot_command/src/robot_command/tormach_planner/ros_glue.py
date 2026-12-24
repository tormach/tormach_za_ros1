"""Glue between robot_command move commands and tormach_planner."""

import hashlib
import math
import time

import numpy as np
import rospy
from moveit_msgs.msg import RobotTrajectory
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint

from ..gcode.ik_za6 import FastChain, GeometryError
from ..gcode.kinematics import Chain
from ..gcode.planner import PlanOptions
from ..rpl.exceptions import MovePlanningError
from .paths import CircPath, LinePath
from .single import (
    PlanError,
    ToolChain,
    _stationary,
    check_joint_target,
    plan_joint,
    plan_single,
)
from . import seq

PARAM = '/robot_command/tormach_planner'
COLLISION_STEP_RAD = (
    0.02  # check the planning scene wherever some joint has moved this much
)
_chain = {}


# Operator text for a move that cannot be planned: (plain cause, what to do). The planner's own
# text stays in the log.
ERR_EDGE_OF_REACH = (
    "the pose is at the edge of the robot's reach (arm fully stretched)",
    'Move the target closer to the robot.',
)
ERR_OUT_OF_REACH = (
    "the path goes out of the robot's reach",
    'Move the target closer to the robot, or check the active user and tool frames.',
)
ERR_CONFIGURATION = (
    'the path can only be followed by changing the arm configuration',
    'Use movej to change the arm configuration first, or choose a different target.',
)
ERR_JOINT_LIMIT = (
    'the path would take {joint} past its joint limit{values}',
    'Move the target or add a waypoint so that the path stays within the joint limits.',
)
ERR_PASSES_JOINT_LIMIT = (
    '{joint} would pass its limit{values}',
    'Move the target away from the joint limit.',
)
ERR_SINGULARITY = (
    'the path passes through or too close to a singularity',
    'Add a waypoint to go around it, or use movej.',
)
ERR_SINGULAR_JOINT_LIMIT = (
    'the path passes close to {where}, where {joint} would have to turn past its joint limit',
    ERR_SINGULARITY[1],
)
# {where} of ERR_SINGULAR_JOINT_LIMIT, by single.singularity_at's names
SINGULARITY_PLACE = dict(
    wrist='the wrist singularity',
    elbow='the elbow singularity (the arm fully stretched)',
    shoulder='the shoulder singularity (the wrist right above the base axis)',
)
ERR_NO_JOINT_SOLUTION = (
    'the robot cannot reach the path (no joint solution)',
    'Check the target, the active user and tool frames, and the arm configuration.',
)
ERR_TARGET_OUTSIDE_LIMITS = (
    'the {joint}target{value} is outside the joint limits{values}',
    'Choose a target within the joint limits.',
)
ERR_PATH_TOO_FAST = (
    'the robot cannot follow the path within its joint speed and acceleration limits',
    'Move the path away from singularities, for example with a waypoint, or use movej.',
)
ERR_JOINT_MOVE_TOO_FAST = (
    'the move cannot be timed within the joint speed and acceleration limits',
    'Lower the speed or acceleration of the move.',
)
ERR_NO_LENGTH = (
    'the move has no length (its target is where the previous move ends)',
    'Remove the move or change its target.',
)
ERR_TOO_SHORT = (
    'the moves are too short to plan',
    'Lengthen the moves or remove the very short ones.',
)
ERR_ARC = (
    'the points of the arc are on one straight line',
    'Move the interim point of movec off that line, or use movel.',
)
ERR_BLEND = (
    'a blend between two of the moves cannot be built',
    'Reduce the blend radius.',
)
ERR_START_IN_COLLISION = (
    'the robot is already touching an object in the collision model at its current position',
    'Jog the robot clear, or check the tool and scene objects.',
)
ERR_COLLISION = (
    'the robot would touch an object in the collision model on the way',
    'Move the target or add a waypoint to go around the object, '
    'or check the tool and scene objects.',
)
ERR_INVALID_STATE = (
    'the path leaves the joint limits',
    'Move the target or add a waypoint so that the path stays within the joint limits.',
)
ERR_OTHER = (
    'no valid path was found',
    'Check that the path stays within reach and joint limits, or add a waypoint in between.',
)
# pose paths (pose_path.PosePath planned by spin.plan_pose_path: the rotation of the tool about
# its axis, the spin, is chosen by the planner)
ERR_SPIN_REACH = (
    'the point is out of reach however the tool is turned about its axis',
    'Move the path closer to the robot, or check the active user and tool frames.',
)
ERR_SPIN_LIMIT = (
    '{joint} would pass its limit however the tool is turned about its axis',
    None,
)
ERR_SPIN_CONTINUITY = (
    'the tool cannot turn about its axis along the path without a joint passing its limit or '
    'the arm changing configuration',
    None,
)
ERR_SPIN_START_RANGE = (
    "the tool's spin at the start of the path is outside spin_range",
    None,
)
ERR_SPIN_ACTION = (
    'Start the path with the tool turned differently about its axis (spin), widen spin_range, '
    'or split the path.'
)
ERR_PATH_SPARSE = (
    'the points are too sparse or uneven for a smooth path through them',
    'Add points between them, or increase the blend tolerance.',
)


def spin_suggestion(info):
    """What makes a failed pose path plannable, from PlanError.info['suggest'] (spin._suggest),
    as a sentence for the operator; '' when nothing is known.
    """
    s = info.get('suggest') or {}
    out = []
    if 'start' in s:
        d = math.degrees(s['start'])
        out.append(
            f'Starting the path with the tool turned {abs(d):.0f} deg '
            f'{"counter-clockwise" if d > 0 else "clockwise"} about its axis '
            '(seen from the tool tip) is reachable.'
        )
    if 'range' in s:
        lo, hi = (math.degrees(x) for x in s['range'])
        out.append(f'A spin_range of ({lo:.0f}, {hi:.0f}) deg is reachable.')
    return ' '.join(out)


def error_text(e):
    """(plain cause, what to do) of a planner error (PlanError or ValueError), for the operator."""
    import re

    kind, info, msg = getattr(e, 'kind', None), getattr(e, 'info', {}), str(e)

    def joint_name(name, default):
        m = re.match(r'joint_?(\d+)$', name or '')
        return f'J{m.group(1)}' if m else name or default

    def range_deg(d):
        # ' (lower to upper deg)', '' if the error does not carry the limits
        if d.get('lower_deg') is None or d.get('upper_deg') is None:
            return ''
        return ' ({:.1f} to {:.1f} deg)'.format(d['lower_deg'], d['upper_deg'])

    if kind == 'spin':
        if info.get('start_outside_range'):
            cause = ERR_SPIN_START_RANGE[0]
        elif 'out of reach' in msg:
            return ERR_SPIN_REACH
        elif info.get('joint'):
            cause = ERR_SPIN_LIMIT[0].format(
                joint=joint_name(info.get('joint'), 'a joint')
            )
        else:
            cause = ERR_SPIN_CONTINUITY[0]
        return cause, spin_suggestion(info) or ERR_SPIN_ACTION
    if kind is None and 'departs' in msg:
        return ERR_PATH_SPARSE
    if kind == 'ik':
        diag = info.get('diag') or {}
        found = diag.get('kind')
        if found == 'unreachable':
            return (
                ERR_EDGE_OF_REACH
                if 'edge' in diag.get('message', '')
                and not diag.get('target_out_of_reach')
                else ERR_OUT_OF_REACH
            )
        if found == 'configuration_change':
            return ERR_CONFIGURATION
        if found == 'joint_limit':
            near = (diag.get('detail') or {}).get('near_singularity')
            if near in SINGULARITY_PLACE:
                return (
                    ERR_SINGULAR_JOINT_LIMIT[0].format(
                        where=SINGULARITY_PLACE[near],
                        joint=joint_name(diag.get('joint'), 'a joint'),
                    ),
                    ERR_SINGULAR_JOINT_LIMIT[1],
                )
            detail = diag.get('detail') or {}
            values = (
                ' (it would need {:.1f} deg, limit {:.1f} deg)'.format(
                    detail['value_deg'], detail['limit_deg']
                )
                if detail.get('value_deg') is not None
                and detail.get('limit_deg') is not None
                else ''
            )
            return (
                ERR_JOINT_LIMIT[0].format(
                    joint=joint_name(diag.get('joint'), 'a joint'),
                    values=values,
                ),
                ERR_JOINT_LIMIT[1],
            )
        if found == 'singularity':
            return ERR_SINGULARITY
        return ERR_NO_JOINT_SOLUTION
    if kind == 'limits':
        if 'outside the joint limits' in msg:
            joint = joint_name(info.get('joint'), '')
            return (
                ERR_TARGET_OUTSIDE_LIMITS[0].format(
                    joint=f'{joint} ' if joint else '',
                    value=(
                        ' {:.1f} deg'.format(info['value_deg'])
                        if info.get('value_deg') is not None
                        else ''
                    ),
                    values=range_deg(info),
                ),
                ERR_TARGET_OUTSIDE_LIMITS[1],
            )
        if 'would pass its limit' in msg:
            return (
                ERR_PASSES_JOINT_LIMIT[0].format(
                    joint=joint_name(info.get('joint'), 'a joint'),
                    values=range_deg(info),
                ),
                ERR_PASSES_JOINT_LIMIT[1],
            )
        if 'joint move' in msg:
            return ERR_JOINT_MOVE_TOO_FAST
        return ERR_PATH_TOO_FAST
    if kind == 'empty':
        return ERR_NO_LENGTH if 'target equals' in msg else ERR_TOO_SHORT
    if kind == 'geometry' or 'collinear' in msg:
        return ERR_ARC
    if kind == 'blend':
        return ERR_BLEND
    return ERR_OTHER


def cannot_be_planned(where, text):
    """'line 84 (movel) cannot be planned: <cause>. <what to do>' (where: the move or moves)."""
    cause, action = text
    return f'{where} cannot be planned: {cause}. {action}'


def _collision_text(i, contacts):
    if not contacts:
        return ERR_INVALID_STATE
    return ERR_START_IN_COLLISION if i == 0 else ERR_COLLISION


def enabled():
    return bool(rospy.get_param(PARAM, True))


def chain():
    urdf = rospy.get_param('/robot_description')
    key = hashlib.sha1(urdf.encode()).hexdigest()
    if key not in _chain:
        _chain.clear()
        base = Chain(urdf)
        try:
            # exact closed-form IK for ZA6-style arms (KDL stays the fallback and gives error messages)
            _chain[key] = FastChain(base)
            if _chain[key].approx is not None:
                rospy.loginfo(
                    'tormach_planner: calibrated robot description, closed-form IK refined on '
                    f'it ({_chain[key].approx})'
                )
        except GeometryError as e:
            rospy.loginfo(f'tormach_planner: using KDL IK ({e})')
            _chain[key] = base
    return _chain[key]


def to_frame(target):
    """robot_command Pose, geometry_msgs Pose/PoseStamped or joint values -> kdl.Frame of tool0."""
    import PyKDL as kdl

    if hasattr(target, 'to_kdl_frame'):
        return target.to_kdl_frame()
    if hasattr(target, 'pose'):
        target = target.pose
    if hasattr(target, 'position') and hasattr(target, 'orientation'):
        p, o = target.position, target.orientation
        return kdl.Frame(
            kdl.Rotation.Quaternion(o.x, o.y, o.z, o.w),
            kdl.Vector(p.x, p.y, p.z),
        )
    return chain().fk(np.asarray(target, float))


CARTESIAN_LIMITS_PARAM = '/robot_description_planning/cartesian_limits'
PLANNER_CARTESIAN_LIMITS_PARAM = (
    '/robot_description_planning/tormach_planner/cartesian_limits'
)


def cartesian_limits():
    """The Cartesian limits tormach_planner plans with: its own parameters
    (PLANNER_CARTESIAN_LIMITS_PARAM, e.g. za6_robot's tormach_planner_cartesian_limits.yaml) over the
    shared cartesian_limits that Pilz uses; a robot without them gets the shared ones.
    """
    cart = dict(rospy.get_param(CARTESIAN_LIMITS_PARAM))
    cart.update(rospy.get_param(PLANNER_CARTESIAN_LIMITS_PARAM, None) or {})
    return cart


def _limits(names):
    jl = rospy.get_param('/robot_description_planning/joint_limits')
    cart = cartesian_limits()
    return (
        [jl[n]['max_velocity'] for n in names],
        [jl[n]['max_acceleration'] for n in names],
        cart,
    )


def current_q(joints_to_pose, names):
    js = joints_to_pose.get_current_joint_state()
    pos = dict(zip(js.name, js.position))
    return np.array([pos[n] for n in names])


def check_collisions(names, q, group):
    """Planning-scene validity (collisions and path constraints; not the joint limits) of the planned
    joint path, sampled so that no joint moves more than COLLISION_STEP_RAD between checks. Returns
    (ok, index, contacts, n_checked, s).
    """
    from moveit_msgs.msg import RobotState
    from moveit_msgs.srv import GetStateValidity, GetStateValidityRequest
    from sensor_msgs.msg import JointState

    t0 = time.perf_counter()
    srv = rospy.ServiceProxy(
        '/check_state_validity', GetStateValidity, persistent=True
    )
    idx, last = [0], q[0]
    for i in range(1, len(q)):
        if np.max(np.abs(q[i] - last)) >= COLLISION_STEP_RAD:
            idx.append(i)
            last = q[i]
    if idx[-1] != len(q) - 1:
        idx.append(len(q) - 1)
    try:
        for i in idx:
            req = GetStateValidityRequest(group_name=group)
            # is_diff: apply the joints to move_group's current state; a full state would replace it
            # and drop the attached bodies (the tool/gripper), which then would not be checked
            req.robot_state = RobotState(
                joint_state=JointState(name=list(names), position=list(q[i])),
                is_diff=True,
            )
            res = srv(req)
            if not res.valid:
                c = [
                    f'{x.contact_body_1}-{x.contact_body_2}'
                    for x in res.contacts
                ][:4]
                return False, i, c, len(idx), time.perf_counter() - t0
    finally:
        srv.close()
    return True, None, [], len(idx), time.perf_counter() - t0


def plan(
    kind,
    target_frame,
    joints_to_pose,
    names,
    vs,
    acc,
    interim_xyz=None,
    target_q=None,
    tool=None,
    duration=0.0,
    on_path_check=None,
    on_warning=None,
    jvel=None,
    jacc=None,
    on_feed_drop=None,
):
    """Plan a single move from the current joint state: 'line' (movel) or 'circ' (movec) to
    target_frame, or 'joint' (movej) to target_q. With tool (TCP pose in tool0, kdl.Frame) the
    target_frame and interim_xyz are TCP poses and the path is a straight line/arc of the TCP;
    without, they are tool0 poses. A movel/movec may end in another arm configuration than it
    starts in if the path requires it (no configuration check). duration (s, movel/movec duration=): a shorter move is stretched
    in time to take that long. on_path_check: called with path_check_failures(), if any. on_warning:
    called with the text of a warning for the operator (default rospy.logwarn): a duration= that
    cannot be reached, a move starting where the arm can turn either way. jvel, jacc (movel/movec):
    scale of the joint limits (single.plan_single; None: vs, acc). on_feed_drop: called with
    dict(speed, feed, cause) (m/s; feed.drops) if a movel/movec without duration= cannot hold its feed;
    it may raise (strict_limits). Returns a RobotTrajectory; raises MovePlanningError.
    """
    t0 = time.perf_counter()
    ch = chain() if tool is None else ToolChain(chain(), tool)
    vlim, alim, cart = _limits(names)
    q0 = current_q(joints_to_pose, names)
    try:
        if kind == 'joint':
            check_joint_target(target_q, ch)
            r = plan_joint(q0, target_q, vlim, alim, vs, acc, PlanOptions())
            what = 'max joint travel %.1f deg' % np.degrees(
                np.max(np.abs(np.asarray(target_q) - q0))
            )
        else:
            f0 = ch.fk(q0)
            if kind == 'circ':
                path = CircPath(f0, interim_xyz, target_frame, cart)
            else:
                path = LinePath(f0, target_frame, cart)
            r = plan_single(
                path,
                ch,
                q0,
                vlim,
                alim,
                cart,
                vs,
                acc,
                PlanOptions(),
                jvel=jvel,
                jacc=jacc,
                duration=duration,
            )
            what = '{:.1f} mm / {:.1f} deg, path dev {:.1f} um'.format(
                1e3 * path.L, np.degrees(path.theta), 1e6 * r['pos_dev_m']
            )
    except (PlanError, ValueError) as e:
        rospy.loginfo(f'tormach_planner ({kind}): {e}')
        raise MovePlanningError(
            cannot_be_planned(line_name(None, kind), error_text(e))
        ) from e
    if r.get('branch_warning'):
        (on_warning or rospy.logwarn)(r['branch_warning'])
    fastest = r.get('fastest', r['duration'])
    if duration and 'stretch' not in r and duration < fastest:
        (on_warning or rospy.logwarn)(
            f'duration={duration:.3f} s is not reachable: the move takes {fastest:.3f} s '
            'at the fastest'
        )
    if duration:
        what += (
            ', duration={:.3f} s: stretched from {:.3f} s'.format(
                duration, fastest
            )
            if 'stretch' in r
            else ', duration={:.3f} s: not reachable, fastest is {:.3f} s'.format(
                duration, fastest
            )
        )
    if on_feed_drop is not None and not duration and r.get('feed_drop'):
        on_feed_drop(r['feed_drop'])
    group = rospy.get_param('/moveit/move_group', 'manipulator')
    ok, i, contacts, n_checked, t_coll = check_collisions(names, r['q'], group)
    if not ok:
        rospy.loginfo(
            f'tormach_planner ({kind}): path not valid at {r["t"][i]:.2f} s of {r["duration"]:.2f} s '
            f'(collision/limits: {", ".join(contacts) or "invalid state"})'
        )
        raise MovePlanningError(
            cannot_be_planned(
                line_name(None, kind), _collision_text(i, contacts)
            )
        )
    _report_path_checks(r, on_path_check)
    rospy.loginfo(
        f'tormach_planner {kind}: {what}, {r["duration"]:.3f} s before Maxvel scaling, peaks v/a '
        f'{r["ratios"][0]:.2f}/{r["ratios"][1]:.2f}, {n_checked} states collision-checked in '
        f'{t_coll:.3f} s, planned in {time.perf_counter() - t0:.3f} s'
    )
    return _trajectory(names, r)


def _trajectory(names, r):
    jt = JointTrajectory(joint_names=list(names))
    for t, q, qd, qdd in zip(
        r['t'], r['q'].tolist(), r['qd'].tolist(), r['qdd'].tolist()
    ):
        jt.points.append(
            JointTrajectoryPoint(
                positions=q,
                velocities=qd,
                accelerations=qdd,
                time_from_start=rospy.Duration.from_sec(float(t)),
            )
        )
    return RobotTrajectory(joint_trajectory=jt)


def plan_sequence(
    items,
    joints_to_pose,
    names,
    tool=None,
    lines=None,
    warned=None,
    on_path_check=None,
    length_text=None,
    on_feed_drop=None,
):
    """Plan a sequence (seq.SeqItem list: movel 'line' / movec 'circ' to TCP frames, movej 'joint' to
    joint values; blend radius in m at the end of each item) from the current joint state as one
    trajectory, blends included. With tool (TCP pose in tool0) the frames are TCP poses, else tool0
    poses. Warnings (radius reduced, blend turned into a stop, ...) go to rospy.logwarn. Returns a
    RobotTrajectory; raises MovePlanningError naming the item (counted from 1). lines: program line of
    each item (messages then name the line); warned: set of warnings already given in this program run
    (each is given once per program line and kind, not on every pass of a loop). on_path_check:
    called with path_check_failures(), if any. length_text: lengths in m -> text in the program's
    unit (else mm). on_feed_drop: called with (index in items, dict(speed, feed, cause)) for each
    movel/movec that cannot hold its feed (feed.drops); it may raise (strict_limits).
    """
    t0 = time.perf_counter()
    ch = chain() if tool is None else ToolChain(chain(), tool)
    vlim, alim, cart = _limits(names)
    q0 = current_q(joints_to_pose, names)
    what = f'tormach_planner sequence of {len(items)} moves'
    rospy.logdebug(
        what
        + ': '
        + ', '.join(
            f'{it.kind} v={it.vel:.3f} a={it.acc:.3f} r={1e3 * it.blend:.1f}mm'
            for it in items
        )
    )
    # moves that go where the robot already is (a looping program back at its start point, a
    # repeated waypoint) are skipped, as single moves plan a stationary trajectory for them
    keep, todo = _skip_repeats(items, ch, q0)
    if not todo:
        rospy.loginfo(f'{what}: already at the target')
        return _trajectory(names, _stationary(q0, t0))
    # a repeated waypoint after the first planned move is likely a slip in the program (a copied
    # line), so it is reported; skipped moves at the start (a looping program back at its start
    # point) are not
    for k in range(keep[0] + 1, len(items)):
        if k not in keep:
            w = (
                f'{_move_name(items, k, lines)}: the target is where the previous move ends, '
                'so this move is skipped'
            )
            if lines is None:
                rospy.logwarn(f'{what}: {w}')
            else:
                warn_once(warned, w)
    try:
        r = seq.plan_sequence(todo, ch, q0, vlim, alim, cart, PlanOptions())
    except (PlanError, ValueError) as e:
        rospy.loginfo(f'{what}: {_item_names(str(e), items, keep, lines)}')
        raise MovePlanningError(
            cannot_be_planned(
                _error_place(e, items, keep, lines), error_text(e)
            )
        ) from e
    for w in r['warnings']:
        if lines is None:
            rospy.logwarn(
                f'{what}: {_lengths(_item_names(w, items, keep), length_text)}'
            )
        else:
            msg = _lengths(_item_names(w, items, keep, lines), length_text)
            warn_once(warned, msg, warning_key(msg))
    if on_feed_drop is not None:
        for i, drop in enumerate(r['feed_drops']):
            if drop:
                on_feed_drop(keep[i], drop)
    # the technical reason of each blend turned into a stop: log only
    for c in r['corners']:
        if c.get('why'):
            name = _item_names(f'item {c["item"]}', items, keep, lines)
            rospy.loginfo(
                f'{what}: {name}: blend turned into a stop ({c["reason"]})'
            )
    group = rospy.get_param('/moveit/move_group', 'manipulator')
    ok, i, contacts, n_checked, t_coll = check_collisions(names, r['q'], group)
    if not ok:
        t = r['t'][i]
        k = next(
            (k for k, rec in enumerate(r['items']) if rec.get('t1', 0.0) >= t),
            len(todo) - 1,
        )
        name = _item_names(f'item {k}', items, keep, lines)
        rospy.loginfo(
            f'{what}: path not valid in {name} at {t:.2f} s of '
            f'{r["duration"]:.2f} s (collision/limits: {", ".join(contacts) or "invalid state"})'
        )
        raise MovePlanningError(
            cannot_be_planned(name, _collision_text(i, contacts))
        )
    _report_path_checks(r, on_path_check)
    blends = [c for c in r['corners'] if c['rule'] == 'blend']
    rospy.loginfo(
        f'{what}: {len(blends)} blends, {r["n_groups"]} stops, {r["duration"]:.3f} s before Maxvel '
        f'scaling, peaks v/a {r["ratios"][0]:.2f}/{r["ratios"][1]:.2f}, path dev '
        f'{1e6 * r["pos_dev_m"]:.1f} um, blend dist/r {r["blend_dist_ratio"]:.3f}, {n_checked} states '
        f'collision-checked in {t_coll:.3f} s, planned in {time.perf_counter() - t0:.3f} s'
    )
    return _trajectory(names, r)


# The planned path is verified against the programmed one (FK between the samples too); these
# bounds are far above what normal plans reach (well under 0.05 mm, 0.02 deg, blend ratio 1.0).
# Beyond them the plan is still executed, with a warning (see path_check_failures).
PATH_CHECKS = (
    # (result key, bound, quantity, what it measures)
    ('pos_dev_m', 1e-4, 'length', 'distance from the programmed path'),
    ('rot_dev_rad', math.radians(0.05), 'angle', 'orientation error'),
    ('blend_dist_ratio', 1.001, 'ratio', 'blend distance / blend radius'),
    ('end_err_rad', 1e-4, 'angle', 'joint error at the target'),
)


def path_check_failures(r):
    """Path checks of a plan result beyond their bounds: [(what, quantity, value, bound)], values in
    m, rad or as a ratio."""
    return [
        (what, quantity, float(r[key]), bound)
        for key, bound, quantity, what in PATH_CHECKS
        if r.get(key) is not None and r[key] > bound
    ]


def _report_path_checks(r, on_path_check):
    failures = path_check_failures(r)
    if not failures:
        return
    if on_path_check is not None:
        on_path_check(failures)
    else:
        rospy.logwarn(
            'tormach_planner: path check: '
            + ', '.join(
                f'{w} {v:.6g} (bound {b:.6g})' for w, _, v, b in failures
            )
        )


AT_TARGET_M, AT_TARGET_RAD = (
    1e-5,
    1e-4,
)  # a move this short is "already there" (servo following error)


def _is_at(item, ch, q0, f0=None):
    """True if the item's target is the position q0 (zero-length movel/movej). q0 None: only the
    TCP pose f0 is known (the end of a Cartesian move), so a movej to joint values never matches,
    as it may change the arm configuration."""
    import PyKDL as kdl

    if item.kind == 'circ':
        return False
    if item.kind == 'joint' and not isinstance(item.target, kdl.Frame):
        return (
            q0 is not None
            and float(np.max(np.abs(np.asarray(item.target, float) - q0)))
            < AT_TARGET_RAD
        )
    if f0 is None:
        f0 = ch.fk(q0)
    return (item.target.p - f0.p).Norm() < AT_TARGET_M and (
        f0.M.Inverse() * item.target.M
    ).GetRotAngle()[0] < AT_TARGET_RAD


def _skip_repeats(items, ch, q0):
    """(indices of the items to plan, those items): an item whose target is where the previous
    planned item (or, at the start, the robot) ends is left out. Its blend radius, the corner at
    that point, goes to the previous planned item, so a repeated last move still ends the sequence
    with a stop."""
    import dataclasses

    import PyKDL as kdl

    keep, todo, q, f = [], [], np.asarray(q0, float), None
    for k, it in enumerate(items):
        it = seq._as_item(it)
        if _is_at(it, ch, q, f):
            if todo:
                todo[-1] = dataclasses.replace(todo[-1], blend=it.blend)
            continue
        keep.append(k)
        todo.append(it)
        if it.kind == 'joint' and not isinstance(it.target, kdl.Frame):
            q, f = np.asarray(it.target, float), None
        else:
            q, f = None, it.target
    return keep, todo


def _lengths(msg, length_text):
    """The planner's lengths in msg ('12.5 mm') as length_text(metres) gives them (program units)."""
    import re

    if length_text is None:
        return msg
    return re.sub(
        r'(\d+(?:\.\d+)?) mm\b',
        lambda m: length_text(float(m.group(1)) * 1e-3),
        msg,
    )


_CMD = {'line': 'movel', 'circ': 'movec', 'joint': 'movej'}


def line_name(line, kind):
    """'line 12 (movel)' for a move at program line 12 ('movel' if the line is unknown)."""
    return (
        f'line {line} ({_CMD.get(kind, kind)})'
        if line is not None
        else _CMD.get(kind, kind)
    )


def warn_once(warned, msg, key=None):
    """rospy.logwarn(msg), unless its key (default: msg) is in warned (a set kept per program run;
    None: always)."""
    if warned is not None:
        key = msg if key is None else key
        if key in warned:
            return
        warned.add(key)
    rospy.logwarn(msg)


def _move_name(items, k, lines=None):
    """'line 12 (movel)' for items[k] at a known program line, else 'move 3 (movel)' (counted from 1)."""
    if lines is not None and lines[k] is not None:
        return line_name(lines[k], items[k].kind)
    return f'move {k + 1} ({_CMD.get(items[k].kind, items[k].kind)})'


def warning_key(msg):
    """'Once per program line' key of a warning: the move named before the first ':' and the rest
    without its numbers (a corner's radius can differ a little between passes of a loop, e.g. when
    the first pass starts somewhere else)."""
    import re

    head, sep, tail = msg.partition(':')
    return head + sep + re.sub(r'\d+(?:\.\d+)?', '#', tail)


def _error_place(e, items, keep, lines):
    """The move(s) a sequence planning error is about: 'line 84 (movel)', 'lines 12-15' (or 'move 3
    (movel)', 'moves 1-4' without lines), else the whole sequence. keep: index in items of each
    planned item (_skip_repeats)."""
    info = getattr(e, 'info', {})
    if 'item' in info:
        return _item_names(f'item {info["item"]}', items, keep, lines)
    g = info.get('items')
    if g:
        if g[0] == g[-1]:
            return _item_names(f'item {g[0]}', items, keep, lines)
        return _item_names(f'items {g[0]}-{g[-1]}', items, keep, lines)
    return f'The blended sequence of {len(items)} moves'


def _item_names(msg, items, first=0, lines=None):
    """seq counts the planned items from 0 ('item 2 (line)', 'items 0-3'); the program reader counts
    the sequence's moves from 1 (skipped moves included) and knows them by command name, or, with
    lines (program line of each item), by line. first: the number of skipped leading moves, or the
    index in items of each planned item."""
    import re

    def index(k):
        if isinstance(first, int):
            return k + first
        return first[k] if k < len(first) else len(items)

    def one(m):
        k = index(int(m.group(1)))
        if k >= len(items):
            return m.group(0)
        return _move_name(items, k, lines)

    def rng(m):
        a, b = index(int(m.group(1))), index(int(m.group(2)))
        if (
            lines is not None
            and a < len(lines)
            and b < len(lines)
            and None not in (lines[a], lines[b])
        ):
            return f'lines {lines[a]}-{lines[b]}'
        return f'moves {a + 1}-{b + 1}'

    msg = re.sub(r'items (\d+)-(\d+)', rng, msg)
    msg = re.sub(r'item (\d+)(?: \((?:line|circ|joint)\))?', one, msg)
    return msg
