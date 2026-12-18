"""Optional cross-check against a real ros_control header (no ROS node needed).

Set TOOLPATH_CONTROLLER_INCLUDE to joint_trajectory_controller/include.
"""

import os
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unittest

from robot_toolpath import SplineSegment, TrajectoryPoint


@unittest.skipUnless(
    os.environ.get('TOOLPATH_CONTROLLER_INCLUDE') and shutil.which('g++'),
    'set TOOLPATH_CONTROLLER_INCLUDE and install g++ for controller oracle',
)
class ControllerReferenceTests(unittest.TestCase):
    def test_matches_controller_for_derivative_orders_and_boundaries(self):
        rng = random.Random(601)
        requests, actual = [], []
        for first in range(3):
            for last in range(3):
                for duration in (0.01, 0.1, 1.0, 10.0):
                    p0, v0, a0, p1, v1, a1 = (
                        rng.uniform(-3, 3) for _ in range(6)
                    )
                    t0, t1 = 1.0, 1.0 + duration
                    start = TrajectoryPoint(t0, (p0,), *((v0,), (a0,))[:first])
                    end = TrajectoryPoint(t1, (p1,), *((v1,), (a1,))[:last])
                    segment = SplineSegment(start, end)
                    for u in (-0.1, 0, 0.1, 0.5, 0.9, 1, 1.1):
                        t = t0 + u * duration
                        requests.append(
                            ' '.join(
                                map(
                                    str,
                                    (
                                        first,
                                        last,
                                        t0,
                                        t1,
                                        p0,
                                        v0,
                                        a0,
                                        p1,
                                        v1,
                                        a1,
                                        t,
                                    ),
                                )
                            )
                        )
                        state = segment.sample(t)
                        actual.append(
                            (
                                state.positions[0],
                                state.velocities[0],
                                state.accelerations[0],
                            )
                        )
        with tempfile.TemporaryDirectory() as folder:
            binary = str(Path(folder) / 'spline_reference')
            subprocess.run(
                [
                    'g++',
                    '-std=c++11',
                    '-O2',
                    '-I' + os.environ['TOOLPATH_CONTROLLER_INCLUDE'],
                    str(Path(__file__).with_name('spline_reference.cpp')),
                    '-o',
                    binary,
                ],
                check=True,
                capture_output=True,
            )
            result = subprocess.run(
                [binary],
                input='\n'.join(requests) + '\n',
                text=True,
                check=True,
                capture_output=True,
            )
        reference = [
            tuple(map(float, row.split())) for row in result.stdout.splitlines()
        ]
        self.assertEqual(len(reference), len(actual))
        for index, (got, expected) in enumerate(zip(actual, reference)):
            for a, b in zip(got, expected):
                self.assertAlmostEqual(
                    a, b, delta=2e-8 * (1 + abs(b)), msg=requests[index]
                )
