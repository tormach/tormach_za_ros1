"""ZA6 closed-form IK (gcode/ik_za6.FastChain) on a calibrated chain: the fixture URDF with
synthetic millimetre / milliradian joint origin deviations, as za6_robot's robot_description.py
applies a robot_calibration.yaml (no ROS, no robot)."""

import os
import xml.etree.ElementTree as ET

import numpy as np
import pytest

PyKDL = pytest.importorskip('PyKDL')
from robot_command.gcode import ik_za6  # noqa: E402
from robot_command.gcode.ik_za6 import FastChain, GeometryError  # noqa: E402
from robot_command.gcode.kinematics import Chain, pose_error  # noqa: E402

kdl = PyKDL
FIX = os.path.join(os.path.dirname(__file__), '..', 'gcode', 'fixtures')
# synthetic calibration: origin shifts (m) and tilts / zero offsets (rad, URDF rpy) per arm joint
CALIBRATION = {
    'joint_1': ([0.0, 0.0, 0.0], [0.0005, -0.0003, 0.0]),
    'joint_2': ([0.0004, 0.0002, 0.0], [0.0, -0.003, 0.0001]),
    'joint_3': ([0.0012, -0.0003, 0.0008], [-0.002, 0.0015, 0.0005]),
    'joint_4': ([0.0005, 0.0003, 0.0], [0.004, 0.0, -0.001]),
    'joint_5': ([0.001, 0.0, -0.0002], [0.0, -0.0007, -0.0004]),
    'joint_6': ([0.0003, 0.0, -0.0002], [0.0, 0.0006, 0.0003]),
}


def nominal_urdf():
    with open(os.path.join(FIX, 'za6.urdf')) as f:
        return f.read()


def calibrated_urdf(deviations=CALIBRATION):
    """The fixture URDF with each arm joint's origin moved by deviations (added to xyz, rpy)."""
    root = ET.fromstring(nominal_urdf())
    for joint in root.findall('joint'):
        if joint.get('name') in deviations:
            dxyz, drpy = deviations[joint.get('name')]
            origin = joint.find('origin')
            xyz = [float(x) for x in origin.get('xyz').split()]
            rpy = [float(x) for x in origin.get('rpy').split()]
            origin.set('xyz', ' '.join(repr(a + b) for a, b in zip(xyz, dxyz)))
            origin.set('rpy', ' '.join(repr(a + b) for a, b in zip(rpy, drpy)))
    return ET.tostring(root, encoding='unicode')


@pytest.fixture(scope='module')
def nominal():
    c = Chain(nominal_urdf())
    return c, FastChain(c)


@pytest.fixture(scope='module')
def calibrated():
    c = Chain(calibrated_urdf())
    return c, FastChain(c)


def _poses(c, n, rng, margin=2.5, wrist=0.05):
    """Random joint vectors inside the limits, away from the wrist singularity."""
    lo, hi = np.maximum(c.lower, -margin), np.minimum(c.upper, margin)
    out = []
    while len(out) < n:
        q = rng.uniform(lo, hi)
        if abs(q[4]) >= wrist:
            out.append(q)
    return out


def _at(c, q, frame, pos=1e-8, rot=1e-7):
    e = pose_error(c.fk(np.asarray(q, float)), frame)
    return e[0] < pos and e[1] < rot


def test_calibrated_chain_is_solved_approximately(nominal, calibrated):
    assert nominal[1].approx is None
    assert 'refined' not in nominal[1].stats
    assert isinstance(calibrated[1].approx, str)
    assert 'refined' in calibrated[1].stats


def test_not_a_za6_is_rejected_in_both_forms():
    # the wrist axes 3 cm apart: neither the exact nor the nearest ZA6 form fits
    urdf = calibrated_urdf({'joint_5': ([0.0, 0.0, 0.03], [0.0, 0.0, 0.0])})
    with pytest.raises(GeometryError, match='not a calibrated ZA6 either'):
        FastChain(Chain(urdf))


def test_seeded_ik_reaches_the_calibrated_pose_on_the_seed_branch(calibrated):
    c, fc = calibrated
    rng = np.random.default_rng(2)
    n = same = 0
    for q in _poses(c, 300, rng):
        f = c.fk(q)
        seed = q + rng.uniform(-0.01, 0.01, 6)
        qs = fc.ik(f, seed, max_step=0.05)
        assert _at(c, qs, f)
        assert np.max(np.abs(qs - seed)) <= 0.05
        assert fc.branch_of(qs)[:2] == fc.branch_of(q)[:2]
        same += np.max(np.abs(qs - q)) < 1e-6
        n += 1
    assert same >= 0.95 * n


def test_nominal_solution_is_not_accurate_on_the_calibrated_chain(
    nominal, calibrated
):
    """The point of the refinement: the exact nominal solution misses the calibrated pose."""
    cn, fn = nominal
    cc, fc = calibrated
    rng = np.random.default_rng(3)
    worst, solved = 0.0, 0
    for q in _poses(cc, 50, rng):
        f = cc.fk(q)
        assert _at(cc, fc.ik(f, q, max_step=0.2), f)
        try:
            q_nominal = fn.ik(f, q, max_step=0.2)
        except RuntimeError:
            continue  # the nominal arm cannot reach the calibrated pose from there
        worst = max(worst, pose_error(cc.fk(q_nominal), f)[0])
        solved += 1
    assert solved >= 40 and worst > 1e-4


