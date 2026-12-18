"""Offline tests for run_gcode's output switching (M3/M4/M5, M64/M65): parsing, the operation
splits, the order of the switches against the trajectories and the plan cache (no ROS master, no
robot)."""

import os
import types

import numpy as np
import pytest

from robot_command.gcode import artifact
from robot_command.gcode.parser import GCodeError, parse

FIX = os.path.join(os.path.dirname(__file__), 'fixtures')
HEAD = 'G21 G90\nG0 X0 Y0 Z10\nG0 Z5\n'  # the start position, then a move: operation 0


def _write(tmp_path, text, name='t.nc'):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


# ------------------------------------------------------------------ parser
def test_parse_io_words_split_operations(tmp_path):
    prog = parse(
        _write(
            tmp_path,
            HEAD + 'M3 S1\nG1 Z0 F600\nG1 X10\nM64 P2\nG1 X20\nM65 P2\nG1 X30\n'
            'M5\nG0 Z10\n',
        )
    )
    assert [m.op for m in prog.moves] == [0, 1, 1, 2, 3, 4]
    ev = prog.events
    assert [(e['before_op'], e['line'], e['text']) for e in ev] == [
        (1, 4, 'M3 S1'),
        (2, 7, 'M64 P2'),
        (3, 9, 'M65 P2'),
        (4, 11, 'M5'),
    ]
    assert [e['io'] for e in ev] == [
        dict(kind='tool', on=True, nr=None),
        dict(kind='output', on=True, nr=2),
        dict(kind='output', on=False, nr=2),
        dict(kind='tool', on=False, nr=None),
    ]


def test_parse_m4_is_tool_on_and_other_m_words_carry_no_switch(tmp_path):
    prog = parse(
        _write(tmp_path, HEAD + 'M4 S500\nG1 Z0 F600\nM8\nG1 X10\nM9 M5\n')
    )
    assert [e['io'] for e in prog.events] == [
        dict(kind='tool', on=True, nr=None),
        None,
        dict(kind='tool', on=False, nr=None),
    ]
    assert (
        prog.events[-1]['before_op'] == 3
    )  # a trailing switch, after the last operation


def test_parse_trailing_switch_before_any_motion(tmp_path):
    prog = parse(
        _write(tmp_path, 'G21 G90\nM3\nG0 X0 Y0 Z10\nG1 Z0 F600\nM5\n')
    )
    assert [(e['before_op'], e['text']) for e in prog.events] == [
        (0, 'M3'),
        (1, 'M5'),
    ]
    assert {m.op for m in prog.moves} == {0}


@pytest.mark.parametrize(
    'body, msg',
    [
        ('M62 P1\nG1 Z0 F600\n', 'line 4: M62 is not supported by run_gcode'),
        ('M63 P1\nG1 Z0 F600\n', 'line 4: M63 is not supported by run_gcode'),
        ('M64\nG1 Z0 F600\n', 'line 4: M64 needs P'),
        (
            'M65 P1.5\nG1 Z0 F600\n',
            'line 4: M65 P must be a digital output number',
        ),
        (
            'M64 P0\nG1 Z0 F600\n',
            'line 4: M64 P must be a digital output number',
        ),
        ('M3 M64 P1\nG1 Z0 F600\n', 'line 4: one of M3/M4/M5/M64/M65 per line'),
    ],
)
def test_parse_rejects_io_words_it_cannot_follow(tmp_path, body, msg):
    with pytest.raises(GCodeError) as e:
        parse(_write(tmp_path, HEAD + body))
    assert str(e.value).startswith(msg)


def test_m62_error_says_what_to_use_instead(tmp_path):
    with pytest.raises(GCodeError) as e:
        parse(_write(tmp_path, HEAD + 'M62 P1\nG1 Z0 F600\n'))
    assert 'M64/M65' in str(e.value) and 'M3/M5' in str(e.value)


# ------------------------------------------------------------------ artifact (the plan cache)
def _fake_plan(op, q0=0.0, q1=0.0):
    """A planned operation of two samples, the joints q0 at its start and q1 at its end."""
    from robot_command.gcode.planner import OperationPlan

    p = OperationPlan(op)
    p.t = np.array([0.0, 1.0])
    p.q = np.array([[q0] * 6, [q1] * 6])
    p.qd = np.zeros((2, 6))
    p.qdd = np.zeros((2, 6))
    p.verification = dict(duration_s=1.0)
    return p


