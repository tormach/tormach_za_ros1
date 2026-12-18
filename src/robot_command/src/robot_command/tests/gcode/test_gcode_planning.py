"""Offline tests for run_gcode parsing and planning (no ROS master, no robot)."""

import math
import os

import numpy as np
import pytest

from robot_command.gcode import artifact
from robot_command.gcode.parser import GCodeError, parse
from robot_command.gcode.planner import (
    PlanOptions,
    plan_operation,
    plan_operation_any_config,
)

PyKDL = pytest.importorskip('PyKDL')
from robot_command.gcode.kinematics import Chain, frame_from_pose  # noqa: E402

FIX = os.path.join(os.path.dirname(__file__), 'fixtures')
# the ZA6's 'table' user frame used in the 2026-11 tests (metres, radians)
TABLE = frame_from_pose(0.4619248, -0.1108856, 0.3882621, 0, 0, 0)
SEED = np.radians([-32.3, 14.0, 52.1, 0.0, 23.9, 117.7])
VLIM = [2.0, 3.1, 3.9, 4.4, 5.7, 9.3]
ALIM = [6.0, 10.0, 12.0, 40.0, 48.0, 80.0]


def _write(tmp_path, text, name='t.nc'):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


@pytest.fixture(scope='module')
def chain():
    return Chain(open(os.path.join(FIX, 'za6.urdf')).read())


# ------------------------------------------------------------------ parser
def test_parse_logo_units_ops_and_g30_warning():
    prog = parse(os.path.join(FIX, 'logo.nc'))
    assert prog.units == 'inch'
    assert {m.op for m in prog.moves} == {0}
    assert [n['line'] for n in prog.notes if n['level'] == 'warning'] == [
        6,
        252,
    ]
    # the leading "G0 X Y" (no Z yet) is the start position, not a move at an assumed Z
    assert prog.moves[0].start == (-5.3798, -4.2295, 0.6)


def test_parse_multiop_arcs():
    prog = parse(os.path.join(FIX, 'multiop_arcs.nc'))
    assert sorted({m.op for m in prog.moves}) == [0, 1, 2]
    assert prog.op_names[1].startswith('Op2')
    arcs = [m for m in prog.moves if m.kind == 'arc']
    full = [m for m in arcs if m.line in (26, 27, 28, 30)]
    assert all(
        abs(m.sweep - 2 * math.pi) < 1e-9 for m in full
    )  # G3 full circles
    corners = [m for m in arcs if m.line in (43, 45, 47, 49)]
    assert all(
        abs(m.sweep + math.pi / 2) < 1e-9 for m in corners
    )  # G2 quarter arcs
    assert any('M6' in e['text'] for e in prog.events if e['before_op'] == 1)


@pytest.mark.parametrize(
    'body, msg',
    [
        ('G20\nG0 X0 Y0 Z1\nG18\n', 'G18'),
        ('G20\nG0 X0 Y0 Z1\nG2 X1 Y0 R0.5 F10\n', 'R-form'),
        ('G0 X0 Y0 Z1\n', 'units'),
        ('G20\nG0 X0 Y0 Z1\nG1 X1\n', 'feed'),
        ('G20\nG0 X0 Y0 Z1 A10\n', 'axis word'),
    ],
)
def test_parse_rejects(tmp_path, body, msg):
    with pytest.raises(GCodeError, match=msg):
        parse(_write(tmp_path, body))


# ------------------------------------------------------------------ planner
def _plan(prog, chain, frame=TABLE, opts=None):
    opts = opts or PlanOptions(spin_deg=-150.0)
    unit = 0.0254 if prog.units == 'inch' else 0.001
    plans, seed = [], SEED
    for op in sorted({m.op for m in prog.moves}):
        p = plan_operation(
            op,
            [m for m in prog.moves if m.op == op],
            unit,
            chain,
            lambda f: frame * f,
            seed,
            VLIM,
            ALIM,
            opts,
            'test.nc',
        )
        plans.append(p)
        if p.failure:
            break
        seed = p.q[-1]
    return plans


def test_plan_logo_within_limits_and_on_path(chain):
    prog = parse(os.path.join(FIX, 'logo.nc'))
    (p,) = _plan(prog, chain)
    assert p.failure is None
    v = p.verification
    assert v['max_joint_vel_frac'] <= 1.0 and v['max_joint_acc_frac'] <= 1.0
    assert v['fk_deviation_max_m'] < 5e-5
    assert np.allclose(p.qd[0], 0) and np.allclose(p.qd[-1], 0)
    assert np.all(np.diff(p.t) > 0)
    # positions, velocities and accelerations consistent (no knot-rate ripple)
    vel_mismatch = np.abs(np.gradient(p.q, p.t, axis=0) - p.qd)
    assert np.percentile(vel_mismatch, 99) < np.radians(0.5)
    types = {s['type'] for s in p.segments}
    assert types == {'rapid', 'lead_in', 'cut', 'lead_out'}
    assert all(
        s['sources'][0]['line_range'][0] <= s['sources'][0]['line_range'][1]
        for s in p.segments
    )


