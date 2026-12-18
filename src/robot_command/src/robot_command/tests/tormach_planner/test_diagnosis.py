"""Why a pose has no IK solution near a seed (Chain.diagnose, FastChain.diagnose) and the planner
errors built on it. No ROS master or robot; the operator-text tests import ros_glue, which needs
the ROS Python packages (rospy, moveit_msgs)."""

import math
import os

import numpy as np
import pytest

PyKDL = pytest.importorskip('PyKDL')
from robot_command.gcode.ik_za6 import FastChain  # noqa: E402
from robot_command.gcode.kinematics import Chain  # noqa: E402
from robot_command.gcode.planner import PlanOptions  # noqa: E402
from robot_command.tormach_planner.paths import LinePath  # noqa: E402
from robot_command.tormach_planner.single import (  # noqa: E402
    PlanError,
    plan_single,
)

kdl = PyKDL
FIX = os.path.join(os.path.dirname(__file__), '..', 'gcode', 'fixtures')
VLIM = [1.8, 2.8, 3.5, 4.0, 5.2, 8.4]
ALIM = [6.0, 10.0, 12.0, 40.0, 48.0, 80.0]
CART = dict(
    max_trans_vel=1.5,
    max_trans_acc=4.0,
    max_trans_dec=-4.0,
    max_rot_vel=3.5,
    max_rot_acc=14.0,
)


@pytest.fixture(scope='module')
def chains():
    with open(os.path.join(FIX, 'za6.urdf')) as f:
        c = Chain(f.read())
    return c, FastChain(c)


def plan_error(chain, q0, target, vel=0.1):
    """The PlanError of a movel from q0 to the frame target (fails the test if it plans)."""
    path = LinePath(chain.fk(q0), target, CART)
    with pytest.raises(PlanError) as e:
        plan_single(
            path,
            chain,
            q0,
            VLIM,
            ALIM,
            CART,
            vel / CART['max_trans_vel'],
            0.5,
            PlanOptions(),
            jvel=1.0,
            jacc=1.0,
        )
    return e.value


def test_wrapped_joint_past_its_limit_is_a_joint_limit(chains):
    """J6 (+-360 deg) turning past its limit: the solution wrapped back into the limits is a full
    turn away from the seed, but the joint is moving continuously into its limit, not jumping.
    """
    c, _ = chains
    seed = np.radians([0, 10, -20, 0, 40, 359.9])
    q = seed.copy()
    q[5] = math.radians(360.5)
    d = c.diagnose(c.fk(q), seed, 0.05)
    assert d['kind'] == 'joint_limit' and d['joint'] == 'joint_6'
    assert d['detail']['value_deg'] == pytest.approx(360.5, abs=0.05)


def test_movel_turning_j6_past_its_limit(chains):
    c, fc = chains
    q0 = np.radians([0, 10, -20, 0, 40, 340])
    f0 = c.fk(q0)
    target = kdl.Frame(f0.M * kdl.Rotation.RotX(math.radians(-40)), f0.p)
    e = plan_error(fc, q0, target)
    assert e.info['diag']['kind'] == 'joint_limit'
    assert e.info['diag']['joint'] == 'joint_6'


def pose(x, y, z, a, b, c):
    """kdl.Frame of a program pose p[x, y, z, a, b, c] (mm, deg), as robot_command builds it."""
    a, b, c = (math.radians(v) for v in (a, b, c))
    return kdl.Frame(
        kdl.Rotation.EulerZYX(c, b, a), kdl.Vector(x / 1e3, y / 1e3, z / 1e3)
    )


def test_joint_limit_near_the_wrist_singularity_says_so(chains):
    """A movel passing close to the wrist singularity (J5 ~ 0.6 deg): J4 swings fast and runs into
    its limit. That is a joint limit, and the operator is told that the singularity causes it.
    """
    from robot_command.tormach_planner import ros_glue

    _, fc = chains
    q0 = np.radians([-118.317, 4.114, -31.914, 83.871, 14.552, -113.680])
    e = plan_error(
        fc, q0, pose(-265.855, -406.492, 1216.022, 27.513, -52.964, 10.290)
    )
    d = e.info['diag']
    assert d['kind'] == 'joint_limit' and d['joint'] == 'joint_4'
    assert d['detail']['near_singularity'] == 'wrist'
    assert 'wrist singularity' in d['message']
    cause, action = ros_glue.error_text(e)
    assert cause == (
        'the path passes close to the wrist singularity, where J4 would have to turn past '
        'its joint limit'
    )
    assert action == ros_glue.ERR_SINGULARITY[1]


