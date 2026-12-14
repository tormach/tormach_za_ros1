"""Offline tests for tormach_planner sequences with blends (seq.py). No ROS master, no robot."""

import math
import os

import numpy as np
import pytest

PyKDL = pytest.importorskip('PyKDL')
from scipy.interpolate import CubicSpline  # noqa: E402

from robot_command.gcode import planner as PL  # noqa: E402
from robot_command.gcode.kinematics import Chain  # noqa: E402
from robot_command.gcode.planner import PlanOptions  # noqa: E402
from robot_command.tormach_planner import seq  # noqa: E402
from robot_command.tormach_planner.paths import CircPath, LinePath  # noqa: E402
from robot_command.tormach_planner.seq import (  # noqa: E402
    CartBlend,
    SeqItem,
    plan_sequence,
)
from robot_command.tormach_planner.single import (  # noqa: E402
    PlanError,
    ToolChain,
    plan_joint,
    plan_single,
)

kdl = PyKDL

# ZA6 fixture URDF, test limits (as test_single_moves.py)
FIX = os.path.join(os.path.dirname(__file__), '..', 'gcode', 'fixtures')
SEED = np.radians([-32.3, 14.0, 52.1, 0.0, 23.9, 117.7])
VLIM = np.array([1.8, 2.8, 3.5, 4.0, 5.2, 8.4])
ALIM = np.array([6.0, 10.0, 12.0, 40.0, 48.0, 80.0])
CART = dict(
    max_trans_vel=1.0, max_trans_acc=2.25, max_trans_dec=-5.0, max_rot_vel=1.57
)
TOOL = kdl.Frame(
    kdl.Rotation.RPY(0, math.radians(30), 0), kdl.Vector(0.05, 0, 0.2)
)
# blend_test.py section 3 (Pilz blend kicks, 2026-11-01): A -> B -> C -> A, 30 mm, 250 mm/s
WA = np.radians([0.000, 9.923, 46.332, -0.013, 4.741, 0.018])
WB = np.radians([0.000, 19.903, 32.104, -0.004, 8.989, 0.008])
WC = np.radians([-30.000, 19.903, 32.104, -0.004, 8.989, 0.008])


def make_chain():
    with open(os.path.join(FIX, 'za6.urdf')) as f:
        return Chain(f.read())


def off(f, dx=0.0, dy=0.0, dz=0.0, rx=0.0, ry=0.0, rz=0.0):
    return kdl.Frame(
        f.M * kdl.Rotation.RPY(rx, ry, rz), f.p + kdl.Vector(dx, dy, dz)
    )


def square(f0, side=0.15, r=0.02, vel=0.25, acc=1.0, rot=0.0):
    """Closed square in the XY plane, four movel, blended corners (last one stops)."""
    pts = [(side, 0), (side, side), (0, side), (0, 0)]
    return [
        ('line', off(f0, dx=x, dy=y, rz=rot * (i + 1)), None, vel, acc, r)
        for i, (x, y) in enumerate(pts)
    ]


OPTS = PlanOptions()
JLIM = OPTS.jerk_factor * ALIM / OPTS.jerk_window


@pytest.fixture(scope='module')
def chain():
    return make_chain()


def _plan(items, chain, q0=SEED):
    return plan_sequence(items, chain, q0, VLIM, ALIM, CART, OPTS)


def _tcp(chain, Q):
    return np.array([list(chain.fk(q).p) for q in Q])


def _speed(chain, r):
    P = _tcp(chain, r['q'])
    return np.linalg.norm(np.gradient(P, r['t'], axis=0), axis=1)


def _check_smooth(r):
    """q, qd, qdd consistent and continuous: no velocity steps (a kick shows as |dqd/dt| far above the
    acceleration limit), no acceleration steps beyond the soft jerk bound, positions integrate the
    velocities, controller interpolation within 95 % of the limits, rest at both ends.
    """
    t, q, qd, qdd = r['t'], r['q'], r['qd'], r['qdd']
    dt = np.diff(t)[:, None]
    assert np.all(dt > 0)
    assert np.max(np.abs(np.diff(qd, axis=0)) / dt / ALIM) <= 0.96
    assert np.max(np.abs(np.diff(qdd, axis=0)) / dt / JLIM) <= 1.0
    # (a sanity bound, far below what the jerk limit allows over one sample interval; the joint
    # spline follows the sharp joint-space blends of wrist-heavy movej corners exactly now)
    assert (
        np.max(np.abs(np.diff(q, axis=0) / dt - 0.5 * (qd[1:] + qd[:-1])))
        < 1e-2
    )
    assert max(r['ratios'][:2]) <= 0.95 + 1e-9
    assert np.allclose(qd[[0, -1]], 0) and np.allclose(qdd[[0, -1]], 0)


# ------------------------------------------------------------------ building blocks
def test_topp_per_sample_arrays_are_core_topp(chain):
    """planner.topp with per-sample limit arrays (as seq uses it), constant values and g = 1, gives
    exactly the result of the scalar/per-joint call (run_gcode, plan_single)."""
    f0 = chain.fk(SEED)
    path = LinePath(f0, off(f0, dx=0.2, dy=0.05, rz=0.4), CART)
    from robot_command.tormach_planner.single import _ik_samples

    u, Q = _ik_samples(path, chain, SEED, 0.05)
    xyz, n = path.xyz(u), len(u)
    asc = np.linspace(0.6, 1.0, n)
    a = PL.topp(Q, u, xyz, 0.3, VLIM * 0.9, ALIM * 0.93, 2.0, asc)
    b = PL.topp(
        Q,
        u,
        xyz,
        np.full(n, 0.3),
        np.tile(VLIM * 0.9, (n, 1)),
        ALIM * 0.93 * asc[:, None],
        2.0 * asc,
        1.0,
        np.ones(n),
    )
    assert np.array_equal(a[0], b[0]) and a[1] == b[1]


def test_right_jacobian():
    """Body angular velocity of exp(phi(t)) equals _jr(phi) phi' (orientation blend end rates)."""
    phi0, dphi = np.array([0.3, -0.5, 0.8]), np.array([0.2, 0.7, -0.4])
    h = 1e-3  # central difference; KDL's GetRotAngle loses precision for tiny angles
    Ra, Rb = seq._exp(phi0 - h * dphi), seq._exp(phi0 + h * dphi)
    w_num = seq._rotvec(Ra.Inverse() * Rb) / (2 * h)
    assert np.allclose(w_num, seq._jr(phi0) @ dphi, atol=1e-4)


def test_cart_blend_is_g2_and_in_sphere(chain):
    """Line -> arc corner: the blend leaves the line with zero curvature and joins the arc with its
    curvature 1/R, and stays inside the sphere."""
    f0 = chain.fk(SEED)
    f1 = off(f0, dx=0.1)
    pin = LinePath(f0, f1, CART)
    p1 = np.array(list(f1.p))
    pout = CircPath(
        f1, p1 + [0.05, 0.05, 0], off(f0, dx=0.2), CART
    )  # half circle, R = 0.05
    b = CartBlend(pin, pout, p1, 0.02)
    k = PL.bl.bezier_curvature(b.C, np.array([0.0, 1.0]))
    assert k[0] < 1e-9 and abs(k[1] - 1 / pout.r) < 1e-6
    X = b.xyz(np.linspace(0, b.U, 500))
    assert np.max(np.linalg.norm(X - p1, axis=1)) <= 0.02 * (1 + 1e-9)


# ------------------------------------------------------------------ equivalence with single moves
def test_single_item_is_plan_single(chain):
    tc = ToolChain(chain, TOOL)
    f0 = tc.fk(SEED)
    f1 = off(f0, dx=0.1, dy=-0.05, rz=math.radians(40), rx=math.radians(15))
    a = plan_single(
        LinePath(f0, f1, CART), tc, SEED, VLIM, ALIM, CART, 0.5, 0.5, OPTS
    )
    b = plan_sequence(
        [('line', f1, None, 0.5, 0.5, 0.0)], tc, SEED, VLIM, ALIM, CART, OPTS
    )
    assert abs(a['duration'] - b['duration']) < 1e-12
    assert np.array_equal(a['q'], b['q'])


def test_single_movej_close_to_plan_joint(chain):
    q1 = SEED + np.radians([20, -10, -15, 30, -20, 45])
    a = plan_joint(SEED, q1, VLIM, ALIM, 0.5, 0.5, OPTS)
    b = _plan([('joint', q1, None, 0.5, 0.5, 0.0)], chain)
    assert np.allclose(b['q'][-1], q1, atol=1e-9)
    assert abs(b['duration'] / a['duration'] - 1) < 0.05
    _check_smooth(b)


def test_radius_zero_is_separate_stops(chain):
    """Radius 0 everywhere: exact stops; same trajectory as the moves planned one by one."""
    f0 = chain.fk(SEED)
    items = square(f0, r=0.0)
    r = _plan(items, chain)
    assert r['n_groups'] == 4 and not r['warnings']
    total, q, f_prev = 0.0, SEED, f0
    for it in items:
        s = plan_single(
            LinePath(f_prev, it[1], CART),
            chain,
            q,
            VLIM,
            ALIM,
            CART,
            it[3],
            it[4],
            OPTS,
        )
        total += s['duration']
        q, f_prev = s['q'][-1], it[1]
    assert abs(r['duration'] - total) < 1e-9
    # at each programmed corner the robot is at rest, exactly there
    for rec, it in zip(r['items'], items):
        i = int(np.argmin(np.abs(r['t'] - rec['t1'])))
        assert abs(r['t'][i] - rec['t1']) < 1e-6
        assert np.allclose(r['qd'][i], 0) and np.allclose(r['qdd'][i], 0)
        assert (chain.fk(r['q'][i]).p - it[1].p).Norm() < 2e-6
    _check_smooth(r)


# ------------------------------------------------------------------ blends
def test_blended_square(chain):
    f0 = chain.fk(SEED)
    stop = _plan(square(f0, r=0.0), chain)
    r = _plan(square(f0, r=0.02), chain)
    _check_smooth(r)
    assert r['n_groups'] == 1
    assert [c['rule'] for c in r['corners']] == ['blend'] * 3
    assert (
        r['pos_dev_m'] < 1e-5
    )  # on the programmed lines outside the blend spheres
    assert r['blend_dist_ratio'] <= 1.0 + 1e-4  # inside the blend spheres
    assert r['duration'] < 0.9 * stop['duration']
    assert r['tcp_speed_max'] <= 0.25 * 1.02
    # never further from the corner than r; touches the lines again outside it
    P = _tcp(chain, r['q'])
    corners = [np.array(list(it[1].p)) for it in square(f0)]
    for c, rec in zip(r['corners'], r['items']):
        sel = (r['t'] > c['t0']) & (r['t'] < c['t1'])
        d = np.linalg.norm(P[sel] - corners[c['item']], axis=1)
        assert (
            d.max() <= 0.02 + 1e-6 and d.min() > 0.005
        )  # rounded, not through the corner


