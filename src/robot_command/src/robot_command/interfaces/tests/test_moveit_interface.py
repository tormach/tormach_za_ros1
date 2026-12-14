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


# ------------------------------------------------------------------- movej to a p[] target
import math  # noqa: E402
import os  # noqa: E402
import types  # noqa: E402
import xml.etree.ElementTree as ET  # noqa: E402

import numpy as np  # noqa: E402

PyKDL = pytest.importorskip('PyKDL')
from robot_command.gcode.ik_za6 import FastChain  # noqa: E402
from robot_command.gcode.kinematics import Chain, pose_error  # noqa: E402
from robot_command.rpl import Pose as RplPose  # noqa: E402
from robot_command.tormach_planner import ros_glue  # noqa: E402

kdl = PyKDL
FIX = os.path.join(os.path.dirname(__file__), 'fixtures', 'za6.urdf')
Q_HOME = [0.0, math.radians(20), math.radians(40), 0.0, math.radians(30), 0.0]
Q_TARGET = [math.radians(v) for v in (-32.3, 14.0, 52.1, 10.0, 23.9, 117.7)]


def _urdf(calibrated):
    """The fixture URDF (world -> tool0: the pose joints_to_pose reports and the movej IK
    server solves for), calibrated: with synthetic millimetre / milliradian joint origin
    deviations."""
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


_CHAINS = {}


def _chain(calibrated=False):
    if calibrated not in _CHAINS:
        _CHAINS[calibrated] = FastChain(Chain(_urdf(calibrated)))
    return _CHAINS[calibrated]


@pytest.fixture
def chain(monkeypatch, request):
    """ros_glue.chain() giving the fixture chain (param: calibrated, default nominal)."""
    ch = _chain(getattr(request, 'param', False))
    monkeypatch.setattr(ros_glue, 'chain', lambda: ch)
    return ch


def _pose(chain, q):
    return RplPose.from_kdl_frame(chain.fk(np.asarray(q, float)))


def _moveit(ik_result, chain, current=Q_HOME):
    """The real MoveItInterface, without its ROS connections: the movej IK server (answering
    ik_result) is stubbed, joints_to_pose computes the FK of the chain and the robot is at
    current."""
    m = MoveItInterface.__new__(MoveItInterface)
    m.joint_names = ['joint_%d' % i for i in range(1, 7)]
    m._movej_handler = types.SimpleNamespace(
        call_movej_ik_server=lambda target: ik_result
    )
    m._joints_to_pose = types.SimpleNamespace(
        get_pose_from_joint_values=lambda joints: _pose(
            chain, joints
        ).to_ros_pose()
    )
    m._movej_current_joints = lambda: np.array(current, float)
    return m


def test_movej_ik_solution_at_the_target_is_accepted(chain):
    target = _pose(chain, Q_TARGET)
    got = _moveit((tuple(Q_TARGET), True), chain).movej_pose_to_joints(target)
    assert np.max(np.abs(np.array(got) - Q_TARGET)) < 1e-9


def test_movej_ik_server_returning_the_current_joints_is_rejected(chain):
    """The server could return the current joints with success: the robot would not move and
    the program would go on."""
    target = _pose(chain, Q_TARGET)
    with pytest.raises(ValueError, match='IK solution'):
        _moveit((tuple(Q_HOME), True), chain).movej_pose_to_joints(target)


def test_movej_ik_without_success_or_without_joints_is_rejected(chain):
    target = _pose(chain, Q_TARGET)
    for result in (
        ([], False),
        (tuple(Q_TARGET), False),
        ([], True),
        (None, True),
        (tuple(Q_TARGET[:5]), True),
        (tuple(Q_TARGET + [0.0]), True),
    ):
        with pytest.raises(ValueError, match='IK solution'):
            _moveit(result, chain).movej_pose_to_joints(target)


def test_movej_ik_solution_tolerance(chain):
    """The solution's FK must be at the target within 0.1 mm and 1e-3 rad."""
    f = chain.fk(np.array(Q_TARGET))
    m = _moveit(None, chain)
    for offset, fits in (
        (kdl.Frame(kdl.Vector(0.00005, 0, 0)), True),
        (kdl.Frame(kdl.Vector(0, 0.0002, 0)), False),
        (kdl.Frame(kdl.Rotation.RotZ(0.0005)), True),
        (kdl.Frame(kdl.Rotation.RotX(0.002)), False),
    ):
        target = RplPose.from_kdl_frame(f * offset)
        assert m._movej_ik_fits(Q_TARGET, target) == fits


def test_movej_solution_of_the_analytic_model_is_solved_on_the_robot_description(
    chain,
):
    """The IK server's analytic model leaves out the arm's millimetre offsets: its solution
    misses the target by about 1 mm. movej goes to the exact solution next to it, in the same
    configuration."""
    target = _pose(chain, Q_TARGET)
    server = [
        float(x)
        for x in np.array(Q_TARGET) + np.radians([0.1, 0, 0, 0, 0, 0.1])
    ]
    assert (
        pose_error(chain.fk(np.array(server)), target.to_kdl_frame())[0] > 5e-4
    )
    got = _moveit((server, True), chain).movej_pose_to_joints(target)
    assert pose_error(chain.fk(np.array(got)), target.to_kdl_frame())[0] < 1e-6
    assert np.max(np.abs(np.array(got) - Q_TARGET)) < 1e-6


