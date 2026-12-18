"""Batched (numpy) kinematics and path orientations used by the planners' path checks: each must
give the same result as the per-sample KDL version it replaces."""

import math
import os

import numpy as np
import pytest

PyKDL = pytest.importorskip('PyKDL')
from robot_command.gcode.ik_za6 import FastChain  # noqa: E402
from robot_command.gcode.kinematics import Chain  # noqa: E402
from robot_command.tormach_planner import paths  # noqa: E402
from robot_command.tormach_planner.paths import (  # noqa: E402
    CircPath,
    LinePath,
    rot_angle_batch,
)
from robot_command.tormach_planner.seq import _exp, _exp_batch  # noqa: E402
from robot_command.tormach_planner.single import ToolChain  # noqa: E402

kdl = PyKDL
FIX = os.path.join(os.path.dirname(__file__), '..', 'gcode', 'fixtures')
CART = dict(
    max_trans_vel=1.0, max_trans_acc=2.25, max_trans_dec=-5.0, max_rot_vel=1.57
)
TOOL = kdl.Frame(
    kdl.Rotation.RPY(0, math.radians(30), 0), kdl.Vector(0.05, 0, 0.2)
)


def _np(M):
    return np.array([[M[r, c] for c in range(3)] for r in range(3)])


@pytest.fixture(scope='module')
def chain():
    with open(os.path.join(FIX, 'za6.urdf')) as f:
        return Chain(f.read())


@pytest.mark.parametrize('wrap', ['chain', 'fast', 'tool'])
def test_fk_batch_matches_fk(chain, wrap):
    ch = {
        'chain': chain,
        'fast': FastChain(chain),
        'tool': ToolChain(chain, TOOL),
    }[wrap]
    rng = np.random.default_rng(1)
    Q = rng.uniform(chain.lower, chain.upper, (200, chain.n))
    R, P = ch.fk_batch(Q)
    for q, Rb, pb in zip(Q, R, P):
        f = ch.fk(q)
        assert np.allclose(pb, list(f.p), atol=1e-12)
        assert np.allclose(Rb, _np(f.M), atol=1e-12)
    assert np.allclose(ch.fk_xyz(Q), P, atol=1e-12)


def test_fk_batch_rejects_bad_input(chain):
    with pytest.raises(ValueError):
        chain.fk_batch(np.zeros((3, chain.n - 1)))
    with pytest.raises(ValueError):
        chain.fk_batch(np.full((1, chain.n), np.nan))


def _random_rot(rng):
    return kdl.Rotation.RPY(*rng.uniform(-math.pi, math.pi, 3))


def test_rot_angle_batch_matches_kdl_also_for_small_and_large_angles():
    rng = np.random.default_rng(2)
    A, B, ref = [], [], []
    for ang in [0.0, 1e-9, 1e-6, 1e-3, 0.5, 2.0, math.pi - 1e-6]:
        for _ in range(5):
            ra = _random_rot(rng)
            ax = kdl.Vector(*rng.normal(size=3))
            ax.Normalize()
            rb = ra * kdl.Rotation.Rot(ax, ang)
            A.append(_np(ra))
            B.append(_np(rb))
            ref.append(ang)
    got = rot_angle_batch(np.array(A), np.array(B))
    assert np.allclose(got, ref, atol=1e-9)


@pytest.mark.parametrize('kind', ['line', 'circ'])
def test_path_rot_batch_matches_frames(kind):
    f0 = kdl.Frame(kdl.Rotation.RPY(3.0, 0.1, -0.4), kdl.Vector(0.4, 0.0, 0.3))
    f1 = kdl.Frame(kdl.Rotation.RPY(2.6, -0.2, 0.7), kdl.Vector(0.3, 0.2, 0.25))
    if kind == 'line':
        path = LinePath(f0, f1, CART)
    else:
        path = CircPath(f0, [0.38, 0.12, 0.29], f1, CART)
    u = np.linspace(0, path.U, 50)
    R = path.rot_batch(u)
    for Rb, f in zip(R, path.frames(u)):
        assert np.allclose(Rb, _np(f.M), atol=1e-12)
    # clip=True clamps to the path ends, as the deviation check does
    Rc = path.rot_batch(np.array([-1.0, path.U + 1.0]), clip=True)
    ends = path.frames(np.array([0.0, path.U]))
    assert np.allclose(Rc[0], _np(ends[0].M)) and np.allclose(
        Rc[1], _np(ends[1].M)
    )


def test_slerp_batch_matches_slerp_near_and_far():
    q0 = np.array([1.0, 0.0, 0.0, 0.0])
    for q1 in (
        np.array([0.9999, 0.01, 0.0, 0.0]),
        np.array([0.0, 0.0, 1.0, 0.0]),
    ):
        q1 = q1 / np.linalg.norm(q1)
        t = np.linspace(0, 1, 11)
        got = paths.slerp_batch(q0, q1, t)
        ref = np.array([paths._slerp(q0, q1, ti) for ti in t])
        assert np.allclose(got, ref, atol=1e-12)


def test_exp_batch_matches_exp():
    rng = np.random.default_rng(3)
    V = np.vstack(
        [np.zeros(3), 1e-9 * rng.normal(size=3), rng.normal(size=(20, 3))]
    )
    for Rb, v in zip(_exp_batch(V), V):
        assert np.allclose(Rb, _np(_exp(v)), atol=1e-12)