def test_plan_multiop_arcs_chain_operations(chain):
    prog = parse(os.path.join(FIX, 'multiop_arcs.nc'))
    plans = _plan(prog, chain)
    assert [p.failure for p in plans] == [None, None, None]
    for a, b in zip(plans, plans[1:]):
        assert np.allclose(
            a.q[-1], b.q[0], atol=1e-6
        )  # each operation starts where the last ended


def test_plan_wrong_frame_reports_located_failure(chain):
    prog = parse(os.path.join(FIX, 'logo.nc'))
    far = frame_from_pose(0.4619248 + 0.6, -0.1108856, 0.3882621, 0, 0, 0)
    (p,) = _plan(prog, chain, frame=far)
    assert p.failure['kind'] == 'unreachable'
    assert p.failure['source']['line'] >= 15
    assert len(p.failure['location_world_xyz']) == 3
    assert len(p.remainder_world) > 10


# ------------------------------------------------------------------ artifact identity
def test_artifact_ids(chain, tmp_path):
    src = os.path.join(FIX, 'multiop_arcs.nc')
    prog = parse(src)
    plans = _plan(prog, chain)
    ctx = artifact.make_context(
        src,
        dict(name='table', pose=[1, 2, 3, 0, 0, 0, 1]),
        dict(name='', pose=None),
        open(os.path.join(FIX, 'za6.urdf')).read(),
        ['j%d' % i for i in range(6)],
        VLIM,
        ALIM,
        PlanOptions().as_dict(),
    )
    h = artifact.context_hash(ctx)
    assert h == artifact.context_hash(dict(ctx))
    art = artifact.make_artifact(
        ctx, h, ['j%d' % i for i in range(6)], plans, prog, 'multiop_arcs.nc'
    )
    assert artifact.verify_artifact_id(art)
    art['operations'][0]['q'][5][0] += 1e-3
    assert not artifact.verify_artifact_id(art)


def test_cache_round_trip_and_prune(chain, tmp_path, monkeypatch):
    monkeypatch.setattr(artifact, 'CACHE_DIR', str(tmp_path))
    src = os.path.join(FIX, 'multiop_arcs.nc')
    prog = parse(src)
    plans = _plan(prog, chain)
    names = ['j%d' % i for i in range(6)]
    arts = []
    for k in range(3):  # three contexts: same plan, different keys
        ctx = artifact.make_context(
            src,
            dict(name='table', pose=[k, 0, 0, 0, 0, 0, 1]),
            dict(name='', pose=None),
            '<robot/>',
            names,
            VLIM,
            ALIM,
            PlanOptions().as_dict(),
        )
        art = artifact.make_artifact(
            ctx,
            artifact.context_hash(ctx),
            names,
            plans,
            prog,
            'multiop_arcs.nc',
        )
        artifact.save_cached(art)
        arts.append(art)
    got = artifact.load_cached(arts[0]['context_hash'])
    assert np.array_equal(
        got['operations'][1]['q'], np.asarray(arts[0]['operations'][1]['q'])
    )
    (tmp_path / 'old.json').write_text('{}')  # older format: no arrays
    os.utime(
        artifact.cache_path(arts[1]['context_hash']), (0, 0)
    )  # least recently used
    files = {
        a['artifact_id']: (
            artifact.cache_path(a['context_hash']),
            artifact.arrays_path(a['context_hash'], a['artifact_id']),
        )
        for a in arts
    }
    kept = [files[a['artifact_id']] for a in (arts[0], arts[2])]
    artifact.prune_cache(
        max_bytes=sum(os.path.getsize(f) for fs in kept for f in fs)
    )
    assert sorted(os.listdir(tmp_path)) == sorted(
        os.path.basename(f) for fs in kept for f in fs
    )


def test_planner_source_hash_is_stable():
    assert artifact._planner_source_hash() == artifact.PLANNER_SOURCE_SHA256


