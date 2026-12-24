import time

import pytest
import rospy
import tf2_ros
from geometry_msgs.msg import PoseStamped, Pose
from unittest.mock import MagicMock

# noinspection PyUnresolvedReferences
from pytest_mock import mocker  # noqa: F401

from actionlib_msgs.msg import GoalStatus
from robot_jog_msgs.srv import (
    SetPoseResponse,
    SetJointsResponse,
    SetPoseRequest,
    SetJointsRequest,
)
from robot_jog_msgs.msg import JogExecute
from sensor_msgs.msg import JointState

import robot_common.joint_urdf
from robot_jog.interactive_move.interactive_move_base import JogStatus
from robot_command.interfaces import moveit_interface
from robot_command import interfaces


@pytest.fixture(scope="session", autouse=True)
def ros_node():
    rospy.init_node('test_node', anonymous=True)


@pytest.fixture
def moveit_mock(mocker):  # noqa: F811
    mocker.patch.object(interfaces, 'MoveItInterface')
    mocker.patch.object(interfaces, 'JointsToPoseInterface')
    mocker.patch.object(interfaces, 'IkInterface')
    mocker.patch.object(interfaces, 'UserFrameInterface')
    mocker.patch.object(interfaces, 'ToolFrameInterface')
    mocker.patch.object(interfaces, 'MoveTypeInterface')
    mocker.patch.object(interfaces, 'MoveTypeInterfaceSingleton')
    return interfaces.MoveItInterface()


def patch_rospy():
    rospy.get_param = lambda key, default=None: 1.0  # jog rate
    rospy.Service = MagicMock()
    rospy.Subscriber = MagicMock()
    rospy.Publisher = MagicMock()
    rospy.ServiceProxy = MagicMock()


def patch_tf():
    tf2_ros.Buffer = MagicMock()
    tf2_ros.TransformListener = MagicMock()


def patch_free_joints():
    robot_common.joint_urdf.read_robot_description_free_joints = (
        lambda *_, **__: {}
    )


def patch_moveit_pose(move, pose, position_tolerance, orientation_tolerance):
    move._joints_to_pose.get_current_pose = lambda: pose
    move._moveit.goal_orientation_tolerance = orientation_tolerance
    move._moveit.goal_position_tolerance = position_tolerance


def patch_moveit_joints(move, names, values, tolerance):
    move._joints_to_pose.get_active_joints = lambda: names
    move._joints_to_pose.get_current_joint_state = lambda: JointState(
        name=names, position=values
    )
    move._moveit.goal_joint_tolerance = tolerance


@pytest.fixture
def move(moveit_mock):
    patch_rospy()
    patch_tf()
    patch_free_joints()
    from robot_jog import InteractiveMoveServer

    move = InteractiveMoveServer()
    move._moveit.compare_poses = moveit_interface.MoveItInterface.compare_poses
    move._moveit.compare_joints = (
        moveit_interface.MoveItInterface.compare_joints
    )
    move._moveit.pose_reference_frame = ""
    move._user_frames.active_frame_frame = ""
    move._tool_frames.active_frame = ""
    move._active_pub = MagicMock()
    move._failed_pub = MagicMock()
    move._completed_pub = MagicMock()
    move._target_type = move.JointsTarget
    move._completed = False
    move._start_timeout_timer = lambda: None
    move._start_stop_timer = lambda: None

    def plan_fb(*_args, **_kwargs):
        return True, None, 0.0, 0

    move._moveit.plan = plan_fb

    yield move

    move.shutdown()


@pytest.mark.dependency()
def test_move_is_activated_when_receiving_start(move):
    move._on_jog_execute_received(JogExecute(execute=True))

    assert move._active is True


def test_completed_and_reset_are_cleared_when_pose_is_set(move):
    patch_moveit_pose(move, PoseStamped(), 0.001, 0.01)
    move._completed = True
    move._failed = True

    req = SetPoseRequest(frame_name='', axis_names=[], values=[])
    move._jog_offset_set_pose(req)

    assert not move._completed
    assert not move._failed
    assert move._completed_pub.publish.call_count == 1
    assert move._failed_pub.publish.call_count == 1