@pytest.mark.parametrize('angle', [10, 30, 60])
def test_no_speed_dip_at_gentle_corner(chain, angle):
    """At a gentle corner within the lateral acceleration limit the TCP keeps the programmed speed
    (an absolute feed: full joint limits) through the blend; entry and exit are kick-free (speed
    stays flat around them).
    """
    f0 = chain.fk(SEED)
    a = math.radians(angle)
    v = 0.1
    items = [
        SeqItem('line', off(f0, dx=0.15), None, v, 1.0, 0.03, jvel=1.0),
        SeqItem(
            'line',
            off(f0, dx=0.15 + 0.15 * math.cos(a), dy=0.15 * math.sin(a)),
            None,
            v,
            1.0,
            0,
            jvel=1.0,
        ),
    ]
    r = _plan(items, chain)
    _check_smooth(r)
    spd = _speed(chain, r)
    c = r['corners'][0]
    win = (r['t'] >= c['t0'] - 0.1) & (r['t'] <= c['t1'] + 0.1)
    assert spd[win].min() >= 0.98 * v and spd[win].max() <= 1.02 * v


def test_sharp_corner_slows_smoothly(chain):
    """blend_test.py section 3 (where Pilz kicked): 30 mm blends at 250 mm/s. The corner speed dips
    (lateral acceleration), but without velocity steps."""
    fA, fB, fC = chain.fk(WA), chain.fk(WB), chain.fk(WC)
    items = [
        ('line', fB, None, 0.25, 1.0, 0.03),
        ('line', fC, None, 0.25, 1.0, 0.03),
        ('line', fA, None, 0.25, 1.0, 0.0),
    ]
    r = _plan(items, chain, WA)
    _check_smooth(r)
    assert r['blend_dist_ratio'] <= 1 + 1e-4 and r['pos_dev_m'] < 1e-5
    stop = _plan([it[:5] + (0.0,) for it in items], chain, WA)
    assert r['duration'] < stop['duration']


def test_tiny_blends_between_short_moves_cost_little(chain):
    """Lead-out, short move, lead-in (CAM output) with 0.1 mm blends at the 90 deg corners: the
    corners are nearly stops, and the moves between them reach about the speed they reach between
    exact stops. (The densely sampled small blends once spread their slow-down over the whole run:
    more than twice the time of exact stops.)"""
    f0 = chain.fk(WA)
    items = [
        ('line', off(f0, dz=0.005), None, 0.2, 0.5, 1e-4),
        ('line', off(f0, dx=0.01, dz=0.005), None, 0.4, 0.5, 1e-4),
        ('line', off(f0, dx=0.01), None, 0.2, 0.5, 0.0),
    ]
    r = _plan(items, chain, WA)
    assert r['n_groups'] == 1
    stop = _plan([it[:5] + (0.0,) for it in items], chain, WA)
    assert r['duration'] < 1.25 * stop['duration']


def test_topp_smooth_arc_on_uniform_grid_is_the_default(chain):
    f0 = chain.fk(SEED)
    path = LinePath(f0, off(f0, dx=0.1, dy=0.05), CART)
    from robot_command.tormach_planner.single import _ik_samples

    u, Q = _ik_samples(path, chain, SEED, 0.05)
    xyz = path.xyz(u)
    a = PL.topp(Q, u, xyz, 0.3, VLIM, ALIM, 2.0)
    b = PL.topp(Q, u, xyz, 0.3, VLIM, ALIM, 2.0, smooth_arc=True)
    assert np.array_equal(a[0], b[0])


def test_per_item_feed(chain):
    """Each item runs at its own velocity; the blend transitions between them."""
    fA, fB, fC = chain.fk(WA), chain.fk(WB), chain.fk(WC)
    # B -> C rotates the tool more than it translates: the rotation (at most vs * max_rot_vel), not
    # the feed, sets its TCP speed
    bc = LinePath(fB, fC, CART)
    v_bc = 0.05 * min(
        CART['max_trans_vel'], CART['max_rot_vel'] * bc.L / bc.theta
    )
    items = [
        ('line', fB, None, 0.25, 1.0, 0.03),
        ('line', fC, None, 0.05, 1.0, 0.03),
        ('line', fA, None, 0.25, 1.0, 0.0),
    ]
    r = _plan(items, chain, WA)
    _check_smooth(r)
    spd = _speed(chain, r)
    rec = r['items'][1]
    mid = (r['t'] > rec['t0'] + 0.5) & (r['t'] < rec['t1'] - 0.5)
    assert (
        abs(spd[mid].max() - v_bc) < 0.002
        and abs(spd[mid].min() - v_bc) < 0.002
    )
    assert spd.max() <= 0.25 * 1.02 and spd.max() > 0.24


def test_tool_frame_blend(chain):
    """With a tool, the TCP (not tool0) follows the lines and the blends."""
    tc = ToolChain(chain, TOOL)
    f0 = tc.fk(SEED)
    items = square(f0, side=0.12, r=0.02, vel=0.2, rot=math.radians(10))
    r = plan_sequence(items, tc, SEED, VLIM, ALIM, CART, OPTS)
    _check_smooth(r)
    assert r['pos_dev_m'] < 1e-5 and r['rot_dev_rad'] < 1e-4
    assert r['blend_dist_ratio'] <= 1 + 1e-4
    P_tcp, P_flange = _tcp(tc, r['q']), _tcp(chain, r['q'])
    assert np.linalg.norm(P_tcp[-1] - np.array(list(items[-1][1].p))) < 1e-5
    assert np.ptp(P_tcp[:, 2]) < 1e-5  # the square is flat in the TCP ...
    assert np.ptp(P_flange[:, 2]) > 1e-3  # ... and not at tool0


def test_orientation_blend_continuous(chain):
    """Rotating items: orientation continuous through the blends, rotation speed within the limit."""
    f0 = chain.fk(SEED)
    items = [
        ('line', off(f0, dx=0.1, rz=0.3), None, 0.3, 1.0, 0.03),
        (
            'line',
            off(f0, dx=0.1, dy=0.1, rz=-0.2, rx=0.2),
            None,
            0.3,
            1.0,
            0.03,
        ),
        ('line', off(f0, dy=0.1), None, 0.3, 1.0, 0.0),
    ]
    r = _plan(items, chain)
    _check_smooth(r)
    assert r['rot_dev_rad'] < 1e-4 and r['pos_dev_m'] < 1e-5
    F = [chain.fk(q) for q in r['q']]
    w = np.array(
        [seq._rot_angle(F[i].M, F[i + 1].M) for i in range(len(F) - 1)]
    ) / np.diff(r['t'])
    assert w.max() <= CART['max_rot_vel'] * 1.02
    assert (
        np.max(np.abs(np.diff(w, 2))) < 0.02
    )  # no angular velocity step (4 ms samples)


def test_line_arc_line(chain):
    f0 = chain.fk(SEED)
    f1 = off(f0, dx=0.1)
    p1 = np.array(list(f1.p))
    items = [
        ('line', f1, None, 0.2, 1.0, 0.02),
        ('circ', off(f0, dx=0.2), p1 + [0.05, 0.05, 0], 0.2, 1.0, 0.02),
        ('line', off(f0, dx=0.2, dy=-0.1), None, 0.2, 1.0, 0.0),
    ]
    r = _plan(items, chain)
    _check_smooth(r)
    assert r['pos_dev_m'] < 1e-5 and r['blend_dist_ratio'] <= 1 + 1e-4
    assert [c['kind'] for c in r['corners']] == ['cblend', 'cblend']


def test_mixed_movej_movel_movec(chain):
    """movej items blend in joint space; the TCP stays inside the sphere of each blended corner."""
    q1 = SEED + np.radians([20, -5, 5, 0, 10, 0])
    f1 = chain.fk(q1)
    p1 = np.array(list(f1.p))
    items = [
        SeqItem('joint', q1, None, 0.5, 0.5, 0.03),
        SeqItem('line', off(f1, dx=0.1, rz=0.3), None, 0.3, 1.0, 0.02),
        SeqItem(
            'circ',
            off(f1, dx=0.2, dy=0.1, rz=0.3),
            p1 + [0.1707, 0.0293, 0],
            0.3,
            1.0,
            0.02,
        ),
        SeqItem('joint', SEED, None, 0.5, 0.5, 0.0),
    ]
    r = _plan(items, chain)
    _check_smooth(r)
    assert [c['kind'] for c in r['corners']] == ['jblend', 'cblend', 'jblend']
    assert r['blend_dist_ratio'] <= 1 + 1e-4 and r['pos_dev_m'] < 1e-5
    assert np.allclose(r['q'][-1], SEED, atol=1e-9)
    stop = _plan(
        [
            SeqItem(i.kind, i.target, i.interim, i.vel, i.acc, 0.0)
            for i in items
        ],
        chain,
    )
    assert r['duration'] < stop['duration']


def test_movej_movej_blend(chain):
    q1 = SEED + np.radians([25, 0, 0, 0, 0, 0])
    q2 = q1 + np.radians([0, 10, -10, 0, 0, 0])
    r = _plan(
        [
            ('joint', q1, None, 0.5, 1.0, 0.05),
            ('joint', q2, None, 0.5, 1.0, 0.0),
        ],
        chain,
    )
    _check_smooth(r)
    assert (
        r['corners'][0]['kind'] == 'jblend'
        and r['blend_dist_ratio'] <= 1 + 1e-4
    )


def _qframe(p):
    """Frame from (x, y, z, qx, qy, qz, qw)."""
    return kdl.Frame(kdl.Rotation.Quaternion(*p[3:]), kdl.Vector(*p[:3]))


