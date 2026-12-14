from unittest.mock import MagicMock

import pytest
from stop_event_msgs.srv import GetJointTrajectoryErrorContextResponse as ECResp

from robot_command.execution_commands.move_commands import MoveCommand
from robot_command.rpl import MoveExecutionError, PathToleranceError


def _make_move_command(error_code):
    command = MoveCommand.__new__(MoveCommand)  # skip ROS interface setup
    command._error_context = MagicMock()
    command._error_context.get_error_context.return_value = error_code
    command._error_context.get_error_message.return_value = 'controller error'
    command._moveit = MagicMock()
    command._moveit.execution_status_text = 'ABORTED'
    command._moveit.execution_message = 'Timeout reached'
    return command


def test_failed_move_without_controller_error_reports_moveit_outcome():
    command = _make_move_command(ECResp.SUCCESSFUL)

    with pytest.raises(MoveExecutionError) as excinfo:
        command._handle_move_error_context()

    assert str(excinfo.value) == 'Move execution aborted: Timeout reached'


def test_failed_move_with_controller_error_reports_controller_error():
    command = _make_move_command(ECResp.PATH_TOLERANCE_VIOLATED)

    with pytest.raises(PathToleranceError):
        command._handle_move_error_context()