def test_moveit_pose_target_is_set_when_setting_offset_pose(move):
    pose = PoseStamped()
    pose.pose.position.x = 10.0
    pose.pose.position.y = 204.90
    pose.pose.position.z = -100.0
    patch_moveit_pose(move, pose, 0.001, 0.01)

    req = SetPoseRequest(
        frame_name='', axis_names=['x', 'z'], values=[999.15, 304.80]
    )
    res = move._jog_offset_set_pose(req)

    assert res == SetPoseResponse(success=True, is_current=False)
    assert isinstance(move._targets[-1], Pose)
    pose = move._targets[-1]
    assert pose.position.x == pytest.approx(1009.15)
    assert pose.position.y == pytest.approx(204.9)
    assert pose.position.z == pytest.approx(204.8)


def test_moveit_pose_target_is_set_when_setting_absolute_pose(move):
    pose = PoseStamped()
    pose.pose.position.x = 31.62
    pose.pose.position.y = 819.47
    pose.pose.position.z = 477.94
    patch_moveit_pose(move, pose, 0.001, 0.01)

    req = SetPoseRequest(
        frame_name='', axis_names=['y', 'x'], values=[-899.88, 510.48]
    )
    res = move._jog_absolute_set_pose(req)

    assert res == SetPoseResponse(success=True)
    assert isinstance(move._targets[-1], Pose)
    pose = move._targets[-1]
    assert pose.position.y == pytest.approx(-899.88)
    assert pose.position.x == pytest.approx(510.48)
    assert pose.position.z == pytest.approx(477.94)


# TODO: test jog moves