# movel <-> movej corners where the TCP moves only ~0.08-0.19 m per unit of movej progress u
# (R_J x leading joint angle) against 1 on the line (vs_pilz sweep 2026-11-14, seqs 219 and 227).
# A joint-space blend matching dq/du of both sides bulged out of the sphere by 1.06-2.1 x r at every
# radius, so all r x 0.7 retries failed and the corners became exact stops.
JB_219 = dict(
    q0=[
        -0.4185085618470782,
        0.2552810817555885,
        0.835,
        0.24940502531292846,
        0.02783405939795358,
        0.26090910915711946,
    ],
    items=[
        (
            'line',
            [
                0.3751343483429632,
                -0.29985458937066634,
                0.5586781274759252,
                0.8658480155524434,
                -0.480766594196596,
                0.11616794417882995,
                -0.07533727240725875,
            ],
            0.18189961571448698,
        ),
        (
            'joint',
            [
                -0.7309916059474165,
                0.1869990848091235,
                0.41128718705178713,
                0.18567198695274512,
                1.0376414531690132,
                0.5010672040065617,
            ],
            0.2550939896644063,
        ),
        (
            'line',
            [
                0.41112900152395526,
                -0.21732442805178082,
                0.5454239073152534,
                0.7411954877907329,
                -0.6459463622267786,
                -0.046569667897436884,
                -0.17667431062995886,
            ],
            0.27829279211076324,
        ),
    ],
)
JB_227 = dict(  # items 2-4 of seq 227 (line -> movej -> line), from the end of item 1
    q0=[
        -0.8621793804331964,
        0.41424779974333237,
        0.5825028451806058,
        -1.3826925471461033,
        0.8811416657639967,
        0.15304981135667906,
    ],
    items=[
        (
            'line',
            [
                0.18286790973566425,
                -0.39939884533290915,
                0.5501136092004624,
                0.896768543138439,
                0.04601456661687783,
                -0.2577155547324095,
                0.3567513595564689,
            ],
            0.14743108030816013,
        ),
        (
            'joint',
            [
                -1.0445178928264773,
                -0.026579353148210222,
                0.6295552255001667,
                -0.9806828686637434,
                0.49553871553812984,
                -0.8340688989469991,
            ],
            0.49950256220253897,
        ),
        (
            'line',
            [
                0.13008206504826594,
                -0.5059159228339898,
                0.5241472062684137,
                0.8979773061474632,
                0.11786397266255627,
                -0.16555111698147779,
                0.3903045852389266,
            ],
            0.14743108030816013,
        ),
    ],
)


def _joint_line_dev(r, k, q0, q1):
    """Largest distance (rad) of the output samples of item k, outside its blends, from the
    straight joint line q0 -> q1 (the controller's interpolation between samples included).
    """
    rec = r['items'][k]
    t = np.linspace(rec['t0'], rec['t1'], 4000)
    for c in r['corners']:
        if c['rule'] == 'blend' and c['item'] in (k - 1, k):
            t = t[(t < c['t0']) | (t > c['t1'])]
    Q = CubicSpline(r['t'], r['q'], axis=0)(t)
    d = q1 - q0
    s = (Q - q0) @ d / (d @ d)
    return float(np.max(np.linalg.norm(Q - (q0 + s[:, None] * d), axis=1)))


def test_movej_stays_on_its_joint_line_next_to_a_blend(chain):
    """The group's joint spline rang back from a strongly curved joint-space blend into the movej
    samples beside it, so the movej ran up to about 1 mrad off its straight joint line (stress test
    case 200485); the movej samples are now refined against the exact joint line.
    """
    q0 = np.array(
        [-1.1488680230680812, -0.5965897498978132, -1.4880410551040657]
        + [-2.689394292523652, 0.2523915528163676, -0.1544502069014837]
    )
    qa = np.array(
        [-1.1835505841561702, -0.6355422515398675, -1.4317620677192135]
        + [-2.748676704402581, 0.2751294715632984, -0.16864487955808755]
    )
    qb = np.array(
        [-0.8260150750467633, -0.978867289392268, -1.7552069580025096]
        + [-2.4791776998734005, 0.3189246216551302, -0.08055874044858397]
    )
    f1 = kdl.Frame(
        kdl.Rotation.Quaternion(
            -0.3565763621580172,
            -0.5460527224705387,
            -0.038830979834667344,
            0.757081156308719,
        ),
        kdl.Vector(-0.5993265304644596, 0.6134032396194184, 0.8461286693738487),
    )
    r = 0.010124105072911175
    items = [
        ('joint', qa, None, 0.065, 1.0, r),
        ('joint', qb, None, 0.216, 1.0, r),
        ('line', f1, None, 0.216, 1.0, 0.0),
    ]
    r = _plan(items, chain, q0)
    assert [c['rule'] for c in r['corners']] == ['blend', 'blend']
    # a few times the refinement's midpoint tolerance (seq.JOINT_TOL_RAD), far below the 1 mrad
    # of the bug
    assert _joint_line_dev(r, 0, q0, qa) < 5e-6
    assert _joint_line_dev(r, 1, qa, qb) < 5e-6
    _check_smooth(r)


@pytest.mark.parametrize('case', [JB_219, JB_227], ids=['seq219', 'seq227'])
def test_jblend_mismatched_tcp_rate_blends(chain, case):
    """Regression: movel <-> movej corners whose sides move the TCP at very different rates per unit
    u are blended (inside the sphere, C2), not turned into stops."""
    items = []
    for kind, tgt, vel in case['items']:
        items.append(
            SeqItem(
                kind,
                np.array(tgt) if kind == 'joint' else _qframe(tgt),
                None,
                vel,
                0.5,
                0.02,
            )
        )
    r = _plan(items, chain, np.array(case['q0']))
    _check_smooth(r)
    assert [c['rule'] for c in r['corners']] == ['blend', 'blend']
    assert [c['kind'] for c in r['corners']] == ['jblend', 'jblend']
    assert not any('robot stops' in w for w in r['warnings'])
    assert r['blend_dist_ratio'] <= 1 + 1e-4 and r['pos_dev_m'] < 1e-5
    stop = _plan(
        [SeqItem(i.kind, i.target, None, i.vel, i.acc, 0.0) for i in items],
        chain,
        np.array(case['q0']),
    )
    assert r['duration'] < stop['duration']


def test_jblend_progress_map_is_c2():
    """JointBlend: q, dq/du and d2q/du2 at both ends equal the neighbours' although the end
    tangents are rescaled (lam_a != lam_b); tau_of inverts u_of_tau."""
    rng = np.random.default_rng(3)
    qa, da, dda, db, ddb = (rng.normal(size=6) for _ in range(5))
    qb = qa + 0.1 * rng.normal(size=6)
    jb = seq.JointBlend(
        qa, da, dda, qb, db, ddb, 0.02, 0.2, np.zeros(3), 0.01, 0.01, 0.1
    )
    assert jb.U == pytest.approx(0.11)
    uu = np.linspace(0, jb.U, 101)
    assert np.allclose(jb.u_of_tau(jb.tau_of(uu)), uu, atol=1e-14)
    assert np.all(np.diff(jb.tau_of(uu)) > 0)
    # chain rule at the ends, with tau-derivatives of q(tau) and u(tau) by central differences
    # (both are low-order polynomials in tau; a difference in u would be dominated by the large
    # d3q/du3 near the end with the small lam)
    h = 1e-4
    for t0, q0, d0, dd0 in ((0.0, qa, da, dda), (1.0, qb, db, ddb)):
        tt = np.array([t0 - h, t0, t0 + h])
        q, u = jb.q_tau(tt), jb.u_of_tau(tt)
        q_t, q_tt = (q[2] - q[0]) / (2 * h), (q[2] - 2 * q[1] + q[0]) / h**2
        u_t, u_tt = (u[2] - u[0]) / (2 * h), (u[2] - 2 * u[1] + u[0]) / h**2
        assert np.allclose(jb.q(np.array([u[1]]))[0], q0, rtol=0, atol=1e-12)
        assert np.allclose(q_t / u_t, d0, rtol=0, atol=1e-6)
        assert np.allclose(
            (q_tt - q_t / u_t * u_tt) / u_t**2, dd0, rtol=0, atol=2e-3
        )


def test_jblend_random_movel_movej_corners(chain):
    """Random movel -> movej, movej -> movel and movel -> movej -> movel corners, with wrist-heavy
    movej (small TCP motion per unit u): every corner is blended, inside its sphere, C2, within
    the limits. (Before the equal-TCP-tangent jblend, about a quarter of these became stops.)
    """
    rng = np.random.default_rng(1)
    n_ok = 0
    for case in range(16):
        q0 = SEED + np.radians(rng.uniform(-15, 15, 6))
        f0 = chain.fk(q0)
        d = rng.normal(size=3)
        d *= rng.uniform(0.03, 0.12) / np.linalg.norm(d)
        f1 = kdl.Frame(
            f0.M * kdl.Rotation.RPY(*rng.uniform(-0.2, 0.2, 3)),
            f0.p + kdl.Vector(*d),
        )
        dq = np.radians(
            np.concatenate([rng.uniform(-6, 6, 3), rng.uniform(-50, 50, 3)])
        )
        r = rng.uniform(0.005, 0.03)
        order = rng.integers(3)
        try:
            if order == 1:  # movej -> movel
                qj = q0 + dq
                fj = chain.fk(qj)
                items = [
                    SeqItem('joint', qj, None, 0.5, 0.5, r),
                    SeqItem(
                        'line',
                        kdl.Frame(fj.M, fj.p + kdl.Vector(*d)),
                        None,
                        0.3,
                        1.0,
                        0.0,
                    ),
                ]
            else:
                qj = np.asarray(chain.ik(f1, q0, max_step=10.0)) + dq
                items = [
                    SeqItem('line', f1, None, 0.3, 1.0, r),
                    SeqItem('joint', qj, None, 0.5, 0.5, 0.0),
                ]
                if order == 2:  # movel -> movej -> movel
                    fj = chain.fk(qj)
                    items[1].blend = r
                    items.append(
                        SeqItem(
                            'line',
                            kdl.Frame(
                                fj.M * kdl.Rotation.RPY(0.1, 0, 0),
                                fj.p + kdl.Vector(-d[1], d[0], d[2]),
                            ),
                            None,
                            0.3,
                            1.0,
                            0.0,
                        )
                    )
            res = _plan(items, chain, q0)
        except (
            PlanError,
            RuntimeError,
        ):  # unreachable / outside the joint limits: not a corner case
            continue
        n_ok += 1
        _check_smooth(res)
        assert all(
            c['rule'] == 'blend' and c['kind'] == 'jblend'
            for c in res['corners']
        ), (case, res['warnings'])
        assert res['blend_dist_ratio'] <= 1 + 1e-4
    assert n_ok >= 10


def test_jblend_failure_names_the_reason(chain, monkeypatch):
    """A joint-space blend that cannot be kept in its sphere: the warning gives that reason and a
    radius that was actually tried (not the next, untried, shrink)."""
    q1 = SEED + np.radians([25, 0, 0, 0, 0, 0])
    q2 = q1 + np.radians([0, 10, -10, 0, 0, 0])
    good, tried = seq.JointBlend.q_tau, set()

    def q_tau_off(self, tau):  # pushes the TCP out of every sphere
        tried.add(round(1e3 * self.r, 3))
        return good(self, tau) + np.array([0.05, 0, 0, 0, 0, 0])

    monkeypatch.setattr(seq.JointBlend, 'q_tau', q_tau_off)
    r = _plan(
        [
            ('joint', q1, None, 0.5, 1.0, 0.05),
            ('joint', q2, None, 0.5, 1.0, 0.0),
        ],
        chain,
    )
    c = r['corners'][0]
    assert (
        c['rule'] == 'stop'
        and 'leaves its' in c['reason']
        and 'sphere' in c['reason']
    )
    assert float(c['reason'].split(' mm sphere')[0].split()[-1]) in tried
    assert c['why'] == seq.STOP_BLEND_TOO_WIDE
    assert r['warnings'][-1] == (
        "item 0: the blend can't be used here (the blend curve does not fit within the "
        'blend radius), so the robot stops at this point.'
    )


