"""Frame snapshots used by the live preview must match program semantics."""

import importlib.machinery
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import pytest

pytest.importorskip('rospy')
from geometry_msgs.msg import Pose as RosPose, TransformStamped  # noqa: E402
from moveit_msgs.msg import Constraints, MoveItErrorCodes  # noqa: E402

from robot_toolpath.program import ProgramMove, ProgramTarget  # noqa: E402
from robot_toolpath.history import TraceHistory  # noqa: E402
from robot_command_msgs.msg import InterpreterState  # noqa: E402


script = Path(__file__).parents[2] / 'scripts' / 'toolpath_preview_node'
module = importlib.machinery.SourceFileLoader(
    'toolpath_preview_node_frames_test', str(script)
).load_module()


def test_static_program_frames_transform_pose_without_live_frame_writes():
    target = ProgramTarget('pose', (0.3, 0, 0, 0, 0, 0))
    move = ProgramMove(
        'movel',
        target,
        1,
        1,
        user_frame='table',
        tool_frame='tcp',
        user_frame_pose=ProgramTarget('pose', (0.1, 0, 0, 0, 0, 0)),
        tool_frame_pose=ProgramTarget('pose', (0.01, 0, 0, 0, 0, 0)),
    )
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._user_frames = object()
    node._tool_frames = object()

    pose = node._transform_pose_target(target, move)

    assert pose.position.x == pytest.approx(0.39)


def test_existing_frame_is_resolved_without_selecting_it_live():
    target = ProgramTarget('pose', (0.3, 0, 0, 0, 0, 0))
    move = ProgramMove('movel', target, 1, 1, user_frame='table')
    transform = TransformStamped()
    transform.transform.translation.x = 0.1
    transform.transform.rotation.w = 1.0
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._user_frames = SimpleNamespace(get_transform=lambda name: transform)

    pose = node._user_pose(target, move)

    assert pose.x == pytest.approx(0.4)


def test_static_tool_frame_offsets_sampled_tcp():
    target = ProgramTarget('joints', (0, 0, 0, 0, 0, 0))
    move = ProgramMove(
        'movej',
        target,
        1,
        1,
        tool_frame='tcp',
        tool_frame_pose=ProgramTarget('pose', (0.01, 0, 0, 0, 0, 0)),
    )
    pose = RosPose()
    pose.orientation.w = 1.0
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._tool_frames = object()
    node.world_frame = 'world'
    node.tool_link = 'tool0'
    node.joint_names = [f'joint_{i}' for i in range(6)]
    node._fk = lambda request: SimpleNamespace(success=True, pose=pose)

    xyz = node._tcp_xyz([f'joint_{i}' for i in range(6)], target.values, move)

    assert xyz == pytest.approx((0.01, 0, 0))


def test_joint_target_for_arc_is_converted_with_fk():
    target = ProgramTarget('joints', (0, 0, 0, 0, 0, 0))
    move = ProgramMove('movec', target, 1, 1)
    pose = RosPose()
    pose.position.x = 0.4
    pose.orientation.w = 1.0
    requests = []
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node.joint_names = [f'joint_{i}' for i in range(6)]
    node.world_frame = 'world'
    node.tool_link = 'tool0'
    node._fk = lambda request: (
        requests.append(request) or SimpleNamespace(success=True, pose=pose)
    )

    assert node._target_pose(target, move) is pose
    assert requests[0].joint_state.position == list(target.values)


def test_program_trace_records_without_a_preview_entry_target():
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._lock = Lock()
    node._trace_lock = Lock()
    node._state = InterpreterState.STATE_RUNNING
    node._context = InterpreterState.CONTEXT_PROGRAM
    node._jog_active = False
    node._trace_mode = None
    node._progress_armed = False
    node._entry_target_xyz = None
    node._progress = TraceHistory(minimum_distance_m=0.001)
    node._dirty_traces = set()

    for x in (0.1, 0.11):
        pose = RosPose()
        pose.position.x = x
        node._on_pose(SimpleNamespace(pose=pose))

    assert node._progress.snapshot() == [[(0.1, 0.0, 0.0), (0.11, 0.0, 0.0)]]


def test_named_motion_targets_have_waypoint_markers():
    target = ProgramTarget('pose', (0.1, 0.2, 0.3, 0, 0, 0))
    moves = [
        ProgramMove('movel', target, 1, 1, target_name='corner'),
        ProgramMove('movel', target, 2, 2, target_name='corner'),
    ]
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node.world_frame = 'world'
    node._target_xyz = lambda target, move: target.values[:3]

    markers = node._waypoint_markers(moves)

    assert len(markers) == 2
    assert markers[0].pose.position.x == pytest.approx(0.1)
    assert markers[1].text == 'corner'


def test_waypoint_name_visited_in_two_frames_has_two_markers():
    target = ProgramTarget('pose', (0.1, 0, 0, 0, 0, 0))
    moves = [
        ProgramMove(
            'movel', target, 1, 1, target_name='corner', user_frame='frame_a'
        ),
        ProgramMove(
            'movel', target, 2, 1, target_name='corner', user_frame='frame_b'
        ),
    ]
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node.world_frame = 'world'
    node._target_xyz = lambda target, move: (
        0.1 if move.user_frame == 'frame_a' else 0.2,
        0,
        0,
    )

    markers = node._waypoint_markers(moves)

    assert len(markers) == 4
    assert [marker.pose.position.x for marker in markers[::2]] == [0.1, 0.2]