def test_moveit_joint_values_are_set_when_setting_offset_joints(move):
    patch_moveit_joints(
        move,
        ['j1', 'j2', 'j3', 'j4', 'j5', 'j6'],
        [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
        0.001,
    )

    req = SetJointsRequest(
        joint_names=['j1', 'j2', 'j3', 'j4', 'j5', 'j6'],
        values=[639.23, 955.85, 183.29, 622.41, 493.98, 874.80],
    )
    res = move._jog_offset_set_joints(req)

    assert res == SetJointsResponse(success=True, is_current=False)
    assert isinstance(move._targets, list)
    values = move._targets
    assert values[0] == pytest.approx(
        [640.23, 957.85, 186.29, 626.41, 498.98, 880.80]
    )


def test_moveit_joint_values_are_set_when_setting_absolute_joints(move):
    patch_moveit_joints(
        move,
        ['j1', 'j2', 'j3', 'j4', 'j5', 'j6'],
        [129.60, 986.45, -600.07, 237.76, 517.77, 698.96],
        0.001,
    )

    req = SetJointsRequest(
        joint_names=['j2', 'j4', 'j1'], values=[-166.05, 183.39, 783.29]
    )
    res = move._jog_absolute_set_joints(req)

    assert res == SetJointsResponse(success=True, is_current=False)
    assert isinstance(move._targets, list)
    values = move._targets
    assert values[0] == pytest.approx(
        [783.29, -166.05, -600.07, 183.39, 517.77, 698.96]
    )


def test_is_current_is_true_when_target_pose_matches_current(move):
    pose = PoseStamped()
    pose.pose.position.x = 337.33
    pose.pose.position.z = 924.63
    pose.pose.orientation.w = 1.0
    patch_moveit_pose(move, pose, 0.1, 0.1)

    req = SetPoseRequest(
        frame_name='', axis_names=['x', 'z'], values=[337.3, 924.6]
    )
    res = move._jog_absolute_set_pose(req)

    assert res == SetPoseResponse(success=True, is_current=True)


def test_is_current_is_true_when_target_joint_values_match_current(move):
    patch_moveit_joints(move, ['j1', 'j2'], [415.23, 400.87], 0.1)

    req = SetJointsRequest(joint_names=['j1', 'j2'], values=[415.25, 400.82])
    res = move._jog_absolute_set_joints(req)

    assert res == SetJointsResponse(success=True, is_current=True)


@pytest.mark.dependency(depends=['test_move_is_activated_when_receiving_start'])
def test_move_is_stopped_and_completed_when_succeeded_is_received(move):
    move._on_jog_execute_received(JogExecute(execute=True))

    move._moveit.execution_status = GoalStatus.SUCCEEDED
    move._on_execution_active_changed(False)

    assert move._active is False
    assert move._completed is True
    assert move._active_pub.publish.call_count == 2
    assert move._completed_pub.publish.call_count == 1


@pytest.mark.dependency(
    name='test_move_is_stopped_and_not_completed_when_move_fails',
    depends=['test_move_is_activated_when_receiving_start'],
)
@pytest.mark.parametrize(
    'status', [GoalStatus.PREEMPTED, GoalStatus.ABORTED, GoalStatus.REJECTED]
)
def test_move_is_stopped_and_not_completed_when_move_fails(move, status):
    move._on_jog_execute_received(JogExecute(execute=True))

    move._moveit.execution_status = status
    move._on_execution_active_changed(False)

    assert move._active is False
    assert move._completed is False
    assert move._failed is True
    assert move._active_pub.publish.call_count == 2
    assert move._failed_pub.publish.call_count == 1


def test_completed_is_not_triggered_when_receiving_success_and_not_active(move):
    move._moveit.execution_status = GoalStatus.SUCCEEDED
    move._on_execution_active_changed(False)

    assert move._completed is False
    assert move._completed_pub.publish.call_count == 0


# @pytest.mark.dependency(
#     depends=[
#         'test_move_is_activated_when_receiving_start',
#         'test_move_is_stopped_and_not_completed_when_move_fails',
#     ]
# )
def test_move_is_restarted_when_start_is_received_again_after_stop(move):
    n_timer_started = 0

    def start_timer():
        nonlocal n_timer_started
        n_timer_started += 1

    move._start_stop_timer = start_timer
    move._on_jog_execute_received(JogExecute(execute=True))
    move._on_jog_execute_received(JogExecute(execute=False))
    move._on_jog_execute_received(JogExecute(execute=True))

    move._moveit.execution_status = GoalStatus.ABORTED
    move._on_execution_active_changed(False)

    # simulate timer tick
    assert n_timer_started == 1
    move._on_stop_timer_tick(None)

    # time.sleep(move.STOP_TIMER_INTERVAL_MS * 2.0)
    assert move._active is True
    assert move._active_pub.publish.call_count == 3


def test_move_is_stopped_after_timeout(move):
    n_timer_started = 0

    def start_timer():
        nonlocal n_timer_started
        n_timer_started += 1

    move._start_timeout_timer = start_timer
    move._on_jog_execute_received(JogExecute(execute=True))

    # simulate timer tick
    assert n_timer_started == 1
    move._on_timeout_timer_tick(None)

    assert move._stop_waiting is True
    assert move._active_pub.publish.call_count == 1


def test_move_is_aborted_when_jog_rate_is_zero(move):
    rospy.get_param = lambda _, __: 0.0
    move._on_jog_execute_received(JogExecute(execute=True))

    assert move._failed is True
    assert move._failed_pub.publish.call_count == 1


def patch_params(params):
    rospy.get_param = lambda key, default=None: params.get(key, default)


@pytest.mark.parametrize(
    "jograte, maxvel", [(1.0, 0.1), (0.5, 0.5), (1.0, 1.0)]
)
def test_joint_jog_speed_is_jog_rate_times_max_vel(move, jograte, maxvel):
    patch_params(
        {
            move.JOGRATE_PARAM: jograte,
            move.MAXVEL_SCALE_PARAM: maxvel,
        }
    )
    move._targets = [[0.0] * 6]
    move._on_jog_execute_received(JogExecute(execute=True))

    assert move._moveit.max_velocity_scaling_factor == pytest.approx(
        jograte * maxvel
    )


JOINTS = ['joint_1', 'joint_2', 'joint_3', 'joint_4', 'joint_5', 'joint_6']
VEL_LIMITS = [1.8, 2.8, 3.5, 4.0, 5.2, 8.4]


def joint_jog_params(move, jograte, maxvel):
    params = {
        f'/robot_description_planning/joint_limits/{n}/max_velocity': v
        for n, v in zip(JOINTS, VEL_LIMITS)
    }
    params[move.JOGRATE_PARAM] = jograte
    params[move.MAXVEL_SCALE_PARAM] = maxvel
    return params


def start_joint_jog(move, moved):
    """jog the joints in moved (index -> offset rad) from all zero"""
    patch_moveit_joints(move, JOINTS, [0.0] * 6, 0.001)
    target = [0.0] * 6
    for i, offset in moved.items():
        target[i] = offset
    move._targets = [target]
    move._target_joint_names = JOINTS
    move._on_jog_execute_received(JogExecute(execute=True))


@pytest.mark.parametrize("joint", range(6))
def test_joint_jog_speed_is_capped_per_joint(move, joint):
    patch_params(joint_jog_params(move, 1.0, 1.0))
    start_joint_jog(move, {joint: 0.1})

    cap = move.JOG_MAX_JOINT_VELOCITY[JOINTS[joint]]
    assert move._moveit.max_velocity_scaling_factor == pytest.approx(
        cap / VEL_LIMITS[joint]
    )


def test_joint_jog_caps_are_tool_speeds_like_cartesian_jog(move):
    # the long-lever joints are the slow ones
    caps = move.JOG_MAX_JOINT_VELOCITY
    assert max(caps[j] for j in JOINTS[:3]) < min(caps[j] for j in JOINTS[3:])


def test_joint_jog_cap_is_scaled_by_jog_rate_and_max_vel(move):
    patch_params(joint_jog_params(move, 0.5, 0.2))
    start_joint_jog(move, {0: -0.1})

    assert move._moveit.max_velocity_scaling_factor == pytest.approx(
        0.5 * 0.2 * move.JOG_MAX_JOINT_VELOCITY['joint_1'] / VEL_LIMITS[0]
    )


def test_joint_move_uses_the_lowest_cap_of_the_moving_joints(move):
    patch_params(joint_jog_params(move, 1.0, 1.0))
    start_joint_jog(move, {0: 0.1, 5: 0.5})  # e.g. move to a marker

    assert move._moveit.max_velocity_scaling_factor == pytest.approx(
        min(
            move.JOG_MAX_JOINT_VELOCITY['joint_1'] / VEL_LIMITS[0],
            move.JOG_MAX_JOINT_VELOCITY['joint_6'] / VEL_LIMITS[5],
        )
    )


def test_joint_without_a_cap_jogs_at_the_jog_rate(move):
    patch_params({move.JOGRATE_PARAM: 0.5, move.MAXVEL_SCALE_PARAM: 1.0})
    patch_moveit_joints(move, ['other_joint'], [0.0], 0.001)
    move._targets = [[0.1]]
    move._target_joint_names = ['other_joint']
    move._on_jog_execute_received(JogExecute(execute=True))

    assert move._moveit.max_velocity_scaling_factor == pytest.approx(0.5)


def test_cartesian_jog_speed_is_scaled_by_max_vel(move):
    max_trans_vel = 1.0
    patch_params(
        {
            move.JOGRATE_PARAM: 1.0,
            move.MAXVEL_SCALE_PARAM: 0.1,
            '/robot_description_planning/cartesian_limits/max_trans_vel': (
                max_trans_vel
            ),
        }
    )
    move._targets = [Pose()]
    move._rotation_jog = False
    move._on_jog_execute_received(JogExecute(execute=True))

    assert move._moveit.max_velocity_scaling_factor == pytest.approx(
        0.1 * move.JOG_MAX_LINEAR_VELOCITY / max_trans_vel
    )


def test_move_is_aborted_when_max_vel_is_zero(move):
    patch_params({move.JOGRATE_PARAM: 1.0, move.MAXVEL_SCALE_PARAM: 0.0})
    move._targets = [[0.0] * 6]
    move._on_jog_execute_received(JogExecute(execute=True))

    assert move._failed is True
    assert move._failed_pub.publish.call_count == 1


# --- why a jog was refused or stopped early (jog/status) ---

LIMITS = {f'joint_{i}': (-2.0, 2.0) for i in range(1, 7)}
JOINT_NAMES = sorted(LIMITS)


def patch_limits(move):
    from robot_jog.interactive_move.interactive_move_server import JointLimit

    move._free_joints = {n: JointLimit(*v) for n, v in LIMITS.items()}
    offset = 0.01
    move._joint_limits = {
        n: JointLimit(lo + offset, hi - offset)
        for n, (lo, hi) in LIMITS.items()
    }
    move._moveit.goal_joint_tolerance = 0.001


def pose_at(x):
    pose = Pose()
    pose.position.x = x
    pose.orientation.w = 1.0
    return pose


def plan_from(start, end):
    from moveit_msgs.msg import RobotTrajectory
    from trajectory_msgs.msg import JointTrajectoryPoint

    plan = RobotTrajectory()
    plan.joint_trajectory.joint_names = JOINT_NAMES
    plan.joint_trajectory.points = [
        JointTrajectoryPoint(positions=start),
        JointTrajectoryPoint(positions=end),
    ]
    return plan


def run_jog(move, plan, planning_succeeded=True):
    """plan, then (if planned) execute to completion"""
    move._active = True
    move._planning_start_time = time.time()
    move._planners = []
    move._current_planner_index = 0
    move._moveit.planning_status = (
        GoalStatus.SUCCEEDED if planning_succeeded else GoalStatus.ABORTED
    )
    error = MagicMock(error_message='Failed')
    move._moveit.planning_result = (planning_succeeded, plan, 0.0, error)
    move._on_planning_active_changed(False)
    if planning_succeeded:
        move._moveit.execution_status = GoalStatus.SUCCEEDED
        move._on_execution_active_changed(False)


def published_status(move):
    return move._status_pub.publish.call_args[0][0].data


def test_jog_is_blocked_when_a_joint_is_past_its_limit(move):
    patch_limits(move)
    patch_params({move.JOGRATE_PARAM: 1.0, move.MAXVEL_SCALE_PARAM: 1.0})
    patch_moveit_joints(
        move, JOINT_NAMES, [0.0, 0.0, 0.0, 0.0, -2.2, 0.0], 0.001
    )
    move._targets = [[0.0] * 6]
    move._on_jog_execute_received(JogExecute(execute=True))

    assert move._failed is True
    assert move._active is False
    assert published_status(move) == JogStatus.JOINT_LIMIT
    assert 'J5' in move._status_message


def patch_singularity(mocker, which):  # noqa: F811
    from robot_jog.interactive_move import interactive_move_server as server

    chain = MagicMock(joint_names=JOINT_NAMES)
    mocker.patch.object(server, 'robot_chain', return_value=chain)
    mocker.patch.object(server, 'singularity_at', return_value=which)


def test_continuous_cartesian_jog_cut_short_near_singularity(
    move, mocker  # noqa: F811
):
    patch_limits(move)
    patch_singularity(mocker, 'wrist')
    move._targets = [pose_at(0.4)]
    move._continuous = True
    move._jog_name = 'Cartesian jog X+'
    move._joints_to_pose.get_pose_from_joint_values = lambda _: pose_at(0.1)
    move._ik.pose_has_solution = lambda _: True

    run_jog(move, plan_from([0.0] * 6, [0.3, 0.3, 0.3, 0.3, 0.01, 0.3]))

    assert move._completed is True
    assert published_status(move) == JogStatus.SINGULARITY
    assert move._status_message.startswith(
        'Cartesian jog X+ stopped near the wrist singularity (J5 at 0.6 deg)'
    )


@pytest.mark.parametrize('which', [None, 'raises'])
def test_jog_cut_short_without_a_known_cause_claims_no_singularity(
    move, mocker, which  # noqa: F811
):
    patch_limits(move)
    patch_singularity(mocker, which)
    if which == 'raises':
        from robot_jog.interactive_move import interactive_move_server as srv

        srv.robot_chain.side_effect = KeyError('robot_description')
    move._targets = [pose_at(0.4)]
    move._continuous = True
    move._joints_to_pose.get_pose_from_joint_values = lambda _: pose_at(0.1)
    move._ik.pose_has_solution = lambda _: True

    run_jog(move, plan_from([0.0] * 6, [0.3] * 6))

    assert published_status(move) == JogStatus.OK
    assert 'singularity' not in move._status_message
    assert 'no motion plan goes further' in move._status_message


def test_continuous_cartesian_jog_cut_short_at_reach_limit(move):
    patch_limits(move)
    move._targets = [pose_at(0.4)]
    move._continuous = True
    move._joints_to_pose.get_pose_from_joint_values = lambda _: pose_at(0.1)
    move._ik.pose_has_solution = lambda _: False

    run_jog(move, plan_from([0.0] * 6, [0.3] * 6))

    assert published_status(move) == JogStatus.OUT_OF_REACH


def test_continuous_cartesian_jog_cut_short_at_joint_limit(move):
    patch_limits(move)
    move._targets = [pose_at(0.4)]
    move._continuous = True
    move._joints_to_pose.get_pose_from_joint_values = lambda _: pose_at(0.1)
    move._ik.pose_has_solution = lambda _: True

    run_jog(move, plan_from([0.0] * 6, [0.0, 0.0, 1.99, 0.0, 0.0, 0.0]))

    assert published_status(move) == JogStatus.JOINT_LIMIT
    assert 'J3 at its joint limit (114.0 deg, limit 114.6 deg)' in (
        move._status_message
    )


def test_cartesian_jog_reaching_its_target_reports_nothing(move):
    patch_limits(move)
    move._targets = [pose_at(0.4)]
    move._continuous = True
    move._joints_to_pose.get_pose_from_joint_values = lambda _: pose_at(0.4)

    run_jog(move, plan_from([0.0] * 6, [0.3] * 6))

    assert move._completed is True
    assert move._status_pub.publish.call_count == 0


def test_released_cut_short_jog_reports_nothing(move):
    patch_limits(move)
    move._targets = [pose_at(0.4)]
    move._continuous = True
    move._joints_to_pose.get_pose_from_joint_values = lambda _: pose_at(0.1)
    move._ik.pose_has_solution = lambda _: True
    move._active = True
    move._planning_start_time = 0.0
    move._moveit.planning_status = GoalStatus.SUCCEEDED
    move._moveit.planning_result = (
        True,
        plan_from([0.0] * 6, [0.3] * 6),
        0.0,
        None,
    )
    move._on_planning_active_changed(False)
    move._stop_waiting = True
    move._moveit.execution_status = GoalStatus.PREEMPTED
    move._on_execution_active_changed(False)

    assert move._status_pub.publish.call_count == 0


def test_cartesian_jog_that_cannot_plan_is_reported(move, mocker):  # noqa: F811
    patch_limits(move)
    patch_singularity(mocker, 'elbow')
    patch_moveit_joints(move, JOINT_NAMES, [0.0] * 6, 0.001)
    move._targets = [pose_at(0.4)]
    move._continuous = True
    move._joints_to_pose.get_pose_from_joint_values = lambda _: pose_at(0.0)
    move._ik.pose_has_solution = lambda _: True

    run_jog(move, None, planning_succeeded=False)

    assert move._failed is True
    assert published_status(move) == JogStatus.SINGULARITY
    assert 'blocked' in move._status_message


def test_step_jog_to_unreachable_target_is_reported(move):
    patch_limits(move)
    patch_moveit_joints(move, JOINT_NAMES, [0.0] * 6, 0.001)
    move._targets = [pose_at(2.0)]
    move._continuous = False
    move._ik.pose_has_solution = lambda _: False

    run_jog(move, None, planning_succeeded=False)

    assert published_status(move) == JogStatus.OUT_OF_REACH


def test_continuous_joint_jog_to_limit_is_reported(move):
    patch_limits(move)
    patch_moveit_joints(move, JOINT_NAMES, [0.0] * 6, 0.001)
    req = SetJointsRequest(joint_names=['joint_5'], values=[1.0])
    move._jog_continuous_set_joints(req)

    run_jog(move, plan_from([0.0] * 6, move._targets[0]))

    assert published_status(move) == JogStatus.JOINT_LIMIT
    assert 'J5 at its joint limit (114.0 deg, limit 114.6 deg)' in (
        move._status_message
    )


def test_status_is_cleared_when_a_new_target_is_set(move):
    patch_limits(move)
    patch_moveit_joints(move, JOINT_NAMES, [0.0] * 6, 0.001)
    move._set_status(JogStatus.SINGULARITY, 'blocked')
    req = SetJointsRequest(joint_names=['joint_1'], values=[0.1])
    move._jog_offset_set_joints(req)

    assert published_status(move) == JogStatus.OK
    assert move._status_message == ''


@pytest.mark.parametrize('pressed_again', [False, True])
def test_jog_released_during_slow_planning_is_reported(move, pressed_again):
    move._targets = [pose_at(0.4)]
    move._active = True
    move._stop_waiting = True
    move._start_waiting = pressed_again
    move._total_planning_time = 0.0
    move._planning_start_time = time.time() - 2.0 * move.SLOW_PLANNING_S
    move._on_planning_active_changed(False)

    assert move._active is False
    assert bool(move._status_message) is not pressed_again


def test_step_jog_to_unreachable_target_is_refused_before_planning(move):
    patch_limits(move)
    patch_params(
        {
            move.JOGRATE_PARAM: 1.0,
            move.MAXVEL_SCALE_PARAM: 1.0,
            '/robot_description_planning/cartesian_limits/max_trans_vel': 1.0,
        }
    )
    patch_moveit_joints(move, JOINT_NAMES, [0.0] * 6, 0.001)
    move._targets = [pose_at(2.0)]
    move._continuous = False
    move._ik.pose_has_solution = lambda _: False
    move._on_jog_execute_received(JogExecute(execute=True))

    assert move._failed is True
    assert move._active is False
    assert published_status(move) == JogStatus.OUT_OF_REACH


# --- a release while the jog is being checked never lets it move ---


class SlowService:
    """a service call that blocks until released, like a slow FK/IK"""

    def __init__(self, result):
        import threading

        self.result = result
        self.called = threading.Event()
        self.go_on = threading.Event()

    def __call__(self, *_args, **_kwargs):
        self.called.set()
        assert self.go_on.wait(5.0)
        return self.result


def in_thread(function, *args):
    import threading

    thread = threading.Thread(target=function, args=args, daemon=True)
    thread.start()
    return thread


def release_returns_promptly(move):
    """the release is handled while the slow service still runs"""
    thread = in_thread(move._on_jog_execute_received, JogExecute(execute=False))
    thread.join(1.0)
    return not thread.is_alive()


def set_joint_target(move, value):
    patch_moveit_joints(move, JOINT_NAMES, [0.0] * 6, 0.001)
    move._jog_offset_set_joints(
        SetJointsRequest(joint_names=['joint_1'], values=[value])
    )


def planned_continuous_jog(move):
    """a continuous Cartesian jog whose plan just succeeded; its diagnosis
    (FK) is slow"""
    patch_limits(move)
    move._targets = [pose_at(0.4)]
    move._continuous = True
    move._ik.pose_has_solution = lambda _: True
    fk = SlowService(pose_at(0.1))
    move._joints_to_pose.get_pose_from_joint_values = fk
    move._active = True
    move._planning_start_time = time.time()
    move._total_planning_time = 0.0
    move._moveit.planning_status = GoalStatus.SUCCEEDED
    move._moveit.planning_result = (
        True,
        plan_from([0.0] * 6, [0.3] * 6),
        0.0,
        None,
    )
    return fk


@pytest.mark.parametrize('press_again', [False, True])
def test_release_during_slow_plan_diagnosis_does_not_move(move, press_again):
    fk = planned_continuous_jog(move)
    planning = in_thread(move._on_planning_active_changed, False)
    assert fk.called.wait(5.0)

    assert release_returns_promptly(move)
    if press_again:
        set_joint_target(move, 0.1)
        move._on_jog_execute_received(JogExecute(execute=True))
    fk.go_on.set()
    planning.join(5.0)

    move._moveit.execute.assert_not_called()
    assert move._active is False
    assert move._stop_waiting is False
    assert move._status_message == ''
    if press_again:
        # the next keep-alive starts the new jog, with its own target
        planned = []
        move._moveit.plan = lambda target, **_: planned.append(target)
        move._on_jog_execute_received(JogExecute(execute=True))
        assert move._active is True
        assert planned == [move._targets[-1]]
        assert planned[0][0] == pytest.approx(0.1)


def test_plan_is_executed_when_not_released_during_diagnosis(move):
    fk = planned_continuous_jog(move)
    fk.go_on.set()
    move._on_planning_active_changed(False)

    move._moveit.execute.assert_called_once()
    assert move._active is True


@pytest.mark.parametrize('press_again', [False, True])
def test_release_during_slow_start_check_does_not_start(move, press_again):
    patch_limits(move)
    patch_params(
        {
            move.JOGRATE_PARAM: 1.0,
            move.MAXVEL_SCALE_PARAM: 1.0,
            '/robot_description_planning/cartesian_limits/max_trans_vel': 1.0,
        }
    )
    patch_moveit_joints(move, JOINT_NAMES, [0.0] * 6, 0.001)
    move._targets = [pose_at(0.5)]
    move._continuous = False  # a step jog: its target is checked by IK
    ik = SlowService(True)
    move._ik.pose_has_solution = ik
    planned = []
    move._moveit.plan = lambda target, **_: planned.append(target)
    starting = in_thread(
        move._on_jog_execute_received, JogExecute(execute=True)
    )
    assert ik.called.wait(5.0)

    assert release_returns_promptly(move)
    if press_again:
        set_joint_target(move, 0.1)
    ik.go_on.set()
    starting.join(5.0)

    assert move._active is False
    assert planned == []
    if press_again:
        move._on_jog_execute_received(JogExecute(execute=True))
        assert move._active is True
        assert planned[0][0] == pytest.approx(0.1)


def test_refusal_found_after_release_and_new_press_is_not_reported(move):
    patch_limits(move)
    patch_moveit_joints(move, JOINT_NAMES, [0.0] * 6, 0.001)
    move._targets = [pose_at(0.4)]
    move._continuous = True
    move._ik.pose_has_solution = lambda _: True
    fk = SlowService(pose_at(0.0))
    move._joints_to_pose.get_pose_from_joint_values = fk
    move._active = True
    move._planning_start_time = time.time()
    move._total_planning_time = 0.0
    move._planners = []
    move._current_planner_index = 0
    move._moveit.planning_status = GoalStatus.ABORTED
    move._moveit.planning_result = (
        False,
        None,
        0.0,
        MagicMock(error_message='Failed'),
    )
    failing = in_thread(move._on_planning_active_changed, False)
    assert fk.called.wait(5.0)

    assert release_returns_promptly(move)
    set_joint_target(move, 0.1)
    move._on_jog_execute_received(JogExecute(execute=True))
    fk.go_on.set()
    failing.join(5.0)

    assert move._active is False
    assert move._failed is False  # the new jog is not refused
    assert move._stop_waiting is False
    assert move._status_message == ''
