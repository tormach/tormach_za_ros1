"""Offline tests for tormach_planner pose paths (5-axis tool vectors, spin optimisation)."""

import math
import os

import numpy as np
import pytest

PyKDL = pytest.importorskip('PyKDL')
from robot_command.gcode.ik_za6 import FastChain  # noqa: E402
from robot_command.gcode.kinematics import Chain  # noqa: E402
from robot_command.gcode.planner import PlanOptions  # noqa: E402
from robot_command.tormach_planner.pose_path import PosePath  # noqa: E402
from robot_command.tormach_planner.single import (  # noqa: E402
    PlanError,
    ToolChain,
)
from robot_command.tormach_planner.spin import plan_pose_path  # noqa: E402

kdl = PyKDL
FIX = os.path.join(os.path.dirname(__file__), '..', 'gcode', 'fixtures')
SEED = np.radians([-32.3, 14.0, 52.1, 0.0, 23.9, 117.7])
VLIM = [2.0, 3.1, 3.9, 4.4, 5.7, 9.3]
ALIM = [6.0, 10.0, 12.0, 40.0, 48.0, 80.0]
CART = dict(
    max_trans_vel=1.0, max_trans_acc=2.25, max_trans_dec=-5.0, max_rot_vel=1.57
)
# an angled tool: TCP 200 mm out along tool0 z and 50 mm sideways, tilted 30 deg, so that the
# spin about the tool axis moves all wrist joints (a straight tool would spin J6 alone)
TOOL = kdl.Frame(
    kdl.Rotation.RPY(0, math.radians(30), 0), kdl.Vector(0.05, 0, 0.2)
)
OPTS = PlanOptions()


@pytest.fixture(scope='module')
def chain():
    with open(os.path.join(FIX, 'za6.urdf')) as f:
        return ToolChain(FastChain(Chain(f.read())), TOOL)


def helix(turns=1.5, n=200):
    """A 60 mm helix in front of the robot, the tool tilting up to 35 deg from straight down."""
    th = np.linspace(0, turns * 2 * math.pi, n)
    P = np.stack(
        [
            0.55 + 0.06 * np.cos(th),
            0.06 * np.sin(th),
            0.45 + 0.03 * th / (2 * math.pi),
        ],
        1,
    )
    tilt = math.radians(35) * np.sin(th / 3)
    D = np.stack(
        [np.sin(tilt) * np.cos(th), np.sin(tilt) * np.sin(th), -np.cos(tilt)], 1
    )
    return P, D


def plan(chain, P, D=None, R=None, spin='auto', vs=0.05, **kw):
    """D: the TCP z axis (into the work); the path takes CNC tool vectors, V = -D."""
    path = PosePath(P, None if D is None else -np.asarray(D), R=R, cart=CART)
    return (
        path,
        plan_pose_path(
            path,
            chain,
            SEED,
            VLIM,
            ALIM,
            CART,
            vs,
            1.0,
            OPTS,
            spin=spin,
            jvel=1.0,
            jacc=1.0,
            **kw,
        ),
    )


def test_helix_auto_spin_holds_feed_within_limits(chain):
    P, D = helix()
    path, r = plan(chain, P, D)
    assert (
        r['feed_drop'] is None
    )  # 50 mm/s held wherever the joints allow: everywhere here
    assert max(r['ratios'][:2]) <= 0.95 and r['ratios'][2] <= 1.0
    assert r['pos_dev_m'] < 2e-6 and r['rot_dev_rad'] < 2e-5
    assert abs(r['tcp_speed_max'] - 0.05) < 0.0025
    assert (
        abs(r['duration'] - path.L / 0.05) < 0.5
    )  # feed-limited (plus the ramps)
    assert path.spline_dev_m < 1e-4
    assert not r['at_start'] and r['q_start'].shape == (6,)
    # the output follows the path: the tool axis at every sample is the path's direction
    R, X = chain.fk_batch(r['q'])
    Dp = path.rot_batch(r['u'])[:, :, 2]
    assert (
        np.max(np.arccos(np.clip(np.sum(R[:, :, 2] * Dp, axis=1), -1, 1)))
        < 2e-5
    )


