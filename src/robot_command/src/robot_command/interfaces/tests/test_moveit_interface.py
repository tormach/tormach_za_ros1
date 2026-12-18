import pytest

from geometry_msgs.msg import Pose, Point, Quaternion
from moveit_msgs.msg import MoveItErrorCodes
from pytest_mock import mocker  # noqa: F401

from robot_command.interfaces.moveit_interface import MoveItInterface


@pytest.mark.parametrize(
    'pose1, pose2, position_tolerance, orientation_tolerance, expected',
    [
        (
            Pose(
                position=Point(x=0, y=0, z=0),
                orientation=Quaternion(x=0, y=0, z=0, w=1),
            ),
            Pose(
                position=Point(x=0, y=0, z=0),
                orientation=Quaternion(x=0, y=0, z=0, w=1),
            ),
            0.1,
            0.1,
            True,
        ),
        (
            Pose(
                position=Point(x=46.54, y=548.22, z=218.54),
                orientation=Quaternion(x=178.17, y=766.19, z=359.10, w=1),
            ),
            Pose(
                position=Point(x=46.5, y=548.3, z=218.54),
                orientation=Quaternion(x=178.17, y=766.1, z=359.18, w=1),
            ),
            0.1,
            0.1,
            True,
        ),
        (
            Pose(
                position=Point(x=143.58, y=400.59, z=45.32),
                orientation=Quaternion(x=447.56, y=394.46, z=949.68, w=1),
            ),
            Pose(
                position=Point(x=46.5, y=548.3, z=218.54),
                orientation=Quaternion(x=178.17, y=766.1, z=359.18, w=1),
            ),
            0.23,
            0.04,
            False,
        ),
    ],
)
def test_comparing_poses_within_tolerance_limit_returns_true(
    pose1, pose2, position_tolerance, orientation_tolerance, expected
):
    assert expected is MoveItInterface.compare_poses(
        pose1, pose2, position_tolerance, orientation_tolerance
    )