def test_ik_wraps_revolute_joints_into_limits(chain):
    # a solution reported with J5 beyond +180 deg must come back as the equivalent angle within limits
    q = np.radians([-30.0, 20.0, 40.0, 0.0, -103.0, 100.0])
    f = chain.fk(q)
    seed = q.copy()
    seed[4] += 2 * math.pi  # seed J5 at +257 deg
    sol = chain.ik(f, seed, max_step=10.0)
    assert chain.lower[4] <= sol[4] <= chain.upper[4]
    assert abs(sol[4] - q[4]) < 1e-6


def test_first_operation_configuration_is_deterministic(chain):
    prog = parse(os.path.join(FIX, 'logo.nc'))
    moves = [m for m in prog.moves if m.op == 0]
    a = plan_operation_any_config(
        0,
        moves,
        0.0254,
        chain,
        lambda f: TABLE * f,
        None,
        VLIM,
        ALIM,
        PlanOptions(spin_deg=-150.0),
        't.nc',
    )
    b = plan_operation_any_config(
        0,
        moves,
        0.0254,
        chain,
        lambda f: TABLE * f,
        None,
        VLIM,
        ALIM,
        PlanOptions(spin_deg=-150.0),
        't.nc',
    )
    assert a.failure is None and b.failure is None
    assert np.allclose(a.q, b.q)


def test_parse_full_circle_rule_matches_linuxcnc(tmp_path):
    # LinuxCNC: an arc whose angle is below 1e-6 rad is a full circle; a few-micron gap is a real (tiny or
    # almost-full) arc, exactly as PathPilot's interpreter executes it
    def sweep(end_x, end_y, g='G3'):
        prog = parse(
            _write(
                tmp_path,
                f'G21\nG0 X10 Y0 Z1\n{g} X{end_x:.6f} Y{end_y:.6f} I-10 J0 F100\n',
            )
        )
        return prog.moves[0].sweep

    assert abs(sweep(10, 0) - 2 * math.pi) < 1e-12
    assert abs(sweep(10, 0, 'G2') + 2 * math.pi) < 1e-12
    assert 0 < sweep(10, 0.00003) < 1e-5  # ends just ahead (CCW): tiny arc
    assert (
        2 * math.pi - 1e-5 < sweep(10, -0.00003) < 2 * math.pi
    )  # ends just behind: almost a full circle


# ------------------------------------------------------------------ path modes (G64 P / G61 / G61.1)
def test_parse_path_modes_per_move(tmp_path):
    prog = parse(
        _write(
            tmp_path,
            'G21\nG0 X0 Y0 Z5\nG1 Z0 F100\nG64 P0.1 Q0.01\nG1 X10\nG61\nG1 Y10\n'
            'G61.1\nG1 X0\nG64\nG1 Y0\nG64 P0\nG1 X5\n',
        )
    )
    assert [m.path_mode for m in prog.moves] == [
        ('blend', None),
        ('blend', 0.1),
        ('exact_path',),
        ('exact_stop',),
        ('blend', None),
        ('blend', None),
    ]
    assert prog.events == []  # G64's P and Q are not non-motion events
    assert {m.op for m in prog.moves} == {
        0
    }  # ... and do not split the operation
    texts = [n['text'] for n in prog.notes]
    assert any('Q0.01' in t for t in texts) and any('P0' in t for t in texts)


def test_parse_g64_words_not_mistaken(tmp_path):
    # R on a G64 line is PathPilot's contour tolerance, not an R-form arc
    prog = parse(
        _write(tmp_path, 'G20\nG64 P0.001 R0.0001 L2\nG0 X0 Y0 Z1\nG1 X1 F10\n')
    )
    assert prog.moves[0].path_mode == ('blend', 0.001)
    with pytest.raises(GCodeError, match='negative'):
        parse(_write(tmp_path, 'G20\nG64 P-0.001\nG0 X0 Y0 Z1\n'))


SQUARE = 'G21\n{mode}\nG0 X0 Y0 Z10\nG1 Z0 F300\nG1 X40 F3000\nG1 Y40\nG1 X0\nG1 Y0\nG1 Z10 F300\n'


def _square(tmp_path, chain, mode):
    prog = parse(
        _write(
            tmp_path, SQUARE.format(mode=mode), name=f'sq{abs(hash(mode))}.nc'
        )
    )
    (p,) = _plan(prog, chain, opts=PlanOptions(spin_deg=-150.0))
    assert p.failure is None
    return prog, p


def _tcp_user(chain, p, frame=TABLE):
    inv = frame.Inverse()
    return np.array([list((inv * chain.fk(q)).p) for q in p.q])


def _dist_to_polyline(X, P):
    from robot_command.gcode.blending import polyline_distance

    return polyline_distance(X, np.asarray(P, float))


