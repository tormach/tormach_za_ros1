import math
import unittest

from robot_toolpath import (
    JointTrajectory,
    TrajectoryPoint,
    trajectory_chunk,
    make_document,
)


class SamplingTests(unittest.TestCase):
    def test_rotating_offset_tool_follows_arc_not_endpoint_chord(self):
        tr = JointTrajectory(
            ('yaw',),
            [TrajectoryPoint(0, (0,)), TrajectoryPoint(1, (math.pi / 2,))],
        )

        def fk(names, q):
            self.assertEqual(names, ('yaw',))
            return (0.1 * math.cos(q[0]), 0.1 * math.sin(q[0]), 0.2)

        chunk = trajectory_chunk(
            tr, fk, chunk_id='arc', interval_s=0.25, include_feed=True
        )
        self.assertEqual(chunk['time_s'], [0, 0.25, 0.5, 0.75, 1])
        self.assertAlmostEqual(chunk['points_xyz'][6], 0.1 / math.sqrt(2))
        for speed in chunk['feed_mps']:
            self.assertAlmostEqual(speed, math.pi * 0.05, places=7)
        make_document([chunk], 'arc-test')

    def test_knots_limits_and_cancellation(self):
        tr = JointTrajectory(
            ('x',),
            [
                TrajectoryPoint(0, (0,)),
                TrajectoryPoint(0.23, (1,)),
                TrajectoryPoint(0.5, (2,)),
            ],
        )

        def fk(names, q):
            return q[0], 0, 0

        chunk = trajectory_chunk(tr, fk, chunk_id='test', interval_s=0.1)
        self.assertIn(0.23, chunk['time_s'])
        self.assertEqual(len(chunk['time_s']), 7)
        self.assertNotIn('feed_mps', chunk)
        with self.assertRaises(ValueError):
            trajectory_chunk(tr, fk, chunk_id='test', max_points=2)
        with self.assertRaises(InterruptedError):
            trajectory_chunk(tr, fk, chunk_id='test', cancelled=lambda: True)
        with self.assertRaises(ValueError):
            trajectory_chunk(
                tr, lambda names, q: (math.nan, 0, 0), chunk_id='test'
            )

    def test_product_sampling_skips_dense_knots(self):
        tr = JointTrajectory(
            ('x',),
            [TrajectoryPoint(i * 0.01, (i * 0.01,)) for i in range(101)],
        )
        samples = []

        def fk(names, q):
            samples.append(q[0])
            return q[0], 0, 0

        chunk = trajectory_chunk(
            tr,
            fk,
            chunk_id='dense',
            interval_s=0.02,
            include_knots=False,
        )
        self.assertLessEqual(len(samples), 52)
        self.assertEqual(chunk['time_s'][0], 0)
        self.assertEqual(chunk['time_s'][-1], 1)

    def test_required_checkpoint_times_are_retained(self):
        tr = JointTrajectory(
            ('x',),
            [
                TrajectoryPoint(0, (0,)),
                TrajectoryPoint(1, (1,)),
            ],
        )

        def fk(names, q):
            return q[0], 0, 0

        chunk = trajectory_chunk(
            tr,
            fk,
            chunk_id='checkpoints',
            interval_s=0.4,
            required_times_s=[0.125, 0.5, 0.5, 0.875],
        )
        for checkpoint in (0.125, 0.5, 0.875):
            self.assertIn(checkpoint, chunk['time_s'])
        self.assertEqual(chunk['sampling']['required_times'], 3)
        with self.assertRaises(ValueError):
            trajectory_chunk(tr, fk, chunk_id='before', required_times_s=[-0.1])
        with self.assertRaises(ValueError):
            trajectory_chunk(tr, fk, chunk_id='after', required_times_s=[1.1])
        with self.assertRaises(ValueError):
            trajectory_chunk(
                tr,
                fk,
                chunk_id='limit',
                interval_s=1,
                required_times_s=[0.2, 0.4, 0.6, 0.8],
                max_points=5,
            )