@pytest.mark.parametrize(
    'joints1, joints2, tolerance, expected',
    [
        (
            [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            [0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            0.1,
            True,
        ),
        (
            [515.52, 322.17, 610.70, 663.10, 397.53, 848.02],
            [515.56, 322.17, 610.62, 663.10, 397.58, 848.02],
            0.1,
            True,
        ),
        (
            [818.62, 772.99, 944.91, 654.27, 64.19, 280.57],
            [818.7, 772.99, 944.91, 654.2, 64.19, 280.57],
            0.01,
            False,
        ),
    ],
)
def test_comparing_joints_within_tolerance_limit_returns_true(
    joints1, joints2, tolerance, expected
):
    assert expected is MoveItInterface.compare_joints(
        joints1, joints2, tolerance
    )


# ---------------------------------------------------------------- the movej IK solution check
import math  # noqa: E402
import os  # noqa: E402
import types  # noqa: E402
import xml.etree.ElementTree as ET  # noqa: E402

PyKDL = pytest.importorskip('PyKDL')
from robot_command.rpl import Pose as RplPose  # noqa: E402

kdl = PyKDL
FIX = os.path.join(os.path.dirname(__file__), 'fixtures', 'za6.urdf')
Q_HOME = [0.0, math.radians(20), math.radians(40), 0.0, math.radians(30), 0.0]
Q_TARGET = [math.radians(v) for v in (-32.3, 14.0, 52.1, 0.0, 23.9, 117.7)]


def _za6_fk():
    """Forward kinematics of the ZA6 model (the fixture URDF, world -> tool0: the pose
    joints_to_pose reports and the movej IK server solves for)."""
    root = ET.parse(FIX).getroot()
    by_child = {j.find('child').get('link'): j for j in root.findall('joint')}
    joints, link = [], 'tool0'
    while link != 'world':
        joints.append(by_child[link])
        link = joints[-1].find('parent').get('link')
    chain = kdl.Chain()
    for j in reversed(joints):
        o = j.find('origin')
        xyz = [float(v) for v in (o.get('xyz', '') or '0 0 0').split()]
        rpy = [float(v) for v in (o.get('rpy', '') or '0 0 0').split()]
        f = kdl.Frame(kdl.Rotation.RPY(*rpy), kdl.Vector(*xyz))
        if j.get('type') == 'fixed':
            joint = kdl.Joint(j.get('name'), getattr(kdl.Joint, 'None'))
        else:
            ax = j.find('axis')
            axis = kdl.Vector(*[float(v) for v in ax.get('xyz').split()])
            joint = kdl.Joint(j.get('name'), f.p, f.M * axis, kdl.Joint.RotAxis)
        chain.addSegment(kdl.Segment(j.find('child').get('link'), joint, f))
    assert chain.getNrOfJoints() == 6
    solver = kdl.ChainFkSolverPos_recursive(chain)

    def fk(q):
        ja = kdl.JntArray(len(q))
        for i, v in enumerate(q):
            ja[i] = v
        out = kdl.Frame()
        assert solver.JntToCart(ja, out) >= 0
        return out

    fk.chain = chain  # the solver does not keep the chain alive
    return fk


@pytest.fixture(scope='module')
def fk():
    return _za6_fk()


def _moveit(ik_result, fk):
    """The real MoveItInterface, without its ROS connections: the movej IK server (answering
    ik_result) is stubbed and joints_to_pose computes the FK of the model."""
    m = MoveItInterface.__new__(MoveItInterface)
    m.joint_names = ['joint_%d' % i for i in range(1, 7)]
    m._movej_handler = types.SimpleNamespace(
        call_movej_ik_server=lambda target: ik_result
    )
    m._joints_to_pose = types.SimpleNamespace(
        get_pose_from_joint_values=lambda joints: RplPose.from_kdl_frame(
            fk(joints)
        ).to_ros_pose()
    )
    return m


def test_movej_ik_solution_at_the_target_is_accepted(fk):
    target = RplPose.from_kdl_frame(fk(Q_TARGET))
    m = _moveit((tuple(Q_TARGET), True), fk)
    assert m.movej_pose_to_joints(target) == Q_TARGET


def test_movej_ik_server_returning_the_current_joints_is_rejected(fk):
    """The server can log 'Failed IK search at iteration ... SUCCESS at attempt: 10' and return
    the current joints with success: the robot would not move and the program would go on.
    """
    target = RplPose.from_kdl_frame(fk(Q_TARGET))
    with pytest.raises(ValueError, match='IK solution'):
        _moveit((tuple(Q_HOME), True), fk).movej_pose_to_joints(target)


def test_movej_ik_without_success_or_without_joints_is_rejected(fk):
    target = RplPose.from_kdl_frame(fk(Q_TARGET))
    for result in (
        ([], False),
        (tuple(Q_TARGET), False),
        ([], True),
        (None, True),
        (tuple(Q_TARGET[:5]), True),
        (tuple(Q_TARGET + [0.0]), True),
    ):
        with pytest.raises(ValueError, match='IK solution'):
            _moveit(result, fk).movej_pose_to_joints(target)


def test_movej_ik_solution_tolerance(fk):
    """The IK server's analytic model can place its solution about 1 mm from the target as the
    URDF computes it: accepted within 5 mm and 0.01 rad, rejected beyond."""
    f = fk(Q_TARGET)
    for offset, fits in (
        (kdl.Frame(kdl.Vector(0.001, 0, 0)), True),
        (kdl.Frame(kdl.Vector(0, 0.006, 0)), False),
        (kdl.Frame(kdl.Rotation.RotZ(0.005)), True),
        (kdl.Frame(kdl.Rotation.RotX(0.02)), False),
    ):
        target = RplPose.from_kdl_frame(f * offset)
        m = _moveit((tuple(Q_TARGET), True), fk)
        if fits:
            assert m.movej_pose_to_joints(target) == Q_TARGET
        else:
            with pytest.raises(ValueError, match='IK solution'):
                m.movej_pose_to_joints(target)


def test_pilz_ptp_request_uses_the_checked_solution(fk):
    """movej(p[...]) with Pilz: the PTP request's joint goal goes through the check."""
    target = RplPose.from_kdl_frame(fk(Q_TARGET))
    m = _moveit((tuple(Q_HOME), True), fk)
    with pytest.raises(ValueError, match='IK solution'):
        m._create_request(
            target, None, planner_id=m.PTP_MOVE_PLANNER['planner_id']
        )


def test_failed_sequence_reports_planning_error_details():
    """A failed sequence plan returns PlanningErrorDetails (as single moves do), not the raw
    MoveItErrorCodes message, so the move command can report it."""
    from types import SimpleNamespace

    from moveit_msgs.msg import MoveItErrorCodes

    from robot_command.interfaces.moveit_interface import PlanningErrorDetails

    mi = MoveItInterface.__new__(MoveItInterface)
    mi._seq_move_group_action = SimpleNamespace(gh=None)
    mi._planning_goal = SimpleNamespace(
        request=SimpleNamespace(
            items=[SimpleNamespace(req=None), SimpleNamespace(req=None)]
        )
    )
    mi._set_planning_active = lambda value: None
    result = SimpleNamespace(
        response=SimpleNamespace(
            error_code=MoveItErrorCodes(val=MoveItErrorCodes.NO_IK_SOLUTION),
            planned_trajectories=[],
            planning_time=0.25,
        )
    )
    mi._seq_move_group_done_cb(3, result)
    success, plan, planning_time, details = mi._planning_result
    assert not success and plan is None and planning_time == 0.25
    assert isinstance(details, PlanningErrorDetails)
    assert details.error_message == 'No IK solution'
    assert details.context_error_string == 'sequence of 2 moves'


@pytest.mark.parametrize(
    'code',
    [MoveItErrorCodes.FAILURE, MoveItErrorCodes.PLANNING_FAILED],
)
def test_generic_planning_failure_codes_have_operator_text(code):
    """Pilz's sequence capability returns FAILURE when blending fails and PLANNING_FAILED from the
    planning pipeline; neither may show as "Unknown error"."""
    from robot_command.interfaces.moveit_interface import PlanningErrorDetails

    details = PlanningErrorDetails(
        error_code=code,
        context_error_string='sequence of 3 moves',
        context_error_code=code,
    )
    assert details.error_message == 'Planning failed'


# ---------------------------------------------------------- movej on a calibrated robot
import os  # noqa: E402
import xml.etree.ElementTree as ET  # noqa: E402

import numpy as np  # noqa: E402

from robot_command.rpl import Pose as RplPose  # noqa: E402
from robot_command.tormach_planner import ros_glue  # noqa: E402

PyKDL = pytest.importorskip('PyKDL')
from robot_command.gcode.ik_za6 import FastChain  # noqa: E402
from robot_command.gcode.kinematics import Chain, pose_error  # noqa: E402

FIX = os.path.join(
    os.path.dirname(__file__),
    '..',
    '..',
    'tests',
    'gcode',
    'fixtures',
    'za6.urdf',
)
Q = np.radians([-32.3, 14.0, 52.1, 10.0, 23.9, 117.7])


def _urdf(calibrated):
    """The fixture URDF, with synthetic millimetre / milliradian joint origin deviations."""
    with open(FIX) as f:
        urdf = f.read()
    if not calibrated:
        return urdf
    root = ET.fromstring(urdf)
    for i, joint in enumerate(
        j for j in root.findall('joint') if j.get('name').startswith('joint_')
    ):
        origin = joint.find('origin')
        xyz = [float(x) for x in origin.get('xyz').split()]
        rpy = [float(x) for x in origin.get('rpy').split()]
        xyz[i % 3] += 0.0008
        rpy[(i + 1) % 3] += 0.0015
        origin.set('xyz', ' '.join(repr(x) for x in xyz))
        origin.set('rpy', ' '.join(repr(x) for x in rpy))
    return ET.tostring(root, encoding='unicode')


@pytest.fixture
def interface(monkeypatch, request):
    """A MoveItInterface without ROS, ros_glue.chain() giving the (calibrated) fixture chain."""
    chain = FastChain(Chain(_urdf(request.param)))
    monkeypatch.setattr(ros_glue, 'chain', lambda: chain)
    mi = MoveItInterface.__new__(MoveItInterface)
    return mi, chain


@pytest.mark.parametrize('interface', [False], indirect=True)
def test_movej_joints_are_untouched_on_a_nominal_robot(interface):
    mi, chain = interface
    joints = [float(x) for x in Q]
    assert (
        mi._movej_refined(RplPose.from_kdl_frame(chain.fk(Q)), joints) is joints
    )
    assert mi._calibrated_chain is False


@pytest.mark.parametrize('interface', [True], indirect=True)
def test_movej_joints_are_refined_on_a_calibrated_robot(interface):
    """The IK server solves on the nominal kinematics: its joints miss the target on the
    calibrated chain by the calibration; refined, they reach it, in the same configuration.
    """
    mi, chain = interface
    target = chain.fk(Q)
    server_joints = [
        float(x) for x in Q + np.radians([0.1, -0.15, 0.2, 0.3, -0.2, 0.1])
    ]
    assert pose_error(chain.fk(server_joints), target)[0] > 1e-4
    got = mi._movej_refined(RplPose.from_kdl_frame(target), server_joints)
    assert pose_error(chain.fk(got), target)[0] < 1e-6
    assert np.max(np.abs(np.array(got) - Q)) < 1e-6
    assert chain.branch_of(got) == chain.branch_of(server_joints)
    assert mi._calibrated_chain is chain


@pytest.mark.parametrize('interface', [True], indirect=True)
def test_movej_keeps_the_nominal_joints_when_refinement_fails(
    interface, monkeypatch
):
    mi, chain = interface
    warnings = []
    monkeypatch.setattr(ros_glue.rospy, 'logwarn', warnings.append)
    monkeypatch.setattr(
        FastChain,
        'ik',
        lambda self, *a, **kw: (_ for _ in ()).throw(RuntimeError('x')),
    )
    joints = [float(x) for x in Q]
    assert (
        mi._movej_refined(RplPose.from_kdl_frame(chain.fk(Q)), joints) is joints
    )
    assert len(warnings) == 1 and 'nominal solution' in warnings[0]
