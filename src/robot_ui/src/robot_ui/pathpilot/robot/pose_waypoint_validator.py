import math

import rospy
from cartesian_state_msgs.srv import GetPose, GetPoseRequest
from PySide6.QtCore import Property, Signal, Slot
from PySide6.QtQml import QPyQmlParserStatus, QmlElement

from movej_ik_server.movej_ik_server_handler import MovejIkServerHandler
from movej_ik_server.arm_configs import ArmConfigType
from movej_ik_server_msgs.msg import ArmConfigs, IKSolverError, IKSolverWarning
from sensor_msgs.msg import JointState

from .pose_conversions import pose_list_to_kdl_frame, kdl_frame_to_ros_pose


QML_IMPORT_NAME = 'pathpilot.robot.validator'
QML_IMPORT_MAJOR_VERSION = 1
QML_IMPORT_MINOR_VERSION = 0


@QmlElement
class PoseWaypointValidator(QPyQmlParserStatus):
    validChanged = Signal()
    armConfigChanged = Signal()
    revCountChanged = Signal()

    def __init__(self):
        super().__init__()
        self._valid = True
        self._movej_ik_server_handler = MovejIkServerHandler()
        self._get_pose = None

    def classBegin(self):
        # This method will be called when QML starts creating an object of this class
        pass

    def componentComplete(self):
        # This method will be called when QML finishes creating an object of this class
        pass

    @Property(bool, notify=validChanged)
    def valid(self):
        return self._valid

    @Property(str, notify=armConfigChanged)
    def armConfig(self):
        return self._arm_config

    @Property(int, notify=revCountChanged)
    def revCount(self):
        return self._rev_count

    @Slot()
    def updateValid(self):
        (
            response,
            success,
        ) = self._movej_ik_server_handler.get_arm_config_service_call()
        print(
            f"Inside updateValid [PYTHON]: valid? {response.is_arm_config_valid} arm_config: {response.arm_config}, rev_count: {response.rev_count}"
        )

        if (
            IKSolverWarning.REQUESTED_CONFIG_NEAR_SINGULARITY
            in response.warning_codes
        ):
            self._valid = False
        else:
            self._valid = True

        # self._valid = response.is_arm_config_valid
        self._arm_config = str(ArmConfigType(response.arm_config))
        self._rev_count = response.rev_count
        self.validChanged.emit()
        self.armConfigChanged.emit()
        self.revCountChanged.emit()

    # the FK of the IK solution must be this close to the pose asked for; the IK server can
    # answer with success and joints that do not reach the pose
    REACH_POSITION_TOLERANCE_M = 5e-3
    REACH_ORIENTATION_TOLERANCE_RAD = 0.01

    @Slot(list, list, list, 'QVariant', 'QVariant', result=str)
    def checkPoseReachable(
        self, target, frame_pose, tool_pose, arm_config, rev_count
    ):
        """Check whether the robot can reach a pose waypoint, as movej() would solve it.

        target is the waypoint pose in the user frame whose world pose is frame_pose; tool_pose
        is the active tool frame on the flange; all in m and rad. arm_config and rev_count are
        the waypoint's own constraints, or None. Returns '' when the pose is reachable or the
        check is not available, else a short reason."""
        flange_pose = kdl_frame_to_ros_pose(
            pose_list_to_kdl_frame(frame_pose)
            * pose_list_to_kdl_frame(target)
            * pose_list_to_kdl_frame(tool_pose).Inverse()
        )
        try:
            response = (
                self._movej_ik_server_handler.movej_closest_ik_service_client(
                    flange_pose,
                    (
                        ArmConfigs.ANY_ARM_CONFIG
                        if arm_config is None
                        else int(arm_config)
                    ),
                    (
                        ArmConfigs.ANY_REV_COUNT
                        if rev_count is None
                        else int(rev_count)
                    ),
                )
            )
        except (rospy.ServiceException, rospy.ROSException) as e:
            rospy.logdebug(f'Waypoint reach check skipped: {e}')
            return ''
        if not response.success or response.error_codes:
            return self._unreachable_reason(response.error_codes)
        if not self._solution_reaches(response.joint_values, flange_pose):
            return self._unreachable_reason([])
        return ''

    def _solution_reaches(self, joints, pose):
        if len(joints) != 6:
            return False
        try:
            if self._get_pose is None:
                self._get_pose = rospy.ServiceProxy(
                    'joints_to_pose/get_pose', GetPose
                )
            response = self._get_pose(
                GetPoseRequest(
                    joint_state=JointState(position=list(joints)),
                    tool_frame_id=rospy.get_param(
                        'moveit/tool_reference_frame', 'tool0'
                    ),
                    base_frame_id=rospy.get_param(
                        'moveit/pose_reference_frame', 'world'
                    ),
                )
            )
        except (rospy.ServiceException, rospy.ROSException) as e:
            rospy.logdebug(f'Waypoint reach check without FK: {e}')
            return True
        got, want = response.pose, pose
        distance = math.dist(
            (got.position.x, got.position.y, got.position.z),
            (want.position.x, want.position.y, want.position.z),
        )
        a, b = got.orientation, want.orientation
        dot = min(1.0, abs(a.x * b.x + a.y * b.y + a.z * b.z + a.w * b.w))
        return (
            distance <= self.REACH_POSITION_TOLERANCE_M
            and 2 * math.acos(dot) <= self.REACH_ORIENTATION_TOLERANCE_RAD
        )

    def _unreachable_reason(self, error_codes):
        reasons = {
            IKSolverError.NO_ANALYTICAL_SOLUTION: self.tr(
                "it is outside the robot's reach"
            ),
            IKSolverError.SOLUTION_OUTSIDE_JOINT_LIMITS: self.tr(
                "it needs joint positions outside the joint limits"
            ),
            IKSolverError.INVALID_CONFIG_CANDIDATES: self.tr(
                "it cannot be reached with the waypoint's arm configuration"
            ),
            IKSolverError.UNREACHABLE_REV_COUNT: self.tr(
                "it cannot be reached with the waypoint's revolution count"
            ),
            IKSolverError.WRIST_NEAR_SINGULARITY: self.tr(
                "the wrist is too close to a singularity there"
            ),
            IKSolverError.ELBOW_NEAR_SINGULARITY: self.tr(
                "the elbow is too close to a singularity there"
            ),
        }
        for code in error_codes:
            if code in reasons:
                return reasons[code]
        return self.tr("no joint solution was found for it")
