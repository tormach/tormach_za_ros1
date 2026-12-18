import pytest
from moveit_msgs.msg import MoveItErrorCodes

from robot_command.execution_commands import move_commands
from robot_command.execution_commands.move_commands import MoveCommand
from robot_command.interfaces.moveit_interface import PlanningErrorDetails
from robot_command.rpl import MovePlanningError


@pytest.fixture
def logged(monkeypatch):
    log = []
    monkeypatch.setattr(move_commands.rospy, 'loginfo', log.append)
    return log


def _command(name='movel'):
    cmd = MoveCommand.__new__(MoveCommand)
    cmd.name = name
    return cmd


def _details(code, text='', context_code=None):
    return PlanningErrorDetails(
        error_code=code,
        context_error_string=text,
        context_error_code=code if context_code is None else context_code,
    )


def _message(cmd, details, **kwargs):
    with pytest.raises(MovePlanningError) as e:
        cmd._handle_planning_error_context(details, 0.25, **kwargs)
    return str(e.value)


def test_single_move_names_the_move_and_the_action(logged):
    """The operator message says which move failed, why and what to do; the planner's error code
    and text go to the log only."""
    msg = _message(
        _command('movel'),
        _details(
            MoveItErrorCodes.NO_IK_SOLUTION,
            'Failed to compute inverse kinematics for link: tool0 of goal pose',
        ),
    )
    assert msg == (
        'movel cannot be planned: the robot cannot reach the target (no joint solution). '
        'Check the target, the active user and tool frames, and the arm configuration.'
    )
    assert len(logged) == 1
    assert '-31' in logged[0] and 'No IK solution' in logged[0]
    assert 'Failed to compute inverse kinematics' in logged[0]
    assert '0.250 s' in logged[0]


def test_unrecognized_code_gives_a_generic_reason(logged):
    msg = _message(
        _command('movej'),
        _details(MoveItErrorCodes.PLANNING_FAILED, 'Could not solve request'),
    )
    assert msg.startswith('movej cannot be planned: no valid path was found. ')
    assert 'Could not solve request' not in msg
    assert 'Could not solve request' in logged[0]
    assert 'Planning failed' in logged[0]  # no longer "Unknown error"


def test_rejected_arm_configuration(logged):
    """A plan whose end arm configuration is not allowed (planning itself succeeded)."""
    msg = _message(
        _command(),
        _details(MoveItErrorCodes.SUCCESS, 'Goal arm config is not allowed.'),
    )
    assert 'arm configuration that is not allowed' in msg


def test_start_state_in_collision(logged):
    msg = _message(
        _command('movel'),
        _details(MoveItErrorCodes.START_STATE_IN_COLLISION),
    )
    assert msg == (
        'movel cannot be planned: the robot is already touching an object in the '
        'collision model at its current position. '
        'Jog the robot clear, or check the tool and scene objects.'
    )


@pytest.mark.parametrize(
    'code, reason',
    [
        (
            MoveItErrorCodes.INVALID_MOTION_PLAN,
            'blend radii of neighboring moves may overlap',
        ),
        (MoveItErrorCodes.FAILURE, 'blend radius may be too large'),
        (
            MoveItErrorCodes.NO_IK_SOLUTION,
            'one of its moves failed: the robot cannot reach the target',
        ),
    ],
)
def test_blended_sequence(logged, code, reason):
    msg = _message(
        _command(),
        _details(code, 'blended sequence of 4 moves'),
        sequence_size=4,
    )
    assert msg.startswith('The blended sequence of 4 moves cannot be planned: ')
    assert reason in msg
    if code != MoveItErrorCodes.NO_IK_SOLUTION:
        assert msg.endswith(
            'Reduce the blend radius (set_path_blending) or lengthen the moves.'
        )


def test_blended_sequence_names_its_lines(logged):
    msg = _message(
        _command(),
        _details(MoveItErrorCodes.INVALID_MOTION_PLAN),
        sequence_size=3,
        lines=[12, 13, 15],
    )
    assert msg.startswith(
        'The blended moves at lines 12-15 cannot be planned: '
    )


def test_blended_sequence_with_unknown_lines_counts_moves(logged):
    msg = _message(
        _command(),
        _details(MoveItErrorCodes.INVALID_MOTION_PLAN),
        sequence_size=3,
        lines=[12, None, 15],
    )
    assert msg.startswith('The blended sequence of 3 moves cannot be planned: ')


def test_program_line_outside_a_program_is_none():
    assert MoveCommand._program_line() is None


def test_program_line_is_the_reported_position(monkeypatch):
    import multiprocessing
    import types

    process = multiprocessing.current_process()
    monkeypatch.setattr(
        process,
        '_interpreter',
        types.SimpleNamespace(_last_position=(42, 'prog.py')),
        raising=False,
    )
    assert MoveCommand._program_line() == 42


def test_combined_command_gives_the_last_command_all_lines():
    from robot_command.rpl.command import CombinedCommand

    class Move:
        def __init__(self, line):
            self.line = line

        def execute(self, data, last=False):
            data.append(self.line)
            return getattr(self, 'sequence_lines', None) if last else None

    moves = [Move(10), Move(11), Move(14)]
    assert CombinedCommand(moves).execute()[-1] == [10, 11, 14]
