import time
from typing import Union
import rospy

from tf2_geometry_msgs import transform_to_kdl

from stop_event_msgs.srv import GetJointTrajectoryErrorContextResponse as ECResp

from ..execution_commands.constants import (
    STOP_PLANNING_WAIT_S,
    SYNC_TIME,
    plan_timeout,
)
from ..program_interpreter import InterpreterProcess, ProgramExit
from ..program_interpreter.interpreter import ProgramPause
from ..rpl import (
    Pose,
    Joints,
    MovePlanningError,
    PathToleranceError,
    GoalToleranceError,
    ProbeUnexpectedContactError,
    ProbeContactAtStartError,
    ProbeFailedError,
    MoveExecutionError,
)
from ..interfaces import (
    UserFrameInterfaceSingleton,
    GlobalWaypointInterfaceSingleton,
    MoveItInterfaceSingleton,
    JointsToPoseInterfaceSingleton,
    ConfigInterfaceSingleton,
    ToolFrameInterfaceSingleton,
    ProbeSetupInterfaceSingleton,
    JointTrajectoryErrorContextInterfaceSingleton,
    MachineMaxvelInterfaceSingleton,
    LidarServiceHandler,
)
from ..interfaces.moveit_interface import PlanningErrorDetails
from moveit_msgs.msg import MoveItErrorCodes
from ..rpl.units import force_units, ureg

from ..interfaces.feedhold_interface import FeedholdInterfaceSingleton
from ..interfaces.move_type_interface import MoveTypeInterfaceSingleton


class TormachSequenceItem:
    """Sequence entry while tormach_planner is on: the Pilz request (used if
    the sequence goes to Pilz after all, e.g. when another move in it has
    duration=) and the tormach_planner item (seq.SeqItem)."""

    def __init__(
        self,
        request,
        item,
        line=None,
        blend_arg=False,
        pilz_scales=(None, None),
        strict=False,
        feed_abs=False,
    ):
        self.request, self.item = request, item
        self.line = line  # program line of the move (warnings name it)
        self.blend_arg = (
            blend_arg  # radius from the move's blend= (not set_path_blending)
        )
        # an absolute velocity= / accel= as fractions of the shared Cartesian limits (None: not
        # given), for the Pilz request (_check_vel_accel_params, _pilz_request)
        self.pilz_scales = pilz_scales
        # strict_limits, and an absolute velocity= (a feed it cannot hold is a warning)
        self.strict, self.feed_abs = strict, feed_abs


# Operator text for a move that cannot be planned, by MoveIt error code: (reason, what to do).
# The error code and the planner's own message are logged, not shown.
PLANNING_ERROR_TEXT_DEFAULT = (
    'no valid path was found',
    'Check that the path stays within reach and joint limits, '
    'or add a waypoint in between.',
)
PLANNING_ERROR_TEXT = {
    MoveItErrorCodes.NO_IK_SOLUTION: (
        'the robot cannot reach the target (no joint solution)',
        'Check the target, the active user and tool frames, '
        'and the arm configuration.',
    ),
    MoveItErrorCodes.GOAL_IN_COLLISION: (
        'the robot would be in collision at the target',
        'Move the target away from the collision.',
    ),
    MoveItErrorCodes.START_STATE_IN_COLLISION: (
        'the robot is already touching an object in the collision model '
        'at its current position',
        'Jog the robot clear, or check the tool and scene objects.',
    ),
    # planned, then rejected by robot_command: the goal arm configuration is not allowed
    MoveItErrorCodes.SUCCESS: (
        'the move would end in an arm configuration that is not allowed',
        'Choose a target the robot reaches in an allowed arm configuration, '
        'or change the allowed configurations.',
    ),
}
# Pilz's error codes for a failed blended sequence (set_path_blending). The code does not say which
# check failed (an item's own planning error can carry the same code), so the text says "may".
PLANNING_ERROR_TEXT_SEQUENCE = {
    MoveItErrorCodes.INVALID_MOTION_PLAN: (
        'the blend radii of neighboring moves may overlap',
        'Reduce the blend radius (set_path_blending) or lengthen the moves.',
    ),
    MoveItErrorCodes.FAILURE: (
        'the blend radius may be too large for two of its moves',
        'Reduce the blend radius (set_path_blending) or lengthen the moves.',
    ),
}