def test_j4_turning_past_180_is_still_a_joint_limit(chains):
    """J4 turning continuously past -180 deg (a move past the shoulder singularity) stays a J4
    joint limit."""
    _, fc = chains
    q0 = np.radians([-36.221, -17.505, -41.027, -135.487, -29.553, -105.426])
    e = plan_error(
        fc,
        q0,
        pose(34.797, 27.839, 1324.291, -55.587, 8.903, -95.536),
        vel=0.15,
    )
    assert e.info['diag']['kind'] == 'joint_limit'
    assert e.info['diag']['joint'] == 'joint_4'
    # J1 swings by the shoulder singularity on this path, and J4 with it
    assert e.info['diag']['detail']['near_singularity'] == 'shoulder'


def test_reachable_pose_is_not_reported_out_of_reach(chains):
    """A movel through the wrist singularity where KDL does not converge from the seed: the pose
    where the IK stops has exact solutions, so it is not at the edge of the robot's reach but
    the singularity."""
    from robot_command.tormach_planner import ros_glue

    _, fc = chains
    q0 = np.radians([101.595, -10.197, -3.738, 42.369, -24.309, -140.499])
    target = pose(-104.218, 402.021, 1065.322, 89.184, 10.309, -153.573)
    e = plan_error(fc, q0, target, vel=0.05)
    f = LinePath(fc.fk(q0), target, CART).frames(np.array([e.info['at_u']]))[0]
    assert fc.all_solutions(f)
    assert e.info['diag']['kind'] == 'singularity'
    assert ros_glue.error_text(e) == ros_glue.ERR_SINGULARITY


def test_unreachable_pose_is_still_out_of_reach(chains):
    c, fc = chains
    f = c.fk(np.radians([0, 10, -20, 0, 40, 0]))
    far = kdl.Frame(f.M, f.p + kdl.Vector(1.0, 0, 0))
    assert not fc.all_solutions(far)
    assert fc.diagnose(far, np.radians([0, 10, -20, 0, 40, 0]), 0.05)[
        'kind'
    ] == ('unreachable')


def test_movel_to_a_target_out_of_reach(chains):
    """A movel to a target that no joint position reaches is out of reach, not 'at the edge of
    the reach' where the path leaves it."""
    from robot_command.tormach_planner import ros_glue

    c, fc = chains
    q0 = np.radians([0, 10, -20, 0, 40, 0])
    f0 = c.fk(q0)
    e = plan_error(fc, q0, kdl.Frame(f0.M, f0.p + kdl.Vector(1.0, 0, 0)))
    assert e.info['diag']['kind'] == 'unreachable'
    assert ros_glue.error_text(e) == ros_glue.ERR_OUT_OF_REACH


def test_path_leaving_the_reach_between_reachable_ends(chains):
    """Both ends reachable, the line between them is not (the elbow would have to stretch beyond
    straight): the path is at the edge of the reach."""
    from robot_command.tormach_planner import ros_glue

    _, fc = chains
    q0 = np.radians([-0.034, 38.585, -81.970, -36.431, -105.275, -76.268])
    target = pose(388.408, 31.655, 1162.284, -105.511, -4.892, 133.651)
    assert fc.all_solutions(target)
    e = plan_error(fc, q0, target)
    assert ros_glue.error_text(e) == ros_glue.ERR_EDGE_OF_REACH


def test_joint_limit_reports_the_value_the_path_needs(chains):
    """The IK stops at the sample where J1 reaches its limit; the diagnosis gives how far the path
    would take J1 (about 180 deg here), not the limit itself."""
    c, fc = chains
    q0 = np.radians([160, 10, -20, 0, 40, 0])
    q1 = q0.copy()
    q1[0] = math.radians(180)
    e = plan_error(fc, q0, c.fk(q1))
    d = e.info['diag']
    assert d['kind'] == 'joint_limit' and d['joint'] == 'joint_1'
    assert d['detail']['limit_deg'] == pytest.approx(169.6, abs=0.05)
    assert d['detail']['value_deg'] == pytest.approx(180.0, abs=0.5)
    assert 'would need up to 180.0 deg' in d['message']


