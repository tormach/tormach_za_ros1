import time
from collections import namedtuple
from copy import deepcopy
from functools import partial
from math import acos, degrees, pi, radians, sqrt
from threading import Timer, Lock

import rospy
import tf2_ros
from PyKDL import Rotation
from actionlib_msgs.msg import GoalStatus
from tf.transformations import (
    euler_from_quaternion,
    quaternion_from_euler,
    quaternion_slerp,
)
from tf2_geometry_msgs import transform_to_kdl
from tf_conversions import posemath
from geometry_msgs.msg import Pose

from robot_command import interfaces
from robot_command.tormach_planner.ros_glue import chain as robot_chain
from robot_command.tormach_planner.single import singularity_at

from std_msgs.msg import String
from robot_jog_msgs.srv import (
    CheckPose,
    CheckPoseResponse,
    SetPose,
    SetJoints,
    SetPoseResponse,
    SetJointsResponse,
)
from robot_jog_msgs.msg import JogExecute
from std_msgs.msg import Bool, Int8

from robot_common import joint_urdf
from robot_common.tools import get_param
from .interactive_move_base import InteractiveMoveBase, JogStatus


class TargetType:
    PoseTarget = 0
    JointsTarget = 1


JointLimit = namedtuple('JointLimit', 'minimum maximum')