def test_auto_spin_is_continuous_and_smooth(chain):
    P, D = helix()
    path, r = plan(chain, P, D)
    phi = path.spin_at(r['u'])
    dphi = np.diff(phi)
    assert np.all(np.abs(dphi) < math.radians(2))  # per 4 ms sample
    assert np.max(np.abs(np.diff(r['q'], axis=0))) < 0.05  # no joint jump
    # the spin rate is bounded: the rotation limit holds the tool turning rate
    assert np.max(np.abs(dphi) / np.diff(r['t'])) < CART['max_rot_vel'] * 1.05


def test_auto_spin_is_deterministic(chain):
    P, D = helix()
    _, a = plan(chain, P, D)
    _, b = plan(chain, P, D)
    for k in ('t', 'q', 'qd', 'u'):
        assert np.array_equal(a[k], b[k])
    assert np.array_equal(a['spin']['phi_nodes'], b['spin']['phi_nodes'])


def test_auto_spin_succeeds_where_path_spin_winds_the_wrist(chain):
    P, D = helix()
    with pytest.raises(PlanError) as e:
        plan(
            chain, P, D, spin='path'
        )  # 1.5 turns of tangent-following spin: J4 past 180 deg
    assert 'joint_4' in str(e.value)
    _, r = plan(chain, P, D, spin='auto')
    assert r['feed_drop'] is None
    # auto also keeps J5 further from its limit than a constant spin
    _, c = plan(chain, P, D, spin=0.0)
    j5 = (
        lambda res: np.max(np.abs(res['q'][:, 4])) / chain.upper[4]
    )  # noqa: E731
    assert j5(r) < j5(c) - 0.1


def test_constant_spin_is_relative_to_reference_frame(chain):
    P, D = helix(turns=0.5)
    path, r = plan(chain, P, D, spin=math.radians(90))
    R, _ = chain.fk_batch(r['q'])
    B = path.base_rot_batch(r['u'])
    # TCP x axis = reference frame y axis (spin 90 deg about the tool axis)
    assert np.max(np.linalg.norm(R[:, :, 0] - B[:, :, 1], axis=1)) < 1e-4


def test_no_spin_error_names_the_point_and_reason(chain):
    P, D = helix()
    with pytest.raises(PlanError) as e:
        plan(chain, P + np.array([1.5, 0, 0]), D)
    assert e.value.kind == 'spin' and 'out of reach' in str(e.value)
    with pytest.raises(PlanError) as e:
        plan(chain, P + np.array([-0.9, 0, -0.3]), D)
    assert e.value.kind == 'spin'
    msg = str(e.value)
    assert msg.startswith('no spin angle keeps') or msg.startswith(
        'no continuous spin keeps'
    )
    assert 'mm along the path (point' in msg and 'limits' in msg


class _Branches:
    """A stand-in arm whose IK gives, at every pose, three solutions on the shoulder branch -1
    that leave the limits of joint_2 and two on branch +1 that leave those of joint_3.
    """

    joint_names = [f'joint_{j}' for j in range(1, 7)]
    lower, upper = -np.full(6, 2.0), np.full(6, 2.0)

    def all_solutions(self, f):
        bad2 = [-1.0, 2.5, 0.0, 0.0, 1.0, 0.0]
        bad3 = [1.0, 0.0, 2.5, 0.0, 1.0, 0.0]
        return [np.array(bad2)] * 3 + [np.array(bad3)] * 2

    @staticmethod
    def branch_of(q):
        return (1 if q[0] >= 0 else -1, 1, 1 if q[4] >= 0 else -1)


class _Poses:
    def frames_with_spin(self, u, phi):
        return [None] * len(phi)