@pytest.mark.parametrize(
    'strict, expected_scales',
    [
        (False, [1.0, 0.1]),
        (True, [1.0]),
    ],
)
def test_cartesian_preview_retries_only_non_strict_planning_failures(
    strict, expected_scales
):
    move = ProgramMove(
        'movel',
        ProgramTarget('pose', (0, 0, 0, 0, 0, 0)),
        1,
        1,
        parameters={'strict_limits': strict},
    )
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node.group_name = 'manipulator'
    node.planning_time = 5.0
    node._transform_pose_target = lambda target, move: RosPose()
    node._pose_constraints = lambda pose: Constraints()
    scales = []

    def plan(request):
        scales.append(request.motion_plan_request.max_velocity_scaling_factor)
        code = (
            MoveItErrorCodes.SUCCESS
            if len(scales) == 2
            else MoveItErrorCodes.PLANNING_FAILED
        )
        return SimpleNamespace(
            motion_plan_response=SimpleNamespace(
                error_code=SimpleNamespace(val=code), trajectory='planned'
            )
        )

    node._plan = plan
    if strict:
        with pytest.raises(ValueError, match='planning failed'):
            node._plan_move(move, object())
    else:
        assert node._plan_move(move, object()) == 'planned'
    assert scales == expected_scales


def test_frame_change_during_run_keeps_markers_until_stop():
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._lock = Lock()
    node._trace_lock = Lock()
    node._loaded_filename = 'triangle.py'
    node._state = InterpreterState.STATE_RUNNING
    node._context = InterpreterState.CONTEXT_PROGRAM
    node._revision = 1
    node._preview_ready = True
    node._pending = None
    node._frame_timer = None
    node._state_dependent_start = False
    node._trace_mode = None
    node._progress_armed = False
    cleared = []
    started = []
    node._publish_clear = lambda: cleared.append(True)
    node._start = lambda filename, revision: started.append(filename)

    node._on_frame_changed()
    assert not cleared
    assert node._pending == 'triangle.py'
    node._on_state(
        SimpleNamespace(
            state=InterpreterState.STATE_STOPPED,
            context=InterpreterState.CONTEXT_UNDEFINED,
        )
    )
    assert started == ['triangle.py']


def test_latched_nonzero_position_loads_and_caches_program_source(tmp_path):
    program_file = tmp_path / 'program.py'
    program_file.write_text('def main():\n    pass\n')
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._lock = Lock()
    node._state = InterpreterState.STATE_STOPPED
    node._frame_timer = None
    node._last_signature = None
    node._loaded_filename = None
    node._revision = 0
    node._publish_clear = lambda: None
    node._clear_progress = lambda: None
    node._start = lambda filename, revision: None
    message = SimpleNamespace(filename=str(program_file), line_number=17)

    node._on_position(message)
    assert node._loaded_source == 'def main():\n    pass\n'
    program_file.write_text('def main():\n    exit()\n')
    node._on_position(message)
    assert node._loaded_source == 'def main():\n    pass\n'


def test_mdi_position_keeps_preview_without_warning(monkeypatch):
    warnings = []
    monkeypatch.setattr(module.rospy, 'logwarn', lambda *a: warnings.append(a))
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._lock = Lock()
    node._loaded_filename = 'program.py'
    node._revision = 3

    node._on_position(
        SimpleNamespace(filename=module.MDI_FILENAME, line_number=1)
    )

    assert warnings == []
    assert node._loaded_filename == 'program.py'
    assert node._revision == 3


def test_empty_program_clears_preview_without_notice(monkeypatch):
    monkeypatch.setattr(
        module.rospy, 'get_param', lambda name, default: default
    )
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._lock = Lock()
    node._trace_lock = Lock()
    node._revision = 1
    node._state = InterpreterState.STATE_STOPPED
    node._loaded_source = 'def main():\n    pass\n'
    node._user_frames = SimpleNamespace(active_frame='')
    node._tool_frames = SimpleNamespace(active_frame='')
    node._entry_target_xyz = (1, 2, 3)
    node._check_cancelled = lambda revision: None
    node._publish_clear = lambda: None
    notices = []
    node._notice = SimpleNamespace(
        publish=lambda message: notices.append(message.data)
    )

    node._generate('program.py', 1)

    assert node._entry_target_xyz is None
    assert notices == []
    assert node._preview_ready


def test_unsupported_program_notice_names_the_line_and_logs_debug(
    monkeypatch,
):
    monkeypatch.setattr(
        module.rospy, 'get_param', lambda name, default: default
    )
    logged = []
    monkeypatch.setattr(
        module.rospy, 'logdebug', lambda *args: logged.append('debug')
    )
    monkeypatch.setattr(
        module.rospy, 'logwarn', lambda *args: logged.append('warn')
    )
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._lock = Lock()
    node._trace_lock = Lock()
    node._revision = 1
    node._state = InterpreterState.STATE_STOPPED
    node._loaded_source = (
        'def main():\n'
        '    name = get_param("frame")\n'
        '    movel(p[0, 0, 0, 0, 0, 0, name])\n'
    )
    node._user_frames = SimpleNamespace(active_frame='')
    node._tool_frames = SimpleNamespace(active_frame='')
    node._entry_target_xyz = None
    node._preview_ready = False
    node._check_cancelled = lambda revision: None
    node._publish_clear = lambda: None
    notices = []
    node._notice = SimpleNamespace(
        publish=lambda message: notices.append(message.data)
    )

    node._generate('program.py', 1)

    assert notices == [
        'Preview not available: line 2: '
        'this value is only known while the program runs'
    ]
    assert logged == ['debug']
    assert node._preview_ready
