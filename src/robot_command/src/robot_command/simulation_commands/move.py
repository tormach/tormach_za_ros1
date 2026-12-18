from abc import ABCMeta

import rospy

from ..rpl import Command, Pose, Joints
from ..rpl.units import ureg


class Move(Command):
    __metaclass__ = ABCMeta
    name = 'move'
    TORMACH_PLANNER_PARAM = '/robot_command/tormach_planner'

    def _check_target(self, target):
        if isinstance(target, (Pose, Joints) + (str,)):
            return target
        elif isinstance(target, list):
            return Pose(*target)
        else:
            raise TypeError(
                '{} requires Pose or Joints type as target argument'.format(
                    self.name
                )
            )

    def _check_move_params(self, a, v):
        if not (isinstance(a, (float, int)) and 0.0 < a <= 1.0):
            raise TypeError(
                '{} a parameter must be a number between 0.0 and 1.0'.format(
                    self.name
                )
            )

        if not (isinstance(v, (float, int)) and 0.0 < v <= 1.0):
            raise TypeError(
                '{} v parameter must be a number between 0.0 and 1.0'.format(
                    self.name
                )
            )

    def _check_blend(self, blend, duration=None, probe=0):
        """The checks of execution_commands.MoveCommand._check_blend, so that a program is
        rejected in simulation where it would be on the robot: a blend radius > 0 needs the
        tormach_planner and can't be combined with duration= or probing."""
        if blend is None:
            return None
        if not isinstance(blend, (float, int, ureg.Quantity)) or isinstance(
            blend, bool
        ):
            raise TypeError(
                f'{self.name} requires a numeric value as blend argument.'
            )
        radius = blend.magnitude if isinstance(blend, ureg.Quantity) else blend
        if radius < 0.0:
            raise ValueError('The blend radius must be a positive value.')
        if radius > 0.0:
            if not rospy.get_param(self.TORMACH_PLANNER_PARAM, True):
                raise ValueError(
                    f'{self.name}: blend= needs the tormach_planner '
                    f'(ROS parameter {self.TORMACH_PLANNER_PARAM})'
                )
            if duration:
                raise ValueError(
                    f'{self.name}: blend= can not be combined with duration='
                )
            if probe:
                raise ValueError(
                    f'{self.name}: blend= can not be combined with probe='
                )
        return blend