@pytest.mark.parametrize(
    'q0, prev, joint',
    [
        (
            None,
            None,
            'joint_2',
        ),  # no branch known: the joint most solutions leave
        ([0.5, 0, 0, 0, -1, 0], None, 'joint_3'),  # the robot's branch (+1)
        ([0.5, 0, 0, 0, 1, 0], [[0.4, 0, 0, 0, 1, 0]], 'joint_3'),
        (
            [0.5, 0, 0, 0, 1, 0],
            [[-0.4, 0, 0, 0, 1, 0]],
            'joint_2',
        ),  # planned on -1
    ],
)
def test_no_spin_error_names_the_joint_of_the_planned_branch(q0, prev, joint):
    from robot_command.tormach_planner.spin import _no_spin_error

    with pytest.raises(PlanError) as e:
        _no_spin_error(
            _Poses(),
            _Branches(),
            0.1,
            3,
            _Branches.lower,
            _Branches.upper,
            np.zeros(4),
            q0=None if q0 is None else np.array(q0),
            prev=None if prev is None else np.array(prev),
        )
    assert e.value.kind == 'spin' and e.value.info['joint'] == joint
    assert f'leaves the limits of {joint},' in str(e.value)


def test_rotation_limit_caps_the_feed_and_is_reported(chain):
    # 20 mm of travel while the tool sweeps 120 deg: 6 deg/mm, far over 90 deg/s at 200 mm/s
    n = 40
    P = np.stack(
        [0.55 + np.linspace(0, 0.02, n), np.zeros(n), np.full(n, 0.45)], 1
    )
    a = np.radians(np.linspace(-60, 60, n))
    D = np.stack([np.sin(a), np.zeros(n), -np.cos(a)], 1)
    path, r = plan(chain, P, D, vs=0.2)
    assert r['feed_drop'] is not None
    assert (
        r['feed_drop']['cause']
        == 'the tool turns faster than the rotation limit'
    )
    assert r['tcp_speed_max'] < 0.02
    # the tool turning rate stays within the rotation limit
    R, _ = chain.fk_batch(r['q'])
    from robot_command.tormach_planner.paths import rot_angle_batch

    w = rot_angle_batch(R[:-1], R[1:]) / np.diff(r['t'])
    assert w.max() < CART['max_rot_vel'] * 1.05


def test_six_axis_input_fixes_the_spin(chain):
    n = 30
    P = np.stack(
        [0.55 + np.linspace(0, 0.05, n), np.zeros(n), np.full(n, 0.45)], 1
    )
    R = np.array([[[0, 1, 0], [1, 0, 0], [0, 0, -1.0]]] * n)
    path, r = plan(chain, P, R=R, vs=0.1)
    assert path.has_orientation and r['spin']['mode'] == 'fixed'
    assert r['rot_dev_rad'] < 1e-6 and r['feed_drop'] is None
    Rk, _ = chain.fk_batch(r['q'])
    assert np.max(np.abs(Rk - R[0])) < 1e-5


def test_sparse_uneven_points_are_rejected():
    P = np.array(
        [
            [0.5, 0, 0.45],
            [0.52, 0.01, 0.45],
            [0.54, -0.01, 0.45],
            [0.56, 0.01, 0.45],
            [0.58, -0.01, 0.45],
        ]
    )
    with pytest.raises(ValueError) as e:
        PosePath(P, np.tile([0, 0, 1.0], (5, 1)), cart=CART)
    assert 'departs' in str(e.value)