def test_artifact_keeps_the_switches_in_order(tmp_path, monkeypatch):
    """The switches are in the cached plan with the operation they precede, a trailing one in
    events_after, so that a cached plan switches the outputs like a fresh one.
    """
    monkeypatch.setattr(artifact, 'CACHE_DIR', str(tmp_path / 'cache'))
    src = _write(
        tmp_path, HEAD + 'M3\nG1 Z0 F600\nM64 P2\nG1 X10\nM5\nM65 P2\n'
    )
    prog = parse(src)
    plans = [_fake_plan(op) for op in sorted({m.op for m in prog.moves})]
    names = ['j%d' % i for i in range(6)]
    ctx = artifact.make_context(
        src,
        dict(name='', pose=None),
        dict(name='', pose=None),
        '<robot/>',
        names,
        [1.0] * 6,
        [1.0] * 6,
        {},
    )
    h = artifact.context_hash(ctx)
    art = artifact.make_artifact(ctx, h, names, plans, prog, 't.nc')
    artifact.save_cached(art)
    back = artifact.load_cached(h)
    assert back is not None
    before = [
        [(e['line'], e['io']) for e in op['events_before']]
        for op in back['operations']
    ]
    assert before == [
        [],
        [(4, dict(kind='tool', on=True, nr=None))],
        [(6, dict(kind='output', on=True, nr=2))],
    ]
    assert [(e['line'], e['io']) for e in back['events_after']] == [
        (8, dict(kind='tool', on=False, nr=None)),
        (9, dict(kind='output', on=False, nr=2)),
    ]


def test_artifact_says_whether_an_operation_starts_where_the_previous_ends():
    """boundary.start.from_previous: no joint move before the operation (None for the first)."""
    src = os.path.join(FIX, 'multiop_arcs.nc')
    prog = parse(src)
    ops = sorted({m.op for m in prog.moves})
    plans = [_fake_plan(ops[0], 0.0, 0.5), _fake_plan(ops[1], 0.5, 0.5)]
    plans += [_fake_plan(op, 0.2, 0.2) for op in ops[2:]]
    art = artifact.make_artifact({}, 'h', ['j'] * 6, plans, prog, 'm.nc')
    assert [
        op['boundary']['start']['from_previous'] for op in art['operations']
    ] == [None, True, False] + [True] * (len(ops) - 3)


# ------------------------------------------------------------------ execution order
@pytest.fixture
def noros(monkeypatch):
    """RunGCode without the ROS interfaces its base classes connect to."""
    from robot_command.execution_commands import run_gcode as rg

    monkeypatch.setattr(rg.Command, '__init__', lambda self: None)
    monkeypatch.setattr(rg.MoveCommand, '__init__', lambda self: None)
    return rg


@pytest.fixture
def run(noros, monkeypatch, tmp_path):
    """A RunGCode with ROS mocked: the plan comes from a fake cache, trajectories and output
    switches are recorded in order."""
    from robot_command.execution_commands import set_digital_out as sdo

    rg = noros

    log = dict(order=[], warnings=[], info=[], joints={})
    names = ['joint_%d' % i for i in range(1, 7)]

    class FakeSetDigitalOut:
        def __init__(self, nr_or_name, state):
            if isinstance(nr_or_name, str):
                if nr_or_name != 'torch':
                    raise KeyError(f'No digital output pin named {nr_or_name}')
                nr_or_name = 7
            elif not 0 < nr_or_name <= 8:
                raise ValueError(
                    'Digital output pin number must be in range 1-8'
                )
            self.nr, self.state = nr_or_name, state

        def execute(self):
            log['order'].append(('out', self.nr, self.state))

    class FakeExecuteTrajectory:
        def __init__(self, trajectory):
            self.trajectory = trajectory

        def execute(self, at_start=None):
            log['order'].append(
                ('start', self.trajectory)
            )  # the joint move to the start
            if at_start is not None:
                at_start()
            log['order'].append(('traj', self.trajectory))

    def fake_art(ctx_hash, **_kwargs):  # as artifact.load_cached (log=)
        prog = parse(log['src'])
        plans = [
            _fake_plan(op, *log['joints'].get(op, (0.0, 0.0)))
            for op in sorted({m.op for m in prog.moves})
        ]
        ctx = dict(schema='run_gcode_context/0')
        art = artifact.make_artifact(ctx, ctx_hash, names, plans, prog, 't.nc')
        for op in art['operations']:
            op['t'] = np.asarray(op['t'])
        return art

    from robot_command.tormach_planner import ros_glue

    monkeypatch.setattr(sdo, 'SetDigitalOut', FakeSetDigitalOut)
    monkeypatch.setattr(
        ros_glue, 'cartesian_limits', lambda: dict(max_trans_vel=1.0)
    )  # a file with tool vectors asks for them
    monkeypatch.setattr(rg, 'ExecuteTrajectory', FakeExecuteTrajectory)
    monkeypatch.setattr(artifact, 'load_cached', fake_art)
    monkeypatch.setattr(artifact, 'to_joint_trajectory', lambda art, k: k)
    monkeypatch.setattr(
        rg.rospy,
        'get_param',
        lambda name, default=None: (
            {n: dict(max_velocity=1.0, max_acceleration=1.0) for n in names}
            if name.endswith('joint_limits')
            else '<robot/>'
        ),
    )
    monkeypatch.setattr(
        rg.rospy, 'loginfo', lambda m, *a, **k: log['info'].append(m)
    )
    monkeypatch.setattr(
        rg.rospy, 'logwarn', lambda m, *a, **k: log['warnings'].append(m)
    )

    def make(text, **kw):
        log['src'] = _write(tmp_path, text)
        cmd = rg.RunGCode(log['src'], **kw)
        cmd._config = types.SimpleNamespace(
            linear_unit='mm', angular_unit='deg', time_unit='s'
        )
        cmd._moveit = types.SimpleNamespace(joint_names=names)
        cmd._frames = lambda: (
            dict(name='', pose=None),
            dict(name='', pose=None),
            (lambda f: f),
            None,
        )
        return cmd

    log['make'] = make
    return log


