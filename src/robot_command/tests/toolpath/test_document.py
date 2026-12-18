from copy import deepcopy
import math
import tempfile
from pathlib import Path
import unittest

from robot_toolpath import (
    make_document,
    validate_document,
    save_document,
    load_document,
)


class DocumentTests(unittest.TestCase):
    def setUp(self):
        self.chunk = dict(
            id='cut-1',
            motion_kind='cut',
            points_xyz=[0, 0, 0, 1, 2, 3],
            time_s=[0, 1],
            feed_mps=[0, 0.1],
            feed_method='jacobian',
        )
        self.doc = make_document([self.chunk], 'fixture')

    def test_roundtrip_and_input_independence(self):
        self.chunk['points_xyz'][0] = 99
        self.assertEqual(self.doc['chunks'][0]['points_xyz'][0], 0)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'path.json'
            save_document(self.doc, path)
            self.assertEqual(load_document(path), self.doc)

    def test_rejects_misaligned_nonfinite_or_ambiguous_data(self):
        for key, value in (
            ('points_xyz', [0, 0, math.nan, 1, 1, 1]),
            ('time_s', [0, 0]),
            ('feed_mps', [1]),
            ('feed_mps', [-1, 2]),
            ('id', ''),
        ):
            doc = deepcopy(self.doc)
            doc['chunks'][0][key] = value
            with self.assertRaises(ValueError, msg=key):
                validate_document(doc)
        doc = deepcopy(self.doc)
        doc['chunks'].append(deepcopy(doc['chunks'][0]))
        with self.assertRaises(ValueError):
            validate_document(doc)

    def test_rejects_unknown_version_and_nonfinite_metadata(self):
        for key, value in (
            ('schema_version', 2),
            ('schema_version', True),
            ('metadata', {'value': math.inf}),
        ):
            doc = deepcopy(self.doc)
            doc[key] = value
            with self.assertRaises(ValueError):
                validate_document(doc)

    def test_empty_partial_result_is_valid(self):
        doc = make_document(
            [],
            'stopped',
            status='partial',
            diagnostics=[{'message': 'Input required', 'line': 12}],
        )
        self.assertEqual(validate_document(doc)['status'], 'partial')

    def test_planner_source_range_and_motion_failure(self):
        doc = deepcopy(self.doc)
        doc['chunks'][0].update(
            status='failed',
            quality='nominal',
            sources=[
                dict(
                    file='program.py',
                    line=12,
                    occurrence=2,
                    line_range=[10, 14],
                )
            ],
            planner=dict(
                speed_cap_mps=0.4, cap_reduced=True, binding=['joint_2_acc']
            ),
        )
        doc['diagnostics'] = [
            dict(
                kind='motion_failure',
                failure_kind='joint_limit',
                message='Joint 2 would exceed its limit.',
                location_world_xyz=[0.1, 0.2, 0.3],
                source=dict(file='program.py', line=12, occurrence=2),
                time_s=1.2,
                path_s=0.4,
                joint='joint_2',
                detail=dict(limit_deg=90.0, value_deg=91.0),
            )
        ]
        self.assertEqual(validate_document(doc), doc)
        # A missing frame can be diagnosed honestly without inventing a location.
        doc['diagnostics'][0] = dict(
            kind='motion_failure',
            failure_kind='frame',
            message='User frame "fixture" does not exist.',
        )
        self.assertEqual(validate_document(doc), doc)

    def test_rejects_invalid_failure_planner_or_source_range(self):
        base = deepcopy(self.doc)
        changes = [
            (
                'diagnostics',
                [
                    dict(
                        kind='motion_failure',
                        failure_kind='unknown',
                        message='bad',
                    )
                ],
            ),
            (
                'diagnostics',
                [
                    dict(
                        kind='motion_failure',
                        failure_kind='collision',
                        message='',
                        location_world_xyz=[0, 0, 0],
                    )
                ],
            ),
            (
                'diagnostics',
                [
                    dict(
                        kind='motion_failure',
                        failure_kind='collision',
                        message='hit',
                        location_world_xyz=[0, 0],
                    )
                ],
            ),
        ]
        for key, value in changes:
            doc = deepcopy(base)
            doc[key] = value
            with self.assertRaises(ValueError):
                validate_document(doc)
        for key, value in (
            (
                'sources',
                [dict(file='p.py', line=8, occurrence=1, line_range=[9, 10])],
            ),
            ('planner', dict(speed_cap_mps=-1)),
            ('planner', dict(cap_reduced=1)),
            ('planner', dict(binding=['ok', ''])),
        ):
            doc = deepcopy(base)
            doc['chunks'][0][key] = value
            with self.assertRaises(ValueError):
                validate_document(doc)

    def test_frame_annotations_are_in_document_coordinates(self):
        frame = dict(
            id='user-table',
            role='user',
            label='User frame: table',
            position_xyz=[0.1, 0.2, 0.3],
            orientation_xyzw=[0, 0, 0, 1],
            axis_length_m=0.05,
        )
        doc = make_document([self.chunk], 'frame', frames=[frame])
        self.assertEqual(doc['frames'], [frame])
        for change in (
            lambda f: f.update(orientation_xyzw=[0, 0, 0, 2]),
            lambda f: f.update(position_xyz=[0, 0]),
            lambda f: f.update(axis_length_m=0),
            lambda f: f.update(label=''),
        ):
            invalid = deepcopy(doc)
            change(invalid['frames'][0])
            with self.assertRaises(ValueError):
                validate_document(invalid)
        duplicate = deepcopy(doc)
        duplicate['frames'].append(deepcopy(frame))
        with self.assertRaises(ValueError):
            validate_document(duplicate)
