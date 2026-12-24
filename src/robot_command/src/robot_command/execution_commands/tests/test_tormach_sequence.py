"""Sequences (path blending) with the tormach_planner switch: which items movel/movec/movej collect and
which planner _plan_sequence calls. ROS is mocked; no master, no robot."""

import math
import types

import pytest

PyKDL = pytest.importorskip('PyKDL')
from geometry_msgs.msg import TransformStamped  # noqa: E402

from robot_command.execution_commands import move_commands as mc  # noqa: E402
from robot_command.execution_commands.move_commands import (  # noqa: E402
    TormachSequenceItem,
)
from robot_command.execution_commands.movec import MoveC  # noqa: E402
from robot_command.execution_commands.movej import MoveJ  # noqa: E402
from robot_command.execution_commands.movel import MoveL  # noqa: E402
from robot_command.rpl import Joints, Pose  # noqa: E402
from robot_command.tormach_planner import ros_glue  # noqa: E402
from robot_command.tormach_planner.seq import SeqItem  # noqa: E402

kdl = PyKDL
FEEDRATE = 0.8
BLEND_M = 0.02
TOOL = kdl.Frame(
    kdl.Rotation.RPY(0, math.radians(30), 0), kdl.Vector(0.05, 0, 0.2)
)


class FakeMoveIt:
    LIN_MOVE_PLANNER = {'planner_id': 'LIN'}
    CIRC_MOVE_PLANNER = {'planner_id': 'CIRC'}
    PTP_MOVE_PLANNER = {'planner_id': 'PTP'}
    joint_names = ['joint_%d' % i for i in range(1, 7)]

    def __init__(self):
        self.planning_active = False
        self.planning_result = (True, 'pilz plan', 0.1, None)
        self.sent = None
        self.blend_radius = 0.0

    def create_sequence_item(self, target, interim_target=None, **kw):
        return types.SimpleNamespace(
            target=target,
            interim=interim_target,
            kw=kw,
            duration=kw.get('duration') or 0.0,
            max_velocity_scaling_factor=self.max_velocity_scaling_factor,
        )

    def set_pilz_industrial_motion_planner_parameters(self, **kw):
        pass

    def plan_sequence(self, sequence, wait=True):
        self.sent = list(sequence)
        return self.planning_result

    def movej_pose_to_joints(self, target):
        return [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]


class FakeToolFrames:
    def __init__(self, tool):
        self.tool = tool
        self.active_frame = 'tool' if tool is not None else None

    def get_transform(self, name, inverse=False):
        f = self.tool.Inverse() if inverse else self.tool
        t = TransformStamped()
        (
            t.transform.translation.x,
            t.transform.translation.y,
            t.transform.translation.z,
        ) = f.p
        q = f.M.GetQuaternion()
        r = t.transform.rotation
        r.x, r.y, r.z, r.w = q
        return t


@pytest.fixture
def env(monkeypatch):
    state = dict(param=False, planned=None)
    monkeypatch.setattr(
        mc.rospy,
        'get_param',
        lambda name, default=None: (
            state['param']
            if name == mc.MoveCommand.TORMACH_PLANNER_PARAM
            else default
        ),
    )
    for f in ('loginfo', 'logwarn', 'logdebug'):
        monkeypatch.setattr(mc.rospy, f, lambda *a, **k: None)
    monkeypatch.setattr(
        mc.InterpreterProcess, 'spin_command', staticmethod(lambda: True)
    )

    def fake_plan_sequence(
        items,
        joints_to_pose,
        names,
        tool=None,
        lines=None,
        warned=None,
        on_path_check=None,
        length_text=None,
        on_feed_drop=None,
    ):
        state['planned'] = dict(
            items=items, tool=tool, names=names, lines=lines
        )
        return 'tormach plan'

    monkeypatch.setattr(ros_glue, 'plan_sequence', fake_plan_sequence)
    return state


def _make(cls, tool=None, **attrs):
    cmd = cls.__new__(cls)
    cmd._config = types.SimpleNamespace(
        linear_unit='mm', angular_unit='deg', blend_radius=BLEND_M
    )
    cmd._moveit = attrs.pop('moveit')
    cmd._maxvel = types.SimpleNamespace(feedrate=FEEDRATE)
    cmd._user_frames = types.SimpleNamespace(active_frame=None)
    cmd._tool_frames = FakeToolFrames(tool)
    cmd._move_type_interface = types.SimpleNamespace(
        specify_program_move=lambda v: None
    )
    cmd._joints_to_pose = None
    cmd._probe_mode = 0
    cmd._move_result = None
    cmd._final_velocity_scale = cmd._final_accel_scale = 0.0
    cmd.strict_limits = False
    cmd.executed = []
    cmd._execute_and_wait = cmd.executed.append
    for k, v in attrs.items():
        setattr(cmd, k, v)
    return cmd