def test_wrapping_joint_limit_reports_the_value_the_path_needs(chains):
    """The same for J6 turning past +-360 deg, where the IK wraps angles (the tool turns 40 deg
    about its x axis from J6 = 340 deg; J4 turns too and J6 ends near 398.6 deg).
    """
    c, fc = chains
    q0 = np.radians([0, 10, -20, 0, 40, 340])
    f0 = c.fk(q0)
    target = kdl.Frame(f0.M * kdl.Rotation.RotX(math.radians(-40)), f0.p)
    d = plan_error(fc, q0, target).info['diag']
    assert d['joint'] == 'joint_6'
    assert d['detail']['value_deg'] == pytest.approx(398.6, abs=0.1)


@pytest.mark.parametrize(
    'joint, start, end',
    [(0, -160.0, -180.0), (1, -95.0, -110.0), (2, -110.0, -125.0)],
)
def test_lower_joint_limit_reports_the_value_the_path_needs(
    chains, joint, start, end
):
    """A joint running into its LOWER limit: the value logged is past that limit."""
    c, fc = chains
    q0 = np.radians([0, 10, -20, 0, 40, 0])
    q0[joint] = math.radians(start)
    q1 = q0.copy()
    q1[joint] = math.radians(end)
    d = plan_error(fc, q0, c.fk(q1)).info['diag']
    assert d['kind'] == 'joint_limit' and d['joint'] == f'joint_{joint + 1}'
    assert d['detail']['side'] == 'lower'
    lim = math.degrees(c.lower[joint])
    assert d['detail']['value_deg'] < lim - 3.0
    assert (
        f'would need up to {d["detail"]["value_deg"]:.1f} deg' in d['message']
    )


def test_short_move_with_a_large_rotation_reports_the_value_the_path_needs(
    chains,
):
    """0.5 mm of travel with 40 deg of rotation: J6 still followed to where the path takes it."""
    c, fc = chains
    q0 = np.radians([0, 10, -20, 0, 40, 340])
    f0 = c.fk(q0)
    target = kdl.Frame(
        f0.M * kdl.Rotation.RotX(math.radians(-40)),
        f0.p + kdl.Vector(0.0005, 0, 0),
    )
    d = plan_error(fc, q0, target).info['diag']
    assert d['joint'] == 'joint_6'
    assert d['detail']['value_deg'] > 395.0


def test_joint_limit_near_the_wrist_singularity_reports_the_value(chains):
    """J4 swings fast near the wrist singularity; it is still followed past its limit."""
    _, fc = chains
    q0 = np.radians([-118.317, 4.114, -31.914, 83.871, 14.552, -113.680])
    d = plan_error(
        fc, q0, pose(-265.855, -406.492, 1216.022, 27.513, -52.964, 10.290)
    ).info['diag']
    assert d['joint'] == 'joint_4'
    assert d['detail']['value_deg'] > 181.0


def test_joint_limit_near_the_shoulder_singularity_says_so(chains):
    """A movel passing the wrist point close beside the J1 axis: J1 swings by ~160 deg and J4 runs
    into its limit. The singularity nearest the pose where the IK stops is named: the shoulder
    one."""
    from robot_command.tormach_planner import ros_glue

    _, fc = chains
    q0 = np.radians([83.489, -16.574, -41.780, 11.254, -62.442, -172.515])
    e = plan_error(
        fc,
        q0,
        pose(15.816, -146.275, 1360.606, 2.305, -31.708, 98.286),
        vel=0.05,
    )
    d = e.info['diag']
    assert d['kind'] == 'joint_limit' and d['joint'] == 'joint_4'
    assert d['detail']['near_singularity'] == 'shoulder'
    assert 'near the shoulder singularity' in d['message']
    cause, action = ros_glue.error_text(e)
    assert cause.startswith('the path passes close to the shoulder singularity')
    assert action == ros_glue.ERR_SINGULARITY[1]


def test_closed_form_capability_is_tested_not_guessed(chains):
    """Only a chain with a closed-form IK (FastChain, or a ToolChain on one) offers all_solutions;
    an AttributeError raised inside it is a real error, not 'no closed form'."""
    from robot_command.tormach_planner import single

    c, fc = chains
    tool = kdl.Frame(kdl.Vector(0, 0, 0.1))
    assert hasattr(single.ToolChain(fc, tool), 'all_solutions')
    assert not hasattr(single.ToolChain(c, tool), 'all_solutions')
    assert single._out_of_reach(c, c.fk(np.zeros(6))) is None

    class Broken:
        def all_solutions(self, frame):
            raise AttributeError('a bug inside the solver')

    with pytest.raises(AttributeError):
        single._out_of_reach(Broken(), c.fk(np.zeros(6)))
