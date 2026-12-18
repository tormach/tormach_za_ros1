"""Offline tests for run_gcode tool vectors: parsing G0/G1 X Y Z I J K and planning 5-axis
operations as pose paths (no ROS master, no robot)."""

import math
import os

import numpy as np
import pytest

from robot_command.gcode.parser import GCodeError, parse

PyKDL = pytest.importorskip('PyKDL')
from robot_command.gcode import artifact  # noqa: E402
from robot_command.gcode.ik_za6 import FastChain  # noqa: E402
from robot_command.gcode.kinematics import Chain, frame_from_pose  # noqa: E402
from robot_command.gcode.planner import PlanOptions  # noqa: E402
from robot_command.gcode.pose_ops import (  # noqa: E402
    is_pose_operation,
    plan_pose_operation,
)

kdl = PyKDL
FIX = os.path.join(os.path.dirname(__file__), 'fixtures')
TABLE = frame_from_pose(0.4619248, -0.1108856, 0.3882621, 0, 0, 0)
VLIM = [2.0, 3.1, 3.9, 4.4, 5.7, 9.3]
ALIM = [6.0, 10.0, 12.0, 40.0, 48.0, 80.0]
CART = dict(
    max_trans_vel=1.0, max_trans_acc=2.25, max_trans_dec=-5.0, max_rot_vel=1.57
)


def _write(tmp_path, text, name='t.nc'):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


@pytest.fixture(scope='module')
def chain():
    return FastChain(Chain(open(os.path.join(FIX, 'za6.urdf')).read()))


# ------------------------------------------------------------------ parser
def test_parse_tool_vectors_are_modal(tmp_path):
    prog = parse(
        _write(
            tmp_path,
            'G21 G90\nG0 X0 Y0 Z10 I0 J0 K2\nG1 Z0 F600\nG1 X10 I0.5 J0 K0.866\nG1 X20\n'
            'G2 X30 Y10 I0 J10\nG0 Z10 I0 J0 K1\n',
        )
    )
    v = [m.vec for m in prog.moves]
    assert v[0] == (0, 0, 1) and prog.moves[0].vec_start == (
        0,
        0,
        1,
    )  # the leading G0 sets it
    assert v[1] == pytest.approx((0.5 / 0.99998, 0, 0.866 / 0.99998), rel=1e-4)
    assert v[2] == v[1] and prog.moves[2].vec_start == v[1]  # modal
    assert (
        prog.moves[3].kind == 'arc' and v[3] == v[1]
    )  # I J: the centre; the vector is kept
    assert prog.moves[3].centre == (20.0, 10.0)
    assert v[4] == (0, 0, 1) and prog.moves[4].vec_start == v[1]
    assert is_pose_operation(prog.moves)


def test_parse_without_tool_vectors_is_unchanged():
    prog = parse(os.path.join(FIX, 'multiop_arcs.nc'))
    assert all(m.vec is None and m.vec_start is None for m in prog.moves)
    assert not is_pose_operation(prog.moves)


def test_parse_zero_tool_vector_is_an_error(tmp_path):
    with pytest.raises(GCodeError) as e:
        parse(_write(tmp_path, 'G21 G90\nG0 X0 Y0 Z10\nG1 X5 I0 J0 K0 F100\n'))
    assert 'line 3' in str(e.value) and 'must not be zero' in str(e.value)


def test_parse_fanuc_g43_5_file_runs_with_a_warning(tmp_path):
    """A Fanuc-posted 5-axis file switches tool center point control on with G43.5 and off with
    G49: run_gcode always moves the tool tip, so G43.5 is ignored with a warning (its H too) and
    the moves are the same as without it."""
    body = 'G0 X0 Y0 Z10 I0 J0 K1\nG1 Z0 F600\nG1 X10 I0.5 J0 K0.866\n'
    fanuc = parse(
        _write(tmp_path, 'G21 G90\nG43.5 H1\n' + body + 'G49\n', name='f.nc')
    )
    plain = parse(_write(tmp_path, 'G21 G90\n' + body, name='p.nc'))
    assert [(m.end, m.vec) for m in fanuc.moves] == [
        (m.end, m.vec) for m in plain.moves
    ]
    g435 = [x for x in fanuc.notes if x['line'] == 2]
    assert (
        len(g435) == 1
        and g435[0]['level'] == 'warning'
        and 'G43.5' in g435[0]['text']
    )


