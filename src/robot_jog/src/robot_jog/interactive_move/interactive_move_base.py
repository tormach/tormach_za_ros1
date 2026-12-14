class JogStatus:
    """Why the last jog was refused or stopped before its target.

    The values match the jog warning codes the UI shows on its LEDs.
    """

    OK = 0
    SINGULARITY = 2
    JOINT_LIMIT = 5
    OUT_OF_REACH = 6


class InteractiveMoveBase:
    JOG_OFFSET_SET_POSE_SERVICE = 'jog/offset/set_pose'
    JOG_OFFSET_SET_JOINTS_SERVICE = 'jog/offset/set_joints'
    JOG_OFFSET_CHECK_POSE_REACHABLE_SERVICE = 'jog/offset/check_pose_reachable'
    JOG_ABSOLUTE_SET_POSE_SERVICE = 'jog/absolute/set_pose'
    JOG_ABSOLUTE_SET_JOINTS_SERVICE = 'jog/absolute/set_joints'
    JOG_ABSOLUTE_CHECK_POSE_REACHABLE_SERVICE = (
        'jog/absolute/check_pose_reachable'
    )
    JOG_CONTINUOUS_SET_POSE_SERVICE = 'jog/continuous/set_pose'
    JOG_CONTINUOUS_SET_JOINTS_SERVICE = 'jog/continuous/set_joints'
    EXECUTE_TRAJECTORY_FEEDBACK_TOPIC = 'execute_trajectory/feedback'
    JOG_EXECUTE_TOPIC = 'jog/execute'
    JOG_ACTIVE_TOPIC = 'jog/active'
    JOG_FAILED_TOPIC = 'jog/failed'
    JOG_COMPLETED_TOPIC = 'jog/completed'
    JOG_STATUS_TOPIC = 'jog/status'
    JOG_STATUS_MESSAGE_TOPIC = 'jog/status_message'
    PLANNING_FRAME_TOPIC = 'user_frames/active_frame'
    TOOL_FRAME_TOPIC = 'tool_frames/active_frame'
    JOGRATE_PARAM = 'user_config/jograte'
    MAXVEL_SCALE_PARAM = 'user_config/maximum_velocity_scale'
