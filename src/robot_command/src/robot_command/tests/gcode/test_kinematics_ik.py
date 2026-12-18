"""Chain.ik, the seeded numeric IK behind the closed-form solver's fallback."""

import math
import os

import numpy as np
import pytest

pytest.importorskip('PyKDL')
from robot_command.gcode.kinematics import Chain, pose_error  # noqa: E402

URDF = os.path.join(os.path.dirname(__file__), 'fixtures', 'za6.urdf')


@pytest.fixture(scope='module')
def chain():
    with open(URDF) as f:
        return Chain(f.read())


def test_ik_near_the_wrist_singularity_stays_at_the_seed(chain):
    """At |J5| = 1e-4 rad, J4 and J6 trade off almost freely: from a seed that already solves the
    pose, the solution is the seed (no drift along J4/J6)."""
    q = np.array([0.3, 0.4, -0.5, 0.8, 1e-4, -1.2])
    sol = chain.ik(chain.fk(q), q)
    assert np.max(np.abs(sol - q)) < 1e-9


def test_ik_takes_the_smallest_joint_step(chain):
    """Near the wrist singularity a small orientation change is taken by the smallest joint
    motion, not by a J4/J6 swing."""
    q = np.array([0.3, 0.4, -0.5, 0.8, 1e-4, -1.2])
    target = np.array([0.3, 0.4, -0.5, 0.8, 1e-4, -1.2]) + np.array(
        [1e-3, -1e-3, 1e-3, 0.0, 0.0, 0.0]
    )
    sol = chain.ik(chain.fk(target), q)
    err = pose_error(chain.fk(sol), chain.fk(target))
    assert err[0] < 1e-9 and err[1] < 1e-8
    assert np.max(np.abs(sol - q)) < 5e-3


def test_ik_keeps_a_joint_at_its_limit_inside_the_range(chain):
    """A target that needs J6 past its limit near the wrist singularity: J6 stops inside its range
    and J4 takes the rest of the rotation (J4 and J6 rotate about nearly the same axis).
    """
    hi6 = chain.upper[5]
    q = np.array([0.3, 0.4, -0.5, 0.8, 1e-4, hi6 - 2e-3])
    target = q.copy()
    target[3] += 5e-3
    target[5] += 5e-3  # J6 5 mrad further: 3 mrad past its limit
    frame = chain.fk(target)
    sol = chain.ik(frame, q)
    assert sol[5] <= hi6
    assert sol[3] > q[3]
    err = pose_error(chain.fk(sol), frame)
    assert err[0] < 1e-6 and err[1] < 1e-5


def test_ik_is_repeatable(chain):
    """The same frame and seed give the same solution, bit for bit."""
    q = np.array([-0.2, 0.1, 0.3, -1.0, 0.7, 2.0])
    seed = q + 0.03
    a = chain.ik(chain.fk(q), seed)
    b = chain.ik(chain.fk(q), seed)
    assert np.array_equal(a, b)
    assert math.isclose(float(np.max(np.abs(a - q))), 0.0, abs_tol=1e-9)