def test_parse_g43_4_asks_for_a_tool_vector_post(tmp_path):
    with pytest.raises(GCodeError) as e:
        parse(_write(tmp_path, 'G21 G90\nG43.4 H1\nG0 X0 Y0 Z10 A0 B0\n'))
    assert 'line 2' in str(e.value) and 'tool vectors' in str(e.value)


# ------------------------------------------------------------------ planning
def _five_axis(n=40, tilt_deg=25.0, feed=600.0, corner=False):
    """A 5-axis file in mm: a 60 mm arc in XY at Z0 with the tool tilting about the direction of
    travel, after a plunge; corner: a straight 90-degree corner at the end (a stop).
    """
    lines = ['G21 G90 G64 P0.1', 'G0 X60 Y0 Z10 I0 J0 K1', f'G1 Z0 F{feed:.0f}']
    for k in range(1, n + 1):
        t = math.pi / 2 * k / n
        a = math.radians(tilt_deg) * math.sin(t)
        x, y = 60 * math.cos(t), 60 * math.sin(t)
        i, j, kk = (
            math.sin(a) * math.cos(t),
            math.sin(a) * math.sin(t),
            math.cos(a),
        )
        lines.append(f'G1 X{x:.3f} Y{y:.3f} Z0 I{i:.5f} J{j:.5f} K{kk:.5f}')
    if corner:
        lines.append('G1 X0 Y30 I0 J0 K1')
    lines.append('G0 Z10')
    return '\n'.join(lines) + '\n'


def _plan(
    tmp_path,
    chain,
    text,
    spin_mode='fixed',
    spin_deg=0.0,
    spin_range=None,
    frame=TABLE,
    op=0,
    seed=None,
):
    path = _write(tmp_path, text)
    prog = parse(path)
    opts = PlanOptions(
        spin_mode=spin_mode,
        spin_deg=spin_deg,
        spin_range_deg=spin_range,
        cart=CART,
    )
    p = plan_pose_operation(
        op,
        [m for m in prog.moves if m.op == op],
        0.001,
        chain,
        (frame, kdl.Frame.Identity()),
        seed,
        VLIM,
        ALIM,
        opts,
        'f.nc',
    )
    return prog, p


def test_plan_five_axis_operation_fixed_spin(tmp_path, chain):
    prog, p = _plan(tmp_path, chain, _five_axis())
    assert p.failure is None
    v = p.verification
    # the plunge, the arc and the retract: sharp corners between them are stops
    assert v['five_axis'] and v['stops'] == 2 and v['fk_deviation_max_m'] < 5e-5
    assert v['max_joint_vel_frac'] <= 1.0 and v['max_joint_acc_frac'] <= 1.0
    assert np.allclose(p.qd[0], 0) and np.allclose(p.qd[-1], 0)
    assert np.all(np.diff(p.t) > 0)
    assert [s['type'] for s in p.segments] == ['pose'] * 3
    assert p.segments[1]['sources'][0]['line_range'] == [3, len(prog.moves) + 1]
    assert p.segments[1]['points'] == 41
    # the tool follows the programmed vectors (TCP z = -(I, J, K), the table frame is not
    # turned) and the fixed spin holds the tool x along the table's x where the tool is upright
    f = chain.fk(p.q[np.searchsorted(p.t, p.segments[1]['point_times'][-1])])
    v = prog.moves[-2].vec
    assert [f.M[i, 2] for i in range(3)] == pytest.approx(
        [-x for x in v], abs=2e-3
    )
    f = chain.fk(p.q[np.searchsorted(p.t, p.segments[1]['point_times'][1])])
    assert f.M[0, 0] == pytest.approx(1.0, abs=2e-2)


def test_plan_five_axis_operation_auto_spin_and_range(tmp_path, chain):
    prog, p = _plan(tmp_path, chain, _five_axis(), spin_mode='auto')
    assert p.failure is None and p.verification['spin'] == 'auto'
    prog, r = _plan(
        tmp_path,
        chain,
        _five_axis(),
        spin_mode='auto',
        spin_range=(-30.0, 30.0),
    )
    assert r.failure is None


def test_plan_five_axis_corner_is_a_stop_and_parts_join(tmp_path, chain):
    prog, p = _plan(tmp_path, chain, _five_axis(corner=True))
    assert p.failure is None
    assert p.verification['stops'] == 3 and len(p.segments) == 4
    for a, b in zip(p.segments, p.segments[1:]):
        assert a['t1'] == pytest.approx(b['t0'])
        k = np.searchsorted(p.t, b['t0'])
        assert np.allclose(p.qd[k], 0, atol=1e-6)


