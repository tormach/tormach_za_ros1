from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import rospy

from movej_ik_server_msgs.msg import ArmConfigs, IKSolverError
from robot_ui.pathpilot.robot.pose_waypoint_validator import (
    PoseWaypointValidator,
)
from robot_ui.pathpilot.robot.pose_conversions import (
    pose_list_to_ros_pose,
    ros_pose_to_pose_list,
)

JOINTS = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
NO_FRAME = [0.0] * 6


def ik_response(success=True, error_codes=(), joints=JOINTS):
    return SimpleNamespace(
        success=success, error_codes=list(error_codes), joint_values=joints
    )


@pytest.fixture
def validator(qtbot):
    validator = PoseWaypointValidator()
    validator._movej_ik_server_handler = MagicMock()
    validator._get_pose = MagicMock()

    def fk_at_ik_target(request):
        # FK of the joints lands where the IK was asked to go
        call = (
            validator._movej_ik_server_handler.movej_closest_ik_service_client
        )
        return SimpleNamespace(success=True, pose=call.call_args.args[0])

    validator._get_pose.side_effect = fk_at_ik_target
    return validator


def ik_call(validator):
    return validator._movej_ik_server_handler.movej_closest_ik_service_client


def test_reachable_pose_passes(validator):
    ik_call(validator).return_value = ik_response()

    assert (
        validator.checkPoseReachable(
            [0.5, 0, 0.5, 0, 0, 0], NO_FRAME, NO_FRAME, None, None
        )
        == ''
    )
    pose, arm_config, rev_count = ik_call(validator).call_args.args
    assert arm_config == ArmConfigs.ANY_ARM_CONFIG
    assert rev_count == ArmConfigs.ANY_REV_COUNT


def test_waypoint_config_is_passed_on(validator):
    ik_call(validator).return_value = ik_response()

    validator.checkPoseReachable(
        [0.5, 0, 0.5, 0, 0, 0], NO_FRAME, NO_FRAME, ArmConfigs.NUT, 1
    )

    _, arm_config, rev_count = ik_call(validator).call_args.args
    assert arm_config == ArmConfigs.NUT
    assert rev_count == 1


def test_user_and_tool_frame_are_applied(validator):
    ik_call(validator).return_value = ik_response()

    validator.checkPoseReachable(
        [0.1, 0.0, 0.0, 0.0, 0.0, 0.0],
        [0.4, -0.2, 0.5, 0.0, 0.0, 0.0],
        [0.0, 0.0, 0.1, 0.0, 0.0, 0.0],
        None,
        None,
    )

    flange = ros_pose_to_pose_list(ik_call(validator).call_args.args[0])
    assert flange == pytest.approx([0.5, -0.2, 0.4, 0.0, 0.0, 0.0])


def test_out_of_reach_pose_is_reported(validator):
    ik_call(validator).return_value = ik_response(
        success=False,
        error_codes=[IKSolverError.NO_ANALYTICAL_SOLUTION],
        joints=[],
    )

    reason = validator.checkPoseReachable(
        [3.0, 0, 0.5, 0, 0, 0], NO_FRAME, NO_FRAME, None, None
    )

    assert "reach" in reason


def test_success_with_joints_that_miss_the_pose_is_reported(validator):
    # the IK server can report success and send back the current joints
    ik_call(validator).return_value = ik_response()
    validator._get_pose.side_effect = None
    validator._get_pose.return_value = SimpleNamespace(
        success=True, pose=pose_list_to_ros_pose([0.562, 0, 0.939, 0, 0, 0])
    )

    assert (
        validator.checkPoseReachable(
            [3.0, 0, 0.5, 0, 0, 0], NO_FRAME, NO_FRAME, None, None
        )
        != ''
    )


def test_missing_ik_service_does_not_block_the_edit(validator):
    ik_call(validator).side_effect = rospy.ServiceException("no service")

    assert (
        validator.checkPoseReachable(
            [0.5, 0, 0.5, 0, 0, 0], NO_FRAME, NO_FRAME, None, None
        )
        == ''
    )


def test_missing_fk_service_trusts_the_ik_answer(validator):
    ik_call(validator).return_value = ik_response()
    validator._get_pose.side_effect = rospy.ServiceException("no service")

    assert (
        validator.checkPoseReachable(
            [0.5, 0, 0.5, 0, 0, 0], NO_FRAME, NO_FRAME, None, None
        )
        == ''
    )