class MoveCommand:
    name = 'move'

    PROBE_MODE_MAX_VELOCITY_SCALE = 0.1

    error_context_exception_map = {
        ECResp.PATH_TOLERANCE_VIOLATED: PathToleranceError,
        ECResp.GOAL_TOLERANCE_VIOLATED: GoalToleranceError,
        ECResp.PROBE_UNEXPECTED_RISING_EDGE: ProbeUnexpectedContactError,
        ECResp.PROBE_UNEXPECTED_FALLING_EDGE: ProbeUnexpectedContactError,
        ECResp.PROBE_CONTACT_AT_START: ProbeContactAtStartError,
        ECResp.PROBE_REACHED_MOTION_END: ProbeFailedError,
        ECResp.HARDWARE_STOP_EVENT: ProgramPause,
        ECResp.HARDWARE_ESTOP_EVENT: ProgramPause,
    }

    def __init__(self):
        self._config = ConfigInterfaceSingleton()
        self._moveit = MoveItInterfaceSingleton()
        self._joints_to_pose = JointsToPoseInterfaceSingleton()
        self._user_frames = UserFrameInterfaceSingleton()
        self._tool_frames = ToolFrameInterfaceSingleton()
        self._global_waypoints = GlobalWaypointInterfaceSingleton()
        self._probe = ProbeSetupInterfaceSingleton()
        self._error_context = JointTrajectoryErrorContextInterfaceSingleton()
        self._maxvel = MachineMaxvelInterfaceSingleton()
        self._final_velocity_scale = 0.0
        self._final_accel_scale = 0.0
        self._probe_mode = 0
        self._move_result = None
        self.strict_limits = False
        self._feedhold_interface = FeedholdInterfaceSingleton()
        self._move_type_interface = MoveTypeInterfaceSingleton()
        self._lidar_service_handler = LidarServiceHandler()

        self._error_context_param = (
            f'{self._config.MACHINE_STATE_PREFIX}/controller_error_code'
        )
        # program line of the move (planning errors of a blended sequence name its lines)
        self.line = self._program_line()

    def _handle_move_error_context(self):
        error_code = self._error_context.get_error_context()
        if error_code == ECResp.SUCCESSFUL:
            # The controller saw no error, so MoveIt stopped the move
            # (e.g. execution timeout or preemption); report its outcome
            raise MoveExecutionError(
                f'Move execution {self._moveit.execution_status_text.lower()}: '
                f'{self._moveit.execution_message}'
            )
        exc_type = self.error_context_exception_map.get(
            error_code, MoveExecutionError
        )
        message = self._error_context.get_error_message(error_code)
        raise exc_type(message)

    def _handle_planning_error_context(
        self,
        error_details: PlanningErrorDetails,
        planning_time: float,
        sequence_size: int = None,
        lines=None,
    ):
        """Raise MovePlanningError with an operator message (what failed, why, what to do).
        The planner's error code and text go to the log only. sequence_size: number of moves of
        a failed blended sequence (None: a single move); lines: program line of each of its moves.
        """
        code = getattr(error_details, 'error_code', None)
        planner_text = getattr(error_details, 'context_error_string', '')
        rospy.loginfo(
            f"{self.name}: planning failed after {planning_time:.3f} s: "
            f"MoveIt error code {code} "
            f"({getattr(error_details, 'error_message', '')}); "
            f"planner: {planner_text or '-'} "
            f"(code {getattr(error_details, 'context_error_code', None)})"
        )
        if sequence_size is not None:
            known = [line for line in (lines or ()) if line]
            if known and len(known) == len(lines):
                what = f'The blended moves at lines {min(known)}-{max(known)}'
            else:
                what = f'The blended sequence of {sequence_size} moves'
            reason, action = PLANNING_ERROR_TEXT_SEQUENCE.get(
                code, (None, None)
            )
            if reason is None:
                reason, action = PLANNING_ERROR_TEXT.get(
                    code, PLANNING_ERROR_TEXT_DEFAULT
                )
                reason = f'one of its moves failed: {reason}'
        else:
            what = self.name
            reason, action = PLANNING_ERROR_TEXT.get(
                code, PLANNING_ERROR_TEXT_DEFAULT
            )
        raise MovePlanningError(f'{what} cannot be planned: {reason}. {action}')

    def _check_target(self, target):
        if isinstance(target, (Pose, Joints, str)):
            return target
        elif isinstance(target, list):
            return Pose(*target)
        else:
            raise TypeError(
                f'{self.name} requires Pose or Joints type as target argument'
            )

    def _check_vel_accel_params(
        self,
        velocity_scale=0.5,
        accel_scale=0.5,
        accel_abs=None,
        velocity_abs=None,
        duration=None,
    ):
        if accel_scale is not None:
            if not isinstance(accel_scale, (float, int)):
                raise TypeError(
                    f"{self.name} requires a numeric values as \"accel_scale\" argument."
                )
            elif not 0.0 < accel_scale <= 1.0:
                raise ValueError(
                    f'{self.name} \"accel_scale\" parameter must be > 0.0 and <= 1.0'
                )

        if velocity_scale is not None:
            if not isinstance(velocity_scale, (float, int)):
                raise TypeError(
                    f"{self.name} requires a numeric values as \"velocity_scale\" argument."
                )
            elif not 0.0 < velocity_scale <= 1.0:
                raise ValueError(
                    f'{self.name} \"velocity_scale\" parameter must be > 0.0 and <= 1.0'
                )

        # an absolute velocity= / accel= is held by tormach_planner within the full rotation limits
        # wherever the joint limits allow it (a velocity= without accel= keeps the full acceleration
        # limits as well); velocity_scale / accel_scale also scale the joint and rotation limits
        # (_joint_scales)
        self._velocity_abs = velocity_abs is not None
        self._accel_abs = accel_abs is not None
        # the same velocity= / accel= as fractions of the shared Cartesian limits, for a sequence
        # that goes to Pilz after all (_sequence_entry); None without an absolute value
        self._pilz_scales = [None, None]
        if velocity_abs is not None:
            if not isinstance(velocity_abs, (float, int, ureg.Quantity)):
                raise TypeError(
                    f"{self.name} requires a numeric value as \"velocity\" argument."
                )
            if isinstance(velocity_abs, ureg.Quantity) and velocity_abs.check(
                '1/[time]'
            ):
                velocity_si = velocity_abs.to(ureg.radians / ureg.s).magnitude
                limit = 'max_rot_vel'
            else:
                velocity_si = (
                    force_units(
                        velocity_abs,
                        ureg.Quantity(self._config.linear_unit)
                        / ureg.Quantity(self._config.time_unit),
                    )
                    .to(ureg.m / ureg.s)
                    .magnitude
                )
                limit = 'max_trans_vel'
            velocity_scale = velocity_si / self._cartesian_max(duration)[limit]
            self._pilz_scales[0] = (
                velocity_si / self._pilz_cartesian_max()[limit]
            )

            if velocity_scale <= 0.0:
                raise ValueError("The move velocity must be greater than zero.")
            elif velocity_scale > 1.0:
                velocity_scale = 1.0
                rospy.logwarn(
                    "The specified move velocity exceeded the maximum Cartesian"
                    " velocity limit and has been clamped."
                )

        if accel_abs is not None:
            if not (isinstance(accel_abs, (float, int, ureg.Quantity))):
                raise TypeError(
                    f"{self.name} requires a numeric value as \"accel\" argument."
                )
            accel_si = (
                force_units(
                    accel_abs,
                    ureg.Quantity(self._config.linear_unit)
                    / ureg.Quantity(self._config.time_unit) ** 2,
                )
                .to(ureg.m / ureg.s**2)
                .magnitude
            )
            accel_scale = (
                accel_si / self._cartesian_max(duration)['max_trans_acc']
            )
            self._pilz_scales[1] = (
                accel_si / self._pilz_cartesian_max()['max_trans_acc']
            )
            if accel_scale <= 0.0:
                raise ValueError(
                    "The move acceleration must be greater than zero."
                )
            elif accel_scale > 1.0:
                accel_scale = 1.0
                rospy.logwarn(
                    "The specified move acceleration exceeded the maximum"
                    " Cartesian acceleration limit and has been clamped."
                )

        if duration is not None:
            if not isinstance(duration, (float, int, ureg.Quantity)):
                raise TypeError(
                    f"{self.name} requires a numeric value as duration argument."
                )
            duration = (
                force_units(duration, ureg.Quantity(self._config.time_unit))
                .to(ureg.s)
                .magnitude
            )
            if duration <= 0.0:
                raise ValueError(
                    "The target move duration must be greater than zero."
                )
        else:
            duration = 0.0

        return velocity_scale, accel_scale, duration

    def _cartesian_max(self, duration=None):
        """The Cartesian limits that velocity= and accel= are fractions of: tormach_planner's own
        limits when it plans this move (duration: the move's duration= argument), else the shared
        ones that Pilz uses, so that the planner runs the absolute value as given.
        """
        if self._use_tormach_planner(duration):
            from ..tormach_planner import ros_glue

            return ros_glue.cartesian_limits()
        return self._pilz_cartesian_max()

    def _pilz_cartesian_max(self):
        """The shared Cartesian limits that Pilz plans against."""
        return dict(
            max_trans_vel=self._maxvel.cartesian_max_trans_velocity,
            max_trans_acc=self._maxvel.cartesian_max_trans_acceleration,
            max_rot_vel=self._maxvel.cartesian_max_rot_velocity,
        )

    def _pilz_request(self, entry):
        """The Pilz request of a TormachSequenceItem, for a sequence that goes to Pilz after all:
        a move with an absolute velocity= / accel= was scaled against tormach_planner's Cartesian
        limits; the request gets the same feed as a fraction of the shared limits, clamped (with a
        warning) as a single Pilz move clamps it."""
        from ..tormach_planner import ros_glue

        feedrate = self._maxvel.feedrate
        for scale, field, what in zip(
            entry.pilz_scales,
            ('max_velocity_scaling_factor', 'max_acceleration_scaling_factor'),
            ('velocity', 'acceleration'),
        ):
            if scale is None:
                continue
            if scale > 1.0:
                rospy.logwarn(
                    f'{ros_glue.line_name(entry.line, entry.item.kind)}: the move {what} '
                    f'exceeds the maximum Cartesian {what} limit of the Pilz planner and has '
                    'been clamped.'
                )
                scale = 1.0
            setattr(entry.request, field, feedrate * scale)
        return entry.request

    def _joint_scales(self):
        """(jvel, jacc) for a tormach_planner movel/movec: None, the joint and rotation limits are
        scaled like the translation ones (velocity_scale, accel_scale), or 1.0 for an absolute
        velocity= / accel= (full joint and rotation limits, so that the feed is held wherever the
        joints allow it). A velocity= without accel= keeps the full acceleration limits too, so
        the feed is held through corners; accel_scale then bounds the Cartesian acceleration alone.
        """
        velocity_abs = getattr(self, '_velocity_abs', False)
        return (
            1.0 if velocity_abs else None,
            1.0 if velocity_abs or getattr(self, '_accel_abs', False) else None,
        )

    def _check_other_params(self, strict_limits):
        if not isinstance(strict_limits, bool):
            raise TypeError(
                f"{self.name} strict_limits argument must be True or False."
            )

    def _resolve_waypoint(self, target) -> Union[Pose, Joints]:
        if isinstance(target, str):
            return self._global_waypoints.get_global_waypoint(target)
        else:
            return target

    def _target_is_current(self, target):
        if isinstance(target, Pose):
            current_pose = self._joints_to_pose.get_current_pose()
            target_is_current = self._moveit.compare_poses(
                target.to_ros_pose(),
                current_pose.pose,
                position_tolerance=self._moveit.goal_position_tolerance,
                orientation_tolerance=self._moveit.goal_joint_tolerance,
            )
            # NOTE: a target pose with joint config requires additional checks
        else:
            current_joints = self._joints_to_pose.get_current_joint_values()
            target_is_current = self._moveit.compare_joints(
                target,
                current_joints,
                tolerance=self._moveit.goal_joint_tolerance,
            )

        if not target_is_current:
            return False
        rospy.logdebug("Already at target, skipping move.")
        return True

    def _check_pose_frame(self, target):
        if not target.frame:
            return
        active_frame = self._user_frames.active_frame
        if target.frame != active_frame:
            rospy.logwarn(
                f"Target pose was captured with user frame \"{target.frame}\""
                f", but a different frame is currently active."
            )

    def _apply_frames_to_pose(self, target: Pose) -> Pose:
        new_target = target
        if active_frame := self._user_frames.active_frame:
            if transform := self._user_frames.get_transform(active_frame):
                new_target = Pose.from_kdl_frame(
                    transform_to_kdl(transform) * new_target.to_kdl_frame()
                )

        if active_frame := self._tool_frames.active_frame:
            if transform := self._tool_frames.get_transform(
                active_frame, inverse=True
            ):
                new_target = Pose.from_kdl_frame(
                    new_target.to_kdl_frame() * transform_to_kdl(transform)
                )

        new_target.conf = target.conf
        new_target.rev = target.rev
        return new_target

    def _update_vel_accel(self, accel_scale, velocity_scale, use_feedrate=True):
        if self._probe_mode in (2, 3, 4, 5):
            # Force a slow maximum speed to avoid over-travel
            velocity_scale = min(
                velocity_scale, self.PROBE_MODE_MAX_VELOCITY_SCALE
            )
            rospy.loginfo(
                f"Probing: using limited velocity_scale={velocity_scale}, "
                f"accel_scale={accel_scale}"
            )
        while InterpreterProcess.spin_command():
            if use_feedrate:
                feedrate = self._maxvel.feedrate
                accel = feedrate * accel_scale
                velocity = feedrate * velocity_scale
            else:
                accel = accel_scale
                velocity = velocity_scale

            self._final_accel_scale = accel
            self._final_velocity_scale = velocity

            if (
                self._final_accel_scale > 0.0
                and self._final_velocity_scale > 0.0
            ):
                break
            else:
                rospy.sleep(SYNC_TIME)

        self._moveit.max_acceleration_scaling_factor = self._final_accel_scale
        self._moveit.max_velocity_scaling_factor = self._final_velocity_scale

    def _pause_on_soft_stop(self):
        ec = self._config.get_machine_param(self._error_context_param)
        if ec == ECResp.HARDWARE_STOP_EVENT:
            raise ProgramPause('Hardware soft stop event')

    def _execute_and_wait(self, plan):
        was_paused = False
        if self._probe_mode:
            # Probe mode only lasts for the next planned move,
            # so we only need to set it if it's not a default
            self._probe.set_next_probe_move(self._probe_mode)
        self._moveit.execute(plan, wait=False)  # then execute
        try:
            while InterpreterProcess.spin_pause():
                if was_paused:
                    self._lidar_service_handler.resume_data_collection()
                    self._feedhold_interface.toggle_feedhold(False)
                    rospy.loginfo('Continuing executing move')
                    was_paused = False

                try:
                    while InterpreterProcess.spin_command():
                        if not self._moveit.execution_active:
                            self._pause_on_soft_stop()
                            message = (
                                f'Executing move {self._moveit.execution_status_text}: '
                                f'{self._moveit.execution_message}'
                            )

                            rospy.loginfo(message)
                            if not self._moveit.success:
                                self._handle_move_error_context()
                            break
                        rospy.sleep(SYNC_TIME)

                    # Only query for probe result if the move completed successfully
                    if (
                        self._probe_mode in (2, 3, 4, 5)
                        and self._moveit.success
                    ):
                        self._move_result = self._probe.get_probe_result()
                    break

                except ProgramPause as e:
                    self._lidar_service_handler.pause_data_collection()
                    self._feedhold_interface.toggle_feedhold(True)
                    rospy.loginfo(f'Paused executing move:  {e}')
                    was_paused = True

        except ProgramExit as e:
            self._lidar_service_handler.clear_data_collection()
            if was_paused:
                self._moveit.stop()
                self._moveit._set_execution_active(False)
                rospy.sleep(0.5)
                self._feedhold_interface.toggle_feedhold(False)

            else:
                self._moveit.stop()
                self._moveit._set_execution_active(False)
                while self._moveit.execution_active:
                    rospy.sleep(SYNC_TIME)

            while self._moveit.execution_active:
                rospy.sleep(SYNC_TIME)
            raise e

    TORMACH_PLANNER_PARAM = '/robot_command/tormach_planner'

    def _use_tormach_planner(self, duration=None):
        """tormach_planner: movel/movec/movej, sequences of them and the joint move to
        execute_trajectory's (and run_gcode's operations') start when the ROS parameter is set
        (default on; set it false to plan with Pilz). Single moves pass their
        duration= to _plan_tormach; a sequence containing a move with duration=
        still uses Pilz (pass that duration here; unset duration is 0.0)."""
        return not duration and bool(
            rospy.get_param(self.TORMACH_PLANNER_PARAM, True)
        )

    def _plan_tormach(self, kind, target, interim=None, duration=0.0):
        # imported here: the planner needs scipy, which other robot programs do not
        from ..tormach_planner import ros_glue

        self._move_type_interface.specify_program_move(
            self._final_velocity_scale
        )
        where = ros_glue.line_name(getattr(self, 'line', None), kind)

        def on_path_check(failures):
            self._warn_path_checks(failures, where)

        def on_warning(text):
            # once per line and warning in a program run (the values may differ between passes)
            warned = getattr(
                getattr(self, 'interpreter', None), 'blend_warnings', None
            )
            key = ('warning', where, text.split(':')[0])
            if warned is not None:
                if key in warned:
                    return
                warned.add(key)
            rospy.logwarn(f'{where}: {text}')

        if kind == 'joint':
            return ros_glue.plan(
                kind,
                None,
                self._joints_to_pose,
                list(self._moveit.joint_names),
                self._final_velocity_scale,
                self._final_accel_scale,
                target_q=list(target),
                on_path_check=on_path_check,
            )
        frame, interim_xyz, tool = self._tcp_targets(target, interim)
        jvel, jacc = self._joint_scales()

        def on_feed_drop(drop):
            self._feed_drop(
                where,
                drop,
                bool(getattr(self, 'strict_limits', False)),
                getattr(self, '_velocity_abs', False),
            )

        return ros_glue.plan(
            kind,
            frame,
            self._joints_to_pose,
            list(self._moveit.joint_names),
            self._final_velocity_scale,
            self._final_accel_scale,
            interim_xyz,
            tool=tool,
            duration=float(duration or 0.0),
            on_path_check=on_path_check,
            on_warning=on_warning,
            jvel=jvel,
            jacc=jacc,
            on_feed_drop=on_feed_drop,
        )

    def _feed_drop(self, where, drop, strict, feed_abs):
        """A movel/movec that cannot hold its programmed feed (drop: ros_glue on_feed_drop, m/s;
        peak: the move never reaches it, speed is the highest it gets): an error with
        strict_limits; else, for an absolute velocity=, a warning once per line in a program run.
        """
        text = (
            f'the speed {"reaches only" if drop.get("peak") else "drops to"} '
            f'{self._to_program_speed(drop["speed"])} (programmed '
            f'{self._to_program_speed(drop["feed"])}) because {drop["cause"]}'
        )
        if strict:
            raise MovePlanningError(
                f'{where} cannot hold the programmed speed (strict_limits): {text}. Reduce the '
                'speed or the reorientation, or turn strict_limits off.'
            )
        if not feed_abs:
            return
        warned = getattr(
            getattr(self, 'interpreter', None), 'blend_warnings', None
        )
        key = ('feed', where)
        if warned is not None:
            if key in warned:
                return
            warned.add(key)
        rospy.logwarn(f'{where}: {text}.')

    def _to_program_speed(self, mps):
        """A speed in m/s as text in the program's units (3 significant digits)."""
        lin = self._config.linear_unit
        tu = getattr(self._config, 'time_unit', None) or 's'
        value = (mps * ureg.m / ureg.s).to(f'{lin} / {tu}').magnitude
        return (
            f'{value:.0f} {lin}/{tu}'
            if value >= 100
            else f'{value:.3g} {lin}/{tu}'
        )

    def _tcp_targets(self, target, interim=None):
        """(target frame, interim xyz, tool) for tormach_planner: target/interim arrive as tool0
        poses (_apply_frames_to_pose); with a tool frame active, plan in the TCP so that the tool tip
        (not tool0) follows the line/arc. The pose's arm configuration (conf) is not used: movel and
        movec follow the path from the current configuration and may change configuration where the
        path requires it, without a check (unlike Pilz); conf makes movej targets deterministic.
        """
        from ..tormach_planner import ros_glue

        tool = self._active_tool_kdl()
        frame = ros_glue.to_frame(target)
        if tool is not None:
            frame = frame * tool
        interim_xyz = None
        if interim is not None:
            f_int = ros_glue.to_frame(interim)
            interim_xyz = list((f_int * tool if tool is not None else f_int).p)
        return frame, interim_xyz, tool

    def _sequence_entry(
        self, request, kind, target, interim=None, duration=None
    ):
        """What a move appends to a sequence: the Pilz request, or, with tormach_planner on and no
        duration=, a TormachSequenceItem (the request plus the tormach_planner item: TCP target, the
        speed scales from _update_vel_accel, the blend radius in m)."""
        if not self._use_tormach_planner(duration):
            return request
        from ..tormach_planner.seq import SeqItem

        if kind == 'joint':
            if isinstance(target, Pose):
                target = self._moveit.movej_pose_to_joints(target)
            target, interim_xyz = list(target), None
        else:
            target, interim_xyz, _ = self._tcp_targets(target, interim)
        blend = getattr(self, 'blend', None)
        jvel, jacc = (None, None) if kind == 'joint' else self._joint_scales()
        item = SeqItem(
            kind,
            target,
            interim_xyz,
            self._final_velocity_scale,
            self._final_accel_scale,
            float(
                blend
                if blend is not None
                else (self._config.blend_radius or 0.0)
            ),
            jvel=jvel,
            jacc=jacc,
        )
        return TormachSequenceItem(
            request,
            item,
            line=getattr(self, 'line', None),
            blend_arg=blend is not None,
            pilz_scales=tuple(getattr(self, '_pilz_scales', (None, None))),
            strict=bool(getattr(self, 'strict_limits', False)),
            feed_abs=getattr(self, '_velocity_abs', False),
        )

    def _plan_tormach_sequence(self, entries):
        """entries: TormachSequenceItem list in program order (one blended run or one
        set_path_blending sequence)."""
        from dataclasses import replace

        from ..tormach_planner import ros_glue

        items = [e.item for e in entries]
        lines = [e.line for e in entries]
        interpreter = getattr(self, 'interpreter', None)
        warned = getattr(interpreter, 'blend_warnings', None)
        last = entries[-1]
        if last.blend_arg and last.item.blend > 0.0:
            # a blended move followed by something that is not a move: the robot stops there
            reason = (
                getattr(self, 'run_end', None)
                or 'the next statement is not a move'
            )
            msg = (
                f'{ros_glue.line_name(last.line, last.item.kind)}: '
                f'{ros_glue.seq.blend_stop_text(reason)}'
            )
            ros_glue.warn_once(warned, msg, ros_glue.warning_key(msg))
        self._move_type_interface.specify_program_move(
            max(item.vel for item in items)
        )
        # the last move ends the sequence (as MoveItInterface.plan_sequence)
        items = items[:-1] + [replace(items[-1], blend=0.0)]
        known = [line for line in lines if line is not None]
        where = (
            f'lines {known[0]}-{known[-1]}'
            if len(set(known)) > 1
            else ros_glue.line_name(known[0] if known else None, 'sequence')
        )

        def on_feed_drop(k, drop):
            e = entries[k]
            self._feed_drop(
                ros_glue.line_name(e.line, e.item.kind),
                drop,
                getattr(e, 'strict', False),
                getattr(e, 'feed_abs', False),
            )

        return ros_glue.plan_sequence(
            items,
            self._joints_to_pose,
            list(self._moveit.joint_names),
            tool=self._active_tool_kdl(),
            lines=lines,
            warned=warned,
            on_path_check=lambda failures: self._warn_path_checks(
                failures, where
            ),
            length_text=self._to_program_length,
            on_feed_drop=on_feed_drop,
        )

    def _warn_path_checks(self, failures, where):
        """WARN, once per program line and check in a program run, that the planned path leaves the
        programmed one by more than a path check allows (failures: ros_glue.path_check_failures).
        """
        warned = getattr(
            getattr(self, 'interpreter', None), 'blend_warnings', None
        )
        for what, quantity, value, bound in failures:
            key = ('path check', where, what)
            if warned is not None:
                if key in warned:
                    continue
                warned.add(key)
            if quantity == 'length':
                text = [self._to_program_length(x) for x in (value, bound)]
            elif quantity == 'angle':
                unit = self._config.angular_unit
                text = [
                    f'{(x * ureg.rad).to(unit).magnitude:.4g} {unit}'
                    for x in (value, bound)
                ]
            else:
                text = [f'{x:.4g}' for x in (value, bound)]
            rospy.logwarn(
                f'{where}: the planned path exceeds a check ({what} {text[0]}, '
                f'bound {text[1]}); the move runs as planned'
            )

    def _to_program_length(self, metres):
        """A length in m as text in the program's linear unit, for messages."""
        unit = self._config.linear_unit
        value = (metres * ureg.m).to(unit).magnitude
        return f'{value:.4g} {unit}'

    def _check_blend(self, blend, duration=None, probe=0):
        """blend= of a move: None (not given) or the radius in m. The corner at the END of the move
        is rounded within this radius of the programmed point; 0 = exact stop. Needs the
        tormach_planner; can't be combined with duration= or probing."""
        if blend is None:
            return None
        if not isinstance(blend, (float, int, ureg.Quantity)) or isinstance(
            blend, bool
        ):
            raise TypeError(
                f'{self.name} requires a numeric value as blend argument.'
            )
        radius = (
            force_units(blend, self._config.linear_unit).to(ureg.m).magnitude
        )
        if radius < 0.0:
            raise ValueError('The blend radius must be a positive value.')
        if radius > 0.0:
            if not self._use_tormach_planner():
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
        return float(radius)

    def _joins_tormach_sequence(self, other):
        """With the tormach_planner on, every move without duration= joins a set_path_blending
        sequence: speed changes and movel/movec/movej mixes no longer end it (with Pilz they still
        do). Moves with duration= still go to Pilz, so they keep the Pilz rule.
        """
        return (
            other.name in ('movel', 'movec', 'movej')
            and not getattr(self, 'duration', None)
            and not getattr(other, 'duration', None)
            and self._use_tormach_planner()
        )

    @property
    def can_join_blend_run(self):
        """A probing move or a move with duration= is planned on its own: it ends a blended run."""
        return not getattr(self, '_probe_mode', 0) and not getattr(
            self, 'duration', None
        )

    @staticmethod
    def _program_line():
        """Line of the program statement being executed (None outside a program)."""
        try:
            from ..program_interpreter import InterpreterProcess

            pos = InterpreterProcess.interp_process()._last_position
            return pos[0] if pos else None
        except Exception:  # noqa: BLE001 - no interpreter process (tests, MDI)
            return None

    def _active_tool_kdl(self):
        """TCP pose in tool0 (kdl.Frame) of the active tool frame, or None."""
        if active_frame := self._tool_frames.active_frame:
            if transform := self._tool_frames.get_transform(active_frame):
                return transform_to_kdl(transform)
        return None

    def _plan_and_wait(self, target, planner, **kwargs):
        self._move_type_interface.specify_program_move(
            self._final_velocity_scale
        )

        if planner['pipeline_id'] == self._moveit.PILZ_PLANNER_PIPELINE:
            self._moveit.set_pilz_industrial_motion_planner_parameters(
                strict_limits=self.strict_limits
            )
        self._moveit.plan(
            target,
            wait=False,
            **planner,
            **kwargs,
        )
        self._wait_for_planning('move')
        (
            success,
            plan,
            planning_time,
            error_details,
        ) = self._moveit.planning_result

        if success:
            rospy.loginfo(
                f"Planning move successful, time: {planning_time:.3f}s"
            )
        else:
            self._handle_planning_error_context(error_details, planning_time)

        return plan

    def _wait_for_planning(self, what, n_items=1):
        """Wait for the planning request sent to move_group.

        Stop cancels the request. Pause does not: planning finishes and the program then pauses here,
        before the robot moves (raising ProgramPause out of the program would end it with an error).
        A request that move_group does not answer within plan_timeout(n_items) is abandoned with a
        MovePlanningError, so a planner that never answers cannot hang the program (or the Stop
        button) forever."""
        timeout = plan_timeout(n_items)
        deadline = time.monotonic() + timeout
        paused = False
        try:
            while self._moveit.planning_active:
                try:
                    if not InterpreterProcess.spin_command():
                        break
                except ProgramPause as e:
                    if not paused:
                        rospy.loginfo(
                            f'Pause while planning {what}: pausing when planning has finished '
                            f'({e})'
                        )
                    paused = True
                if time.monotonic() > deadline:
                    self._moveit.abandon_planning()
                    if paused:
                        InterpreterProcess.spin_pause()
                    raise MovePlanningError(
                        f'Motion planning did not finish within '
                        f'{timeout:.0f} s (planner not responding)'
                    )
                rospy.sleep(SYNC_TIME)
        except ProgramExit:
            self._moveit.stop()
            stop_deadline = time.monotonic() + STOP_PLANNING_WAIT_S
            while self._moveit.planning_active:
                if time.monotonic() > stop_deadline:
                    rospy.logwarn(
                        f'Planner did not confirm the cancelled {what} request; '
                        'abandoning it'
                    )
                    self._moveit.abandon_planning()
                    break
                rospy.sleep(SYNC_TIME)
            raise
        if paused:
            # blocks while paused; Stop while paused raises ProgramExit
            InterpreterProcess.spin_pause()
            rospy.loginfo(f'Continuing after planning {what}')

    def _plan_sequence(self, sequence):
        tormach = [x for x in sequence if isinstance(x, TormachSequenceItem)]
        if tormach:
            if len(tormach) == len(sequence):
                return self._plan_tormach_sequence(tormach)
            pilz = [
                x for x in sequence if not isinstance(x, TormachSequenceItem)
            ]
            why = (
                'contains moves with duration='
                if any(getattr(x, 'duration', 0.0) for x in pilz)
                else 'was collected with the tormach_planner on and it is off now'
            )
            rospy.loginfo(f'Sequence {why}: planned with Pilz')
            sequence = [
                (
                    self._pilz_request(x)
                    if isinstance(x, TormachSequenceItem)
                    else x
                )
                for x in sequence
            ]
        self._move_type_interface.specify_program_move(
            max(item.max_velocity_scaling_factor for item in sequence)
        )
        self._moveit.set_pilz_industrial_motion_planner_parameters(
            strict_limits=self.strict_limits
        )
        self._moveit.plan_sequence(sequence, wait=False)
        self._wait_for_planning('sequence', len(sequence))
        (
            success,
            plan,
            planning_time,
            error_details,
        ) = self._moveit.planning_result

        if success:
            rospy.loginfo(
                f"Planning sequence successful, time: {planning_time:.3f}s"
            )
        else:
            self._handle_planning_error_context(
                error_details,
                planning_time,
                sequence_size=len(sequence),
                lines=getattr(self, 'sequence_lines', None),
            )

        return plan
