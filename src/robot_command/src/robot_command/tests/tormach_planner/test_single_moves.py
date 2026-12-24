"""Offline tests for tormach_planner single moves (no ROS master, no robot)."""

import math
import os

import numpy as np
import pytest

PyKDL = pytest.importorskip('PyKDL')
from scipy.interpolate import CubicSpline  # noqa: E402

from robot_command.gcode.kinematics import Chain  # noqa: E402
from robot_command.gcode.planner import PlanOptions  # noqa: E402
from robot_command.tormach_planner.paths import CircPath, LinePath  # noqa: E402
from robot_command.tormach_planner.single import (  # noqa: E402
    PlanError,
    ToolChain,
    plan_joint,
    plan_single,
)

kdl = PyKDL
FIX = os.path.join(os.path.dirname(__file__), '..', 'gcode', 'fixtures')
SEED = np.radians([-32.3, 14.0, 52.1, 0.0, 23.9, 117.7])
VLIM = [1.8, 2.8, 3.5, 4.0, 5.2, 8.4]
ALIM = [6.0, 10.0, 12.0, 40.0, 48.0, 80.0]
CART = dict(
    max_trans_vel=1.0, max_trans_acc=2.25, max_trans_dec=-5.0, max_rot_vel=1.57
)
# a long, angled tool: TCP 200 mm out along tool0 z and 50 mm sideways, tilted 30 deg
TOOL = kdl.Frame(
    kdl.Rotation.RPY(0, math.radians(30), 0), kdl.Vector(0.05, 0, 0.2)
)


@pytest.fixture(scope='module')
def chain():
    with open(os.path.join(FIX, 'za6.urdf')) as f:
        return Chain(f.read())


def _offset(f, dx=0.0, dy=0.0, dz=0.0, rx=0.0, ry=0.0, rz=0.0):
    """f moved in world xyz and rotated about its own axes."""
    return kdl.Frame(
        f.M * kdl.Rotation.RPY(rx, ry, rz), f.p + kdl.Vector(dx, dy, dz)
    )


def _line_dev(P, a, b):
    d = b - a
    t = np.clip((P - a) @ d / (d @ d), 0, 1)
    return np.linalg.norm(P - (a + t[:, None] * d), axis=1).max()


def test_tool_line_keeps_tcp_straight(chain):
    tc = ToolChain(chain, TOOL)
    f0 = tc.fk(SEED)
    f1 = _offset(
        f0, dx=0.10, dy=-0.05, rz=math.radians(40), rx=math.radians(15)
    )
    r = plan_single(
        LinePath(f0, f1, CART),
        tc,
        SEED,
        VLIM,
        ALIM,
        CART,
        0.5,
        0.5,
        PlanOptions(),
    )
    tcp = np.array([list(tc.fk(q).p) for q in r['q']])
    flange = np.array([list(chain.fk(q).p) for q in r['q']])
    a, b = np.array(list(f0.p)), np.array(list(f1.p))
    assert _line_dev(tcp, a, b) < 1e-5  # TCP on the line
    assert r['pos_dev_m'] < 1e-5
    # and tool0 is not: with this rotation and tool it bows by centimetres
    assert _line_dev(flange, flange[0], flange[-1]) > 5e-3
    # ends where asked, in the TCP
    fe = tc.fk(r['q'][-1])
    assert (fe.p - f1.p).Norm() < 1e-5
    assert (fe.M.Inverse() * f1.M).GetRotAngle()[0] < 1e-4


def test_tool_speed_is_tcp_speed(chain):
    """The feed limits the TCP speed (with a tool), not the tool0 speed."""
    tc = ToolChain(chain, TOOL)
    f0 = tc.fk(SEED)
    f1 = _offset(f0, dx=0.25)
    vs = 0.1
    r = plan_single(
        LinePath(f0, f1, CART),
        tc,
        SEED,
        VLIM,
        ALIM,
        CART,
        vs,
        1.0,
        PlanOptions(),
    )
    assert r['tcp_speed_max'] <= vs * CART['max_trans_vel'] * 1.02
    assert r['tcp_speed_max'] >= vs * CART['max_trans_vel'] * 0.9


