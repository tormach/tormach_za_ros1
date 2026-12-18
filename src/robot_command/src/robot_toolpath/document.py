"""Version 1 path document; plain JSON, SI units, no renderer dependencies."""

import json
from copy import deepcopy
from math import sqrt

from .trajectory import finite_number


STATUSES = ('building', 'complete', 'partial', 'failed', 'cancelled', 'stale')
QUALITIES = ('planned', 'generated', 'nominal', 'conditional')
FAILURE_KINDS = (
    'unreachable',
    'joint_limit',
    'singularity',
    'collision',
    'frame',
    'limits_infeasible',
)


def _text(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f'{label} must be a nonempty string')


def _source(value, label='source'):
    if not isinstance(value, dict):
        raise ValueError(f'{label} must be an object')
    _text(value.get('file'), f'{label} file')
    for key in ('line', 'occurrence'):
        if type(value.get(key)) is not int or value[key] < 1:
            raise ValueError(f'{label} {key} must be a positive integer')
    if 'line_range' in value:
        lines = value['line_range']
        if (
            not isinstance(lines, list)
            or len(lines) != 2
            or any(type(line) is not int or line < 1 for line in lines)
            or lines[1] < lines[0]
            or not lines[0] <= value['line'] <= lines[1]
        ):
            raise ValueError(
                f'{label} line_range must be an inclusive range containing line'
            )


def _motion_failure(value):
    if value.get('failure_kind') not in FAILURE_KINDS:
        raise ValueError('invalid motion failure kind')
    _text(value.get('message'), 'motion failure message')
    if 'location_world_xyz' in value:
        location = value['location_world_xyz']
        if not isinstance(location, list) or len(location) != 3:
            raise ValueError('motion failure location must be an XYZ triple')
        for coordinate in location:
            finite_number(coordinate, 'motion failure coordinate')
    if 'source' in value:
        _source(value['source'], 'motion failure source')
    for key in ('time_s', 'path_s'):
        if key in value and finite_number(value[key], key) < 0:
            raise ValueError(f'{key} must be nonnegative')
    if 'joint' in value:
        _text(value['joint'], 'motion failure joint')
    if 'detail' in value and not isinstance(value['detail'], dict):
        raise ValueError('motion failure detail must be an object')


def _frame(value, ids):
    if not isinstance(value, dict):
        raise ValueError('frame annotation must be an object')
    _text(value.get('id'), 'frame id')
    if value['id'] in ids:
        raise ValueError('frame annotation ids must be unique')
    ids.add(value['id'])
    _text(value.get('label'), 'frame label')
    _text(value.get('role'), 'frame role')
    position = value.get('position_xyz')
    orientation = value.get('orientation_xyzw')
    if not isinstance(position, list) or len(position) != 3:
        raise ValueError('frame position must be an XYZ triple')
    if not isinstance(orientation, list) or len(orientation) != 4:
        raise ValueError('frame orientation must be an XYZW quaternion')
    for coordinate in position:
        finite_number(coordinate, 'frame position')
    quaternion = [
        finite_number(item, 'frame orientation') for item in orientation
    ]
    norm = sqrt(sum(item * item for item in quaternion))
    if abs(norm - 1.0) > 1e-6:
        raise ValueError('frame orientation quaternion must be normalized')
    if (
        'axis_length_m' in value
        and finite_number(value['axis_length_m'], 'axis_length_m') <= 0
    ):
        raise ValueError('axis_length_m must be positive')


