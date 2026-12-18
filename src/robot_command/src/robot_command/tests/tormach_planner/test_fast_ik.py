"""Exact ZA6 IK (gcode/ik_za6.FastChain) against KDL (no ROS, no robot)."""

import math
import os

import numpy as np
import pytest

PyKDL = pytest.importorskip('PyKDL')
from robot_command.gcode.ik_za6 import FastChain  # noqa: E402
from robot_command.gcode.kinematics import Chain  # noqa: E402
from robot_command.gcode.planner import PlanOptions  # noqa: E402
from robot_command.tormach_planner.paths import LinePath  # noqa: E402
from robot_command.tormach_planner.single import (  # noqa: E402
    ToolChain,
    plan_single,
)  # noqa: E402

kdl = PyKDL
FIX = os.path.join(os.path.dirname(__file__), '..', 'gcode', 'fixtures')
SEED = np.radians([-32.3, 14.0, 52.1, 0.0, 23.9, 117.7])
VLIM = [1.8, 2.8, 3.5, 4.0, 5.2, 8.4]
ALIM = [6.0, 10.0, 12.0, 40.0, 48.0, 80.0]
CART = dict(
    max_trans_vel=1.0, max_trans_acc=2.25, max_trans_dec=-5.0, max_rot_vel=1.57
)


@pytest.fixture(scope='module')
def chains():
    with open(os.path.join(FIX, 'za6.urdf')) as f:
        c = Chain(f.read())
    return c, FastChain(c)


def test_seeded_ik_is_exact_and_stays_on_branch(chains):
    c, fc = chains
    rng = np.random.default_rng(1)
    lo, hi = np.asarray(c.lower), np.asarray(c.upper)
    n = same = 0
    for _ in range(300):
        q = rng.uniform(np.maximum(lo, -2.5), np.minimum(hi, 2.5))
        if (
            abs(q[4]) < 0.05
        ):  # skip the wrist singularity for the exactness check
            continue
        seed = q + rng.uniform(-0.01, 0.01, 6)
        qs = fc.ik(c.fk(q), seed, max_step=0.05)
        f1, f2 = c.fk(qs), c.fk(q)
        assert (f1.p - f2.p).Norm() < 1e-9
        assert (f1.M.Inverse() * f2.M).GetRotAngle()[0] < 1e-8
        # near the elbow singularity the 1 mm offsets give neighbouring exact solutions: any one
        # within the step limit is on the seed's branch
        assert np.max(np.abs(qs - seed)) <= 0.05
        same += np.max(np.abs(qs - q)) < 1e-6
        n += 1
    assert n > 200 and same >= 0.95 * n


def test_unreachable_still_fails(chains):
    _, fc = chains
    f = kdl.Frame(kdl.Rotation.Identity(), kdl.Vector(3.0, 0, 0))
    with pytest.raises(RuntimeError):
        fc.ik(f, SEED)


def test_plan_single_matches_kdl(chains):
    c, fc = chains
    tool = kdl.Frame(
        kdl.Rotation.RPY(0, math.radians(30), 0), kdl.Vector(0.05, 0, 0.2)
    )
    for ch_k, ch_f in ((c, fc), (ToolChain(c, tool), ToolChain(fc, tool))):
        f0 = ch_k.fk(SEED)
        f1 = kdl.Frame(
            f0.M * kdl.Rotation.RPY(0.2, 0, 0.5),
            f0.p + kdl.Vector(0.1, -0.05, 0.03),
        )
        a = plan_single(
            LinePath(f0, f1, CART),
            ch_k,
            SEED,
            VLIM,
            ALIM,
            CART,
            0.5,
            0.5,
            PlanOptions(),
        )
        b = plan_single(
            LinePath(f0, f1, CART),
            ch_f,
            SEED,
            VLIM,
            ALIM,
            CART,
            0.5,
            0.5,
            PlanOptions(),
        )
        assert abs(a['duration'] - b['duration']) < 0.01 * a['duration']
        assert np.allclose(a['q'][-1], b['q'][-1], atol=1e-5)
        assert b['pos_dev_m'] < 1e-5