def test_no_tool_unchanged(chain):
    """ToolChain with the identity tool plans the same move as the bare chain."""
    f0 = chain.fk(SEED)
    f1 = _offset(f0, dx=0.1, dz=-0.05, rz=math.radians(20))
    a = plan_single(
        LinePath(f0, f1, CART),
        chain,
        SEED,
        VLIM,
        ALIM,
        CART,
        0.5,
        0.5,
        PlanOptions(),
    )
    tc = ToolChain(chain, kdl.Frame())
    b = plan_single(
        LinePath(f0, f1, CART),
        tc,
        SEED,
        VLIM,
        ALIM,
        CART,
        0.5,
        0.5,
        PlanOptions(),
    )
    assert abs(a['duration'] - b['duration']) < 1e-9
    assert np.allclose(a['q'], b['q'])


def test_tool_arc_keeps_tcp_on_circle(chain):
    tc = ToolChain(chain, TOOL)
    f0 = tc.fk(SEED)
    f1 = _offset(f0, dx=0.12, dy=0.12, rz=math.radians(30))
    mid = np.array(list(f0.p)) + np.array(
        [0.12 - 0.12 / math.sqrt(2), 0.12 / math.sqrt(2), 0.0]
    )
    path = CircPath(f0, mid, f1, CART)
    r = plan_single(path, tc, SEED, VLIM, ALIM, CART, 0.5, 0.5, PlanOptions())
    tcp = np.array([list(tc.fk(q).p) for q in r['q']])
    assert np.abs(np.linalg.norm(tcp - path.c, axis=1) - path.r).max() < 1e-5
    assert r['pos_dev_m'] < 1e-5


def test_limits_respected(chain):
    tc = ToolChain(chain, TOOL)
    f0 = tc.fk(SEED)
    f1 = _offset(f0, dx=0.2, dy=0.1, dz=-0.1, rz=math.radians(60))
    r = plan_single(
        LinePath(f0, f1, CART),
        tc,
        SEED,
        VLIM,
        ALIM,
        CART,
        1.0,
        1.0,
        PlanOptions(),
    )
    assert max(r['ratios'][:2]) <= 0.95 + 1e-9


def test_unreachable_line_raises(chain):
    f0 = chain.fk(SEED)
    f1 = _offset(f0, dx=2.0)  # 2 m away: out of reach
    with pytest.raises(PlanError):
        plan_single(
            LinePath(f0, f1, CART),
            chain,
            SEED,
            VLIM,
            ALIM,
            CART,
            0.5,
            0.5,
            PlanOptions(),
        )


def test_joint_move(chain):
    q1 = SEED + np.radians([20, -10, 15, 30, -20, 45])
    r = plan_joint(SEED, q1, VLIM, ALIM, 0.5, 0.5, PlanOptions())
    assert np.allclose(r['q'][-1], q1, atol=1e-6)
    assert max(r['ratios'][:2]) <= 0.95 + 1e-9


def test_joint_move_to_current_position_is_a_no_op():
    """A program that loops back to its start point moves to where it already is: no error."""
    r = plan_joint(SEED, SEED, VLIM, ALIM, 0.5, 0.5, PlanOptions())
    assert (
        r['stationary'] and np.allclose(r['q'], SEED) and r['duration'] < 0.05
    )


def test_tiny_joint_move_reaches_its_target():
    """A move that takes less than retime's 1 ms grid used to come out as a trajectory that never
    left the start."""
    q1 = SEED + 1e-6
    r = plan_joint(SEED, q1, VLIM, ALIM, 1.0, 1.0, PlanOptions())
    assert np.allclose(r['q'][-1], q1, rtol=0, atol=1e-12)
    assert np.all(np.diff(r['q'][:, 0]) >= 0)  # monotonic, no overshoot
    assert np.allclose(r['qd'][[0, -1]], 0) and np.allclose(
        r['qdd'][[0, -1]], 0
    )


