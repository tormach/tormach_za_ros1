"""blend= in the simulation interpreter: the same checks as on the robot (execution_commands
MoveCommand._check_blend), so that a program is rejected in simulation where it would be on the
robot. No ROS master."""

import pytest

from robot_command.rpl import Pose
from robot_command.rpl.units import ureg
from robot_command.simulation_commands import move as sim_move
from robot_command.simulation_commands.movec import MoveC
from robot_command.simulation_commands.movej import MoveJ
from robot_command.simulation_commands.movel import MoveL

P1 = Pose(400, 0, 300, 180, 0, 0)
P2 = Pose(400, 100, 300, 180, 0, 90)


@pytest.fixture
def planner(monkeypatch):
    state = dict(param=False)
    monkeypatch.setattr(
        sim_move.rospy,
        'get_param',
        lambda name, default=None: (
            state['param']
            if name == sim_move.Move.TORMACH_PLANNER_PARAM
            else default
        ),
    )
    return state


def test_blend_needs_the_tormach_planner(planner):
    assert MoveL(P1, a=0.5, v=0.5).blend is None
    assert MoveL(P1, a=0.5, v=0.5, blend=0).blend == 0  # a stop never needs it
    for make in (
        lambda **kw: MoveL(P1, a=0.5, v=0.5, **kw),
        lambda **kw: MoveC(P1, P2, a=0.5, v=0.5, **kw),
        lambda **kw: MoveJ(P1, v=0.5, **kw),
    ):
        with pytest.raises(ValueError, match='tormach_planner'):
            make(blend=5)
        planner['param'] = True
        assert make(blend=5).blend == 5
        assert make(blend=ureg.Quantity(0.25, 'inch')).blend == ureg.Quantity(
            0.25, 'inch'
        )
        planner['param'] = False


def test_blend_argument_checks(planner):
    planner['param'] = True
    with pytest.raises(ValueError, match='positive'):
        MoveL(P1, a=0.5, v=0.5, blend=-1)
    with pytest.raises(TypeError):
        MoveL(P1, a=0.5, v=0.5, blend='5')
    with pytest.raises(TypeError):
        MoveL(P1, a=0.5, v=0.5, blend=True)
    with pytest.raises(ValueError, match='duration='):
        MoveL(P1, a=0.5, v=0.5, blend=5, duration=2.0)
    with pytest.raises(ValueError, match='duration='):
        MoveC(P1, P2, a=0.5, v=0.5, blend=5, duration=2.0)
    with pytest.raises(ValueError, match='probe='):
        MoveL(P1, a=0.5, v=0.5, blend=5, probe=2)
    with pytest.raises(ValueError, match='probe='):
        MoveJ(P1, v=0.5, blend=5, probe=2)