def test_reorientation_stretch_holds_position(chain):
    n = 30
    Pa = np.stack(
        [0.55 + np.linspace(0, 0.05, n), np.zeros(n), np.full(n, 0.45)], 1
    )
    Da = np.tile([0, 0, -1.0], (n, 1))
    a = np.radians(np.linspace(0, 60, 20))
    Db = np.stack([np.sin(a), np.zeros(20), -np.cos(a)], 1)
    Pb = np.tile(Pa[-1], (20, 1))
    Pc, Dc = Pa + np.array([0.05, 0, 0]), np.tile(Db[-1], (n, 1))
    P, D = np.vstack([Pa, Pb[1:], Pc[1:]]), np.vstack([Da, Db[1:], Dc[1:]])
    path, r = plan(chain, P, D, spin=0.0, vs=0.1)
    assert path.stretch.sum() == 19 and abs(path.L - 0.1) < 1e-6
    assert path.U > path.L + path.r_eq * math.radians(59)
    assert r['pos_dev_m'] < 5e-6
    assert (
        np.all(np.diff(r['s_tcp']) >= -1e-12)
        and abs(r['s_tcp'][-1] - 0.1) < 1e-6
    )
    # the tool turns through 60 deg while the TCP holds at the stretch
    on = (r['u'] > path.u_knots[n - 1] + 1e-6) & (
        r['u'] < path.u_knots[n + 18] - 1e-6
    )
    _, X = chain.fk_batch(r['q'][on])
    assert np.max(np.linalg.norm(X - Pa[-1], axis=1)) < 5e-6


def test_tool_vector_follows_the_cnc_convention():
    # I J K points from the tool tip back toward the flange: (0, 0, 1) is a tool pointing
    # straight down, so the TCP z axis (into the work) is (0, 0, -1)
    n = 10
    P = np.stack(
        [0.55 + np.linspace(0, 0.05, n), np.zeros(n), np.full(n, 0.45)], 1
    )
    path = PosePath(P, np.tile([0, 0, 1.0], (n, 1)), cart=CART, spin=0.0)
    u = np.linspace(0, path.U, 5)
    assert np.allclose(path.rot_batch(u)[:, :, 2], [0, 0, -1.0], atol=1e-9)
    a = math.radians(20)
    V = np.tile([math.sin(a), 0, math.cos(a)], (n, 1))
    path = PosePath(
        P, 3 * V, cart=CART, spin=0.0
    )  # not normalised: only the direction counts
    assert np.allclose(path.rot_batch(u)[:, :, 2], -V[0], atol=1e-9)


def test_spin_range_keeps_the_auto_spin_inside(chain):
    P, D = helix(turns=0.5)
    _, free = plan(chain, P, D)
    mid = float(np.median(free['spin']['phi_nodes']))
    half = math.radians(40)
    path, r = plan(chain, P, D, spin_offset=mid, spin_range=(-half, half))
    phi = r['spin']['phi_nodes']
    assert np.all(phi >= mid - half - 1e-9) and np.all(phi <= mid + half + 1e-9)
    # the profile between the nodes stays inside too (a little spline overshoot allowed)
    s = path.spin_at(np.linspace(0, path.U, 400))
    assert np.all(np.abs(s - mid) <= half + math.radians(1))
    assert r['rot_dev_rad'] < 1e-4


def test_spin_range_is_checked_and_named_in_errors(chain):
    P, D = helix(turns=0.5)
    with pytest.raises(ValueError):
        plan(chain, P, D, spin=0.0, spin_range=(-1.0, 1.0))
    with pytest.raises(ValueError):
        plan(chain, P, D, spin_range=(1.0, -1.0))
    with pytest.raises(PlanError) as e:
        plan(
            chain,
            P + np.array([1.5, 0, 0]),
            D,
            spin_range=(math.radians(-30), math.radians(30)),
        )
    assert 'every spin angle in spin_range (-30 to 30 deg)' in str(e.value)


def _at_first_pose(chain, P, D, dphi=0.0):
    """The robot at the path's first pose (a free plan's start configuration), its tool turned by
    dphi about its axis: (joints, TCP x axis = the reference the spin is counted from).
    """
    _, free = plan(chain, P, D)
    f0 = chain.fk(free['q_start'])
    f = kdl.Frame(f0.M * kdl.Rotation.RotZ(dphi), f0.p)
    q = np.asarray(chain.ik(f, free['q_start'], max_step=10.0), float)
    f = chain.fk(q)
    return q, [f.M[0, 0], f.M[1, 0], f.M[2, 0]]