@pytest.mark.parametrize('chain', [True], indirect=True)
def test_movej_joints_are_refined_on_a_calibrated_robot(chain):
    """On a calibrated robot the analytic model's joints miss the target by the calibration;
    refined, they reach it, in the same configuration."""
    target = chain.fk(np.array(Q_TARGET))
    server = [
        float(x)
        for x in np.array(Q_TARGET)
        + np.radians([0.1, -0.15, 0.2, 0.3, -0.2, 0.1])
    ]
    assert pose_error(chain.fk(np.array(server)), target)[0] > 1e-4
    got = _moveit((server, True), chain).movej_pose_to_joints(
        RplPose.from_kdl_frame(target)
    )
    assert pose_error(chain.fk(np.array(got)), target)[0] < 1e-6
    assert np.max(np.abs(np.array(got) - Q_TARGET)) < 1e-6
    assert chain.branch_of(got) == chain.branch_of(server)


def test_movej_fails_when_refinement_fails(chain, monkeypatch):
    """No solution on the robot description near the server's: movej fails rather than
    going to the analytic model's joints."""
    monkeypatch.setattr(
        FastChain,
        'ik',
        lambda self, *a, **kw: (_ for _ in ()).throw(RuntimeError('x')),
    )
    target = _pose(chain, Q_TARGET)
    server = [float(x) for x in np.array(Q_TARGET) + np.radians([0.1] * 6)]
    with pytest.raises(ValueError, match='IK solution'):
        _moveit((server, True), chain).movej_pose_to_joints(target)


def test_pilz_ptp_request_uses_the_checked_solution(chain):
    """movej(p[...]) with Pilz: the PTP request's joint goal goes through the check."""
    target = _pose(chain, Q_TARGET)
    m = _moveit((tuple(Q_HOME), True), chain)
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


# ------------------------------------------------- movej to a p[] target at the wrist singularity
Q_SINGULAR = [0.3, 0.2, 0.4, 0.0, 0.0, 0.5]  # J5 = 0


def _near(q, ref, tol):
    return np.max(np.abs(np.array(q) - np.array(ref))) < tol


def _exact(chain, q, target):
    err = pose_error(chain.fk(np.array(q)), target.to_kdl_frame())
    return err[0] < 1e-6 and err[1] < 1e-5


@pytest.mark.parametrize('chain', [False, True], indirect=True)
def test_movej_to_the_wrist_singularity_solves_the_wrist_exactly(chain):
    """The server's analytic model has a spherical wrist: at J5 = 0 it splits J4 and J6
    arbitrarily (and is ~1 mm off). On the robot J4 and J6 are 1 mm apart and the pose sets J4:
    movej goes to the exact solution, in the server's arm configuration."""
    target = _pose(chain, Q_SINGULAR)
    server = list(np.array(Q_SINGULAR) + np.radians([0.1, 0, 0, 30, 0, -30]))
    current = [1.0, 0.5, 0.2, 0.7, 0.6, -1.0]
    got = _moveit((server, True), chain, current).movej_pose_to_joints(target)
    assert _exact(chain, got, target)
    assert _near(got[:3], Q_SINGULAR[:3], 0.01)
    if not chain.approx:
        # nominal: the pose sets J4 to within the IK tolerance (a few hundredths of a radian)
        assert _near(got, Q_SINGULAR, 0.05)


def test_movej_to_the_home_pose_from_elsewhere(chain):
    """All joints 0 (the pose after RESET) is at the wrist singularity."""
    target = _pose(chain, [0.0] * 6)
    current = [math.radians(v) for v in (30, 20, 30, 40, 30, 50)]
    server = [0, 0, 0, math.radians(40), 0, -math.radians(40)]
    got = _moveit((server, True), chain, current).movej_pose_to_joints(target)
    assert _exact(chain, got, target) and _near(got, [0.0] * 6, 0.05)
    # already there: no motion
    got = _moveit(([0.0] * 6, True), chain, [0.0] * 6).movej_pose_to_joints(
        target
    )
    assert _near(got, [0.0] * 6, 1e-6)


def test_movej_at_the_wrist_singularity_keeps_the_j6_revolution(chain):
    target = _pose(chain, Q_SINGULAR)
    server = list(Q_SINGULAR[:5]) + [Q_SINGULAR[5] - 2 * math.pi]
    current = [0.3, 0.2, 0.4, 0.2, 0.3, -5.0]
    got = _moveit((server, True), chain, current).movej_pose_to_joints(target)
    assert _exact(chain, got, target)
    assert _near(got, Q_SINGULAR[:5] + [Q_SINGULAR[5] - 2 * math.pi], 0.05)


def test_movej_near_the_wrist_singularity(chain):
    q = [0.3, 0.2, 0.4, 0.1, 0.05, 0.5]
    target = _pose(chain, q)
    current = [0.3, 0.2, 0.4, 0.9, 0.3, 0.0]
    got = _moveit((q, True), chain, current).movej_pose_to_joints(target)
    assert _exact(chain, got, target) and _near(got, q, 1e-6)


def test_movej_error_says_why_there_is_no_solution(chain):
    m = _moveit(([], False), chain)
    with pytest.raises(ValueError, match=r'wrist singularity.*j\[\]'):
        m.movej_pose_to_joints(_pose(chain, Q_SINGULAR))
    far = RplPose.from_kdl_frame(kdl.Frame(kdl.Vector(3.0, 0, 0.5)))
    with pytest.raises(ValueError, match=r'out of reach.*j\[\]'):
        m.movej_pose_to_joints(far)
    with pytest.raises(ValueError, match=r'target\. Move the pose'):
        m.movej_pose_to_joints(_pose(chain, Q_TARGET))