def test_line_stays_on_the_path_between_ik_samples(chain):
    """retime interpolates the joints with a cubic spline through the IK samples; where the joints
    are far from polynomial along the line (here a long move with a large reorientation) that
    spline used to leave the line by several um between samples (stress test case 1132).
    """
    q0 = np.array(
        [-0.735637916217347, -0.4417150492374392, -0.39901265946082654]
        + [-0.9435847240251012, 0.8898740689898998, -0.8387533146526756]
    )
    f1 = kdl.Frame(
        kdl.Rotation.Quaternion(
            0.1815954069538578,
            0.26400748909114014,
            -0.12462843518341941,
            0.939037223447924,
        ),
        kdl.Vector(
            0.35668287909535007, -0.05240748198812334, 1.3726289517354988
        ),
    )
    r = plan_single(
        LinePath(chain.fk(q0), f1, CART),
        chain,
        q0,
        VLIM,
        ALIM,
        CART,
        0.5,
        1.0,
        PlanOptions(),
    )
    assert r['pos_dev_m'] < 1e-6


def _za7_like_chain():
    """The ZA6 fixture with the ZA7 link offsets and joint limits (J6 +-180 deg), where stress
    test case 200614 was found; with the closed-form IK, as on the robot."""
    import re

    from robot_command.gcode.ik_za6 import FastChain

    with open(os.path.join(FIX, 'za6.urdf')) as f:
        s = f.read()
    for name, xyz, lo, hi in (
        ('joint_1', '0 0 0.385', -2.95, 2.95),
        ('joint_2', '0.05 0 0.0', -1.38, 2.17),
        ('joint_3', '0.0 0.0 0.44', -math.pi / 2, 1.20),
        ('joint_4', '0.0 0.0 0.04', -3.3, 3.3),
        ('joint_5', '0.42 0.0 0.0', -2.05, 2.05),
        ('joint_6', '0.075 0.0 0.0', -math.pi, math.pi),
    ):
        blk = re.search(
            r'<joint name="%s" type="revolute">.*?</joint>' % name, s, re.S
        ).group(0)
        nb = re.sub(r'xyz="[^"]*"', f'xyz="{xyz}"', blk, count=1)
        nb = re.sub(r'lower="[^"]*"', f'lower="{lo!r}"', nb)
        nb = re.sub(r'upper="[^"]*"', f'upper="{hi!r}"', nb)
        s = s.replace(blk, nb)
    return FastChain(Chain(s))


def _wrist_swing_to_the_j6_limit():
    """A 0.5 mm movel at |J5| = 1e-4 with a tool, whose J4/J6 swing ends J6 1.2 mrad from its
    limit: the joint spline between the IK samples used to pass the limit by 0.47 mrad (stress
    test case 200614). Returns (chain, q0, path, cart)."""
    tool = kdl.Frame(
        kdl.Rotation.Quaternion(
            0.13774567787926006,
            -0.6769295497669306,
            -0.20646944355751992,
            0.6929378628383442,
        ),
        kdl.Vector(
            0.018606971853321247, 0.13175558836645543, 0.024581591912354716
        ),
    )
    tc = ToolChain(_za7_like_chain(), tool)
    q0 = np.array(
        [-0.07803449403999974, 0.44026948946291244, -0.4568929221623338]
        + [0.1583189188559495, -5.9912906200526834e-05, -2.7025634222553556]
    )
    f1 = kdl.Frame(
        kdl.Rotation.Quaternion(
            0.24321324341273978,
            0.06515696604739897,
            -0.2638201237454416,
            0.931128793621534,
        ),
        kdl.Vector(0.7624014903474999, 0.06017787122388469, 0.890385560635535),
    )
    cart = dict(
        max_trans_vel=0.5,
        max_trans_acc=0.8,
        max_trans_dec=-0.8,
        max_rot_vel=1.57,
    )
    return tc, q0, LinePath(tc.fk(q0), f1, cart), cart