def _movel(moveit, target, vs=0.5, acc=0.5, duration=0.0, tool=None):
    return _make(
        MoveL,
        tool,
        moveit=moveit,
        target=target,
        velocity_scale=vs,
        accel_scale=acc,
        duration=duration,
    )


def _run(cmds):
    seq = []
    for c in cmds[:-1]:
        c.execute(seq)
    cmds[-1].execute(seq, last=True)
    return seq, cmds[-1]


P1 = Pose(400, 0, 300, 180, 0, 0)
P2 = Pose(400, 100, 300, 180, 0, 90)
P3 = Pose(300, 100, 250, 180, 0, 90)


def test_switch_off_sequence_unchanged(env):
    """Parameter off: the sequence holds the Pilz requests and they go to move_group as before."""
    m = FakeMoveIt()
    seq, last = _run([_movel(m, P1), _movel(m, P2)])
    assert not any(isinstance(x, TormachSequenceItem) for x in seq)
    assert (
        m.sent == seq
        and [x.kw for x in seq] == [{'planner_id': 'LIN', 'duration': 0.0}] * 2
    )
    assert env['planned'] is None and last.executed == ['pilz plan']


def test_movel_items(env):
    env['param'] = True
    m = FakeMoveIt()
    seq, last = _run(
        [_movel(m, P1, vs=0.25, acc=0.4), _movel(m, P2, vs=0.25, acc=0.4)]
    )
    assert all(isinstance(x, TormachSequenceItem) for x in seq)
    assert m.sent is None and last.executed == ['tormach plan']
    items = env['planned']['items']
    assert [i.kind for i in items] == ['line', 'line']
    for it, p in zip(items, (P1, P2)):
        assert isinstance(it, SeqItem) and it.interim is None
        assert it.vel == pytest.approx(
            FEEDRATE * 0.25
        ) and it.acc == pytest.approx(FEEDRATE * 0.4)
        f = p.to_ros_units('mm', 'deg').to_kdl_frame()
        assert (it.target.p - f.p).Norm() < 1e-12 and kdl.Equal(
            it.target.M, f.M, 1e-12
        )
    # blend radius in m on all but the last item (the last one ends the sequence, as with Pilz)
    assert [i.blend for i in items] == [BLEND_M, 0.0]
    assert seq[0].item.blend == BLEND_M and env['planned']['tool'] is None


def test_movel_items_with_tool_are_tcp_poses(env):
    """With a tool frame the target arrives as a tool0 pose; the item holds the programmed TCP pose."""
    env['param'] = True
    m = FakeMoveIt()
    _run([_movel(m, P1, tool=TOOL), _movel(m, P2, tool=TOOL)])
    items, tool = env['planned']['items'], env['planned']['tool']
    assert kdl.Equal(tool, TOOL, 1e-9)
    for it, p in zip(items, (P1, P2)):
        f = p.to_ros_units('mm', 'deg').to_kdl_frame()
        assert (it.target.p - f.p).Norm() < 1e-9 and kdl.Equal(
            it.target.M, f.M, 1e-9
        )


def test_movec_item(env):
    env['param'] = True
    m = FakeMoveIt()
    c = _make(
        MoveC,
        TOOL,
        moveit=m,
        interim=P2,
        target=P3,
        velocity_scale=0.3,
        accel_scale=0.5,
        duration=0.0,
    )
    _run([_movel(m, P1, vs=0.3, tool=TOOL), c])
    items = env['planned']['items']
    assert [i.kind for i in items] == ['line', 'circ']
    f_int = P2.to_ros_units('mm', 'deg').to_kdl_frame()
    assert max(abs(a - b) for a, b in zip(items[1].interim, f_int.p)) < 1e-9
    assert items[1].vel == pytest.approx(FEEDRATE * 0.3)