@pytest.mark.parametrize('spin_mode', ['fixed', 'auto'])
def test_plan_five_axis_operation_continues_from_the_previous_one(
    tmp_path, chain, spin_mode
):
    """An operation that starts where the previous one ends continues from the spin the robot
    has there: no joint move (no re-orientation of the tool) between the operations.
    """
    lines = _five_axis(n=20).splitlines()
    lines.insert(
        3, 'N20 (cut)'
    )  # the plunge is operation 0, the arc operation 1
    text = '\n'.join(lines) + '\n'
    prog, p0 = _plan(tmp_path, chain, text, spin_mode=spin_mode, op=0)
    assert p0.failure is None and sorted({m.op for m in prog.moves}) == [0, 1]
    prog, p1 = _plan(
        tmp_path, chain, text, spin_mode=spin_mode, op=1, seed=p0.q[-1]
    )
    assert p1.failure is None and p1.warnings == []
    assert np.allclose(p1.q[0], p0.q[-1], atol=1e-6)
    assert 'start_configuration_retry' not in p1.verification


def test_fallback_warning_says_the_turn_comes_before_the_switches(chain):
    """Planned alone from the approach's free end, the cope's cut cannot continue: the warning
    says the tool turns before the operation and before the outputs switched between them.
    """
    prog = parse(os.path.join(FIX, 'tube_cope.nc'))
    W, Ti = _cope_frames()
    opts = PlanOptions(spin_mode='auto', cart=CART)

    def plan(op, seed):
        return plan_pose_operation(
            op,
            [m for m in prog.moves if m.op == op],
            0.001,
            chain,
            (W, Ti),
            seed,
            VLIM,
            ALIM,
            opts,
            'tube_cope.nc',
        )

    p0 = plan(0, None)
    p1 = plan(1, p0.q[-1])
    assert p0.failure is None and p1.failure is None
    assert p1.verification.get('start_configuration_retry')
    assert not np.allclose(p1.q[0], p0.q[-1], atol=1e-3)
    w = [x for x in p1.warnings if 'cannot continue' in x['text']]
    assert len(w) == 1 and w[0]['line'] == min(
        m.line for m in prog.moves if m.op == 1
    )
    assert w[0]['text'].endswith(
        'the robot turns the tool about its axis before the operation, before the outputs '
        'switched between the operations'
    )


def _cope_frames():
    """The example's cope frame placed as research/tube_cope/cope.py (rotary index 90): branch
    axis b along world y, n1 up, n2 away from the robot; a 150 mm straight torch.
    """
    a = math.radians(60.0)
    b, n1, n2 = (
        np.array([math.cos(a), 0, math.sin(a)]),
        np.array([math.sin(a), 0, -math.cos(a)]),
        np.array([0.0, 1.0, 0.0]),
    )
    ey, ez, ex = (
        np.array([0.0, 1.0, 0.0]),
        np.array([1.0, 0.0, 0.0]),
        np.array([0.0, 0.0, -1.0]),
    )
    R = np.outer(ey, b) + np.outer(ez, n1) + np.outer(ex, n2)
    W = kdl.Frame(kdl.Rotation(*R.ravel()), kdl.Vector(0.62, -0.05, 0.30))
    return W, kdl.Frame(kdl.Vector(0, 0, 0.15)).Inverse()


def test_plan_program_chains_operations_through_the_switches(chain):
    """A 5-axis file with M3/M5 around the cut (the example's tube cope): the cut cannot
    continue from the spin the approach happens to end in, so the approach is planned again to
    end where the cut starts; the three operations chain without a joint move between them.
    """
    from robot_command.gcode.pose_ops import plan_program

    prog = parse(os.path.join(FIX, 'tube_cope.nc'))
    assert [(e['before_op'], e['text']) for e in prog.events] == [
        (1, 'M3'),
        (2, 'M5'),
    ]
    W, Ti = _cope_frames()
    opts = PlanOptions(spin_mode='auto', cart=CART)
    plans = plan_program(
        prog, 0.001, chain, None, (W, Ti), VLIM, ALIM, opts, 'tube_cope.nc'
    )
    assert [p.failure for p in plans] == [None] * 3
    assert plans[0].verification.get('end_fixed')
    for p, q in zip(plans[1:], plans[:-1]):
        assert np.allclose(p.q[0], q.q[-1], atol=1e-6)
        assert not p.verification.get('start_configuration_retry')
        assert not any('cannot continue' in w['text'] for w in p.warnings)