def test_auto_spin_starts_from_the_robots_spin(chain):
    """phi_start: the profile starts with the spin the robot has (no move at the start) and is
    optimised from there, whatever that spin is"""
    P, D = helix(turns=0.5)
    for dphi in (0.0, math.pi / 2, math.pi):
        q0, ref = _at_first_pose(chain, P, D, dphi)
        path = PosePath(P, -D, cart=CART, ref=ref)
        r = plan_pose_path(
            path,
            chain,
            q0,
            VLIM,
            ALIM,
            CART,
            0.05,
            1.0,
            OPTS,
            spin='auto',
            jvel=1.0,
            jacc=1.0,
            phi_start=0.0,
        )
        assert r['at_start'] and np.allclose(r['q'][0], q0)
        assert abs(path.spin_at(np.zeros(1))[0]) < 1e-9
        assert abs(r['spin']['phi_nodes'][0]) < 1e-9
        assert r['pos_dev_m'] < 2e-6 and r['rot_dev_rad'] < 1e-4


def test_fixed_and_path_spin_lead_in_from_the_robots_spin(chain):
    """a constant or 'path' spin with phi_start: the spin blends from the robot's spin into
    the programmed one over the first knot interval, then holds it"""
    P, D = helix(turns=0.5)
    q0, ref = _at_first_pose(chain, P, D, math.radians(40))
    for spin in (math.radians(60), 'path'):
        path = PosePath(P, -D, cart=CART, ref=ref)
        r = plan_pose_path(
            path,
            chain,
            q0,
            VLIM,
            ALIM,
            CART,
            0.05,
            1.0,
            OPTS,
            spin=spin,
            jvel=1.0,
            jacc=1.0,
            phi_start=0.0,
        )
        assert r['at_start'] and np.allclose(r['q'][0], q0)
        u1 = path.u_knots[1]
        assert abs(path.spin_at(np.zeros(1))[0]) < 1e-9
        after = path.spin_at(np.array([u1, 0.5 * (u1 + path.U), path.U]))
        nominal = path.spin_at_nominal(
            np.array([u1, 0.5 * (u1 + path.U), path.U])
        )
        assert np.allclose(after, nominal, atol=1e-9)
        if spin != 'path':
            assert np.allclose(after, math.radians(60))


def test_auto_spin_ends_in_the_given_configuration(chain):
    """end=(phi_end, q_end): the profile ends with that spin in that configuration (what
    follows continues without a move), optimised up to it; an end no continuous spin reaches
    is an error."""
    P, D = helix(turns=0.5)
    path, free = plan(chain, P, D)
    U = path.U
    # the free plan's end, turned by 60 deg about the tool axis
    phi_free = float(path.spin_at(np.array([U]))[0])
    f = path.frames_with_spin(
        np.array([U]), np.array([phi_free + math.pi / 3])
    )[0]
    q_end = np.asarray(chain.ik(f, free['q'][-1], max_step=10.0), float)
    path2 = PosePath(P, -D, cart=CART)
    r = plan_pose_path(
        path2,
        chain,
        SEED,
        VLIM,
        ALIM,
        CART,
        0.05,
        1.0,
        OPTS,
        spin='auto',
        jvel=1.0,
        jacc=1.0,
        end=(phi_free + math.pi / 3, q_end),
    )
    assert np.allclose(r['q'][-1], q_end, atol=1e-6)
    assert (
        abs(path2.spin_at(np.array([U]))[0] - (phi_free + math.pi / 3)) < 1e-9
    )
    assert r['pos_dev_m'] < 2e-6 and r['rot_dev_rad'] < 1e-4
    # from the free plan's own start (its spin and configuration pinned), the same end pose
    # with the wrist flipped and J6 a turn further round is a branch change: not reachable
    q_other = max(
        chain.configurations(f, q_end), key=lambda q: abs(q[5] - q_end[5])
    )
    assert abs(q_other[5] - q_end[5]) > 5.0
    with pytest.raises(PlanError) as e:
        plan_pose_path(
            PosePath(P, -D, cart=CART),
            chain,
            free['q'][0],
            VLIM,
            ALIM,
            CART,
            0.05,
            1.0,
            OPTS,
            spin='auto',
            jvel=1.0,
            jacc=1.0,
            phi_start=float(path.spin_at(np.zeros(1))[0]),
            end=(phi_free + math.pi / 3, q_other),
        )
    assert e.value.kind == 'spin' and 'must end in' in str(e.value)