ZA7_VLIM = [2.0, 3.1, 3.9, 3.0, 3.8, 6.2]
ZA7_ALIM = [6.0, 10.0, 12.0, 10.0, 12.0, 20.0]


def test_output_stays_within_the_joint_limits_between_ik_samples(monkeypatch):
    from robot_command.tormach_planner import single

    tc, q0, path, cart = _wrist_swing_to_the_j6_limit()
    lo, hi = np.asarray(tc.lower), np.asarray(tc.upper)

    def excess(r):
        ex, _ = single.limit_excess(r['t'], r['q'], r['qd'], r['qdd'], lo, hi)
        return float(ex.max())

    monkeypatch.setattr(single, 'LIMIT_TOL_RAD', np.inf)  # without the check
    r = plan_single(
        path, tc, q0, ZA7_VLIM, ZA7_ALIM, cart, 1.0, 0.79, PlanOptions()
    )
    assert excess(r) > 1e-4
    monkeypatch.undo()
    r = plan_single(
        path, tc, q0, ZA7_VLIM, ZA7_ALIM, cart, 1.0, 0.79, PlanOptions()
    )
    assert excess(r) <= single.LIMIT_TOL_RAD
    assert r['pos_dev_m'] < 1e-6 and r['end_err_rad'] < 1e-9


