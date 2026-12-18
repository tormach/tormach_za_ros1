"""A frame override must not change a waypoint used by a later move."""

from robot_command.execution_commands import frame_commands
from robot_command.rpl import Pose


def test_set_frame_does_not_mutate_waypoint(monkeypatch):
    monkeypatch.setattr(frame_commands.SetFrameCommand, 'FRAME_INTERFACE',
                        staticmethod(lambda: object()))
    monkeypatch.setattr(frame_commands, 'GlobalWaypointInterfaceSingleton',
                        lambda: object())
    monkeypatch.setattr(frame_commands, 'ConfigInterfaceSingleton',
                        lambda: object())
    waypoint = Pose(x=1, y=2, a=3)

    command = frame_commands.SetFrameCommand(
        'table', waypoint, position=Pose(x=4, y=5)
    )

    assert (waypoint.x, waypoint.y, waypoint.a) == (1, 2, 3)
    assert (command.pose.x, command.pose.y, command.pose.a) == (4, 5, 3)