FILE = HEAD + 'M3 S1\nG1 Z0 F600\nM64 P2\nG1 X10\nM65 P2\nG1 X20\nM5\nG0 Z10\n'


def test_switches_run_between_the_trajectories(run):
    """Each operation: the joint move to its start, the switches before it (the robot at rest
    at the start), the trajectory."""
    cmd = run['make'](FILE, tool_output='torch')
    cmd.execute()
    assert run['order'] == [
        ('start', 0),
        ('traj', 0),
        ('start', 1),
        ('out', 7, True),
        ('traj', 1),
        ('start', 2),
        ('out', 2, True),
        ('traj', 2),
        ('start', 3),
        ('out', 2, False),
        ('traj', 3),
        ('start', 4),
        ('out', 7, False),
        ('traj', 4),
    ]
    assert run['warnings'] == []
    assert not any('starts with a joint move' in m for m in run['info'])


def test_trailing_switch_runs_after_the_last_trajectory(run):
    cmd = run['make'](HEAD + 'M64 P3\nG1 Z0 F600\nM65 P3\n', tool_output=4)
    cmd.execute()
    assert run['order'] == [
        ('start', 0),
        ('traj', 0),
        ('start', 1),
        ('out', 3, True),
        ('traj', 1),
        ('out', 3, False),
    ]


def test_reorientation_before_an_operation_runs_before_its_switches(run):
    """A 3-axis operation, M3, then a 5-axis operation that does not start where the first
    ends (the fallback: the tool turns before it): the joint move runs before the torch is
    switched on, never after."""
    run['joints'] = {
        0: (0.0, 0.5),
        1: (0.9, 0.9),
    }  # operation 1 starts elsewhere
    cmd = run['make'](
        HEAD + 'G1 Z0 F600\nM3\nG1 X10 I0.3 J0 K0.954\nG1 X20 I0 J0 K1\nM5\n',
        tool_output='torch',
    )
    cmd.execute()
    assert run['order'] == [
        ('start', 0),
        ('traj', 0),
        ('start', 1),
        ('out', 7, True),
        ('traj', 1),
        ('out', 7, False),
    ]
    assert [m for m in run['info'] if 'starts with a joint move' in m] == [
        'run_gcode: operation 1 starts with a joint move, before the outputs are switched'
    ]


def test_tool_words_without_tool_output_are_ignored_with_a_warning(run):
    cmd = run['make'](FILE)
    cmd.execute()
    assert [x for x in run['order'] if x[0] == 'out'] == [
        ('out', 2, True),
        ('out', 2, False),
    ]
    assert run['warnings'] == [
        't.nc line 4: M3 S1 ignored (run_gcode has no tool_output)',
        't.nc line 10: M5 ignored (run_gcode has no tool_output)',
    ]


@pytest.mark.parametrize(
    'kw, text, msg',
    [
        (dict(tool_output='plasma'), FILE, 't.nc line 4: M3 S1: No digital'),
        (dict(), HEAD + 'M64 P9\nG1 Z0 F600\n', 't.nc line 4: M64 P9: Digital'),
    ],
)
def test_unknown_outputs_fail_before_the_robot_moves(run, kw, text, msg):
    from robot_command.execution_commands.run_gcode import GCodeFileError

    cmd = run['make'](text, **kw)
    with pytest.raises(GCodeFileError) as e:
        cmd.execute()
    assert str(e.value).startswith(msg)
    assert run['order'] == []


def test_tool_output_argument_is_checked(noros):
    RunGCode = noros.RunGCode

    with pytest.raises(TypeError):
        RunGCode('f.nc', tool_output=1.5)
    with pytest.raises(TypeError):
        RunGCode('f.nc', tool_output=True)
    assert RunGCode('f.nc', tool_output='torch').tool_output == 'torch'
    assert RunGCode('f.nc', tool_output=3).tool_output == 3


def test_simulation_run_gcode_takes_the_same_arguments_and_orders_the_steps(
    tmp_path,
):
    from robot_command.simulation_commands.run_gcode import RunGCode

    src = _write(tmp_path, FILE)
    cmd = RunGCode(
        src,
        spin='auto',
        spin_range=(-90, 90),
        blend_tolerance=0.1,
        tool_output='torch',
    )
    assert cmd.steps() == [
        ('start', 0),
        ('operation', 0),
        ('start', 1),
        ('output', ('torch', True, 4)),
        ('operation', 1),
        ('start', 2),
        ('output', (2, True, 6)),
        ('operation', 2),
        ('start', 3),
        ('output', (2, False, 8)),
        ('operation', 3),
        ('start', 4),
        ('output', ('torch', False, 10)),
        ('operation', 4),
    ]
    assert [s for s in RunGCode(src).steps() if s[0] == 'output'] == [
        ('output', (2, True, 6)),
        ('output', (2, False, 8)),
    ]  # no tool_output: M3/M5 ignored
