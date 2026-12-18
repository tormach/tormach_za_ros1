import math
import unittest

from robot_toolpath import JointTrajectory, SplineSegment, TrajectoryPoint


class TrajectoryTests(unittest.TestCase):
    def test_known_interpolants(self):
        for derivatives, expected in (
            ((), 0.25),
            ((0,), 0.15625),
            ((0, 0), 0.103515625),
        ):
            start = TrajectoryPoint(2, (0,), *[(v,) for v in derivatives])
            end = TrajectoryPoint(4, (1,), *[(v,) for v in derivatives])
            segment = SplineSegment(start, end)
            self.assertAlmostEqual(segment.sample(2.5).positions[0], expected)
            self.assertEqual(segment.order, 1 + 2 * len(derivatives))

    def test_derivative_units_and_boundary_hold(self):
        segment = SplineSegment(
            TrajectoryPoint(1, (0,)), TrajectoryPoint(3, (4,))
        )
        self.assertEqual(segment.sample(2).velocities, (2.0,))
        self.assertEqual(segment.sample(1).velocities, (2.0,))
        self.assertEqual(segment.sample(3).velocities, (2.0,))
        self.assertEqual(segment.sample(0).positions, (0.0,))
        self.assertEqual(segment.sample(4).positions, (4.0,))
        self.assertEqual(segment.sample(4).velocities, (0.0,))

    def test_lowest_common_derivatives(self):
        a = TrajectoryPoint(0, (0,), (1,), (2,))
        b = TrajectoryPoint(1, (1,), (0,))
        self.assertEqual(SplineSegment(a, b).order, 3)
        self.assertEqual(SplineSegment(a, TrajectoryPoint(1, (1,))).order, 1)
        # Acceleration alone is ignored by the controller interpolator.
        self.assertEqual(
            SplineSegment(
                TrajectoryPoint(0, (0,), accelerations=(5,)),
                TrajectoryPoint(1, (1,), accelerations=(6,)),
            ).order,
            1,
        )

    def test_knot_uses_next_segment_and_keeps_joint_revolutions(self):
        tr = JointTrajectory(
            ('joint_a',),
            [
                TrajectoryPoint(0, (0,)),
                TrajectoryPoint(1, (2 * math.pi,)),
                TrajectoryPoint(2, (3 * math.pi,)),
            ],
        )
        self.assertAlmostEqual(tr.sample(0.5).positions[0], math.pi)
        self.assertAlmostEqual(tr.sample(1).velocities[0], math.pi)

    def test_invalid_input(self):
        for value in (math.nan, math.inf, True, '1'):
            with self.assertRaises(ValueError):
                TrajectoryPoint(0, (value,))
        with self.assertRaises(ValueError):
            TrajectoryPoint(0, (1, 2), (1,))
        with self.assertRaises(ValueError):
            JointTrajectory(
                ('a',), [TrajectoryPoint(1, (0,)), TrajectoryPoint(1, (1,))]
            )
        with self.assertRaises(ValueError):
            JointTrajectory(
                ('a', 'a'),
                [TrajectoryPoint(0, (0, 0)), TrajectoryPoint(1, (1, 1))],
            )


if __name__ == '__main__':
    unittest.main()