def validate_document(doc):
    """Validate data used by both displays; return doc or raise ValueError."""
    if (
        not isinstance(doc, dict)
        or type(doc.get('schema_version')) is not int
        or doc['schema_version'] != 1
    ):
        raise ValueError('unsupported schema_version')
    _text(doc.get('preview_id'), 'preview_id')
    if type(doc.get('revision')) is not int or doc['revision'] < 0:
        raise ValueError('revision must be a nonnegative integer')
    if doc.get('status') not in STATUSES or doc.get('quality') not in QUALITIES:
        raise ValueError('invalid status or quality')
    coord = doc.get('coordinate_system', {})
    if not isinstance(coord, dict) or any(
        coord.get(k) != v
        for k, v in (('units', 'm'), ('up', 'z'), ('handedness', 'right'))
    ):
        raise ValueError(
            'coordinate_system must specify meters, z-up, right-handed'
        )
    _text(coord.get('frame'), 'frame')
    if not isinstance(doc.get('chunks'), list) or not isinstance(
        doc.get('diagnostics'), list
    ):
        raise ValueError('chunks and diagnostics must be arrays')
    if 'frames' in doc:
        if not isinstance(doc['frames'], list):
            raise ValueError('frames must be an array')
        frame_ids = set()
        for frame in doc['frames']:
            _frame(frame, frame_ids)
    ids = set()
    for chunk in doc['chunks']:
        if not isinstance(chunk, dict):
            raise ValueError('chunk must be an object')
        _text(chunk.get('id'), 'chunk id')
        if chunk['id'] in ids:
            raise ValueError('chunk ids must be unique')
        ids.add(chunk['id'])
        _text(chunk.get('motion_kind'), 'motion_kind')
        if 'quality' in chunk and chunk['quality'] not in QUALITIES:
            raise ValueError('invalid chunk quality')
        if 'status' in chunk and chunk['status'] not in STATUSES:
            raise ValueError('invalid chunk status')
        points = chunk.get('points_xyz')
        if not isinstance(points, list) or len(points) < 6 or len(points) % 3:
            raise ValueError('points_xyz must contain at least two XYZ triples')
        for p in points:
            finite_number(p, 'coordinate')
        n = len(points) // 3
        for field in ('time_s', 'feed_mps'):
            if field not in chunk:
                continue
            values = chunk[field]
            if not isinstance(values, list) or len(values) != n:
                raise ValueError(f'{field} must have one value per vertex')
            for value in values:
                if finite_number(value, field) < 0:
                    raise ValueError(f'{field} must be nonnegative')
            if field == 'time_s' and any(
                b <= a for a, b in zip(values, values[1:])
            ):
                raise ValueError(
                    'time_s must be strictly increasing within a chunk'
                )
        if 'feed_mps' in chunk:
            _text(chunk.get('feed_method'), 'feed_method')
        planner = chunk.get('planner')
        if planner is not None:
            if not isinstance(planner, dict):
                raise ValueError('planner must be an object')
            if (
                'speed_cap_mps' in planner
                and finite_number(planner['speed_cap_mps'], 'speed_cap_mps') < 0
            ):
                raise ValueError('speed_cap_mps must be nonnegative')
            if (
                'cap_reduced' in planner
                and type(planner['cap_reduced']) is not bool
            ):
                raise ValueError('cap_reduced must be boolean')
            if 'binding' in planner and (
                not isinstance(planner['binding'], list)
                or any(
                    not isinstance(item, str) or not item
                    for item in planner['binding']
                )
            ):
                raise ValueError('planner binding must be an array of strings')
        sources = chunk.get('sources', [])
        if not isinstance(sources, list):
            raise ValueError('sources must be an array')
        for source in sources:
            _source(source)
    for diagnostic in doc['diagnostics']:
        if not isinstance(diagnostic, (str, dict)):
            raise ValueError('diagnostic must be a string or object')
        if (
            isinstance(diagnostic, dict)
            and diagnostic.get('kind') == 'motion_failure'
        ):
            _motion_failure(diagnostic)
    # Also reject non-finite numbers, arbitrary objects or cycles in metadata.
    try:
        json.dumps(doc, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError('document must contain finite JSON data') from exc
    return doc


def make_document(
    chunks,
    preview_id,
    *,
    revision=0,
    quality='generated',
    status='complete',
    frame='world',
    diagnostics=None,
    metadata=None,
    frames=None,
):
    doc = dict(
        schema_version=1,
        preview_id=preview_id,
        revision=revision,
        status=status,
        quality=quality,
        coordinate_system=dict(
            frame=frame, units='m', up='z', handedness='right'
        ),
        chunks=deepcopy(list(chunks)),
        diagnostics=deepcopy(diagnostics or []),
        metadata=deepcopy(metadata or {}),
    )
    if frames is not None:
        doc['frames'] = deepcopy(list(frames))
    return validate_document(doc)


def load_document(path):
    with open(path) as source:
        return validate_document(json.load(source))


def save_document(doc, path):
    validate_document(doc)
    with open(path, 'w') as target:
        json.dump(doc, target, allow_nan=False, indent=2)
        target.write('\n')