def test_item_boundaries(chain):
    f0 = chain.fk(SEED)
    r = _plan(square(f0, r=0.02), chain)
    recs = r['items']
    assert recs[0]['t0'] == 0.0 and abs(recs[-1]['t1'] - r['duration']) < 1e-9
    for a, b in zip(recs[:-1], recs[1:]):
        assert abs(a['t1'] - b['t0']) < 1e-12 and a['t0'] < a['t1']
    for c in r['corners']:  # the item boundary lies inside its blend
        assert c['t0'] < recs[c['item']]['t1'] < c['t1']
    assert np.all(np.diff(r['u']) >= 0) and np.all(
        np.diff(r['s_tcp']) >= -1e-12
    )
    # Cartesian only: u is TCP distance (s_tcp sums sample chords: a few ppm shorter in blends)
    assert abs(r['s_tcp'][-1] - r['u'][-1]) < 1e-4 * r['u'][-1]


# ------------------------------------------------------------------ clamps, stops, failures
def test_radius_clamped_to_half_segment(chain):
    f0 = chain.fk(SEED)
    items = [
        (
            'line',
            off(f0, dx=0.04),
            None,
            0.2,
            1.0,
            0.05,
        ),  # 50 mm radius on a 40 mm move
        ('line', off(f0, dx=0.04, dy=0.2), None, 0.2, 1.0, 0.0),
    ]
    r = _plan(items, chain)
    c = r['corners'][0]
    assert (
        c['clamped'] and abs(c['r_eff'] - 0.02) < 1e-12 and c['rule'] == 'blend'
    )
    assert r['warnings'] == [
        'item 0: blend radius reduced from 50.0 mm to 20.0 mm '
        '(it can be at most half of the shorter neighboring move).'
    ]
    assert r['blend_dist_ratio'] <= 1 + 1e-4
    _check_smooth(r)


def test_reversal_stops_with_warning(chain):
    f0 = chain.fk(SEED)
    items = [
        ('line', off(f0, dx=0.1), None, 0.2, 1.0, 0.02),
        ('line', f0, None, 0.2, 1.0, 0.0),
    ]
    r = _plan(items, chain)
    c = r['corners'][0]
    assert c['rule'] == 'stop' and 'reversal' in c['reason']
    assert r['warnings'] == [
        "item 0: the blend can't be used here (the path reverses direction), "
        'so the robot stops at this point.'
    ]
    _check_smooth(r)


def test_blend_on_a_too_short_move_stops_with_warning(chain):
    f0 = chain.fk(SEED)
    items = [
        ('line', off(f0, dx=1e-4), None, 0.2, 1.0, 0.02),  # 0.1 mm move
        ('line', off(f0, dx=1e-4, dy=0.1), None, 0.2, 1.0, 0.0),
    ]
    r = _plan(items, chain)
    c = r['corners'][0]
    assert c['rule'] == 'stop' and c['why'] == seq.STOP_TOO_SHORT
    assert 'too small' in c['reason']
    # one warning for the corner: the stop, not also the clamp that preceded it
    assert r['warnings'] == [
        "item 0: the blend can't be used here (the move is too short), "
        'so the robot stops at this point.'
    ]


def test_radius_clamp_too_small_to_print_is_not_reported(chain):
    f0 = chain.fk(SEED)
    items = [
        ('line', off(f0, dx=0.04), None, 0.2, 1.0, 0.02002),  # clamped by 20 um
        ('line', off(f0, dx=0.04, dy=0.2), None, 0.2, 1.0, 0.0),
    ]
    r = _plan(items, chain)
    c = r['corners'][0]
    assert (
        c['clamped'] and c['rule'] == 'blend' and abs(c['r_eff'] - 0.02) < 1e-12
    )
    assert r['warnings'] == []


def test_pure_rotation_item_stops(chain):
    f0 = chain.fk(SEED)
    f1 = off(f0, dx=0.1)
    items = [
        ('line', f1, None, 0.2, 1.0, 0.02),
        ('line', off(f1, rz=0.5), None, 0.2, 1.0, 0.02),
        ('line', off(f1, dy=0.1, rz=0.5), None, 0.2, 1.0, 0.0),
    ]
    r = _plan(items, chain)
    assert [c['rule'] for c in r['corners']] == ['stop', 'stop']
    # the rotation is item 1: the corner before it and the one after it
    assert [c['why'] for c in r['corners']] == [
        seq.STOP_NEXT_NO_LENGTH,
        seq.STOP_NO_LENGTH,
    ]
    assert r['warnings'][0] == (
        "item 0: the blend can't be used here (the next move has no length), "
        'so the robot stops at this point.'
    )
    _check_smooth(r)


def test_unreachable_item_names_it(chain):
    f0 = chain.fk(SEED)
    items = [
        ('line', off(f0, dx=0.1), None, 0.2, 1.0, 0.02),
        ('line', off(f0, dx=2.0), None, 0.2, 1.0, 0),
    ]
    with pytest.raises(PlanError) as e:
        _plan(items, chain)
    assert e.value.info['item'] == 1 and 'item 1' in str(e.value)


def test_empty_and_degenerate_items(chain):
    f0 = chain.fk(SEED)
    with pytest.raises(PlanError, match='item 1'):
        _plan(
            [
                ('line', off(f0, dx=0.1), None, 0.2, 1.0, 0.02),
                ('line', off(f0, dx=0.1), None, 0.2, 1.0, 0),
            ],
            chain,
        )
    with pytest.raises(PlanError, match='collinear'):
        p = np.array(list(f0.p))
        _plan([('circ', off(f0, dx=0.2), p + [0.1, 0, 0], 0.2, 1.0, 0)], chain)
    with pytest.raises(PlanError, match='joint limits'):
        _plan(
            [('joint', SEED + [0, 0, 0, 0, 0, 10.0], None, 0.5, 0.5, 0)], chain
        )
    with pytest.raises(PlanError):
        _plan([], chain)


def test_feed_drop_at_a_blend_is_not_overshot(chain):
    """The S-curve smoothing spreads the fast speed of the first move into the slow second one; the
    TCP used to run above the second move's feed after the blend (7 % here)."""
    f0 = chain.fk(SEED)
    r = _plan(
        [
            ('line', off(f0, dx=0.15), None, 0.5, 0.5, 0.001),
            ('line', off(f0, dx=0.15, dy=0.08), None, 0.02, 0.5, 0.0),
        ],
        chain,
    )
    v = np.linalg.norm(np.diff(_tcp(chain, r['q']), axis=0), axis=1) / np.diff(
        r['t']
    )
    after = r['t'][1:] > r['corners'][0]['t1']
    assert v[after].max() <= 0.02 * CART['max_trans_vel'] * 1.01


def test_last_item_blend_ignored_with_warning(chain):
    f0 = chain.fk(SEED)
    r = _plan([('line', off(f0, dx=0.1), None, 0.2, 1.0, 0.02)], chain)
    assert 'last item' in r['warnings'][0]
    assert np.allclose(r['qd'][-1], 0)


# ------------------------------------------------------------------ ros_glue.plan_sequence (ROS mocked)
@pytest.fixture
def glue(chain, monkeypatch):
    from robot_command.tormach_planner import ros_glue

    log = dict(warn=[], coll=(True, None, [], 1, 0.0))
    monkeypatch.setattr(ros_glue, 'chain', lambda: chain)
    monkeypatch.setattr(ros_glue, '_limits', lambda names: (VLIM, ALIM, CART))
    monkeypatch.setattr(ros_glue, 'current_q', lambda jtp, names: SEED.copy())
    monkeypatch.setattr(
        ros_glue, 'check_collisions', lambda names, q, group: log['coll']
    )
    monkeypatch.setattr(
        ros_glue.rospy, 'get_param', lambda name, default=None: default
    )
    monkeypatch.setattr(ros_glue.rospy, 'logwarn', log['warn'].append)
    monkeypatch.setattr(ros_glue.rospy, 'loginfo', lambda *a, **k: None)
    return ros_glue, log


NAMES = ['joint_%d' % i for i in range(1, 7)]


def test_ros_glue_plan_sequence(chain, glue):
    """A looping program's first move to where the robot already is is skipped; warnings name the
    move counted from 1 and reach rospy.logwarn; the trajectory is the planned one.
    """
    ros_glue, log = glue
    f0 = chain.fk(SEED)
    items = [
        SeqItem('line', f0, None, 0.2, 1.0, 0.02),  # already there
        SeqItem(
            'line', off(f0, dx=0.04), None, 0.2, 1.0, 0.05
        ),  # 50 mm radius on 40 mm
        SeqItem('line', off(f0, dx=0.04, dy=0.2), None, 0.2, 1.0, 0.0),
    ]
    rt = ros_glue.plan_sequence(items, None, NAMES)
    pts = rt.joint_trajectory.points
    assert rt.joint_trajectory.joint_names == NAMES and len(pts) > 10
    t = [p.time_from_start.to_sec() for p in pts]
    assert all(b > a for a, b in zip(t, t[1:]))
    assert np.allclose(pts[0].positions, SEED, atol=1e-6) and np.allclose(
        pts[-1].velocities, 0
    )
    assert (
        len(log['warn']) == 1
        and 'move 2 (movel): blend radius reduced from 50.0 mm'
        in log['warn'][0]
    )


def test_ros_glue_plan_sequence_errors(chain, glue, monkeypatch):
    """The operator message names the move, the cause and what to do in plain words; the
    planner's own text goes to the log."""
    from robot_command.rpl.exceptions import MovePlanningError

    ros_glue, log = glue
    info = []
    monkeypatch.setattr(ros_glue.rospy, 'loginfo', info.append)
    f0 = chain.fk(SEED)
    bad = [
        SeqItem('line', off(f0, dx=0.1), None, 0.2, 1.0, 0.02),
        SeqItem('line', off(f0, dx=2.0), None, 0.2, 1.0, 0.0),
    ]
    with pytest.raises(MovePlanningError) as e:
        ros_glue.plan_sequence(bad, None, NAMES)
    assert str(e.value) == (
        "move 2 (movel) cannot be planned: the pose is at the edge of the robot's reach "
        '(arm fully stretched). Move the target closer to the robot.'
    )
    with pytest.raises(MovePlanningError) as e:
        ros_glue.plan_sequence(bad, None, NAMES, lines=[83, 84])
    assert str(e.value).startswith('line 84 (movel) cannot be planned: ')
    assert (
        "line 84 (movel): pose is at the edge of the robot's reach" in info[-1]
    )
    log['coll'] = (False, 5, ['link_6-table'], 3, 0.0)
    ok = [
        SeqItem('line', off(f0, dx=0.1), None, 0.2, 1.0, 0.02),
        SeqItem('line', off(f0, dx=0.1, dy=0.1), None, 0.2, 1.0, 0.0),
    ]
    with pytest.raises(MovePlanningError) as e:
        ros_glue.plan_sequence(ok, None, NAMES)
    assert str(e.value) == (
        'move 1 (movel) cannot be planned: the robot would touch an object in the '
        'collision model on the way. Move the target or add a waypoint to go around the '
        'object, or check the tool and scene objects.'
    )
    assert 'path not valid in move 1 (movel)' in info[-1]
    assert 'link_6-table' in info[-1]
    log['coll'] = (False, 0, ['link_6-table'], 3, 0.0)  # at the start
    with pytest.raises(MovePlanningError, match='already touching'):
        ros_glue.plan_sequence(ok, None, NAMES)
    assert ros_glue.plan_sequence(
        [SeqItem('line', f0)], None, NAMES
    ).joint_trajectory.points