def test_spin_range_rejects_a_start_outside_it(chain):
    P, D = helix(turns=0.5)
    q0, ref = _at_first_pose(chain, P, D)
    path = PosePath(P, -D, cart=CART, ref=ref)
    with pytest.raises(PlanError) as e:
        plan_pose_path(
            path,
            chain,
            q0,
            VLIM,
            ALIM,
            CART,
            0.05,
            1.0,
            OPTS,
            spin='auto',
            jvel=1.0,
            jacc=1.0,
            phi_start=0.0,
            spin_offset=math.radians(90),
            spin_range=(math.radians(-30), math.radians(30)),
        )
    assert e.value.kind == 'spin' and e.value.info.get('start_outside_range')
    assert 'outside spin_range' in str(e.value)


def test_suggestion_covers_the_free_profile(chain):
    """the search behind the error's suggestion: without the spin_range, the span of a profile
    that works (rounded outward to 5 deg); with the start pinned, the start spin of a free
    profile relative to the pinned one"""
    from robot_command.tormach_planner import spin as SP

    P, D = helix(turns=0.5)
    path, free = plan(chain, P, D)
    phi = free['spin']['phi_nodes']
    mid = float(phi[0])
    kw = dict(n_spin=SP.N_SPIN, node_du=SP.NODE_DU, spin_offset=mid)
    s = SP._suggest(path, chain, SEED, VLIM, (-0.01, 0.01), None, kw)
    lo, hi = s['range']
    assert lo <= phi.min() - mid + 1e-9 and hi >= phi.max() - mid - 1e-9
    assert hi - lo <= np.ptp(phi) + math.radians(10) + 1e-9
    _, r = plan(chain, P, D, spin_offset=mid, spin_range=(lo, hi))
    assert r['rot_dev_rad'] < 1e-4
    q0, ref = _at_first_pose(chain, P, D, math.radians(50))
    path = PosePath(P, -D, cart=CART, ref=ref)
    s = SP._suggest(path, chain, q0, VLIM, None, 0.0, dict(kw, spin_offset=0.0))
    assert 'start' in s and -math.pi <= s['start'] <= math.pi


def test_per_move_feed_scales(chain):
    """feed: the second half of the path at half the feed"""
    n = 40
    P = np.stack(
        [0.55 + np.linspace(0, 0.1, n), np.zeros(n), np.full(n, 0.45)], 1
    )
    D = np.tile([0, 0, -1.0], (n, 1))
    feed = np.where(np.arange(n) < n // 2, 1.0, 0.5)
    path = PosePath(P, -D, cart=CART, spin=0.0, feed=feed)
    r = plan_pose_path(
        path,
        chain,
        SEED,
        VLIM,
        ALIM,
        CART,
        0.1,
        1.0,
        OPTS,
        spin=0.0,
        jvel=1.0,
        jacc=1.0,
    )
    assert (
        r['feed_drop'] is None
    )  # the lower feed of the second half is not a drop
    X = chain.fk_xyz(r['q'])
    v = np.linalg.norm(np.diff(X, axis=0), axis=1) / np.diff(r['t'])
    s = r['s_tcp'][1:]
    assert abs(v[(s > 0.02) & (s < 0.045)].max() - 0.1) < 0.003
    assert abs(v[(s > 0.06) & (s < 0.09)].max() - 0.05) < 0.003
    assert (
        path.knot_at(path.u_knots[5]) == 5
        and path.knot_at(path.u_knots[5] + 1e-6) == 6
    )
    assert path.knot_at(0.0) == 1