def test_output_passing_a_joint_limit_names_the_joint(chain, monkeypatch):
    """If the refinement cannot keep the output within a joint limit, the error names the joint,
    for the operator in robot terms (the planning-scene check does not look at joint bounds).
    """
    from robot_command.tormach_planner import ros_glue, single

    f0 = chain.fk(SEED)
    f1 = _offset(f0, dx=0.1)

    def always(t, q, qd, qdd, lo, hi, n_interior=8):
        ex = np.zeros(len(t) - 1)
        ex[len(ex) // 2] = 1e-3
        return ex, np.full(len(ex), 5)

    monkeypatch.setattr(single, 'limit_excess', always)
    with pytest.raises(PlanError) as e:
        plan_single(
            LinePath(f0, f1, CART),
            chain,
            SEED,
            VLIM,
            ALIM,
            CART,
            0.5,
            0.5,
            PlanOptions(),
        )
    assert str(e.value) == 'joint_6 would pass its limit'
    lo, hi = np.degrees(chain.lower[5]), np.degrees(chain.upper[5])
    limits = f'({lo:.1f} to {hi:.1f} deg)'
    assert ros_glue.error_text(e.value) == (
        f'J6 would pass its limit {limits}',
        'Move the target away from the joint limit.',
    )
    assert ros_glue.cannot_be_planned(
        ros_glue.line_name(12, 'line'), ros_glue.error_text(e.value)
    ) == (
        f'line 12 (movel) cannot be planned: J6 would pass its limit {limits}. '
        'Move the target away from the joint limit.'
    )


# stress test case 205208: a movel starting with |J5| = 3e-4, where the IK changes branch within
# the first step (the test limits; no tool)
WRIST_Q0 = np.array(
    [0.11293904670752175, 0.9816735623863135, 0.057012778655749274]
    + [-0.8510252558726554, -0.0002765940437495556, 1.682824299137848]
)
WRIST_TARGET = kdl.Frame(
    kdl.Rotation.Quaternion(
        0.9043696679267574,
        -0.33291977383947363,
        0.23799828650926624,
        -0.12098241004118498,
    ),
    kdl.Vector(0.7010028474473343, 0.07497198675363685, 0.2602567474280253),
)
WRIST_WARNING = (
    'the move starts with the wrist almost straight (J5 near 0), where the arm can turn '
    'either way; it may flip the wrist differently from run to run. Start this move from a '
    'point away from that pose.'
)


def test_singularity_at(chain):
    from robot_command.gcode.ik_za6 import FastChain
    from robot_command.tormach_planner.single import singularity_at

    fc = FastChain(chain)
    assert singularity_at(fc, SEED) is None
    q = SEED.copy()
    q[4] = 0.01
    assert singularity_at(fc, q) == 'wrist'
    assert singularity_at(ToolChain(fc, TOOL), q) == 'wrist'
    q = SEED.copy()
    q[2] = (
        (fc.dph + math.pi) % (2 * math.pi) - math.pi + 0.02
    )  # elbow stretched
    assert fc.lower[2] < q[2] < fc.upper[2]
    assert singularity_at(fc, q) == 'elbow'
    q = SEED.copy()
    W = fc.w2 + fc.w3 * complex(math.cos(q[2]), math.sin(q[2]))
    q2 = math.asin(-fc.x2 / abs(W)) - math.atan2(W.imag, W.real)
    q[1] = (
        (q2 + math.pi) % (2 * math.pi) - math.pi + 0.01
    )  # wrist point above the base axis
    assert fc.lower[1] < q[1] < fc.upper[1]
    assert singularity_at(fc, q) == 'shoulder'
    assert singularity_at(chain, q) is None  # KDL chain: no arm geometry


def test_branch_change_at_the_wrist_singularity_warns(chain):
    """A move that starts with the wrist almost straight: the IK changes branch within a step
    (the midpoint solution differs seeded from either side), which the planner keeps as is, with
    a warning in robot terms; an ordinary move has none."""
    from robot_command.gcode.ik_za6 import FastChain

    fc = FastChain(chain)
    r = plan_single(
        LinePath(fc.fk(WRIST_Q0), WRIST_TARGET, CART),
        fc,
        WRIST_Q0,
        VLIM,
        ALIM,
        CART,
        0.069,
        0.067,
        PlanOptions(),
    )
    assert r['branch_warning'] == WRIST_WARNING
    _, r = _line(fc)
    assert r['branch_warning'] is None


def test_branch_change_at_the_stretched_elbow_warns(chain):
    """Stress test case 205168: a movel starting 0.5 deg from the stretched elbow (ZA6 limits)."""
    from robot_command.gcode.ik_za6 import FastChain

    fc = FastChain(chain)
    q0 = np.array(
        [-1.095090946768384, 0.4448823432259488, -1.488050946168867]
        + [-0.28084614745503345, -1.8462876944062316, 1.3663291778903446]
    )
    f1 = kdl.Frame(
        kdl.Rotation.Quaternion(
            -0.17520562310485513,
            0.52765002376855,
            0.8311950864260692,
            -0.0017805478503821707,
        ),
        kdl.Vector(0.1808726106148854, -0.3907749720114247, 1.2014791365130162),
    )
    cart = dict(
        max_trans_vel=1.5,
        max_trans_acc=4.0,
        max_trans_dec=-4.0,
        max_rot_vel=1.57,
    )
    r = plan_single(
        LinePath(fc.fk(q0), f1, cart),
        fc,
        q0,
        [2.0, 3.1, 3.9, 3.0, 3.8, 6.2],
        [6.0, 10.0, 12.0, 10.0, 12.0, 20.0],
        cart,
        1.0,
        0.134,
        PlanOptions(),
    )
    assert r['branch_warning'] == (
        'the move starts with the elbow almost fully stretched, where the arm can turn '
        'either way; it may bend the elbow differently from run to run. Start this move from '
        'a point away from that pose.'
    )


def test_line_to_current_pose_is_a_no_op(chain):
    f0 = chain.fk(SEED)
    r = plan_single(
        LinePath(f0, f0, CART),
        chain,
        SEED,
        VLIM,
        ALIM,
        CART,
        0.5,
        0.5,
        PlanOptions(),
    )
    assert r['stationary'] and np.allclose(r['q'], SEED)


def _line(chain, vs=0.5, **kw):
    f0 = chain.fk(SEED)
    f1 = _offset(f0, dx=0.15, dy=-0.05, rz=math.radians(20))
    return f0, plan_single(
        LinePath(f0, f1, CART),
        chain,
        SEED,
        VLIM,
        ALIM,
        CART,
        vs,
        0.5,
        PlanOptions(),
        **kw,
    )


def test_samples_are_on_the_exact_grid(chain):
    """The samples are 4 ms apart exactly and the move ends on the grid (the exact curve, at most
    one sample period slower), so a sequence of groups keeps one uniform sample period.
    """
    _, r = _line(chain)
    dt = PlanOptions().dt_out
    assert np.allclose(np.diff(r['t']), dt, rtol=0, atol=1e-12)
    assert r['duration'] == pytest.approx(
        round(r['duration'] / dt) * dt, abs=1e-12
    )
    assert r['fastest'] == r['duration'] and 'stretch' not in r


def test_duration_stretches_a_faster_move(chain):
    """duration= longer than the fastest plan: same path, that long (on the sample grid), gentler."""
    _, r = _line(chain)
    d = 3.0 * r['duration'] + 0.001
    _, s = _line(chain, duration=d)
    dt = PlanOptions().dt_out
    assert d <= s['duration'] < d + dt
    assert s['duration'] == pytest.approx(
        round(s['duration'] / dt) * dt, abs=1e-12
    )
    assert np.allclose(np.diff(s['t']), dt, rtol=0, atol=1e-12)
    k = s['stretch']
    assert (
        k == pytest.approx(s['duration'] / r['duration'])
        and s['fastest'] == r['duration']
    )
    # the same curve: the stretched samples lie on the planned one, at 1/k the speed
    qsp = CubicSpline(r['t'], r['q'], axis=0)
    assert np.max(np.abs(qsp(s['t'] / k) - s['q'])) < 1e-6
    assert s['pos_dev_m'] < 1e-6
    assert np.max(np.abs(s['qd'])) == pytest.approx(
        np.max(np.abs(r['qd'])) / k, rel=0.02
    )
    assert np.max(np.abs(s['qdd'])) == pytest.approx(
        np.max(np.abs(r['qdd'])) / k**2, rel=0.05
    )
    # consistent: the stretched velocities are the time derivative of the stretched positions
    qd_num = np.gradient(s['q'], s['t'], axis=0)
    assert (
        np.max(np.abs(qd_num - s['qd'])) < 0.05 * np.max(np.abs(s['qd'])) + 1e-6
    )


def test_duration_shorter_than_possible_keeps_the_fastest_plan(chain):
    _, r = _line(chain)
    _, s = _line(chain, duration=0.5 * r['duration'])
    assert s['duration'] == r['duration'] and 'stretch' not in s
    assert np.array_equal(s['q'], r['q'])


def test_duration_unset_or_zero_is_unchanged(chain):
    _, r = _line(chain)
    for d in (0.0, None):
        _, s = _line(chain, duration=d)
        assert np.array_equal(s['q'], r['q']) and 'stretch' not in s


def test_duration_on_a_no_op_move_stays_a_no_op(chain):
    f0 = chain.fk(SEED)
    r = plan_single(
        LinePath(f0, f0, CART),
        chain,
        SEED,
        VLIM,
        ALIM,
        CART,
        0.5,
        0.5,
        PlanOptions(),
        duration=5.0,
    )
    assert r['stationary'] and np.allclose(r['q'], SEED)


def _rot_rate(chain, r):
    """Tool rotation rate (rad/s) between the trajectory samples."""
    from robot_command.tormach_planner.paths import rot_angle_batch

    R, _ = chain.fk_batch(r['q'])
    return rot_angle_batch(R[1:], R[:-1]) / np.diff(r['t'])


@pytest.mark.parametrize(
    'vs, acc, absolute',
    [(1.0, 1.0, False), (0.1, 1.0, False), (0.1, 0.1, False), (0.1, 0.1, True)],
)
def test_rotation_dominated_line_follows_the_scales(chain, vs, acc, absolute):
    """A 90 deg tool rotation with 0 to 10 mm of translation: the rotation runs at most at
    rs * max_rot_vel (rs = vs for a scaled move, 1.0 for an absolute feed), and the duration does
    not jump where the move stops being a pure rotation (10 um), so a few um of difference between
    the measured start and a target does not change the speed.
    """
    rs = 1.0 if absolute else vs
    kw = dict(jvel=1.0, jacc=1.0) if absolute else {}
    f0 = chain.fk(SEED)
    durations = []
    for dx in (0.0, 9e-6, 11e-6, 1e-3, 1e-2):
        path = LinePath(f0, _offset(f0, dx=dx, rz=math.pi / 2), CART)
        r = plan_single(
            path, chain, SEED, VLIM, ALIM, CART, vs, acc, PlanOptions(), **kw
        )
        assert _rot_rate(chain, r).max() <= rs * CART['max_rot_vel'] * 1.002
        durations.append(r['duration'])
    assert max(durations) == pytest.approx(min(durations), rel=0.01)
    # at least the time the rotation needs at rs * max_rot_vel
    assert min(durations) > (math.pi / 2) / (rs * CART['max_rot_vel'])


@pytest.mark.parametrize('max_rot_acc', [None, 3.0])
def test_rotation_angular_acceleration_follows_accel_scale(chain, max_rot_acc):
    """The rotation's angular acceleration is bounded by acc * max_rot_acc (without it in the
    limits: max_trans_acc / r_eq), in a pure rotation and with translation alike.
    """
    cart = dict(CART, max_rot_acc=max_rot_acc)
    bound = (
        max_rot_acc
        or CART['max_trans_acc']
        / LinePath(chain.fk(SEED), chain.fk(SEED), CART).r_eq
    )
    f0 = chain.fk(SEED)
    for dx in (0.0, 1e-3):
        path = LinePath(f0, _offset(f0, dx=dx, rz=math.pi / 2), cart)
        for acc in (1.0, 0.2):
            r = plan_single(
                path, chain, SEED, VLIM, ALIM, cart, 1.0, acc, PlanOptions()
            )
            w = _rot_rate(chain, r)
            tm = 0.5 * (r['t'][1:] + r['t'][:-1])
            alpha = np.abs(np.diff(w)) / np.diff(tm)
            assert alpha.max() <= acc * bound * 1.1
            assert alpha.max() >= acc * bound * 0.8  # and it is what binds


def test_arc_centripetal_limit_is_not_reduced_by_its_rotation(chain):
    """A tight arc that also turns the tool a lot: its centripetal acceleration is limited by
    max_trans_acc alone, so the TCP reaches the rotation cap (here below the centripetal limit).
    """
    cart = dict(CART, max_rot_vel=3.5, max_rot_acc=14.0)
    f0 = chain.fk(SEED)
    p0 = np.array(list(f0.p))
    r_arc = 0.02
    mid = p0 + [r_arc, r_arc, 0]
    path = CircPath(f0, mid, _offset(f0, dx=2 * r_arc, rz=math.pi / 2), cart)
    cap = cart['max_rot_vel'] * path.L / path.theta
    assert cap**2 / r_arc < cart['max_trans_acc']
    r = plan_single(
        path, chain, SEED, VLIM, ALIM, cart, 1.0, 1.0, PlanOptions()
    )
    assert r['tcp_speed_max'] == pytest.approx(cap, rel=0.03)


def test_translation_dominated_moves_keep_their_limits(chain):
    """Where the translation dominates (L >= r_eq * theta) the feed and the Cartesian acceleration
    are as before; at vs = 1 the rotation cap is the full max_rot_vel as before.
    """
    f0 = chain.fk(SEED)
    line = LinePath(f0, _offset(f0, dx=0.2, rz=math.radians(5)), CART)
    for acc in (1.0, 0.3):
        assert line.accel_cap(acc, CART) == acc * CART['max_trans_acc']
    for vs in (1.0, 0.3):
        assert line.speed_cap(np.zeros(3), vs, CART) == pytest.approx(
            vs * CART['max_trans_vel']
        )
    rot = LinePath(f0, _offset(f0, dx=0.01, rz=math.pi / 2), CART)
    assert rot.speed_cap(np.zeros(1), 1.0, CART)[0] == pytest.approx(
        CART['max_rot_vel'] * rot.L / rot.theta
    )
    assert rot.accel_cap(1.0, CART) == pytest.approx(
        CART['max_trans_acc'] * rot.L / (rot.r_eq * rot.theta)
    )


def test_absolute_feed_caps_use_the_full_rotation_limits(chain):
    """With a rotation scale of 1.0 (an absolute velocity= / accel=) the caps of a move with
    translation are bounded by the full rotation limits, and so are those of a pure rotation.
    """
    cart = dict(CART, max_rot_acc=3.0)
    f0 = chain.fk(SEED)
    rot = LinePath(f0, _offset(f0, dx=0.01, rz=math.pi / 2), cart)
    assert rot.speed_cap(np.zeros(1), 0.1, cart, 1.0)[0] == pytest.approx(
        min(
            0.1 * cart['max_trans_vel'], cart['max_rot_vel'] * rot.L / rot.theta
        )
    )
    assert rot.speed_cap(np.zeros(1), 0.1, cart)[0] == pytest.approx(
        0.1 * cart['max_rot_vel'] * rot.L / rot.theta
    )
    assert rot.accel_cap(0.1, cart, 1.0) == pytest.approx(
        min(0.1 * cart['max_trans_acc'], 3.0 * rot.L / rot.theta)
    )
    assert rot.accel_cap(0.1, cart) == pytest.approx(
        0.1 * 3.0 * rot.L / rot.theta
    )
    pure = LinePath(f0, _offset(f0, rz=math.pi / 2), cart)
    assert pure.speed_cap(np.zeros(1), 0.1, cart, 1.0)[0] == pytest.approx(
        cart['max_rot_vel'] * pure.r_eq
    )
    assert pure.speed_cap(np.zeros(1), 0.1, cart)[0] == pytest.approx(
        0.1 * cart['max_rot_vel'] * pure.r_eq
    )
    assert pure.accel_cap(0.1, cart, 1.0) == pytest.approx(3.0 * pure.r_eq)
    assert pure.accel_cap(0.1, cart) == pytest.approx(0.1 * 3.0 * pure.r_eq)


def test_scales_slow_the_move_where_the_joint_limits_bind(chain):
    """With joint limits that bind along the whole move, velocity_scale and accel_scale still slow
    it proportionally (the joint limits are scaled as well): at (vs, acc) = (k, k^2) the move is
    the full-speed one slowed by k. An absolute feed (jvel = jacc = 1) uses the full joint limits.
    """
    f0 = chain.fk(SEED)
    path = LinePath(f0, _offset(f0, dx=0.3, dy=0.1), CART)
    vlim = np.array(VLIM) * 0.05
    alim = np.array(ALIM) * 0.05

    def plan(vs, acc, **kw):
        return plan_single(
            path, chain, SEED, vlim, alim, CART, vs, acc, PlanOptions(), **kw
        )

    full = plan(1.0, 1.0)
    assert (
        full['tcp_speed_max'] < 0.5 * CART['max_trans_vel']
    )  # the joints bind
    half = plan(0.5, 0.25)
    assert half['duration'] == pytest.approx(2 * full['duration'], rel=0.03)
    # an absolute feed above what the joints allow: the joint-limited plan at any scale
    held = plan(0.5, 0.25, jvel=1.0, jacc=1.0)
    assert held['duration'] == pytest.approx(full['duration'], rel=0.03)