def test_ros_glue_single_movej_outside_the_joint_limits_is_rejected(
    chain, glue
):
    """A single movej to a joint target beyond a joint limit is a planning error, as in sequences."""
    from robot_command.rpl.exceptions import MovePlanningError

    ros_glue, log = glue
    q1 = SEED.copy()
    q1[2] = chain.upper[2] + np.radians(5)
    with pytest.raises(
        MovePlanningError,
        match=r'movej cannot be planned: the J3 target [-\d.]+ deg is outside '
        r'the joint limits \([-\d.]+ to [-\d.]+ deg\)',
    ):
        ros_glue.plan('joint', None, None, NAMES, 0.5, 1.0, target_q=list(q1))
    q1[2] = chain.upper[2] - np.radians(1)
    rt = ros_glue.plan('joint', None, None, NAMES, 0.5, 1.0, target_q=list(q1))
    assert np.allclose(rt.joint_trajectory.points[-1].positions, q1)


def test_sequence_movej_outside_the_joint_limits_names_the_joint(chain):
    q1 = SEED.copy()
    q1[0] = chain.lower[0] - np.radians(2)
    with pytest.raises(
        PlanError, match=r'joint_1 target .* outside the joint limits'
    ):
        _plan([('joint', list(q1), None, 0.5, 1.0, 0.0)], chain)


def test_check_collisions_request_keeps_attached_bodies(monkeypatch):
    """The validity request is a diff on move_group's current state (is_diff), so the attached tool
    and gripper bodies stay in the check; group and joint names are the planned ones.
    """
    import types

    from robot_command.tormach_planner import ros_glue

    requests = []

    class FakeProxy:
        def __init__(self, name, srv_type, persistent=False):
            assert name == '/check_state_validity'

        def __call__(self, req):
            requests.append(req)
            return types.SimpleNamespace(valid=len(requests) < 3, contacts=[])

        def close(self):
            pass

    monkeypatch.setattr(ros_glue.rospy, 'ServiceProxy', FakeProxy)
    q = np.zeros((50, 6))
    q[:, 1] = np.linspace(0.0, 0.5, 50)
    ok, i, contacts, n_checked, _ = ros_glue.check_collisions(
        NAMES, q, 'manipulator'
    )
    assert not ok and len(requests) == 3 and i > 0
    for req in requests:
        assert req.group_name == 'manipulator'
        assert req.robot_state.is_diff
        assert list(req.robot_state.joint_state.name) == NAMES
    assert list(requests[0].robot_state.joint_state.position) == list(q[0])


def test_sequence_rotation_follows_the_velocity_scale(chain):
    """Rotation-dominated moves in a blended sequence (and the blend between them) rotate at most
    at vs * max_rot_vel, as single moves do; one such move alone times as plan_single.
    """
    from robot_command.tormach_planner.paths import rot_angle_batch

    f0 = chain.fk(SEED)
    vs = 0.2
    a = off(f0, dx=0.002, rz=math.radians(60))
    b = off(a, dy=0.002, rz=math.radians(60))
    r = _plan(
        [
            SeqItem('line', a, None, vs, 1.0, 0.001),
            SeqItem('line', b, None, vs, 1.0, 0.0),
        ],
        chain,
    )
    R, _ = chain.fk_batch(r['q'])
    rate = rot_angle_batch(R[1:], R[:-1]) / np.diff(r['t'])
    assert rate.max() <= vs * CART['max_rot_vel'] * 1.002
    alone = _plan([SeqItem('line', a, None, vs, 0.5, 0.0)], chain)
    single = plan_single(
        LinePath(f0, a, CART), chain, SEED, VLIM, ALIM, CART, vs, 0.5, OPTS
    )
    assert alone['duration'] == pytest.approx(single['duration'], rel=1e-6)


def _angular_acceleration(chain, r):
    """Angular acceleration (rad/s^2) of the tool: differences of the body angular velocity vectors
    between the trajectory samples."""
    R, _ = chain.fk_batch(r['q'])
    w = np.array(
        [
            seq._rotvec(kdl.Rotation(*(R[i].T @ R[i + 1]).flatten()))
            for i in range(len(R) - 1)
        ]
    )
    # spatial angular velocity: the body rate in the base frame
    w = np.einsum('nij,nj->ni', R[:-1], w) / np.diff(r['t'])[:, None]
    tm = 0.5 * (r['t'][1:] + r['t'][:-1])
    return np.linalg.norm(np.diff(w, axis=0), axis=1) / np.diff(tm)


@pytest.mark.parametrize('acc', [1.0, 0.3])
def test_blend_angular_acceleration_follows_max_rot_acc(chain, acc):
    """The angular acceleration stays within acc * max_rot_acc everywhere, in the blend between two
    moves that turn the tool about different axes too (where the rotation axis changes).
    """
    cart = dict(CART, max_rot_vel=3.5, max_rot_acc=3.0)
    f0 = chain.fk(SEED)
    a = off(f0, dx=0.06, rz=math.radians(40))
    b = off(a, dy=0.06, rx=math.radians(40))
    r = plan_sequence(
        [
            SeqItem('line', a, None, 1.0, acc, 0.02),
            SeqItem('line', b, None, 1.0, acc, 0.0),
        ],
        chain,
        SEED,
        VLIM,
        ALIM,
        cart,
        OPTS,
    )
    assert r['corners'][0]['rule'] == 'blend'
    alpha = _angular_acceleration(chain, r)
    assert alpha.max() <= acc * cart['max_rot_acc'] * 1.1


@pytest.mark.parametrize('radius', [0.0, 0.01])
def test_ros_glue_repeated_waypoint_inside_a_sequence_is_skipped(
    chain, glue, radius
):
    """movel A, B, B, C (a repeated waypoint, e.g. a copied line): the second B is a no-op, as a
    single move to the current position is, not a planning error."""
    ros_glue, log = glue
    f0 = chain.fk(SEED)
    A, B, C = off(f0, dx=0.05), off(f0, dx=0.05, dy=0.05), off(f0, dy=0.05)
    items = [
        SeqItem('line', A, None, 0.25, 0.5, radius),
        SeqItem('line', B, None, 0.25, 0.5, radius),
        SeqItem('line', B, None, 0.25, 0.5, radius),
        SeqItem('line', C, None, 0.25, 0.5, 0.0),
    ]
    rt = ros_glue.plan_sequence(items, None, NAMES)
    ref = ros_glue.plan_sequence(items[:2] + items[3:], None, NAMES)
    assert len(rt.joint_trajectory.points) == len(ref.joint_trajectory.points)
    assert np.allclose(
        rt.joint_trajectory.points[-1].positions,
        ref.joint_trajectory.points[-1].positions,
    )


def test_ros_glue_repeated_moves_keep_the_names_and_the_final_stop(chain, glue):
    from robot_command.rpl.exceptions import MovePlanningError

    ros_glue, log = glue
    f0 = chain.fk(SEED)
    qa = list(SEED + np.radians([10, 0, 0, 0, 0, 0]))
    # movej A, movej A: one move; a repeated last move gives its stop to the move before it
    rt = ros_glue.plan_sequence(
        [
            SeqItem('joint', qa, None, 0.5, 1.0, 0.02),
            SeqItem('joint', qa, None, 0.5, 1.0, 0.0),
        ],
        None,
        NAMES,
    )
    assert np.allclose(rt.joint_trajectory.points[-1].positions, qa)
    assert np.allclose(rt.joint_trajectory.points[-1].velocities, 0)
    assert not any('last' in w for w in log['warn'])
    # errors after a skipped move still name the move by its place in the program's sequence
    bad = [
        SeqItem('line', off(f0, dx=0.1), None, 0.2, 1.0, 0.02),
        SeqItem('line', off(f0, dx=0.1), None, 0.2, 1.0, 0.02),
        SeqItem('line', off(f0, dx=2.0), None, 0.2, 1.0, 0.0),
    ]
    with pytest.raises(MovePlanningError, match=r'move 3 \(movel\)'):
        ros_glue.plan_sequence(bad, None, NAMES)


def test_path_check_out_of_bounds_warns_and_still_plans(
    chain, glue, monkeypatch
):
    """A plan whose verified path leaves the programmed one beyond a bound is still returned; the
    failed checks go to on_path_check (else to rospy.logwarn)."""
    ros_glue, log = glue
    real = ros_glue.plan_single

    def deviating(*a, **kw):
        r = real(*a, **kw)
        r['pos_dev_m'], r['rot_dev_rad'] = 2e-4, np.radians(0.01)
        return r

    monkeypatch.setattr(ros_glue, 'plan_single', deviating)
    f0 = chain.fk(SEED)
    got = []
    rt = ros_glue.plan(
        'line',
        off(f0, dx=0.05),
        None,
        NAMES,
        0.5,
        1.0,
        on_path_check=got.append,
    )
    assert rt.joint_trajectory.points
    assert got == [
        [('distance from the programmed path', 'length', 2e-4, 1e-4)]
    ]
    ros_glue.plan('line', off(f0, dx=0.05), None, NAMES, 0.5, 1.0)
    assert 'distance from the programmed path' in log['warn'][-1]
    assert ros_glue.path_check_failures(
        dict(blend_dist_ratio=1.01, end_err_rad=0.0, pos_dev_m=None)
    ) == [('blend distance / blend radius', 'ratio', 1.01, 1.001)]


def test_ros_glue_sequence_messages_in_program_units(chain, glue):
    """Radii in warnings (and lengths in errors) are given in the program's unit."""
    ros_glue, log = glue
    f0 = chain.fk(SEED)
    items = [
        SeqItem('line', off(f0, dx=0.04), None, 0.2, 1.0, 0.05),
        SeqItem('line', off(f0, dx=0.04, dy=0.2), None, 0.2, 1.0, 0.0),
    ]

    def inch(m):
        return f'{m / 0.0254:.4g} inch'

    ros_glue.plan_sequence(items, None, NAMES, length_text=inch)
    assert 'blend radius reduced from 1.969 inch' in log['warn'][-1]
    assert ' mm' not in log['warn'][-1]
    assert ros_glue._lengths('arc of 12.5 mm, 3 mmol', inch) == (
        'arc of 0.4921 inch, 3 mmol'
    )