def test_movej_items(env):
    """movej: joint targets in rad, p[] targets solved by movej_pose_to_joints; speed without feedrate,
    acceleration scale 1."""
    env['param'] = True
    m = FakeMoveIt()
    a = _make(
        MoveJ, moveit=m, target=Joints(10, 20, 30, 0, 45, 0), velocity_scale=0.5
    )
    b = _make(MoveJ, moveit=m, target=P1, velocity_scale=0.5)
    _run([a, b])
    items = env['planned']['items']
    assert [i.kind for i in items] == ['joint', 'joint']
    assert items[0].target == pytest.approx(
        [math.radians(x) for x in (10, 20, 30, 0, 45, 0)]
    )
    assert items[1].target == [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    assert items[0].vel == 0.5 and items[0].acc == 1.0


def test_duration_sends_whole_sequence_to_pilz(env):
    env['param'] = True
    m = FakeMoveIt()
    seq, last = _run(
        [_movel(m, P1), _movel(m, P2, duration=2.0), _movel(m, P3)]
    )
    assert isinstance(seq[0], TormachSequenceItem) and not isinstance(
        seq[1], TormachSequenceItem
    )
    assert env['planned'] is None and last.executed == ['pilz plan']
    assert m.sent == [seq[0].request, seq[1], seq[2].request]
    assert m.sent[1].kw['duration'] == 2.0


def test_parameter_off_midway_sends_sequence_to_pilz(env):
    """The parameter read per move: a sequence collected while it was on goes to Pilz as a whole
    if it is off when a later move joins."""
    env['param'] = True
    m = FakeMoveIt()
    a, b = _movel(m, P1), _movel(m, P2)
    seq = []
    a.execute(seq)
    env['param'] = False
    b.execute(seq, last=True)
    assert isinstance(seq[0], TormachSequenceItem) and not isinstance(
        seq[1], TormachSequenceItem
    )
    assert env['planned'] is None and b.executed == ['pilz plan']
    assert m.sent == [seq[0].request, seq[1]]


def test_is_similar_with_pilz_unchanged(env):
    """Pilz: a set_path_blending sequence still ends at speed changes and movel/movej mixes."""
    m = FakeMoveIt()
    a, b, c = (
        _movel(m, P1, vs=0.5),
        _movel(m, P2, vs=0.5),
        _movel(m, P3, vs=0.25),
    )
    j = _make(MoveJ, moveit=m, target=P1, velocity_scale=0.5)
    assert (
        a.is_similar(b)
        and not a.is_similar(c)
        and not j.is_similar(a)
        and not a.is_similar(j)
    )


def test_is_similar_with_tormach_planner(env):
    """tormach_planner on: speed changes and movel/movej mixes stay in a
    set_path_blending sequence; a move with duration= (planned by Pilz) keeps the Pilz rule.
    """
    env['param'] = True
    m = FakeMoveIt()
    a, c = _movel(m, P1, vs=0.5), _movel(m, P3, vs=0.25)
    j = _make(MoveJ, moveit=m, target=P1, velocity_scale=0.5)
    assert a.is_similar(c) and j.is_similar(a) and a.is_similar(j)
    d = _movel(m, P2, vs=0.25, duration=2.0)
    assert not a.is_similar(d) and not d.is_similar(a)


def _real_moveit(ik_result):
    """The real MoveItInterface, without its ROS connections: only the movej IK server is stubbed."""
    from robot_command.interfaces.moveit_interface import MoveItInterface

    m = MoveItInterface.__new__(MoveItInterface)
    m.joint_names = FakeMoveIt.joint_names
    # no robot description or joints_to_pose here: the server's joints are taken as they are
    m._movej_refined = lambda target, joints: joints
    m._movej_ik_fits = lambda joints, target: True
    m.ik_calls = []

    def call_movej_ik_server(target):
        m.ik_calls.append(target)
        return ik_result

    m._movej_handler = types.SimpleNamespace(
        call_movej_ik_server=call_movej_ik_server
    )
    # the FK check of the solution needs the joints_to_pose service; test_moveit_interface covers it
    m._movej_ik_fits = lambda joints, target: True
    return m


def test_single_movej_pose_target_through_moveit_interface(env, monkeypatch):
    """movej(p[...]) with tormach_planner: the joint target comes from MoveItInterface's movej IK."""
    env['param'] = True
    q = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    m = _real_moveit((q, True))
    planned = {}

    def fake_plan(kind, frame, joints_to_pose, names, vs, acc, *a, **kw):
        planned.update(kind=kind, names=names, **kw)
        return 'tormach plan'

    monkeypatch.setattr(ros_glue, 'plan', fake_plan)
    cmd = _make(MoveJ, moveit=m, target=P1, velocity_scale=0.5)
    cmd._config.get_machine_param = lambda name: None
    cmd.execute()
    assert len(m.ik_calls) == 1 and isinstance(m.ik_calls[0], Pose)
    assert planned['kind'] == 'joint' and planned['target_q'] == q
    assert planned['names'] == FakeMoveIt.joint_names
    assert cmd.executed == ['tormach plan']


def test_movej_pose_without_ik_in_a_sequence_names_its_line(env):
    """A movej p[] without an IK solution is found when the sequence (a blended run) is planned,
    at the statement that ends it: the error names the move's own line."""
    env['param'] = True
    m = FakeMoveIt()

    def no_ik(target):
        raise ValueError(
            'Failed to find IK solution for movej() with p[] target'
        )

    m.movej_pose_to_joints = no_ik
    j = _make(MoveJ, moveit=m, target=P1, velocity_scale=0.5, line=10)
    with pytest.raises(
        ValueError, match=r'^line 10 \(movej\): Failed to find IK'
    ):
        _run([_movel(m, P2), j])


def test_movej_pose_to_joints_without_ik_solution_raises():
    m = _real_moveit(([], False))
    with pytest.raises(ValueError, match='IK solution'):
        m.movej_pose_to_joints(P1)


# ------------------------------------------------------------------ ros_glue helpers
def test_item_names_count_from_one():
    items = [
        SeqItem('line', None),
        SeqItem('circ', None),
        SeqItem('joint', None),
    ]
    assert (
        ros_glue._item_names('item 1 (circ): no IK', items)
        == 'move 2 (movec): no IK'
    )
    assert (
        ros_glue._item_names('items 0-1: cannot follow', items)
        == 'moves 1-2: cannot follow'
    )
    # one leading move skipped (already there): seq's item 0 is the sequence's move 2
    assert (
        ros_glue._item_names('item 0: blend turned into a stop', items, 1)
        == 'move 2 (movec): blend turned into a stop'
    )


def test_is_at():
    class Ch:
        def fk(self, q):
            return kdl.Frame(
                kdl.Rotation.RPY(0, 0, q[0]), kdl.Vector(q[1], 0, 0)
            )

    q0 = [0.3, 0.5, 0, 0, 0, 0]
    here = Ch().fk(q0)
    assert ros_glue._is_at(SeqItem('line', here), Ch(), q0)
    assert ros_glue._is_at(
        SeqItem('joint', [0.3, 0.5, 0, 0, 0, 1e-6]), Ch(), q0
    )
    assert not ros_glue._is_at(
        SeqItem('joint', [0.3, 0.5, 0, 0, 0, 1e-3]), Ch(), q0
    )
    assert not ros_glue._is_at(
        SeqItem('line', Ch().fk([0.3, 0.5001, 0])), Ch(), q0
    )
    assert not ros_glue._is_at(SeqItem('circ', here), Ch(), q0)


# ------------------------------------------------------------------ blend= on a move
def test_blend_arg_sets_the_radius_and_lines_go_to_the_planner(env):
    """blend= (m after _check_blend) overrides the set_path_blending radius; None keeps it"""
    env['param'] = True
    m = FakeMoveIt()
    a, b, c = _movel(m, P1), _movel(m, P2), _movel(m, P3)
    a.blend, a.line = 0.005, 10
    b.blend, b.line = None, 11  # not given: set_path_blending radius
    c.blend, c.line = 0.0, 12
    _run([a, b, c])
    assert [i.blend for i in env['planned']['items']] == [0.005, BLEND_M, 0.0]
    assert env['planned']['lines'] == [10, 11, 12]


def test_blend_on_the_last_move_warns_once_per_line(env, monkeypatch):
    """a run that ends at a statement that is not a move: the last blend becomes a stop, warned
    once per program run (loops) with the line and the radius in program units
    """
    env['param'] = True
    warnings = []
    monkeypatch.setattr(ros_glue.rospy, 'logwarn', warnings.append)
    warned = set()
    for _ in range(2):  # two passes of a loop
        m = FakeMoveIt()
        a, b = _movel(m, P1), _movel(m, P2)
        a.blend, a.line, b.blend, b.line = 0.005, 10, 0.004, 11
        b.interpreter = types.SimpleNamespace(blend_warnings=warned)
        _run([a, b])
        assert env['planned']['items'][-1].blend == 0.0
    assert warnings == [
        "line 11 (movel): the blend can't be used here "
        '(the next statement is not a move), so the robot stops at this point.'
    ]


def test_set_path_blending_last_move_does_not_warn(env, monkeypatch):
    env['param'] = True
    warnings = []
    monkeypatch.setattr(ros_glue.rospy, 'logwarn', warnings.append)
    m = FakeMoveIt()
    _run(
        [_movel(m, P1), _movel(m, P2)]
    )  # radius from set_path_blending on both
    assert warnings == []


def test_check_blend(env):
    m = FakeMoveIt()
    c = _movel(m, P1)
    c.name = 'movel'
    assert c._check_blend(None) is None
    assert (
        c._check_blend(0) == 0.0
    )  # blend=0 (stop) never needs the tormach_planner
    with pytest.raises(ValueError, match='tormach_planner'):
        c._check_blend(5)
    env['param'] = True
    assert c._check_blend(5) == pytest.approx(0.005)  # program units: mm
    assert c._check_blend(mc.ureg.Quantity(0.25, 'inch')) == pytest.approx(
        0.00635
    )
    with pytest.raises(ValueError, match='positive'):
        c._check_blend(-1)
    with pytest.raises(TypeError):
        c._check_blend('5')
    with pytest.raises(TypeError):
        c._check_blend(True)
    with pytest.raises(ValueError, match='duration='):
        c._check_blend(5, duration=2.0)
    with pytest.raises(ValueError, match='probe='):
        c._check_blend(5, probe=2)


def test_can_join_blend_run(env):
    m = FakeMoveIt()
    assert _movel(m, P1).can_join_blend_run
    assert not _movel(m, P1, duration=2.0).can_join_blend_run
    p = _movel(m, P1)
    p._probe_mode = 3
    assert not p.can_join_blend_run


def test_item_names_with_lines():
    items = [
        SeqItem('line', None),
        SeqItem('circ', None),
        SeqItem('joint', None),
    ]
    lines = [20, 21, 25]
    assert (
        ros_glue._item_names('item 1 (circ): no IK', items, 0, lines)
        == 'line 21 (movec): no IK'
    )
    assert (
        ros_glue._item_names('items 0-2: x', items, 0, lines)
        == 'lines 20-25: x'
    )
    assert (
        ros_glue._item_names('item 0: y', items, 1, lines)
        == 'line 21 (movec): y'
    )


def test_path_check_warning_once_per_line_in_program_units(env, monkeypatch):
    """A failed path check warns once per program line and check in a program run, with the values
    in the program's units; the move still runs."""
    env['param'] = True
    warnings = []
    monkeypatch.setattr(mc.rospy, 'logwarn', warnings.append)
    failures = [
        ('distance from the programmed path', 'length', 0.000254, 1e-4),
        ('orientation error', 'angle', math.radians(0.1), math.radians(0.05)),
    ]

    def fake_plan(*a, on_path_check=None, **kw):
        on_path_check(failures)
        return 'tormach plan'

    monkeypatch.setattr(ros_glue, 'plan', fake_plan)
    interp = types.SimpleNamespace(blend_warnings=set())
    for _ in range(
        2
    ):  # a looping program: the second pass does not repeat the warnings
        cmd = _movel(FakeMoveIt(), P1)
        cmd._config.linear_unit = 'inch'
        cmd._config.get_machine_param = lambda name: None
        cmd.interpreter, cmd.line = interp, 12
        cmd.execute()
        assert cmd.executed == ['tormach plan']
    assert len(warnings) == 2
    assert warnings[0].startswith('line 12 (movel): ')
    assert '0.01 inch' in warnings[0] and '0.003937 inch' in warnings[0]
    assert '0.1 deg' in warnings[1] and '0.05 deg' in warnings[1]


def test_sequence_path_check_warning_names_its_lines(env, monkeypatch):
    env['param'] = True
    warnings = []
    monkeypatch.setattr(mc.rospy, 'logwarn', warnings.append)

    def fake_plan_sequence(items, *a, on_path_check=None, **kw):
        on_path_check(
            [('blend distance / blend radius', 'ratio', 1.004, 1.001)]
        )
        return 'tormach plan'

    monkeypatch.setattr(ros_glue, 'plan_sequence', fake_plan_sequence)
    a, b = _movel(FakeMoveIt(), P1), _movel(FakeMoveIt(), P2)
    a.line, b.line = 7, 9
    b._moveit = a._moveit
    _, last = _run([a, b])
    assert last.executed == ['tormach plan']
    assert warnings == [
        'lines 7-9: the planned path exceeds a check (blend distance / blend radius 1.004, '
        'bound 1.001); the move runs as planned'
    ]


def test_absolute_velocity_and_accel_use_the_planners_limits(env, monkeypatch):
    """velocity= and accel= are fractions of the limits of the planner that plans the move, so that
    tormach_planner (own Cartesian limits) runs the absolute value as given; Pilz moves keep the
    shared limits."""
    monkeypatch.setattr(
        ros_glue,
        'cartesian_limits',
        lambda: dict(max_trans_vel=1.0, max_trans_acc=3.2, max_rot_vel=3.5),
    )
    m = FakeMoveIt()
    cmd = _movel(m, P1)
    cmd._config.time_unit = 's'
    cmd._maxvel = types.SimpleNamespace(
        feedrate=FEEDRATE,
        cartesian_max_trans_velocity=1.5,
        cartesian_max_trans_acceleration=4.0,
        cartesian_max_rot_velocity=1.57,
    )
    ureg = mc.ureg

    def scales(duration=None, **kw):
        vs, acc, _ = cmd._check_vel_accel_params(
            0.5,
            0.5,
            kw.get('accel'),
            kw.get('velocity'),
            duration,
        )
        return vs, acc

    env['param'] = True
    assert scales(velocity=100, accel=1600) == pytest.approx((0.1, 0.5))
    assert scales(velocity=0.7 * ureg.rad / ureg.s)[0] == pytest.approx(0.2)
    # velocity_scale / accel_scale stay fractions
    assert scales() == (0.5, 0.5)
    # Pilz: the switch off, or a move with duration= (planned by Pilz)
    for duration in (None, 2.0):
        env['param'] = duration is not None
        assert scales(duration, velocity=150, accel=2000) == pytest.approx(
            (0.1, 0.5)
        )


def test_pilz_fallback_keeps_the_absolute_feed(env, monkeypatch):
    """A sequence that goes to Pilz after all (a move in it has duration=) keeps the velocity= /
    accel= of its moves: their Pilz requests get the feed as a fraction of the shared limits, not
    the fraction of tormach_planner's limits; above a shared limit it is clamped with a warning.
    """
    monkeypatch.setattr(
        ros_glue,
        'cartesian_limits',
        lambda: dict(max_trans_vel=1.0, max_trans_acc=3.2, max_rot_vel=3.5),
    )
    warnings = []
    monkeypatch.setattr(mc.rospy, 'logwarn', warnings.append)
    m = FakeMoveIt()
    maxvel = types.SimpleNamespace(
        feedrate=FEEDRATE,
        cartesian_max_trans_velocity=1.5,
        cartesian_max_trans_acceleration=4.0,
        cartesian_max_rot_velocity=1.57,
    )
    ureg = mc.ureg

    def absolute(target, line=None, **kw):
        cmd = _movel(m, target)
        cmd._config.time_unit = 's'
        cmd._maxvel = maxvel
        cmd.line = line
        cmd.velocity_scale, cmd.accel_scale, _ = cmd._check_vel_accel_params(
            0.5, 0.5, kw.get('accel'), kw.get('velocity')
        )
        return cmd

    env['param'] = True
    a = absolute(P1, velocity=300, accel=1600)  # 0.3 m/s, 1.6 m/s^2
    b = absolute(P2, line=12, velocity=2.0 * ureg.rad / ureg.s)
    assert (a.velocity_scale, a.accel_scale) == pytest.approx((0.3, 0.5))
    assert b.velocity_scale == pytest.approx(2.0 / 3.5)
    seq, last = _run([a, b, _movel(m, P3, duration=2.0)])
    assert last.executed == ['pilz plan']
    assert m.sent == [seq[0].request, seq[1].request, seq[2]]
    assert m.sent[0].max_velocity_scaling_factor == pytest.approx(
        FEEDRATE * 0.3 / 1.5
    )
    assert m.sent[0].max_acceleration_scaling_factor == pytest.approx(
        FEEDRATE * 1.6 / 4.0
    )
    # 2 rad/s is above Pilz's 1.57: clamped, as a single Pilz move clamps it
    assert m.sent[1].max_velocity_scaling_factor == pytest.approx(FEEDRATE)
    assert not hasattr(m.sent[1], 'max_acceleration_scaling_factor')
    assert warnings == [
        'line 12 (movel): the move velocity exceeds the maximum Cartesian velocity limit of '
        'the Pilz planner and has been clamped.'
    ]
    # the tormach_planner items keep the fractions of its own limits
    assert [x.item.vel for x in seq[:2]] == pytest.approx(
        [FEEDRATE * 0.3, FEEDRATE * 2.0 / 3.5]
    )
    assert [x.item.acc for x in seq[:2]] == pytest.approx([FEEDRATE * 0.5] * 2)


def test_absolute_feed_uses_the_full_joint_limits(env, monkeypatch):
    """velocity= / accel= (absolute): the tormach_planner items carry jvel / jacc 1.0 (the feed is
    held wherever the joint limits allow); a velocity= without accel= keeps the full acceleration
    limits as well; velocity_scale / accel_scale: None (the joint limits are scaled as well).
    """
    env['param'] = True
    m = FakeMoveIt()
    scaled = _movel(m, P1)
    absolute = _movel(m, P2)
    absolute._velocity_abs = absolute._accel_abs = True
    feed_only = _movel(m, P3)
    feed_only._velocity_abs = True
    accel_only = _movel(m, P1)
    accel_only._accel_abs = True
    _run([scaled, absolute, feed_only, accel_only])
    items = env['planned']['items']
    assert [(i.jvel, i.jacc) for i in items] == [
        (None, None),
        (1.0, 1.0),
        (1.0, 1.0),
        (None, 1.0),
    ]
    # and a single move passes them to ros_glue.plan
    seen = {}
    monkeypatch.setattr(
        ros_glue, 'plan', lambda *a, **kw: seen.update(kw) or 'tormach plan'
    )
    monkeypatch.setattr(
        mc.MoveCommand, '_tcp_targets', lambda self, t, i=None: (t, None, None)
    )
    cmd = _movel(m, P1)
    cmd._velocity_abs = True
    cmd._plan_tormach('line', P1)
    assert (seen['jvel'], seen['jacc']) == (1.0, 1.0)


def test_velocity_without_accel_keeps_the_full_joint_acceleration(
    env, monkeypatch
):
    """From the arguments: velocity= alone -> full joint velocity and acceleration limits (jvel,
    jacc 1.0); velocity= with accel= -> the Cartesian acceleration is the given value (its scale
    of the planner's limit) and the joint limits stay full; accel= alone -> full joint
    acceleration; scales only -> the joint limits are scaled (None)."""
    monkeypatch.setattr(
        ros_glue,
        'cartesian_limits',
        lambda: dict(max_trans_vel=1.0, max_trans_acc=3.2, max_rot_vel=3.5),
    )
    env['param'] = True
    m = FakeMoveIt()

    def scales(**kw):
        cmd = _movel(m, P1)
        cmd._config.time_unit = 's'
        cmd._maxvel = types.SimpleNamespace(
            feedrate=FEEDRATE,
            cartesian_max_trans_velocity=1.5,
            cartesian_max_trans_acceleration=4.0,
            cartesian_max_rot_velocity=1.57,
        )
        vs, acc, _ = cmd._check_vel_accel_params(
            0.5, 0.5, kw.get('accel'), kw.get('velocity')
        )
        return (vs, acc), cmd._joint_scales()

    assert scales(velocity=300) == ((pytest.approx(0.3), 0.5), (1.0, 1.0))
    assert scales(velocity=300, accel=1600) == (
        (pytest.approx(0.3), pytest.approx(0.5)),
        (1.0, 1.0),
    )
    assert scales(accel=1600) == ((0.5, pytest.approx(0.5)), (None, 1.0))
    assert scales() == ((0.5, 0.5), (None, None))


DROP = dict(
    speed=0.031, feed=0.1, cause='the tool turns faster than the rotation limit'
)


def _feed_cmd(monkeypatch, drop, strict=False, velocity_abs=False):
    """A movel at program line 14 (inch) whose tormach_planner plan reports drop."""

    def fake_plan(*a, on_feed_drop=None, **kw):
        on_feed_drop(drop)
        return 'tormach plan'

    monkeypatch.setattr(ros_glue, 'plan', fake_plan)
    cmd = _movel(FakeMoveIt(), P1)
    cmd._config.linear_unit, cmd._config.time_unit = 'inch', 's'
    cmd._config.get_machine_param = lambda name: None
    cmd.line, cmd.strict_limits, cmd._velocity_abs = 14, strict, velocity_abs
    return cmd


def test_strict_limits_feed_drop_is_an_error(env, monkeypatch):
    env['param'] = True
    cmd = _feed_cmd(monkeypatch, DROP, strict=True)
    with pytest.raises(mc.MovePlanningError) as e:
        cmd.execute()
    assert str(e.value) == (
        'line 14 (movel) cannot hold the programmed speed (strict_limits): the speed drops to '
        '1.22 inch/s (programmed 3.94 inch/s) because the tool turns faster than the rotation '
        'limit. Reduce the speed or the reorientation, or turn strict_limits off.'
    )
    assert cmd.executed == []


def test_feed_drop_warns_once_per_line_for_an_absolute_velocity_only(
    env, monkeypatch
):
    env['param'] = True
    warnings = []
    monkeypatch.setattr(mc.rospy, 'logwarn', warnings.append)
    interp = types.SimpleNamespace(blend_warnings=set())
    for velocity_abs in (
        False,
        True,
        True,
    ):  # velocity_scale; velocity= twice (a loop)
        cmd = _feed_cmd(monkeypatch, DROP, velocity_abs=velocity_abs)
        cmd.interpreter = interp
        cmd.execute()
        assert cmd.executed == ['tormach plan']
    assert warnings == [
        'line 14 (movel): the speed drops to 1.22 inch/s (programmed 3.94 inch/s) because the '
        'tool turns faster than the rotation limit.'
    ]


def test_feed_never_reached_is_reported_as_what_the_speed_reaches(
    env, monkeypatch
):
    """A move that never reaches its feed (peak: the planner reports the highest speed it gets) is
    an error with strict_limits and a warning with velocity=, worded as what it reaches.
    """
    env['param'] = True
    peak = dict(DROP, speed=0.04, peak=True)
    cmd = _feed_cmd(monkeypatch, peak, strict=True)
    with pytest.raises(mc.MovePlanningError) as e:
        cmd.execute()
    assert str(e.value) == (
        'line 14 (movel) cannot hold the programmed speed (strict_limits): the speed reaches '
        'only 1.57 inch/s (programmed 3.94 inch/s) because the tool turns faster than the '
        'rotation limit. Reduce the speed or the reorientation, or turn strict_limits off.'
    )
    warnings = []
    monkeypatch.setattr(mc.rospy, 'logwarn', warnings.append)
    cmd = _feed_cmd(monkeypatch, peak, velocity_abs=True)
    cmd.execute()
    assert cmd.executed == ['tormach plan'] and warnings == [
        'line 14 (movel): the speed reaches only 1.57 inch/s (programmed 3.94 inch/s) because '
        'the tool turns faster than the rotation limit.'
    ]


def test_sequence_feed_drop_names_its_line(env, monkeypatch):
    """In a sequence each move has its own strict_limits and velocity=: the move that cannot hold
    its feed is named."""
    env['param'] = True
    warnings = []
    monkeypatch.setattr(mc.rospy, 'logwarn', warnings.append)

    def fake_plan_sequence(items, *a, on_feed_drop=None, **kw):
        on_feed_drop(1, DROP)
        return 'tormach plan'

    monkeypatch.setattr(ros_glue, 'plan_sequence', fake_plan_sequence)
    for strict in (False, True):
        m = FakeMoveIt()
        cmds = [_movel(m, P1), _movel(m, P2), _movel(m, P3)]
        for i, c in enumerate(cmds):
            c._config.linear_unit, c._config.time_unit = 'mm', 's'
            c.line = 20 + i
        cmds[1].strict_limits, cmds[1]._velocity_abs = strict, True
        if strict:
            with pytest.raises(mc.MovePlanningError) as e:
                _run(cmds)
            assert str(e.value).startswith(
                'line 21 (movel) cannot hold the programmed speed (strict_limits): the speed '
                'drops to 31 mm/s (programmed 100 mm/s)'
            )
        else:
            _run(cmds)
    assert warnings == [
        'line 21 (movel): the speed drops to 31 mm/s (programmed 100 mm/s) because the tool '
        'turns faster than the rotation limit.'
    ]


def test_strict_limits_still_reaches_pilz(env):
    """With the switch off, strict_limits goes to Pilz unchanged."""
    m = FakeMoveIt()
    sent = []
    m.set_pilz_industrial_motion_planner_parameters = lambda **kw: sent.append(
        kw
    )
    a, b = _movel(m, P1), _movel(m, P2)
    a.strict_limits = b.strict_limits = True
    _run([a, b])
    assert sent == [{'strict_limits': True}]


@pytest.mark.parametrize('param', [False, True])
def test_execute_trajectory_moves_to_its_start_with_the_planner_switch(
    env, monkeypatch, param
):
    """execute_trajectory (and run_gcode, operation by operation) moves to the trajectory's start
    with a joint move: Pilz PTP with the switch off, tormach_planner's movej with it on (within the
    joint velocity and acceleration limits); then the trajectory runs as given.
    """
    from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint

    from robot_command.execution_commands import execute_trajectory as et

    env['param'] = param
    monkeypatch.setattr(
        et.InterpreterProcess, 'spin_pause', staticmethod(lambda: True)
    )
    planned, pilz = [], []

    def fake_plan(kind, frame, joints_to_pose, names, vs, acc, *a, **kw):
        planned.append(dict(kind=kind, vs=vs, acc=acc, **kw))
        return 'tormach plan'

    monkeypatch.setattr(ros_glue, 'plan', fake_plan)
    start = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    traj = JointTrajectory(
        joint_names=FakeMoveIt.joint_names,
        points=[
            JointTrajectoryPoint(positions=start),
            JointTrajectoryPoint(positions=[0.2] * 6),
        ],
    )
    m = FakeMoveIt()
    cmd = _make(et.ExecuteTrajectory, moveit=m, trajectory=traj)
    cmd.velocity_scale, cmd.retime = 0.5, False
    cmd._plan_and_wait = lambda target, planner: (
        pilz.append((list(target), planner)) or 'pilz plan'
    )
    at_start = []
    cmd.execute(at_start=lambda: at_start.append(list(cmd.executed)))
    if param:
        assert pilz == [] and len(planned) == 1
        assert planned[0]['kind'] == 'joint' and planned[0]['target_q'] == start
        assert (
            planned[0]['vs'] == pytest.approx(0.5) and planned[0]['acc'] == 1.0
        )
    else:
        assert planned == [] and pilz == [(start, FakeMoveIt.PTP_MOVE_PLANNER)]
    first = 'tormach plan' if param else 'pilz plan'
    assert at_start == [[first]]
    assert cmd.executed[0] == first and len(cmd.executed) == 2
    assert cmd.executed[1].joint_trajectory is traj
