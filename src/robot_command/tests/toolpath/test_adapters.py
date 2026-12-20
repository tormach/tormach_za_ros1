import math
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from robot_toolpath import (
    from_ros_trajectory,
    load_csv_trajectory,
    make_document,
)
from robot_toolpath.rviz import marker_specs


class AdapterTests(unittest.TestCase):
    def read_csv(self, contents):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'trajectory.csv'
            path.write_text(contents)
            return load_csv_trajectory(path)

    def test_csv_orders_units_and_loader_offset(self):
        for fields, order in (
            (('Pos',), 1),
            (('Pos', 'Vel'), 3),
            (('Pos', 'Vel', 'Acc'), 5),
        ):
            header = 'Time,' + ','.join(
                f'Joint {i+1} {f}' for f in fields for i in range(6)
            )
            values = ',' + ','.join(['90'] * (6 * len(fields)))
            trajectory = self.read_csv(
                '# provenance\n\n'
                + header
                + '\n0'
                + values
                + '\n1'
                + values
                + '\n'
            )
            point = trajectory.points[0]
            self.assertEqual(point.time_s, 1e-9)
            self.assertAlmostEqual(point.positions[0], math.pi / 2)
            self.assertEqual(trajectory.segments[0].order, order)
            if point.velocities:
                self.assertAlmostEqual(point.velocities[0], math.pi / 2)
            if point.accelerations:
                self.assertAlmostEqual(point.accelerations[0], math.pi / 2)

    def test_csv_rejects_ambiguous_or_invalid_inputs(self):
        header = 'Time,' + ','.join(f'Joint {i+1} Pos' for i in range(6))
        for text in (
            '',
            'Time,X\n0,1',
            header + '\n0,1',
            header + '\n0,1,1,1,1,1,nan\n1,1,1,1,1,1,1',
        ):
            with self.assertRaises(ValueError):
                self.read_csv(text)

    def test_ros_empty_derivatives_mean_linear(self):
        points = [
            SimpleNamespace(
                time_from_start=SimpleNamespace(to_sec=lambda t=t: t),
                positions=[t],
                velocities=[],
                accelerations=[],
            )
            for t in (0.0, 1.0)
        ]
        trajectory = from_ros_trajectory(
            SimpleNamespace(joint_names=['joint'], points=points)
        )
        self.assertEqual(trajectory.segments[0].order, 1)
        self.assertEqual(trajectory.sample(0.5).positions, (0.5,))

    def test_rviz_keeps_chunks_separate_and_clears_previous_snapshot(self):
        doc = make_document(
            [
                dict(id='a', motion_kind='cut', points_xyz=[0, 0, 0, 1, 0, 0]),
                dict(id='b', motion_kind='cut', points_xyz=[9, 0, 0, 10, 0, 0]),
            ],
            'snapshot',
        )
        specs = marker_specs(doc)
        self.assertEqual(specs[0], dict(action=3))
        self.assertEqual(len(specs), 3)
        self.assertEqual(specs[1]['points'], [[0, 0, 0], [1, 0, 0]])
        self.assertEqual(specs[2]['points'], [[9, 0, 0], [10, 0, 0]])
        self.assertEqual(specs[1]['frame_id'], 'world')
        self.assertEqual(
            marker_specs(make_document([], 'empty')), [dict(action=3)]
        )

    def test_rviz_motion_styles_and_failure_markers(self):
        chunks = [
            dict(
                id='rapid',
                motion_kind='rapid',
                status='complete',
                points_xyz=[0, 0, 0, 1, 0, 0],
            ),
            dict(
                id='failed',
                motion_kind='cut',
                status='failed',
                quality='nominal',
                points_xyz=[1, 0, 0, 2, 0, 0],
            ),
        ]
        failure = dict(
            kind='motion_failure',
            failure_kind='unreachable',
            message='Target is 20 mm outside reach.',
            location_world_xyz=[1.5, 0, 0],
        )
        specs = marker_specs(
            make_document(
                chunks, 'failed', status='failed', diagnostics=[failure]
            )
        )
        self.assertEqual(len(specs), 5)
        self.assertEqual(specs[1]['color'], [0.45, 0.55, 0.62, 0.55])
        self.assertEqual(specs[2]['color'], [0.80, 0.25, 0.95, 1.0])
        self.assertEqual(specs[3]['type'], 2)
        self.assertEqual(specs[3]['position'], [1.5, 0, 0])
        self.assertEqual(specs[4]['type'], 9)
        self.assertEqual(specs[4]['text'], failure['message'])

    def test_rviz_conditional_motion_has_its_own_green(self):
        chunk = dict(
            id='after-gcode',
            motion_kind='movej',
            quality='conditional',
            points_xyz=[0, 0, 0, 1, 0, 0],
        )
        specs = marker_specs(make_document([chunk], 'conditional'))

        self.assertEqual(specs[1]['color'], [0.0, 0.9, 0.48, 1.0])

    def test_rviz_frame_annotation_uses_document_coordinates(self):
        chunk = dict(
            id='path', motion_kind='cut', points_xyz=[0, 0, 0, 1, 0, 0]
        )
        half = math.sqrt(0.5)
        frame = dict(
            id='rotated',
            role='user',
            label='User frame: rotated',
            position_xyz=[1, 2, 3],
            orientation_xyzw=[0, 0, half, half],
            axis_length_m=0.1,
        )
        specs = marker_specs(make_document([chunk], 'frames', frames=[frame]))
        self.assertEqual(len(specs), 6)  # delete, path, XYZ arrows, label
        x_axis = specs[2]
        self.assertEqual(x_axis['type'], 0)
        self.assertEqual(x_axis['points'][0], [1, 2, 3])
        self.assertAlmostEqual(x_axis['points'][1][0], 1)
        self.assertAlmostEqual(x_axis['points'][1][1], 2.1)
        self.assertAlmostEqual(x_axis['points'][1][2], 3)
        self.assertEqual(specs[5]['text'], 'User frame: rotated')