# stress test case 205208 (as test_single_moves.py): a movel starting with |J5| = 3e-4
WRIST_Q0 = np.array(
    [0.11293904670752175, 0.9816735623863135, 0.057012778655749274]
    + [-0.8510252558726554, -0.0002765940437495556, 1.682824299137848]
)
WRIST_TARGET = kdl.Frame(
    kdl.Rotation.Quaternion(
        0.9043696679267574,
        -0.33291977383947363,
        0.23799828650926624,
        -0.12098241004118498,
    ),
    kdl.Vector(0.7010028474473343, 0.07497198675363685, 0.2602567474280253),
)
WRIST_WARNING = (
    'the move starts with the wrist almost straight (J5 near 0), where the arm can turn '
    'either way; it may flip the wrist differently from run to run. Start this move from a '
    'point away from that pose.'
)


def test_branch_change_in_a_sequence_warns_once_per_item(chain):
    from robot_command.gcode.ik_za6 import FastChain

    fc = FastChain(chain)
    items = [
        ('line', WRIST_TARGET, None, 0.069, 0.067, 0.0),
        ('line', off(WRIST_TARGET, dx=0.05), None, 0.069, 0.067, 0.0),
    ]
    r = plan_sequence(items, fc, WRIST_Q0, VLIM, ALIM, CART, OPTS)
    assert r['warnings'] == [f'item 0: {WRIST_WARNING}']


def test_ros_glue_branch_change_warns(chain, glue, monkeypatch):
    from robot_command.gcode.ik_za6 import FastChain

    ros_glue, log = glue
    fc = FastChain(chain)
    monkeypatch.setattr(ros_glue, 'chain', lambda: fc)
    monkeypatch.setattr(
        ros_glue, 'current_q', lambda jtp, names: WRIST_Q0.copy()
    )
    got = []
    ros_glue.plan(
        'line', WRIST_TARGET, None, NAMES, 0.069, 0.067, on_warning=got.append
    )
    assert got == [WRIST_WARNING]
    got.clear()
    ros_glue.plan_sequence(
        [
            SeqItem('line', WRIST_TARGET, None, 0.069, 0.067, 0.0),
            SeqItem(
                'line', off(WRIST_TARGET, dx=0.05), None, 0.069, 0.067, 0.0
            ),
        ],
        None,
        NAMES,
        lines=[12, 13],
        warned=set(),
    )
    assert log['warn'] == [f'line 12 (movel): {WRIST_WARNING}']


def test_ros_glue_unreachable_duration_warns(chain, glue):
    """duration= shorter than the fastest move: the fastest plan runs, with a warning."""
    ros_glue, log = glue
    f0 = chain.fk(SEED)
    got = []
    rt = ros_glue.plan(
        'line',
        off(f0, dx=0.2),
        None,
        NAMES,
        1.0,
        1.0,
        duration=0.01,
        on_warning=got.append,
    )
    assert rt.joint_trajectory.points[-1].time_from_start.to_sec() > 0.1
    assert len(got) == 1 and got[0].startswith(
        'duration=0.010 s is not reachable'
    )
    got.clear()
    ros_glue.plan(
        'line',
        off(f0, dx=0.2),
        None,
        NAMES,
        1.0,
        1.0,
        duration=5.0,
        on_warning=got.append,
    )
    assert got == []


def test_ros_glue_repeated_waypoint_warns_once_per_line(chain, glue):
    """A repeated waypoint inside a sequence is reported (it is likely a slip in the program), once
    per line in a program run; moves skipped at the start (a looping program back at its start
    point) are not."""
    ros_glue, log = glue
    f0 = chain.fk(SEED)
    A, B = off(f0, dx=0.05), off(f0, dx=0.05, dy=0.05)
    items = [
        SeqItem('line', f0, None, 0.25, 0.5, 0.0),
        SeqItem('line', A, None, 0.25, 0.5, 0.0),
        SeqItem('line', A, None, 0.25, 0.5, 0.0),
        SeqItem('line', B, None, 0.25, 0.5, 0.0),
    ]
    warned = set()
    for _ in range(2):
        ros_glue.plan_sequence(
            items, None, NAMES, lines=[10, 11, 12, 13], warned=warned
        )
    hits = [w for w in log['warn'] if 'skipped' in w]
    assert hits == [
        'line 12 (movel): the target is where the previous move ends, so this move is skipped'
    ]


def test_ros_glue_cartesian_limits_planner_parameters_over_the_shared_ones(
    monkeypatch,
):
    from robot_command.tormach_planner import ros_glue

    shared = dict(max_trans_vel=1.5, max_trans_acc=4.0, max_rot_vel=1.57)
    params = {ros_glue.CARTESIAN_LIMITS_PARAM: shared}
    monkeypatch.setattr(
        ros_glue.rospy,
        'get_param',
        lambda name, default=None: params.get(name, default),
    )
    # a robot without the planner's parameters: the shared limits
    assert ros_glue.cartesian_limits() == shared
    params[ros_glue.PLANNER_CARTESIAN_LIMITS_PARAM] = dict(
        max_trans_vel=1.0, max_rot_vel=3.5, max_rot_acc=14.0
    )
    assert ros_glue.cartesian_limits() == dict(
        max_trans_vel=1.0, max_trans_acc=4.0, max_rot_vel=3.5, max_rot_acc=14.0
    )
    assert params[ros_glue.CARTESIAN_LIMITS_PARAM] == shared  # not modified


def test_sequence_joint_limits_follow_the_item_scales(chain):
    """In a sequence, too, a Cartesian item's joint limits follow its velocity_scale and
    accel_scale unless jvel / jacc (an absolute feed) say otherwise; one item alone times as
    plan_single."""
    f0 = chain.fk(SEED)
    a = off(f0, dx=0.3, dy=0.1)
    vlim, alim = VLIM * 0.05, ALIM * 0.05
    for kw in (dict(), dict(jvel=1.0, jacc=1.0)):
        r = plan_sequence(
            [SeqItem('line', a, None, 0.5, 0.25, 0.0, **kw)],
            chain,
            SEED,
            vlim,
            alim,
            CART,
            OPTS,
        )
        single = plan_single(
            LinePath(f0, a, CART),
            chain,
            SEED,
            vlim,
            alim,
            CART,
            0.5,
            0.25,
            OPTS,
            **kw,
        )
        assert r['duration'] == pytest.approx(single['duration'], rel=1e-6)
    slow = plan_sequence(
        [SeqItem('line', a, None, 0.5, 0.25, 0.0)],
        chain,
        SEED,
        vlim,
        alim,
        CART,
        OPTS,
    )
    assert slow['duration'] > 1.8 * r['duration']


# ------------------------------------------------------------------ feed drops (strict_limits)
NOZZLE = kdl.Frame(kdl.Rotation.Identity(), kdl.Vector(0, 0, 0.15))


def _turn(f, ang, dx=0.0, dy=0.0):
    """f turned about the world z axis through its own TCP point, and moved."""
    return kdl.Frame(kdl.Rotation.RotZ(ang) * f.M, f.p + kdl.Vector(dx, dy, 0))


def test_feed_drop_dispensing_corner_that_turns_the_nozzle(chain):
    """100 mm/s (an absolute feed) along a line, a 20 mm quarter arc that turns the nozzle 90 deg,
    and a line: the arc cannot hold the feed, because of the rotation limit; the lines hold it
    except at their blends into the arc."""
    from robot_command.tormach_planner import feed as FD

    tc = ToolChain(chain, NOZZLE)
    p0 = tc.fk(SEED)
    r_arc = 0.02 / (math.pi / 2)
    a = _turn(p0, 0.0, dx=0.05)
    c = _turn(a, math.pi / 2, dx=r_arc, dy=r_arc)
    mid = list(
        a.p
        + kdl.Vector(
            r_arc * math.sin(math.pi / 4),
            r_arc * (1 - math.cos(math.pi / 4)),
            0,
        )
    )
    items = [
        SeqItem('line', a, None, 0.1, 0.5, 0.001, jvel=1.0),
        SeqItem('circ', c, mid, 0.1, 0.5, 0.001, jvel=1.0),
        SeqItem('line', _turn(c, 0.0, dy=0.05), None, 0.1, 0.5, 0.0, jvel=1.0),
    ]
    r = plan_sequence(items, tc, SEED, VLIM, ALIM, CART, OPTS)
    arc = r['feed_drops'][1]
    # an absolute feed turns within the full rotation limit, not the scaled one
    rot_cap = CART['max_rot_vel'] * 0.02 / (math.pi / 2)
    assert arc['cause'] == FD.ROTATION and arc['feed'] == pytest.approx(0.1)
    assert 0.5 * rot_cap < arc['speed'] <= rot_cap * 1.01
    assert r['feed_drops'][2] is None


def _rot_rate_max(chain, r):
    from robot_command.tormach_planner.paths import rot_angle_batch

    R, _ = chain.fk_batch(r['q'])
    return float((rot_angle_batch(R[1:], R[:-1]) / np.diff(r['t'])).max())


def test_absolute_feed_turns_within_the_full_rotation_limit(chain):
    """A line at 100 mm/s (an absolute feed) that turns the tool 90 deg over 50 mm: the feed is
    held, the tool turning within the full rotation limit (jvel 1.0); with velocity_scale (jvel
    None) the rotation limit is scaled too and the feed drops to it."""
    from robot_command.tormach_planner import feed as FD

    cart = dict(CART, max_rot_vel=3.5, max_rot_acc=14.0)
    f0 = chain.fk(SEED)
    path = LinePath(f0, off(f0, dx=0.05, rz=math.pi / 2), cart)
    held = plan_single(
        path, chain, SEED, VLIM, ALIM, cart, 0.1, 1.0, OPTS, jvel=1.0, jacc=1.0
    )
    assert held['feed_drop'] is None
    assert held['tcp_speed_max'] == pytest.approx(0.1, rel=0.02)
    assert 1.0 < _rot_rate_max(chain, held) <= cart['max_rot_vel'] * 1.01
    scaled = plan_single(path, chain, SEED, VLIM, ALIM, cart, 0.1, 1.0, OPTS)
    assert scaled['feed_drop']['cause'] == FD.ROTATION
    rot_cap = 0.1 * cart['max_rot_vel'] * 0.05 / (math.pi / 2)
    assert 0.5 * rot_cap < scaled['feed_drop']['speed'] <= rot_cap * 1.01
    assert _rot_rate_max(chain, scaled) <= 0.1 * cart['max_rot_vel'] * 1.01