def test_seed_shortcut_equals_the_closed_form_route(calibrated):
    """A seed away from the branch boundaries, refined directly, gives the solution the closed
    form (on the pre-compensated target) + refinement gives."""
    c, fc = calibrated
    rng = np.random.default_rng(4)
    checked = 0
    for q in _poses(c, 200, rng):
        f = c.fk(q)
        seed = [float(x) for x in q + rng.uniform(-0.02, 0.02, 6)]
        if any(fc._boundary(seed)):
            continue
        a = fc._nearest(f, seed, 0.2)
        Rt, pt = fc._target(f)
        r = fc._nearest_exact(fc._precompensated(Rt, pt, seed), seed, 0.2)
        assert a is not None and r is not None and r[0] != 'reject'
        b = fc._refine(Rt, pt, r[0])
        assert np.max(np.abs(np.array(a[0]) - fc._wrap(b, seed))) < 1e-6
        checked += 1
    assert checked > 150


def test_all_solutions_are_complete_and_accurate(calibrated):
    c, fc = calibrated
    rng = np.random.default_rng(5)
    counts = []
    for q in _poses(c, 60, rng, margin=2.0, wrist=0.2):
        f = c.fk(q)
        sols = fc.all_solutions(f)
        counts.append(len(sols))
        for s in sols:
            assert _at(c, s, f)
        qp = np.array([ik_za6.math.remainder(x, ik_za6.TWO_PI) for x in q])
        assert any(np.max(np.abs(np.array(s) - qp)) < 1e-6 for s in sols)
    assert np.median(counts) == 8 and min(counts) >= 4


def test_configurations_are_in_limits_and_accurate(calibrated):
    c, fc = calibrated
    q = np.radians([-32.3, 14.0, 52.1, 10.0, 23.9, 117.7])
    f = c.fk(q)
    sols = fc.configurations(f, q)
    assert len(sols) >= 4
    assert np.max(np.abs(sols[0] - q)) < 1e-6
    for s in sols:
        assert _at(c, s, f)
        assert np.all(s >= c.lower - 1e-9) and np.all(s <= c.upper + 1e-9)


def test_unreachable_pose_still_fails(calibrated):
    c, fc = calibrated
    far = kdl.Frame(kdl.Rotation.RPY(0, 0, 0), kdl.Vector(2.5, 0, 0.5))
    with pytest.raises(RuntimeError):
        fc.ik(far, np.zeros(6), max_step=0.2)


def test_newton_step_solves_the_linear_system():
    rng = np.random.default_rng(6)
    for _ in range(20):
        J = rng.normal(size=(6, 6))
        e = rng.normal(size=6)
        cols = [tuple(J[:, k]) for k in range(6)]
        x = FastChain._lu_solve(FastChain._lu(cols), list(e))
        assert np.allclose(np.array(x), np.linalg.solve(J, e), atol=1e-9)
    singular = [tuple(float(r == 0) for r in range(6))] * 6
    assert FastChain._lu(singular) is None


def test_nominal_results_are_those_of_the_exact_solver(nominal):
    """On a nominal chain nothing of the calibrated path runs: the seeded solve is the exact one
    and the module-level reference solutions (the exact solver before the calibrated path
    existed) are reproduced to rounding."""
    c, fc = nominal
    rng = np.random.default_rng(7)
    for q in _poses(c, 50, rng):
        f = c.fk(q)
        seed = q + rng.uniform(-0.01, 0.01, 6)
        a = fc._nearest(f, seed, 0.2)
        b = fc._nearest_exact(f, seed, 0.2)
        assert a == b
    for q, seed, expected in NOMINAL_REFERENCE:
        got = fc.ik(c.fk(np.radians(q)), np.radians(seed), max_step=0.2)
        assert np.max(np.abs(got - np.array(expected))) < 1e-9


# (q deg, seed deg, result rad) recorded with the exact solver on the fixture URDF before the
# calibrated path existed
NOMINAL_REFERENCE = [
    (
        [-32.3, 14.0, 52.1, 0.0, 23.9, 117.7],
        [-32.51, 14.58, 51.88, 0.35, 24.34, 117.57],
        [
            -0.5637413483941682,
            0.24434609527919515,
            0.909316540289062,
            6.25003081580533e-12,
            0.4171336912266395,
            2.054252529591612,
        ],
    ),
    (
        [40.0, -20.0, -60.0, 95.0, 70.0, -30.0],
        [39.93, -20.15, -60.47, 94.97, 69.69, -30.29],
        [
            0.6981317007977323,
            -0.3490658503988655,
            -1.0471975511965985,
            1.6580627893946125,
            1.2217304763960304,
            -0.5235987755982983,
        ],
    ),
    (
        [-80.0, 60.0, -100.0, -170.0, -40.0, 200.0],
        [-80.38, 59.63, -99.62, -170.09, -40.29, 200.11],
        [
            -1.396263401595461,
            1.047197551196686,
            -1.745329251994486,
            -2.9670597284014777,
            -0.6981317007977985,
            3.4906585039971825,
        ],
    ),
    (
        [10.0, 60.0, -90.0, 30.0, 85.0, 5.0],
        [10.13, 60.18, -89.51, 29.58, 84.85, 4.74],
        [
            0.17453292519943286,
            1.0471975511965967,
            -1.570796326794895,
            0.523598775598299,
            1.4835298641951797,
            0.08726646259971607,
        ],
    ),
    (
        [120.0, 30.0, 20.0, -60.0, -100.0, -250.0],
        [119.42, 29.62, 19.87, -60.13, -99.86, -250.06],
        [
            2.0943951023931953,
            0.5235987755982988,
            0.34906585039886573,
            -1.0471975511965976,
            -1.7453292519943295,
            -4.363323129985824,
        ],
    ),
]