def test_wrist_flip_warning():
    """A move that bends J5 to the other side or turns J4 by more than 90 deg warns, naming the
    line; a J6 turn about the tool axis, a small wrist change or no move does not.
    """
    from robot_command.gcode.pose_ops import wrist_flip_warning

    qa = [0.2, 0.4, 0.3, 0.4, 1.3, 0.2]
    flip = [0.2, 0.4, 0.3, 0.4 - math.pi, -1.3, 0.2 + math.pi]
    w = wrist_flip_warning(qa, flip, 17)
    assert w['line'] == 17
    assert 'J5 bends to the other side' in w['text']
    assert 'collision scene' in w['text'] and 'split the file here' in w['text']
    j4 = qa[:3] + [qa[3] + 2.0] + qa[4:]
    assert 'J4 turns 115 deg' in wrist_flip_warning(qa, j4, 3)['text']
    assert wrist_flip_warning(qa, qa[:5] + [qa[5] + 2.5], 5) is None
    assert wrist_flip_warning(qa, qa[:3] + [0.6, 1.0, 0.2], 5) is None
    assert wrist_flip_warning(qa, qa, 5) is None
    # J5 near 0 on one side is passing through the singularity, not a flip
    assert wrist_flip_warning(qa, qa[:4] + [-0.01, 0.2], 5) is None


def test_plan_five_axis_failure_names_the_line(tmp_path, chain):
    far = frame_from_pose(0.4619248 + 1.0, -0.1108856, 0.3882621, 0, 0, 0)
    prog, p = _plan(tmp_path, chain, _five_axis(n=20), frame=far)
    assert p.failure is not None
    assert (
        p.failure['source']['line'] >= 2 and p.failure['segment_type'] == 'pose'
    )
    assert 'point' in p.failure['message'] and '. ' in p.failure['message']
    assert len(p.remainder_world) > 0


def _turning(n=12, step_deg=4.0, hold=None):
    """A 5-axis file in mm: n moves of 5 mm along X, the tool tilting step_deg more about Y on
    each (so each move is several knots of the planned path); hold: the index of a move that
    only turns the tool (the position held)."""
    lines = ['G21 G90 G64 P0.1', 'G0 X0 Y0 Z10 I0 J0 K1', 'G1 Z0 F600']
    x = 0.0
    for k in range(1, n + 1):
        a = math.radians(step_deg * k)
        x += 0.0 if k == hold else 5.0
        lines.append(
            f'G1 X{x:.3f} Y0 Z0 I{math.sin(a):.5f} J0 K{math.cos(a):.5f}'
        )
    return '\n'.join(lines) + '\n'


def test_failure_names_the_programmed_point_and_its_line(tmp_path):
    """A failure inside a move names the move's line and its end point counted in the programmed
    moves of the operation, not in the knots of the planned path (several per move).
    """
    from robot_command.gcode.pose_ops import _failure, _points
    from robot_command.tormach_planner.pose_path import PosePath
    from robot_command.tormach_planner.single import PlanError

    prog = parse(_write(tmp_path, _turning()))
    moves = [m for m in prog.moves if m.op == 0]
    pts = _points(moves, 0.001, PlanOptions())
    cut = pts[2:]  # the turning moves (after the rapid and the plunge)
    path = PosePath(
        np.array([x['p'] for x in cut]),
        np.array([x['v'] for x in cut]),
        cart=CART,
        tol=1e-4,
    )
    assert path.n_knots > 2 * len(moves)  # several knots per programmed move

    def fail_at(u):
        e = PlanError('spin', 'no spin angle', at_u=u, path=path)
        return _failure(e, pts, cut, lambda p: p, 'f.nc')

    for i in (4, 9):  # the operation's moves, counted from 1
        m = moves[i - 1]
        ks = [k for k, x in enumerate(cut) if x['pt'] == i]
        u = 0.5 * (path.u_knots[ks[0] - 1] + path.u_knots[ks[0]])
        f = fail_at(u)
        assert f['message'].startswith(f'point {i} of the operation: ')
        assert f['source']['line'] == m.line
        x = (
            f['location_world_xyz'][0] * 1e3
        )  # where the path fails, inside the move
        assert m.start[0] < x <= m.end[0]
    f = fail_at(path.U)  # the end of the path: the last programmed point
    assert f['message'].startswith(f'point {len(moves)} of the operation: ')
    assert f['source']['line'] == moves[-1].line


