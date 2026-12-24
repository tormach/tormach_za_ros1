import pytest

from robot_command.interfaces import frame_interface
from robot_command.execution_commands.user_frame import UserFrame
from robot_command.rpl import Pose


@pytest.fixture  # noqa: F811
def frame_if(mocker):  # noqa: F811
    frame_interface.UserFrameInterfaceSingleton._instance = None
    mocker.patch.object(frame_interface, 'UserFrameInterface')
    return frame_interface.UserFrameInterface()


def test_frame_command_accepts_valid_pose_argument(frame_if):
    pose = Pose(x=826.91, y=334.53, z=503.21, a=965.18, b=322.75, c=983.05)

    frame = UserFrame(pose)

    assert frame.pose == pose


def test_frame_command_uses_xyz_of_position(frame_if):
    pose = Pose(x=826.91, y=334.53, z=503.21, a=965.18, b=322.75, c=983.05)

    frame = UserFrame(position=pose)

    assert frame.pose.x == pytest.approx(pose.x)
    assert frame.pose.y == pytest.approx(pose.y)
    assert frame.pose.z == pytest.approx(pose.z)
    assert frame.pose.a == 0.0
    assert frame.pose.b == 0.0
    assert frame.pose.c == 0.0


def test_frame_command_uses_abc_of_orientation(frame_if):
    pose = Pose(x=826.91, y=334.53, z=503.21, a=965.18, b=322.75, c=983.05)

    frame = UserFrame(orientation=pose)

    assert frame.pose.x == 0.0
    assert frame.pose.y == 0.0
    assert frame.pose.z == 0.0
    assert frame.pose.a == pytest.approx(pose.a)
    assert frame.pose.b == pytest.approx(pose.b)
    assert frame.pose.c == pytest.approx(pose.c)


@pytest.mark.parametrize('test_input', [(object(), None, None)])
def test_frame_command_fails_with_invalid_message_arguments(
    test_input, frame_if
):
    with pytest.raises(TypeError):
        UserFrame(test_input[0], test_input[1], test_input[2])


@pytest.fixture
def frame_ifs(mocker):
    frame_interface.UserFrameInterfaceSingleton._instance = None
    frame_interface.ToolFrameInterfaceSingleton._instance = None
    mocker.patch.object(frame_interface, 'UserFrameInterface')
    mocker.patch.object(frame_interface, 'ToolFrameInterface')
    user = frame_interface.UserFrameInterface()
    tool = frame_interface.ToolFrameInterface()
    user.frames = {'table': {'pose': [0, 0, 0, 0, 0, 0]}}
    tool.frames = {'gripper': {'pose': [0, 0, 0, 0, 0, 0]}}
    return user, tool


@pytest.mark.parametrize(
    'command, kind',
    [
        ('ChangeUserFrame', 'User frame'),
        ('GetUserFrame', 'User frame'),
        ('ChangeToolFrame', 'Tool frame'),
        ('GetToolFrame', 'Tool frame'),
    ],
)
def test_missing_frame_raises_frame_not_found_error(frame_ifs, command, kind):
    from robot_command import execution_commands
    from robot_command.rpl import FrameNotFoundError, RobotProgramError

    with pytest.raises(FrameNotFoundError) as e:
        getattr(execution_commands, command)('no_such_frame')

    assert isinstance(e.value, RobotProgramError)
    assert not isinstance(e.value, TypeError)
    assert e.value.frame_name == 'no_such_frame'
    assert str(e.value) == (
        f"{kind} 'no_such_frame' does not exist. Create it in the Frames tab "
        f"or correct the name in the program."
    )


@pytest.mark.parametrize(
    'command, name',
    [
        ('ChangeUserFrame', 'table'),
        ('ChangeUserFrame', None),
        ('ChangeUserFrame', ''),
        ('ChangeToolFrame', 'gripper'),
        ('ChangeToolFrame', None),
    ],
)
def test_existing_or_no_frame_is_accepted(frame_ifs, command, name):
    from robot_command import execution_commands

    getattr(execution_commands, command)(name)