@pytest.mark.parametrize(
    'mode, tol', [('G64 P0.5', 0.5e-3), ('G64 P0.05', 0.05e-3), ('', 0.0508e-3)]
)
def test_plan_g64_blends_corners_within_tolerance(tmp_path, chain, mode, tol):
    prog, p = _square(tmp_path, chain, mode)
    v = p.verification
    assert v['stops'] == 0  # one continuous motion
    assert v['blends'] == 5  # plunge, 3 square corners, retract
    assert v['blend_deviation_max_m'] <= tol
    assert v['max_joint_vel_frac'] <= 1.0 and v['max_joint_acc_frac'] <= 1.0
    # independent: TCP (FK of the samples) vs the programmed path
    P = np.array([prog.moves[0].start] + [m.end for m in prog.moves]) * 1e-3
    assert _dist_to_polyline(_tcp_user(chain, p), P).max() <= tol + 2e-6
    # never at rest between the start and the end
    spd = np.linalg.norm(
        np.diff(_tcp_user(chain, p), axis=0), axis=1
    ) / np.diff(p.t)
    inner = (p.t[1:] > 0.3) & (p.t[1:] < p.t[-1] - 0.3)
    assert spd[inner].min() > 1e-3  # > 1 mm/s through every corner


def test_plan_g61_stops_at_corners_and_is_exact(tmp_path, chain):
    prog, p = _square(tmp_path, chain, 'G61')
    v = p.verification
    assert v['blends'] == 0 and v['stops'] == 5
    P = np.array([prog.moves[0].start] + [m.end for m in prog.moves]) * 1e-3
    assert _dist_to_polyline(_tcp_user(chain, p), P).max() < 2e-6
    _, blended = _square(tmp_path, chain, 'G64 P0.5')
    assert blended.verification['duration_s'] < v['duration_s']


def test_plan_g61_1_stops_at_every_move_end(tmp_path, chain):
    # two collinear moves: G61 runs through, G61.1 stops between them
    body = 'G21\n{mode}\nG0 X0 Y0 Z10\nG1 Z0 F300\nG1 X20 F3000\nG1 X40\n'
    plans = {}
    for mode in ('G61', 'G61.1'):
        prog = parse(
            _write(tmp_path, body.format(mode=mode), name=f'c{len(mode)}.nc')
        )
        (plans[mode],) = _plan(prog, chain)
    assert plans['G61'].verification['stops'] == 1  # the plunge corner only
    assert plans['G61.1'].verification['stops'] == 2


def test_parse_spiral_arc_and_centerline_comp(tmp_path):
    # Fusion arcs whose end radius differs slightly from the start radius run as spirals (LinuxCNC);
    # PathPilot centerline compensation (G41.2 D) changes nothing on the robot and is not an event
    from robot_command.gcode.parser import arc_points

    prog = parse(
        _write(
            tmp_path,
            'G20\nG91.1\nG0 X0 Y0 Z1\nG1 G41.2 X0.05712 Y0 D2 F10\n'
            'G3 X-0.05694 Y0 I-0.05712 J0\nG40 G1 X0 Y0\n',
        )
    )
    assert prog.events == [] and len(prog.moves) == 3
    arc = prog.moves[1]
    pts = np.array(arc_points(arc, 1e-6))
    assert np.allclose(pts[-1], arc.end)
    r = np.hypot(pts[:, 0] - arc.centre[0], pts[:, 1] - arc.centre[1])
    assert np.all(
        np.diff(r) <= 1e-12
    )  # radius shrinks monotonically to the end
    with pytest.raises(GCodeError, match='radius differs'):
        parse(
            _write(
                tmp_path, 'G20\nG91.1\nG0 X0 Y0 Z1\nG3 X-0.95 Y0 I-1 J0 F10\n'
            )
        )


def test_retime_does_not_depend_on_the_unit_of_s():
    """The same speed profile on a path measured in tiny units (a few micrometres) times the same:
    the floor that keeps retime away from division by zero is relative to the profile.
    """
    from robot_command.gcode.planner import retime

    n = 200
    s = np.linspace(0.0, 1.0, n)
    Q = np.column_stack([s, s**2, np.sin(s)])
    sdot = np.sqrt(
        np.minimum(2 * s, 2 * (1 - s))
    )  # rest to rest, constant acceleration
    t1, q1, _, _, s1 = retime(Q, sdot, s, PlanOptions())
    k = 1e-5
    t2, q2, _, _, s2 = retime(Q, k * sdot, k * s, PlanOptions())
    assert t2[-1] == pytest.approx(t1[-1], rel=1e-6)
    assert np.allclose(q2, q1, atol=1e-9) and np.allclose(s2, k * s1)