def test_reorientation_warning_names_the_programmed_point_once(tmp_path, chain):
    prog, p = _plan(tmp_path, chain, _turning(hold=6), spin_mode='auto')
    assert p.failure is None
    held = [w for w in p.warnings if 'holds its position' in w['text']]
    moves = [m for m in prog.moves if m.op == 0]
    i = next(i for i, m in enumerate(moves, 1) if m.line == 9)  # hold=6: line 9
    assert held == [
        dict(
            line=9,
            text=f'point {i} of the operation: the robot holds its position while the tool '
            'turns (the point is where the previous one is)',
        )
    ]


@pytest.mark.parametrize('word', ['G0', 'G1 F30000'])
def test_speed_drop_is_a_warning_on_feed_moves_only(tmp_path, chain, word):
    """A move that turns the tool faster than the rotation limit allows cannot hold its speed: a
    warning for a feed move (G1), none for a rapid (G0), whose speed is no programmed feed.
    """
    text = (
        'G21 G90 G64 P0.1\nG0 X0 Y0 Z10 I0 J0 K1\n'
        f'{word} X100 Y0 Z10 I0.7 J0 K0.714\nG1 X120 F600\n'
    )
    prog, p = _plan(tmp_path, chain, text, spin_mode='auto')
    assert p.failure is None and len(p.segments) == 1
    drops = [w for w in p.warnings if 'the speed' in w['text']]
    if word == 'G0':
        assert drops == []
    else:
        assert len(drops) == 1 and drops[0]['line'] == 3
        assert drops[0]['text'].startswith(
            'point 1 of the operation: the speed '
        )
        assert 'programmed 30000 mm/min' in drops[0]['text']


def test_feed_check_skips_rapids_and_reorientation():
    """The feed check (not the speed cap) leaves out the rapids and the re-orientation stretches."""
    from robot_command.tormach_planner.pose_path import PosePath

    P = [[0, 0, 0], [0.05, 0, 0], [0.05, 0, 0], [0.1, 0, 0], [0.15, 0, 0]]
    V = [[0, 0, 1]] * 2 + [
        [0.0, 0.17365, 0.98481]
    ] * 3  # 10 deg in place at knot 2
    rapid = [False, False, False, True, False]  # the move to knot 3 is a rapid
    path = PosePath(P, V, cart=CART, feed=[1.0] * 5, rapid=rapid)
    mid = 0.5 * (path.u_knots[:-1] + path.u_knots[1:])
    assert path.feed_mask(mid).tolist() == [True, False, True, True]
    assert path.feed_check_mask(mid).tolist() == [True, False, False, True]
    plain = PosePath(P, V, cart=CART, feed=[1.0] * 5)
    assert plain.feed_check_mask(mid).tolist() == [True, False, True, True]


def test_five_axis_artifact_round_trip(tmp_path, chain, monkeypatch):
    monkeypatch.setattr(artifact, 'CACHE_DIR', str(tmp_path / 'cache'))
    src = _write(tmp_path, _five_axis(n=20))
    prog = parse(src)
    opts = PlanOptions(spin_mode='auto', cart=CART)
    p = plan_pose_operation(
        0,
        prog.moves,
        0.001,
        chain,
        (TABLE, kdl.Frame.Identity()),
        None,
        VLIM,
        ALIM,
        opts,
        'f.nc',
    )
    ctx = artifact.make_context(
        src,
        dict(name='table', pose=[0] * 7),
        dict(name='', pose=None),
        '<urdf/>',
        chain.joint_names,
        VLIM,
        ALIM,
        opts.as_dict(),
    )
    h = artifact.context_hash(ctx)
    art = artifact.make_artifact(ctx, h, chain.joint_names, [p], prog, 'f.nc')
    assert art['status'] == 'complete' and artifact.verify_artifact_id(art)
    assert art['operations'][0]['verification']['five_axis']
    assert isinstance(art['operations'][0]['warnings'], list)
    artifact.save_cached(art)
    back = artifact.load_cached(h)
    assert back is not None and np.allclose(back['operations'][0]['q'], p.q)