class InteractiveMoveServer(InteractiveMoveBase, TargetType):
    STOP_TIMER_INTERVAL_MS = 100
    TIMEOUT_INTERVAL_MS = 250
    TF_BUFFER_CACHE_TIME_S = 1200
    MIN_SCALING_CORRECTION_FACTOR = 0.005
    JOG_ACCELERATION_SCALE = 0.5
    # Cartesian jog speeds at 100% jog rate
    JOG_MAX_LINEAR_VELOCITY = 440 * 0.0254 / 60  # 440 in/min, in m/s
    JOG_MAX_ANGULAR_VELOCITY = radians(38)  # rad/s
    # Joint jog speeds at 100% jog rate (rad/s), so that a joint jog moves the
    # tool about as fast as a Cartesian jog: J1-J3 turn the tool on a lever
    # of 0.35-0.7 m, J4-J6 on 0-0.25 m. Joints not listed jog at the jog
    # rate times their velocity limit.
    JOG_MAX_JOINT_VELOCITY = {
        'joint_1': radians(19),
        'joint_2': radians(19),
        'joint_3': radians(19),
        'joint_4': radians(56),
        'joint_5': radians(44),
        'joint_6': radians(75),
    }
    # distance of the target of a continuous linear jog, m
    JOG_CONTINUOUS_DISTANCE = 0.4
    # a joint this close to its limit (rad) is what stopped a jog
    JOINT_LIMIT_MARGIN = radians(2.0)
    # a joint further than this past its limit (rad) blocks planning
    JOINT_LIMIT_VIOLATION = 1e-4
    # a jog that ends this close to its target pose reached it
    TARGET_POSITION_TOLERANCE = 0.0005  # m
    TARGET_ORIENTATION_TOLERANCE = radians(0.5)
    # step beyond the stop pose of a Cartesian jog checked for reachability
    REACH_PROBE_DISTANCE = 0.005  # m
    REACH_PROBE_ANGLE = radians(2.0)
    # tell the user when a jog is released after planning this long (s)
    SLOW_PLANNING_S = 1.0

    def __init__(self):
        super().__init__()

        self._tf_buffer = tf2_ros.Buffer(
            cache_time=rospy.Duration.from_sec(self.TF_BUFFER_CACHE_TIME_S)
        )
        self._tf_listener = tf2_ros.TransformListener(self._tf_buffer)
        self._moveit = interfaces.MoveItInterface()
        self._joints_to_pose = interfaces.JointsToPoseInterface()
        self._ik = interfaces.IkInterface()
        self._user_frames = interfaces.UserFrameInterface(
            tf_buffer=self._tf_buffer
        )
        self._tool_frames = interfaces.ToolFrameInterface(
            tf_buffer=self._tf_buffer
        )
        self._move_type_interface = interfaces.MoveTypeInterface()
        self._active = False
        self._failed = False
        self._completed = True
        self._start_waiting = (
            False  # start request while something is still running
        )
        self._stop_waiting = False  # used for breaking planning queue
        self._stop_waiting_lock = Lock()
        # changes with every new target and every release: a plan (or a
        # start) checked for an older request must not move the robot
        self._request_id = 0
        self._target_id = 0  # changes with every new target
        self._stop_timer = None
        self._timeout_timer = None
        self._targets = [None]  # stores 1 or more targets
        self._continuous = False
        self._rotation_jog = False
        self._jogged_joints = []  # joints a joint jog moves
        self._target_joint_names = []  # joint order of a joint target
        self._jog_name = 'Jog'  # e.g. 'Cartesian jog X+', for the messages
        self._stop_reason = None  # (status, message) if the plan stops early
        self._status = JogStatus.OK
        self._status_message = ''
        self._planning_frame = self._moveit.pose_reference_frame
        self._tool_frame = self._moveit.tool_reference_frame

        # read joints from urdf to extract joint limits
        base_link = get_param('base_link', 'base_link')
        self._free_joints = joint_urdf.read_robot_description_free_joints(
            base_link=base_link, joint_name_prefix='joint_'
        )
        self._continuous_joint_jog_limit_offset = get_param(
            'continuous_joint_jog_limit_offset', 0.01
        )
        self._continuous_cartesian_jog_lin_target = get_param(
            'continuous_cartesian_jog_lin_target', 5.0
        )
        self._continuous_cartesian_jog_rot_target = get_param(
            'continuous_cartesian_jog_rot_target', pi
        )
        self._joint_limits = {
            k: JointLimit(
                v.minimum + self._continuous_joint_jog_limit_offset,
                v.maximum - self._continuous_joint_jog_limit_offset,
            )
            for k, v in self._free_joints.items()
        }

        # store planners to use and the current active index
        self._planners = []
        self._current_planner_index = 0
        self._total_planning_time = 0.0

        self._moveit.execution_active_changed.append(
            self._on_execution_active_changed
        )
        self._moveit.planning_active_changed.append(
            self._on_planning_active_changed
        )

        self._srvs = [
            rospy.Service(
                self.JOG_OFFSET_SET_POSE_SERVICE,
                SetPose,
                self._jog_offset_set_pose,
            ),
            rospy.Service(
                self.JOG_OFFSET_SET_JOINTS_SERVICE,
                SetJoints,
                self._jog_offset_set_joints,
            ),
            rospy.Service(
                self.JOG_ABSOLUTE_SET_POSE_SERVICE,
                SetPose,
                self._jog_absolute_set_pose,
            ),
            rospy.Service(
                self.JOG_ABSOLUTE_SET_JOINTS_SERVICE,
                SetJoints,
                self._jog_absolute_set_joints,
            ),
            rospy.Service(
                self.JOG_CONTINUOUS_SET_POSE_SERVICE,
                SetPose,
                self._jog_continuous_set_pose,
            ),
            rospy.Service(
                self.JOG_CONTINUOUS_SET_JOINTS_SERVICE,
                SetJoints,
                self._jog_continuous_set_joints,
            ),
            rospy.Service(
                self.JOG_OFFSET_CHECK_POSE_REACHABLE_SERVICE,
                CheckPose,
                self._jog_offset_check_pose_reachable,
            ),
            rospy.Service(
                self.JOG_ABSOLUTE_CHECK_POSE_REACHABLE_SERVICE,
                CheckPose,
                self._jog_absolute_check_pose_reachable,
            ),
        ]
        self._subs = [
            rospy.Subscriber(
                self.JOG_EXECUTE_TOPIC,
                JogExecute,
                self._on_jog_execute_received,
            ),
            rospy.Subscriber(
                self.TOOL_FRAME_TOPIC, String, self._on_tool_frame_received
            ),
        ]
        self._active_pub = rospy.Publisher(
            self.JOG_ACTIVE_TOPIC, Bool, latch=True, queue_size=1
        )
        self._failed_pub = rospy.Publisher(
            self.JOG_FAILED_TOPIC, Bool, latch=True, queue_size=1
        )
        self._completed_pub = rospy.Publisher(
            self.JOG_COMPLETED_TOPIC, Bool, latch=True, queue_size=1
        )
        self._status_pub = rospy.Publisher(
            self.JOG_STATUS_TOPIC, Int8, latch=True, queue_size=1
        )
        self._status_message_pub = rospy.Publisher(
            self.JOG_STATUS_MESSAGE_TOPIC, String, latch=True, queue_size=1
        )

    def shutdown(self):
        self._moveit.shutdown()
        self._joints_to_pose.shutdown()
        self._ik.shutdown()
        self._user_frames.shutdown()
        self._tool_frames.shutdown()
        self._tf_listener.unregister()
        for sub in self._subs:
            sub.unregister()
        self._stop_timeout_timer()
        self._stop_stop_timer()

    def _start(self):
        if self._active:
            self._start_waiting = True
            return
        rospy.logdebug('Starting move')
        request = self._request_id

        accel = self.JOG_ACCELERATION_SCALE
        vel = rospy.get_param(self.JOGRATE_PARAM, 1.0)
        if accel <= 0.0 or vel <= 0.0:
            rospy.logwarn("Can't start jogging with jog rate set to 0.")
            self._set_failed(True)
            return
        if isinstance(self._targets[-1], Pose):
            # Cartesian jog: the jog rate is a fraction of the Cartesian jog
            # speed, the scaling factor a fraction of the Cartesian limits
            limits = '/robot_description_planning/cartesian_limits/'
            if self._rotation_jog:
                vel *= self.JOG_MAX_ANGULAR_VELOCITY / rospy.get_param(
                    limits + 'max_rot_vel'
                )
            else:
                vel *= self.JOG_MAX_LINEAR_VELOCITY / rospy.get_param(
                    limits + 'max_trans_vel'
                )
            vel = min(vel, 1.0)
        else:
            vel *= self._joint_jog_speed_fraction(self._targets[-1])
        # MAX VEL limits jogs as it limits program moves; the controller does
        # not scale jog moves, so apply it when planning the jog
        maxvel = rospy.get_param(self.MAXVEL_SCALE_PARAM, 1.0)
        if maxvel <= 0.0:
            rospy.logwarn("Can't start jogging with MAX VEL set to 0.")
            self._set_failed(True)
            return
        vel *= min(maxvel, 1.0)
        # refuse at once what no planner can do, instead of failing silently
        # or after seconds of planning
        reason = self._safe_reason(self._start_refusal_reason)
        with self._stop_waiting_lock:
            # the check calls services: the jog may have been released
            # (or replaced) meanwhile, and _stop() ignored that as nothing
            # was active yet
            if request != self._request_id:
                rospy.logdebug('Jog released before it started')
                return
            if reason:
                self._set_status(*reason)
                self._set_failed(True)
                return
            self._moveit.max_velocity_scaling_factor = vel
            self._moveit.max_acceleration_scaling_factor = accel

            self._planners = []
            if isinstance(self._targets[-1], Pose):  # lin for pose targets
                self._planners.append(self._moveit.LIN_MOVE_PLANNER)
            else:
                self._planners.append(self._moveit.PTP_MOVE_PLANNER)
            if (
                not self._continuous
            ):  # disable PTP and free move for continuous jogs
                if self._moveit.PTP_MOVE_PLANNER not in self._planners:
                    self._planners.append(self._moveit.PTP_MOVE_PLANNER)
                self._planners.append(self._moveit.FREE_MOVE_PLANNER)
            self._current_planner_index = 0
            self._total_planning_time = 0.0
            self._stop_reason = None

            self._set_active(True)
            # TODO: consider changing to a service call
            self._move_type_interface.specify_jog_move()
            self._plan_next()

    def _stop(self):
        with self._stop_waiting_lock:
            self._start_waiting = False
            # also when nothing is active yet: a start still checking the
            # jog must not go ahead
            self._request_id += 1
            if not self._active:
                return
            rospy.logdebug('Stopping move')
            self._stop_waiting = True
            self._moveit.stop()
            self._start_stop_timer()

    def _plan_next(self):
        if self._current_planner_index >= len(self._planners):
            return False
        self._planning_start_time = time.time()
        planner = self._planners[self._current_planner_index]
        if planner['pipeline_id'] == 'pilz_industrial_motion_planner':
            self._moveit.set_pilz_industrial_motion_planner_parameters(
                trim_on_failure=self._continuous,
                strict_limits=False,
            )
        if len(self._targets) > 1:
            sequence = [
                self._moveit.create_sequence_item(t, **planner)
                for t in self._targets
            ]
            self._moveit.blend_radius = 0.0
            self._moveit.plan_sequence(sequence, wait=False)
        else:
            self._moveit.plan(self._targets[-1], wait=False, **planner)
        self._current_planner_index += 1
        return True

    def _on_jog_execute_received(self, msg):
        if not (self._completed or self._failed):
            if msg.execute:
                self._start()
                self._start_timeout_timer()
            else:
                self._stop()

    def _on_planning_frame_received(self, msg):
        self._planning_frame = msg.data

    def _on_tool_frame_received(self, msg):
        self._tool_frame = msg.data

    def _on_stop_timer_tick(self, _event):
        if self._active:
            self._stop()
            self._start_stop_timer()
        else:
            self._stop_stop_timer()
            if self._start_waiting:
                self._start()

    def _on_timeout_timer_tick(self, _event):
        rospy.logdebug('Timeout ticked')
        if self._active:
            self._stop()
        self._stop_timeout_timer()

    @staticmethod
    def _modify_pose(ros_pose, modify, compare, **kwargs):
        p = ros_pose.pose.position
        o = ros_pose.pose.orientation
        # convert orientation
        a, b, c = euler_from_quaternion([o.x, o.y, o.z, o.w], axes='sxyz')
        pose = {'x': p.x, 'y': p.y, 'z': p.z, 'a': a, 'b': b, 'c': c}
        new_poses = []
        # modify
        for pose in modify(pose, **kwargs):
            # convert back
            new_pose = deepcopy(ros_pose)
            p = new_pose.pose.position
            o = new_pose.pose.orientation
            q = quaternion_from_euler(
                pose['a'], pose['b'], pose['c'], axes='sxyz'
            )
            o.x, o.y, o.z, o.w = q
            p.x, p.y, p.z = (pose[k] for k in 'xyz')
            new_poses.append(new_pose)
        is_current = compare(ros_pose.pose, new_poses[-1].pose)
        return new_poses, is_current

    def _get_transform(self, frame_id, reference_frame_id, inverse=False):
        target = reference_frame_id
        source = frame_id
        if inverse:
            target, source = source, target
        try:
            return self._tf_buffer.lookup_transform(
                target_frame=target, source_frame=source, time=rospy.Time(0)
            )
        except (
            tf2_ros.LookupException,
            tf2_ros.ConnectivityException,
            tf2_ros.ExtrapolationException,
        ):
            rospy.logwarn(f'Could not find transform for {frame_id}')
            return None

    def _transform_to_planning_frame(self, pose, planning_frame, tool_frame):
        if planning_frame != self._moveit.pose_reference_frame:
            user_frame_tf = self._get_transform(
                planning_frame, self._moveit.pose_reference_frame, inverse=True
            )
            if not user_frame_tf:
                return None
            pose = posemath.toMsg(
                transform_to_kdl(user_frame_tf) * posemath.fromMsg(pose)
            )

        if tool_frame:
            tool_frame_tf = self._tool_frames.get_transform(tool_frame)
            if not tool_frame_tf:
                return None
            pose = posemath.toMsg(
                posemath.fromMsg(pose) * transform_to_kdl(tool_frame_tf)
            )
        return pose

    def _transform_to_world_frame(self, pose, planning_frame, tool_frame):
        if planning_frame != self._moveit.pose_reference_frame:
            user_frame_tf = self._get_transform(
                planning_frame, self._moveit.pose_reference_frame
            )
            if not user_frame_tf:
                return None
            pose = posemath.toMsg(
                transform_to_kdl(user_frame_tf) * posemath.fromMsg(pose)
            )
        if tool_frame:
            tool_frame_tf = self._tool_frames.get_transform(
                tool_frame, inverse=True
            )
            if not tool_frame_tf:
                return None
            pose = posemath.toMsg(
                posemath.fromMsg(pose) * transform_to_kdl(tool_frame_tf)
            )
        return pose

    def _prepare_pose(self, modify_pose, planning_frame):
        planning_frame = planning_frame or self._user_frames.active_frame_frame
        ros_pose = self._joints_to_pose.get_current_pose()
        tool_frame = self._tool_frames.active_frame
        pose = self._transform_to_planning_frame(
            ros_pose.pose, planning_frame, tool_frame
        )
        if pose is not None:
            ros_pose.pose = pose
        else:
            return None, False, False

        position_tolerance = self._moveit.goal_position_tolerance
        orientation_tolerance = self._moveit.goal_orientation_tolerance
        compare = partial(
            self._moveit.compare_poses,
            position_tolerance=position_tolerance,
            orientation_tolerance=orientation_tolerance,
        )
        try:
            ros_poses, is_current = self._modify_pose(
                ros_pose, modify_pose, compare
            )
        except (KeyError, IndexError):
            return None, False, False

        for ros_pose in ros_poses:
            pose = self._transform_to_world_frame(
                ros_pose.pose, planning_frame, tool_frame
            )
            if pose is not None:
                ros_pose.pose = pose
            else:
                return None, False, is_current

        return [rp.pose for rp in ros_poses], True, is_current

    @staticmethod
    def _is_rotation_jog(req):
        # a Cartesian jog that changes only the orientation (a, b, c)
        return all(
            name in ('a', 'b', 'c') or value == 0.0
            for name, value in zip(req.axis_names, req.values)
        )

    @staticmethod
    def _offset_modify_pose(pose, req):
        offset_pose = {
            'x': 0.0,
            'y': 0.0,
            'z': 0.0,
            'a': 0.0,
            'b': 0.0,
            'c': 0.0,
        }
        for i, name in enumerate(req.axis_names):
            offset_pose[name] = req.values[i]
        # orientations need to be handled differently
        pose['x'] += offset_pose['x']
        pose['y'] += offset_pose['y']
        pose['z'] += offset_pose['z']
        rot = Rotation().EulerZYX(
            offset_pose['c'],
            offset_pose['b'],
            offset_pose['a'],
        ) * Rotation().EulerZYX(pose['c'], pose['b'], pose['a'])
        pose['c'], pose['b'], pose['a'] = rot.GetEulerZYX()
        return [pose]

    @staticmethod
    def _absolute_modify_pose(pose, req):
        for i, name in enumerate(req.axis_names):
            pose[name] = req.values[i]
        return [pose]

    @classmethod
    def _jog_modify_pose(cls, pose, req):
        poses = [deepcopy(pose)]

        def add_intermediate_steps(name_, target, step):
            targets = []
            current = pose[name_]
            while abs(current - target) > abs(step):
                current += step
                targets.append(current)
            targets.append(target)
            for index, t in enumerate(targets):
                if index >= len(poses):
                    poses.append(deepcopy(poses[-1]))
                poses[index][name_] = t

        for i, name in enumerate(req.axis_names):
            if name in ('a', 'b', 'c'):
                if req.values[i] <= -1:
                    add_intermediate_steps(name, -pi, -pi / 2)
                elif req.values[i] >= 1:
                    add_intermediate_steps(name, pi, pi / 2)
            else:
                if req.values[i] <= -1:
                    poses[-1][name] = pose[name] - cls.JOG_CONTINUOUS_DISTANCE
                elif req.values[i] >= 1:
                    poses[-1][name] = pose[name] + cls.JOG_CONTINUOUS_DISTANCE
        return poses

    def _jog_offset_set_pose(self, req):
        ros_poses, success, is_current = self._prepare_pose(
            partial(self._offset_modify_pose, req=req), req.frame_name
        )
        if success:
            self._set_pose_targets(
                ros_poses, req, continuous=False, name=self._axis_jog_name(req)
            )
        return SetPoseResponse(success=success, is_current=is_current)

    def _jog_absolute_set_pose(self, req):
        ros_poses, success, is_current = self._prepare_pose(
            partial(self._absolute_modify_pose, req=req), req.frame_name
        )
        if success:
            self._set_pose_targets(ros_poses, req, continuous=False)
        return SetPoseResponse(success=success, is_current=is_current)

    def _jog_continuous_set_pose(self, req):
        ros_poses, success, is_current = self._prepare_pose(
            partial(self._jog_modify_pose, req=req), req.frame_name
        )
        if success:
            self._set_pose_targets(
                ros_poses, req, continuous=True, name=self._axis_jog_name(req)
            )
        return SetPoseResponse(success=success, is_current=is_current)

    @staticmethod
    def _axis_jog_name(req):
        """'Cartesian jog X+' for a jog along one axis"""
        moved = [
            (name, value)
            for name, value in zip(req.axis_names, req.values)
            if value != 0.0
        ]
        if len(moved) != 1:
            return 'Cartesian jog'
        name, value = moved[0]
        return f'Cartesian jog {name.upper()}{"+" if value > 0 else "-"}'

    def _new_target(self):
        """a plan or start for an earlier target must not move the robot"""
        with self._stop_waiting_lock:
            self._request_id += 1
            self._target_id += 1

    def _set_pose_targets(self, ros_poses, req, continuous, name='Jog'):
        self._new_target()
        self._set_failed(False)
        self._set_completed(False)
        self._set_status(JogStatus.OK)
        self._targets = ros_poses
        self._continuous = continuous
        self._rotation_jog = self._is_rotation_jog(req)
        self._jogged_joints = []
        self._jog_name = name

    def _jog_offset_check_pose_reachable(self, req):
        ros_poses, success, is_current = self._prepare_pose(
            partial(self._offset_modify_pose, req=req), req.frame_name
        )
        if success:
            success = self._ik.pose_has_solution(ros_poses[-1], req.frame_name)
        return CheckPoseResponse(success=success, is_current=is_current)

    def _jog_absolute_check_pose_reachable(self, req):
        ros_poses, success, is_current = self._prepare_pose(
            partial(self._absolute_modify_pose, req=req), req.frame_name
        )
        if success:
            success = self._ik.pose_has_solution(ros_poses[-1], req.frame_name)
        return CheckPoseResponse(success=success, is_current=is_current)

    def _set_joints(self, req, modify_joints, continuous, jog=True):
        joint_state = self._joints_to_pose.get_current_joint_state()
        names = joint_state.name
        values = list(joint_state.position)
        tolerance = self._moveit.goal_joint_tolerance
        jv = {name: req.values[i] for i, name in enumerate(req.joint_names)}
        old_values = values[:]
        modify_joints(values, names, jv)
        is_current = self._moveit.compare_joints(
            old_values, values, tolerance=tolerance
        )
        self._new_target()
        self._set_failed(False)
        self._set_completed(False)
        self._set_status(JogStatus.OK)
        self._continuous = continuous
        self._targets = [values]
        self._target_joint_names = list(names)
        # joints the jog moves, to tell the user when one stops at its limit
        self._jogged_joints = (
            [n for n, v in jv.items() if v != 0.0 and n in self._free_joints]
            if jog
            else []
        )
        self._jog_name = 'Jog'
        return SetJointsResponse(success=True, is_current=is_current)

    def _jog_offset_set_joints(self, req):
        def modify_joints(values, names, jv):
            for i, name in enumerate(names):
                values[i] += jv.get(name, 0.0)
                if name in self._joint_limits:  # clamp to joint limits
                    values[i] = min(
                        self._joint_limits[name].maximum,
                        max(self._joint_limits[name].minimum, values[i]),
                    )

        return self._set_joints(req, modify_joints, False)

    def _jog_absolute_set_joints(self, req):
        def modify_joints(values, names, jv):
            for i, name in enumerate(names):
                values[i] = jv.get(name, values[i])

        return self._set_joints(req, modify_joints, False, jog=False)

    def _jog_continuous_set_joints(self, req):
        def modify_joints(values, names, jv):
            for i, name in enumerate(names):
                if name not in self._joint_limits:
                    continue
                value = jv.get(name, 0.0)
                if value <= -1.0:
                    values[i] = self._joint_limits[name].minimum
                elif value >= 1.0:
                    values[i] = self._joint_limits[name].maximum

        return self._set_joints(req, modify_joints, True)

    def _set_active(self, value):
        self._active = value
        self._active_pub.publish(Bool(data=value))
        rospy.logdebug(f'Set active {value}')

    def _set_failed(self, value):
        self._failed = value
        self._failed_pub.publish(Bool(data=value))
        rospy.logdebug(f'Set failed {value}')

    def _set_completed(self, value):
        self._completed = value
        self._completed_pub.publish(Bool(data=value))
        rospy.logdebug(f'Set completed {value}')

    def _set_status(self, status, message='', warn=True):
        """Tell the UI why a jog was refused or stopped early (LED + text)"""
        if (status, message) == (self._status, self._status_message):
            return
        self._status = status
        self._status_message = message
        self._status_message_pub.publish(String(data=message))
        self._status_pub.publish(Int8(data=status))
        if message:
            (rospy.logwarn if warn else rospy.loginfo)(message)

    @staticmethod
    def _joint_label(name):
        return name.replace('joint_', 'J')

    def _joints_at_limit(self, joints, names):
        """names of the joints in `names` at (or past) a joint limit"""
        at_limit = []
        for name in names:
            limit = self._free_joints.get(name)
            if limit is None or name not in joints:
                continue
            value = joints[name]
            if (
                value <= limit.minimum + self.JOINT_LIMIT_MARGIN
                or value >= limit.maximum - self.JOINT_LIMIT_MARGIN
            ):
                at_limit.append(name)
        return at_limit

    def _joint_jog_speed_fraction(self, values):
        """the jog speed cap of the moving joints as a fraction of their
        velocity limits (the lowest, if several joints move)"""
        if not self._target_joint_names:
            return 1.0
        current = self._current_joints()
        fraction = 1.0
        for name, value in zip(self._target_joint_names, values):
            cap = self.JOG_MAX_JOINT_VELOCITY.get(name)
            if cap is None or abs(value - current.get(name, value)) < 1e-9:
                continue
            limit = rospy.get_param(
                f'/robot_description_planning/joint_limits/{name}/max_velocity',
                None,
            )
            if limit:
                fraction = min(fraction, cap / limit)
        return fraction

    def _current_joints(self):
        state = self._joints_to_pose.get_current_joint_state()
        return dict(zip(state.name, state.position))

    def _joints_past_limits_message(self):
        """a message if the robot stands outside a joint limit, else ''"""
        for name, value in self._current_joints().items():
            limit = self._free_joints.get(name)
            if limit is None:
                continue
            if value < limit.minimum - self.JOINT_LIMIT_VIOLATION:
                bound = limit.minimum
            elif value > limit.maximum + self.JOINT_LIMIT_VIOLATION:
                bound = limit.maximum
            else:
                continue
            return (
                f'{self._jog_name} blocked: {self._joint_label(name)} is past'
                f' its joint limit ({self._joint_values(value, bound)}).'
                f' Move it back with an MDI movej.'
            )
        return ''

    @staticmethod
    def _pose_distance(a, b):
        """(position distance in m, rotation angle in rad) between poses"""
        pa, pb = a.position, b.position
        distance = sqrt(
            (pa.x - pb.x) ** 2 + (pa.y - pb.y) ** 2 + (pa.z - pb.z) ** 2
        )
        qa, qb = a.orientation, b.orientation
        dot = abs(qa.x * qb.x + qa.y * qb.y + qa.z * qb.z + qa.w * qb.w)
        return distance, 2.0 * acos(min(1.0, dot))

    def _probe_pose(self, pose, target):
        """a pose a small step from `pose` toward `target`"""
        distance, angle = self._pose_distance(pose, target)
        fraction = 1.0
        if distance > 0.0:
            fraction = min(fraction, self.REACH_PROBE_DISTANCE / distance)
        if angle > 0.0:
            fraction = min(fraction, self.REACH_PROBE_ANGLE / angle)
        probe = deepcopy(pose)
        for axis in 'xyz':
            start = getattr(pose.position, axis)
            end = getattr(target.position, axis)
            setattr(probe.position, axis, start + fraction * (end - start))
        q0, q1 = (
            [p.orientation.x, p.orientation.y, p.orientation.z, p.orientation.w]
            for p in (pose, target)
        )
        o = probe.orientation
        o.x, o.y, o.z, o.w = quaternion_slerp(q0, q1, fraction)
        return probe

    def _next_pose_target(self, pose):
        """the pose target the jog was heading to when it stopped at `pose`"""
        # rotation jogs go through intermediate targets; past the first one
        # the last target is less than half a turn away
        _, angle = self._pose_distance(pose, self._targets[-1])
        if len(self._targets) > 1 and angle > 0.9 * pi:
            return self._targets[0]
        return self._targets[-1]

    @staticmethod
    def _joint_values(value, limit):
        """'-152.1 deg, limit -153.0 deg' (value, limit in rad)"""
        return f'{degrees(value):.1f} deg, limit {degrees(limit):.1f} deg'

    def _at_limit_text(self, joints, names):
        """'J3 at its joint limit (-152.1 deg, limit -153.0 deg)'"""
        texts = []
        for name in names:
            limit = self._free_joints[name]
            value = joints[name]
            bound = (
                limit.minimum
                if abs(value - limit.minimum) < abs(value - limit.maximum)
                else limit.maximum
            )
            texts.append(
                f'{self._joint_label(name)} at its joint limit'
                f' ({self._joint_values(value, bound)})'
            )
        return ', '.join(texts)

    def _singularity_text(self, joints):
        """a description of the singularity the arm is at, or None"""
        chain = robot_chain()
        q = [joints[n] for n in chain.joint_names]
        which = singularity_at(chain, q)
        if which == 'wrist':
            return f'the wrist singularity (J5 at {degrees(q[4]):.1f} deg)'
        if which == 'elbow':
            return 'the elbow singularity (arm fully stretched)'
        if which == 'shoulder':
            return 'the shoulder singularity (wrist above the J1 axis)'
        return None

    def _cartesian_stop_reason(self, joints, moved):
        """(status, message) for a Cartesian jog that stopped at `joints`"""
        what = 'stopped' if moved else 'blocked'
        jog = self._jog_name
        at_limit = self._joints_at_limit(joints, list(self._free_joints))
        if at_limit:
            labels = ', '.join(self._joint_label(n) for n in at_limit)
            return (
                JogStatus.JOINT_LIMIT,
                f'{jog} {what}: {self._at_limit_text(joints, at_limit)}.'
                f' Use joint jog to move {labels} away.',
            )
        pose = self._joints_to_pose.get_pose_from_joint_values(
            [joints[n] for n in list(self._free_joints)]
        )
        target = self._next_pose_target(pose)
        if not self._ik.pose_has_solution(self._probe_pose(pose, target)):
            return (
                JogStatus.OUT_OF_REACH,
                f'{jog} {what}: out of reach in this direction.'
                f' Jog another way or use joint jog.',
            )
        # claim a singularity only where the arm is at one; the planner
        # does not say why it cut the jog short
        singularity = self._safe_reason(self._singularity_text, joints)
        if singularity:
            return (
                JogStatus.SINGULARITY,
                f'{jog} {what} near {singularity}.'
                f' Use joint jog to move away from it.',
            )
        return (
            JogStatus.OK,
            f'{jog} {what}: no motion plan goes further this way.'
            f' Jog another way or use joint jog.',
        )

    def _joint_stop_reason(self, joints):
        at_limit = self._joints_at_limit(joints, self._jogged_joints)
        if not at_limit:
            return None
        # reaching a limit with a joint jog is expected: log it as info
        return (
            JogStatus.JOINT_LIMIT,
            f'Jog stopped: {self._at_limit_text(joints, at_limit)}.',
            False,
        )

    def _plan_stop_reason(self, plan):
        """(status, message[, warn]) if the planned jog stops short of
        its target because of a limit, else None"""
        trajectory = plan.joint_trajectory
        joints = dict(
            zip(trajectory.joint_names, trajectory.points[-1].positions)
        )
        if not isinstance(self._targets[-1], Pose):
            return self._joint_stop_reason(joints)
        if not self._continuous:
            return None  # step jogs reach their target or fail to plan
        pose = self._joints_to_pose.get_pose_from_joint_values(
            [joints[n] for n in list(self._free_joints)]
        )
        distance, angle = self._pose_distance(pose, self._targets[-1])
        if (
            distance < self.TARGET_POSITION_TOLERANCE
            and angle < self.TARGET_ORIENTATION_TOLERANCE
        ):
            return None
        start = dict(
            zip(trajectory.joint_names, trajectory.points[0].positions)
        )
        moved = any(
            abs(joints[n] - start[n]) > self._moveit.goal_joint_tolerance
            for n in self._free_joints
        )
        return self._cartesian_stop_reason(joints, moved)

    def _start_refusal_reason(self):
        """(status, message) if the jog cannot be planned, else None"""
        # the planner rejects any start state outside the joint limits
        message = self._joints_past_limits_message()
        if message:
            return JogStatus.JOINT_LIMIT, message
        if self._target_out_of_reach():
            return self._out_of_reach_refusal()
        return None

    def _out_of_reach_refusal(self):
        return (
            JogStatus.OUT_OF_REACH,
            f'{self._jog_name} refused: the target is out of reach.'
            f' Use a smaller step or jog in another direction.',
        )

    def _target_out_of_reach(self):
        # continuous jogs aim far ahead and stop where the robot can't go on
        return (
            not self._continuous
            and isinstance(self._targets[-1], Pose)
            and not self._ik.pose_has_solution(self._targets[-1])
        )

    def _refusal_reason(self, error_message):
        """(status, message) for a jog no planner could plan"""
        joints = self._current_joints()
        if isinstance(self._targets[-1], Pose):
            if self._target_out_of_reach():
                return self._out_of_reach_refusal()
            return self._cartesian_stop_reason(joints, moved=False)
        reason = self._joint_stop_reason(joints)
        if reason:
            return reason
        return (
            JogStatus.OK,
            f'{self._jog_name} refused: no motion plan found'
            f' ({error_message}).',
        )

    def _safe_reason(self, get_reason, *args):
        """a stop reason; never let the diagnosis break jogging"""
        try:
            return get_reason(*args)
        except Exception as e:  # noqa: B902 service and lookup errors
            rospy.logdebug(f'Could not find why the jog stopped: {e}')
            return None

    def _start_stop_timer(self):
        self._stop_stop_timer()
        self._stop_timer = Timer(
            self.STOP_TIMER_INTERVAL_MS / 1000.0,
            self._on_stop_timer_tick,
        )

    def _stop_stop_timer(self):
        if self._stop_timer:
            self._stop_timer.cancel()
            self._stop_timer = None

    def _start_timeout_timer(self):
        self._stop_timeout_timer()
        self._timeout_timer = Timer(
            self.TIMEOUT_INTERVAL_MS / 1000.0,
            self._on_timeout_timer_tick,
        )

    def _stop_timeout_timer(self):
        if self._timeout_timer:
            self._timeout_timer.cancel()
            self._timeout_timer = None

    def _on_execution_active_changed(self, active):
        if active or not self._active:
            return

        if self._moveit.execution_status == GoalStatus.SUCCEEDED:
            if self._stop_reason:
                self._set_status(*self._stop_reason)
            self._set_active(False)
            self._set_completed(True)
            rospy.loginfo("move completed")
        else:
            self._set_active(False)
            if not self._stop_waiting:
                self._set_failed(True)
                rospy.loginfo("error executing move")
            else:
                rospy.loginfo("move aborted")
            self._stop_waiting = False

    def _on_planning_active_changed(self, active):
        if active or not self._active:
            return

        # ignore planning time returned by result because it's bogus
        # in case of error
        planning_time = time.time() - self._planning_start_time
        self._total_planning_time += planning_time

        with self._stop_waiting_lock:  # makes sure stop is not
            if self._stop_waiting:
                self._abort_planning()
                return
            _success, plan, _, error_details = self._moveit.planning_result
            planned = self._moveit.planning_status == GoalStatus.SUCCEEDED
            request, target = self._request_id, self._target_id
            if not planned and self._plan_next():
                return

        if planned:
            rospy.loginfo(f"planning succeeded in {self._total_planning_time}s")
            # the diagnosis calls services: run it without the lock, so a
            # release is seen at once, and check for one before moving
            stop_reason = self._safe_reason(self._plan_stop_reason, plan)
            with self._stop_waiting_lock:
                if self._stop_waiting or request != self._request_id:
                    self._abort_planning()
                    return
                self._stop_reason = stop_reason
                self._moveit.execute(plan, wait=False)
            return

        rospy.logdebug(
            f"Could not find planning solution,"
            f" tried {self._total_planning_time:.3f}s,"
            f"{error_details.error_message}"
        )
        reason = self._safe_reason(
            self._refusal_reason, error_details.error_message
        )
        with self._stop_waiting_lock:
            self._stop_waiting = False
            self._set_active(False)
            if target != self._target_id:
                return  # the reason is for a jog the user no longer asks for
            self._set_status(
                *(
                    reason
                    or (
                        JogStatus.OK,
                        f'{self._jog_name} refused: no motion plan found.',
                    )
                )
            )
            self._set_failed(True)

    def _abort_planning(self):
        """the jog was released (or replaced) before its plan could run"""
        self._set_active(False)
        self._stop_waiting = False
        rospy.loginfo("aborted planning")
        # unless the user already pressed again
        if (
            self._total_planning_time > self.SLOW_PLANNING_S
            and not self._start_waiting
        ):
            self._set_status(
                JogStatus.OK,
                f'{self._jog_name} released while still planning'
                f' ({self._total_planning_time:.1f} s).'
                f' Hold it until the robot moves.',
            )