def test_dispensing_path_holds_an_absolute_feed_through_a_turn(chain):
    """100 mm/s along a line, a 50 mm quarter arc that turns the nozzle 90 deg, and a line (stops
    between them, strict_limits-style): with an absolute feed no move drops below the feed; with
    velocity_scale the arc is slowed by the scaled rotation limit."""
    from robot_command.tormach_planner import feed as FD

    cart = dict(CART, max_rot_vel=3.5, max_rot_acc=14.0)
    tc = ToolChain(chain, NOZZLE)
    p0 = tc.fk(SEED)
    r_arc = 0.05 / (math.pi / 2)
    a = _turn(p0, 0.0, dx=0.05)
    c = _turn(a, math.pi / 2, dx=r_arc, dy=r_arc)
    mid = list(
        a.p
        + kdl.Vector(
            r_arc * math.sin(math.pi / 4),
            r_arc * (1 - math.cos(math.pi / 4)),
            0,
        )
    )
    for jvel, drops in ((1.0, [None, None, None]), (None, [None, FD.ROTATION])):
        items = [
            SeqItem('line', a, None, 0.1, 0.5, 0.0, jvel=jvel),
            SeqItem('circ', c, mid, 0.1, 0.5, 0.0, jvel=jvel),
            SeqItem(
                'line', _turn(c, 0.0, dy=0.05), None, 0.1, 0.5, 0.0, jvel=jvel
            ),
        ]
        r = plan_sequence(items, tc, SEED, VLIM, ALIM, cart, OPTS)
        got = [d and d['cause'] for d in r['feed_drops']]
        assert got[: len(drops)] == drops


def test_blend_rotation_follows_the_items_rotation_scale(chain):
    """The blend between two moves that turn the tool rotates within the items' rotation scale:
    the full limit for an absolute feed, the velocity scale otherwise."""
    cart = dict(CART, max_rot_vel=3.5, max_rot_acc=14.0)
    f0 = chain.fk(SEED)
    a = off(f0, dx=0.05, rz=math.radians(45))
    b = off(a, dy=0.05, rz=math.radians(45))
    for jvel, lo, hi in ((1.0, 1.0, 3.5), (None, 0.0, 0.35)):
        r = plan_sequence(
            [
                SeqItem('line', a, None, 0.1, 1.0, 0.01, jvel=jvel, jacc=jvel),
                SeqItem('line', b, None, 0.1, 1.0, 0.0, jvel=jvel, jacc=jvel),
            ],
            chain,
            SEED,
            VLIM,
            ALIM,
            cart,
            OPTS,
        )
        assert r['corners'][0]['rule'] == 'blend'
        assert lo < _rot_rate_max(chain, r) <= hi * 1.01
        assert (r['feed_drops'] == [None, None]) == (jvel == 1.0)


@pytest.mark.parametrize('angle', [10, 60])
def test_feed_drop_none_on_a_path_that_holds_the_feed(chain, angle):
    """A translation-only path at an absolute feed it can hold: the ramps out of and into the stops
    and a gentle blended corner are not drops."""
    f0 = chain.fk(SEED)
    a = math.radians(angle)
    items = [
        SeqItem('line', off(f0, dx=0.15), None, 0.1, 1.0, 0.03, jvel=1.0),
        SeqItem(
            'line',
            off(f0, dx=0.15 + 0.15 * math.cos(a), dy=0.15 * math.sin(a)),
            None,
            0.1,
            1.0,
            0.0,
            jvel=1.0,
        ),
    ]
    r = plan_sequence(items, chain, SEED, VLIM, ALIM, CART, OPTS)
    assert r['feed_drops'] == [None, None]
    single = plan_single(
        LinePath(f0, off(f0, dx=0.15), CART),
        chain,
        SEED,
        VLIM,
        ALIM,
        CART,
        0.1,
        1.0,
        OPTS,
        jvel=1.0,
    )
    assert single['feed_drop'] is None


def test_feed_drop_at_a_sharp_blended_corner(chain):
    """A square corner with a 1 mm blend at 250 mm/s: the TCP slows down in the corner, a drop of
    the item whose end it rounds."""
    from robot_command.tormach_planner import feed as FD

    f0 = chain.fk(SEED)
    items = [
        SeqItem('line', off(f0, dx=0.1), None, 0.25, 1.0, 0.001, jvel=1.0),
        SeqItem(
            'line', off(f0, dx=0.1, dy=0.1), None, 0.25, 1.0, 0.0, jvel=1.0
        ),
    ]
    r = plan_sequence(items, chain, SEED, VLIM, ALIM, CART, OPTS)
    corner = r['feed_drops'][0]
    assert corner['cause'] == FD.CORNER and corner['speed'] < 0.5 * 0.25
    assert r['feed_drops'][1] is None


def test_feed_drop_where_the_joint_limits_bind(chain):
    """A line whose feed the (scaled) joint limits cannot reach: a drop, because of a joint."""
    from robot_command.tormach_planner import feed as FD

    f0 = chain.fk(SEED)
    r = plan_single(
        LinePath(f0, off(f0, dx=0.3, dy=0.1), CART),
        chain,
        SEED,
        VLIM * 0.05,
        ALIM,
        CART,
        0.5,
        1.0,
        OPTS,
        jvel=1.0,
    )
    assert r['feed_drop']['cause'] == FD.JOINT_SPEED
    assert r['feed_drop']['speed'] < 0.9 * 0.5


def test_feed_never_reached_because_of_the_rotation(chain):
    """A 20 mm line that turns the tool 90 deg at an absolute 100 mm/s: too short to reach the feed
    within the rotation limit (the speed; the acceleration too when that is scaled), while its
    translation alone would reach it: a finding with the highest speed it gets. At a feed the
    rotation speed allows but the scaled rotation acceleration does not, that is the cause.
    """
    from robot_command.tormach_planner import feed as FD

    cart = dict(CART, max_rot_vel=3.5, max_rot_acc=14.0)
    f0 = chain.fk(SEED)
    path = LinePath(f0, off(f0, dy=0.02, rz=-math.pi / 2), cart)
    for jacc in (None, 1.0):
        r = plan_single(
            path,
            chain,
            SEED,
            VLIM,
            ALIM,
            cart,
            0.1,
            0.5,
            OPTS,
            jvel=1.0,
            jacc=jacc,
        )
        d = r['feed_drop']
        assert r['tcp_speed_max'] < 0.5 * 0.1
        assert d['cause'] == FD.ROTATION and d['speed'] < 0.5 * 0.1
        if jacc is None:  # below the rotation speed cap all along
            assert d['peak']
            assert d['speed'] == pytest.approx(r['tcp_speed_max'], rel=0.02)
    rot_cap = cart['max_rot_vel'] * 0.02 / (math.pi / 2)
    r = plan_single(
        path, chain, SEED, VLIM, ALIM, cart, 0.99 * rot_cap, 0.5, OPTS, jvel=1.0
    )
    d = r['feed_drop']
    assert d['cause'] == FD.ROTATION_ACCEL and d['peak']
    assert d['speed'] == pytest.approx(r['tcp_speed_max'], rel=0.02)


@pytest.mark.parametrize('length_mm', [4, 9, 20])
def test_feed_never_reached_by_a_short_translation_is_not_a_drop(
    chain, length_mm
):
    """A short line at an absolute feed that only its translation acceleration keeps below the
    feed: no finding (nothing in the program could change that)."""
    f0 = chain.fk(SEED)
    r = plan_single(
        LinePath(f0, off(f0, dx=1e-3 * length_mm), CART),
        chain,
        SEED,
        VLIM,
        ALIM,
        CART,
        0.1,
        0.5,
        OPTS,
        jvel=1.0,
    )
    assert r['tcp_speed_max'] < 0.95 * 0.1 and r['feed_drop'] is None


def test_feed_never_reached_because_of_a_joint_limit(chain):
    """A line at an absolute feed that the (scaled) joint acceleration limits keep below the feed
    all along, where its translation acceleration would reach it: a finding, because of a joint.
    """
    from robot_command.tormach_planner import feed as FD

    f0 = chain.fk(SEED)
    r = plan_single(
        LinePath(f0, off(f0, dx=0.06), CART),
        chain,
        SEED,
        VLIM,
        ALIM * 0.02,
        CART,
        0.1,
        0.5,
        OPTS,
        jvel=1.0,
        jacc=1.0,
    )
    d = r['feed_drop']
    assert d['cause'] == FD.JOINT_ACCEL and d['peak']
    assert d['speed'] == pytest.approx(r['tcp_speed_max'], rel=0.02)
    assert d['speed'] < 0.7 * 0.1


def test_feed_never_reached_in_a_sequence_item(chain):
    """In a sequence the check is per item: the turning 20 mm line (stopping, blending into the
    next line, or after a movej) never reaches the feed, the long line after it holds it.
    """
    from robot_command.tormach_planner import feed as FD

    cart = dict(CART, max_rot_vel=3.5, max_rot_acc=14.0)
    f0 = chain.fk(SEED)
    a = off(f0, dy=0.02, rz=-math.pi / 2)
    for blend in (0.0, 0.005):
        items = [
            SeqItem('line', a, None, 0.1, 0.5, blend, jvel=1.0),
            SeqItem('line', off(a, dx=0.1), None, 0.1, 0.5, 0.0, jvel=1.0),
        ]
        r = plan_sequence(items, chain, SEED, VLIM, ALIM, cart, OPTS)
        first, second = r['feed_drops']
        assert first['cause'] == FD.ROTATION and first['speed'] < 0.5 * 0.1
        assert second is None
    q1 = SEED + np.radians([5, 0, 0, 0, 0, 0])
    f1 = chain.fk(q1)
    items = [
        SeqItem('joint', q1, None, 0.5, 0.5, 0.0),
        SeqItem(
            'line',
            off(f1, dy=0.02, rz=-math.pi / 2),
            None,
            0.1,
            0.5,
            0.0,
            jvel=1.0,
        ),
    ]
    r = plan_sequence(items, chain, SEED, VLIM, ALIM, cart, OPTS)
    first, second = r['feed_drops']
    assert first is None
    assert second['cause'] == FD.ROTATION and second['peak']


def test_feed_causes_read_after_because():
    """Each cause completes 'the speed drops to ... because ...'."""
    from robot_command.tormach_planner import feed as FD

    for cause in (
        FD.ROTATION,
        FD.ROTATION_ACCEL,
        FD.JOINT_SPEED,
        FD.JOINT_ACCEL,
        FD.CORNER,
        FD.ARC,
    ):
        assert cause.split()[0] in ('the', 'a') and not cause.endswith('.')


def test_ros_glue_feed_drop_reported_except_with_duration(
    chain, glue, monkeypatch
):
    """ros_glue.plan passes a feed drop of a movel to on_feed_drop; a move with duration= slows down
    on purpose and is not checked."""
    ros_glue, log = glue
    f0 = chain.fk(SEED)
    real = ros_glue.plan_single

    def dropping(*a, **kw):
        r = real(*a, **kw)
        r['feed_drop'] = dict(speed=0.01, feed=0.1, cause='x')
        return r

    monkeypatch.setattr(ros_glue, 'plan_single', dropping)
    for duration, expect in ((0.0, 1), (5.0, 0)):
        got = []
        ros_glue.plan(
            'line',
            off(f0, dx=0.05),
            None,
            NAMES,
            0.1,
            1.0,
            duration=duration,
            on_feed_drop=got.append,
        )
        assert len(got) == expect


def test_ros_glue_warnings_once_per_line_in_program_units(chain, glue):
    """In a looping program each corner's warning is given once per program run, even when the
    numbers differ between passes, and lengths are in the program's unit."""
    ros_glue, log = glue
    f0 = chain.fk(SEED)
    warned = set()

    def inch(m):
        return f'{m / 0.0254:.3g} inch'

    for dx in (0.04, 0.045):  # e.g. the first pass of a loop starts elsewhere
        items = [
            SeqItem('line', off(f0, dx=dx), None, 0.2, 1.0, 0.05),
            SeqItem('line', off(f0, dx=dx, dy=0.2), None, 0.2, 1.0, 0.0),
        ]
        ros_glue.plan_sequence(
            items, None, NAMES, lines=[12, 13], warned=warned, length_text=inch
        )
    assert log['warn'] == [
        'line 12 (movel): blend radius reduced from 1.97 inch to 0.787 inch '
        '(it can be at most half of the shorter neighboring move).'
    ]


def test_warning_key():
    from robot_command.tormach_planner.ros_glue import warning_key

    assert warning_key(
        'line 12 (movel): blend radius reduced from 5.0 mm to 2.1 mm'
    ) == (
        warning_key(
            'line 12 (movel): blend radius reduced from 5.0 mm to 2.4 mm'
        )
    )
    assert warning_key('line 12 (movel): x 1 mm') != warning_key(
        'line 13 (movel): x 1 mm'
    )


def test_ros_glue_blend_stop_reason_goes_to_the_log(chain, glue, monkeypatch):
    """The operator warning says why in plain words; the technical reason is logged at INFO."""
    ros_glue, log = glue
    info = []
    monkeypatch.setattr(ros_glue.rospy, 'loginfo', info.append)
    f0 = chain.fk(SEED)
    items = [
        SeqItem('line', off(f0, dx=0.1), None, 0.2, 1.0, 0.02),
        SeqItem('line', f0, None, 0.2, 1.0, 0.0),
    ]
    ros_glue.plan_sequence(items, None, NAMES, lines=[12, 13], warned=set())
    assert log['warn'] == [
        "line 12 (movel): the blend can't be used here (the path reverses direction), "
        'so the robot stops at this point.'
    ]
    assert any(
        'line 12 (movel): blend turned into a stop (reversal (' in m
        for m in info
    )


def _diag_error(diag_kind, message='', joint=None, detail=None):
    return PlanError(
        'ik',
        message,
        diag=dict(
            kind=diag_kind, message=message, joint=joint, detail=detail or {}
        ),
    )


@pytest.mark.parametrize(
    'error, cause',
    [
        (
            _diag_error(
                'unreachable',
                "pose is at the edge of the robot's reach (arm fully stretched)",
            ),
            "the pose is at the edge of the robot's reach (arm fully stretched)",
        ),
        (
            _diag_error('unreachable', 'pose is out of reach (closest ...)'),
            "the path goes out of the robot's reach",
        ),
        (
            _diag_error('configuration_change'),
            'the path can only be followed by changing the arm configuration',
        ),
        (
            _diag_error('joint_limit', joint='joint_3'),
            'the path would take J3 past its joint limit',
        ),
        (
            _diag_error(
                'joint_limit',
                joint='joint_1',
                detail=dict(value_deg=171.23, limit_deg=169.6),
            ),
            'the path would take J1 past its joint limit '
            '(it would need 171.2 deg, limit 169.6 deg)',
        ),
        (
            _diag_error('singularity'),
            'the path passes through or too close to a singularity',
        ),
        (
            PlanError('ik', 'no IK'),
            'the robot cannot reach the path (no joint solution)',
        ),
        (
            PlanError('limits', 'joint target outside the joint limits'),
            'the target is outside the joint limits',
        ),
        (
            PlanError(
                'limits',
                'joint_3 target 125.0 deg outside the joint limits',
                joint='joint_3',
            ),
            'the J3 target is outside the joint limits',
        ),
        (
            PlanError(
                'limits',
                'joint_5 target 170.0 deg outside the joint limits',
                joint='joint_5',
                value_deg=170.0,
                lower_deg=-142.7,
                upper_deg=142.7,
            ),
            'the J5 target 170.0 deg is outside the joint limits '
            '(-142.7 to 142.7 deg)',
        ),
        (
            PlanError(
                'limits', 'cannot follow the path within the joint limits'
            ),
            'the robot cannot follow the path within its joint speed and acceleration '
            'limits',
        ),
        (
            PlanError('limits', 'cannot time the joint move within the limits'),
            'the move cannot be timed within the joint speed and acceleration limits',
        ),
        (
            PlanError(
                'limits', 'joint_6 would pass its limit', joint='joint_6'
            ),
            'J6 would pass its limit',
        ),
        (
            PlanError(
                'limits',
                'joint_6 would pass its limit',
                joint='joint_6',
                lower_deg=-360.0,
                upper_deg=360.0,
            ),
            'J6 would pass its limit (-360.0 to 360.0 deg)',
        ),
        (
            PlanError(
                'empty', 'item 2 (line): target equals the start of the move'
            ),
            'the move has no length (its target is where the previous move ends)',
        ),
        (
            PlanError('empty', 'group too short to plan'),
            'the moves are too short to plan',
        ),
        (
            PlanError('geometry', 'item 0 (circ): arc points are collinear'),
            'the points of the arc are on one straight line',
        ),
        (
            ValueError('arc points are collinear'),
            'the points of the arc are on one straight line',
        ),
        (
            PlanError('blend', 'blend curve does not fit in its sphere'),
            'a blend between two of the moves cannot be built',
        ),
        (ValueError('something else'), 'no valid path was found'),
        # pose paths (the spin chosen by the planner)
        (
            PlanError(
                'spin',
                'the pose at 12.0 mm is out of reach for every spin angle',
            ),
            'the point is out of reach however the tool is turned about its axis',
        ),
        (
            PlanError(
                'spin',
                'no spin angle keeps the path within the joint limits',
                joint='joint_5',
            ),
            'J5 would pass its limit however the tool is turned about its axis',
        ),
        (
            PlanError(
                'spin', 'no continuous spin keeps the path within the limits'
            ),
            'the tool cannot turn about its axis along the path without a joint passing its '
            'limit or the arm changing configuration',
        ),
        (
            PlanError(
                'spin',
                'the spin at the start of the path (100 deg) is outside spin_range',
                start_outside_range=True,
            ),
            "the tool's spin at the start of the path is outside spin_range",
        ),
        (
            ValueError(
                'the path spline departs 0.400 mm from the programmed points'
            ),
            'the points are too sparse or uneven for a smooth path through them',
        ),
    ],
)
def test_planner_error_text(error, cause):
    """Each planner error has a plain cause and an action (a sentence ending in a period)."""
    from robot_command.tormach_planner import ros_glue

    text = ros_glue.error_text(error)
    assert text[0] == cause
    assert text[1][0].isupper() and text[1].endswith('.')


def test_spin_error_action_names_what_the_planner_found():
    """A spin error's action is what spin._suggest found (a start spin, a spin_range), or the
    general advice when it found nothing."""
    import math

    from robot_command.tormach_planner import ros_glue

    e = PlanError(
        'spin', 'no spin angle keeps the path within the joint limits'
    )
    assert ros_glue.error_text(e)[1] == ros_glue.ERR_SPIN_ACTION
    e.info['suggest'] = dict(start=math.radians(-30))
    assert (
        ros_glue.error_text(e)[1]
        == 'Starting the path with the tool turned 30 deg clockwise about its axis (seen from '
        'the tool tip) is reachable.'
    )
    e.info['suggest'] = dict(
        start=math.radians(45), range=(math.radians(-60), math.radians(90))
    )
    assert ros_glue.error_text(e)[1] == (
        'Starting the path with the tool turned 45 deg counter-clockwise about its axis '
        '(seen from the tool tip) is reachable. A spin_range of (-60, 90) deg is reachable.'
    )


def test_error_place_names_the_moves():
    from robot_command.tormach_planner import ros_glue

    items = [
        SeqItem('line', None),
        SeqItem('circ', None),
        SeqItem('line', None),
    ]
    lines = [10, 12, 15]
    place = ros_glue._error_place

    assert (
        place(PlanError('ik', '', item=1), items, 0, lines) == 'line 12 (movec)'
    )
    assert (
        place(PlanError('ik', '', item=1), items, 0, None) == 'move 2 (movec)'
    )
    assert place(PlanError('limits', '', items=[0, 2]), items, 0, lines) == (
        'lines 10-15'
    )
    assert place(PlanError('limits', '', items=[1]), items, 1, lines) == (
        'line 15 (movel)'
    )
    assert place(PlanError('empty', ''), items, 0, lines) == (
        'The blended sequence of 3 moves'
    )


def test_ros_glue_single_move_errors(chain, glue, monkeypatch):
    """A single move's planning error names the command (the program line is in the error's
    prefix), as for MoveIt planning errors."""
    from robot_command.rpl.exceptions import MovePlanningError

    ros_glue, log = glue
    info = []
    monkeypatch.setattr(ros_glue.rospy, 'loginfo', info.append)
    f0 = chain.fk(SEED)
    with pytest.raises(MovePlanningError) as e:
        ros_glue.plan('line', off(f0, dx=2.0), None, NAMES, 0.5, 0.5)
    assert str(e.value).startswith(
        "movel cannot be planned: the pose is at the edge of the robot's reach "
    )
    assert info[-1].startswith("tormach_planner (line): pose is at the edge")
    log['coll'] = (False, 0, ['link_6-table'], 3, 0.0)
    with pytest.raises(MovePlanningError) as e:
        ros_glue.plan('line', off(f0, dx=0.1), None, NAMES, 0.5, 0.5)
    assert str(e.value) == (
        'movel cannot be planned: the robot is already touching an object in the '
        'collision model at its current position. '
        'Jog the robot clear, or check the tool and scene objects.'
    )
    assert 'link_6-table' in info[-1]
    log['coll'] = (False, 3, [], 3, 0.0)
    with pytest.raises(
        MovePlanningError, match='the path leaves the joint limits'
    ):
        ros_glue.plan('line', off(f0, dx=0.1), None, NAMES, 0.5, 0.5)
