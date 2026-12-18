"""Static line-strip adapter. ROS imports occur only in to_marker_array().

Snapshots begin with DELETEALL. Use a dedicated MarkerArray topic AND a separate
RViz display: this adapter owns all markers in that display. It never publishes
or connects to the robot itself.
"""

from .document import validate_document
from .trajectory import finite_number


MOTION_COLORS = {
    'movej': [0.95, 0.95, 0.95, 1.0],
    'movel': [0.95, 0.95, 0.95, 1.0],
    'movec': [0.95, 0.95, 0.95, 1.0],
    'rapid': [0.45, 0.55, 0.62, 0.55],
    'lead_in': [0.95, 0.62, 0.20, 1.0],
    'lead_out': [0.55, 0.78, 0.30, 1.0],
    'cut': [0.15, 0.85, 0.95, 1.0],
}
AXIS_COLORS = (
    [0.95, 0.20, 0.20, 1.0],
    [0.20, 0.90, 0.25, 1.0],
    [0.25, 0.45, 1.0, 1.0],
)


def _rotate(quaternion, vector):
    """Rotate vector by normalized XYZW quaternion."""
    x, y, z, w = quaternion
    vx, vy, vz = vector
    tx = 2 * (y * vz - z * vy)
    ty = 2 * (z * vx - x * vz)
    tz = 2 * (x * vy - y * vx)
    return (
        vx + w * tx + y * tz - z * ty,
        vy + w * ty + z * tx - x * tz,
        vz + w * tz + x * ty - y * tx,
    )


def marker_specs(document, *, line_width_m=0.001):
    """Return JSON-compatible marker fields, with one strip per path chunk."""
    validate_document(document)
    width = finite_number(line_width_m, 'line_width_m')
    if width <= 0:
        raise ValueError('line_width_m must be positive')
    frame = document['coordinate_system']['frame']
    specs = [dict(action=3)]  # visualization_msgs/Marker.DELETEALL
    for index, chunk in enumerate(document['chunks']):
        points = chunk['points_xyz']
        status = chunk.get('status', document['status'])
        stale = status == 'stale'
        failed = status == 'failed'
        quality = chunk.get('quality', document['quality'])
        nominal = quality == 'nominal'
        if failed:
            color = [0.80, 0.25, 0.95, 1.0]
        elif stale:
            color = [0.55, 0.58, 0.62, 0.6]
        elif quality == 'conditional':
            color = [0.0, 0.9, 0.48, 1.0]
        elif nominal:
            color = [1.0, 0.65, 0.2, 1.0]
        else:
            color = MOTION_COLORS.get(
                chunk['motion_kind'], [0.15, 0.8, 0.95, 1.0]
            )
        specs.append(
            dict(
                action=0,
                type=4,
                id=index,
                ns='tcp_toolpath',
                frame_id=frame,
                width=width,
                color=color,
                points=[points[i : i + 3] for i in range(0, len(points), 3)],
            )
        )
    for frame_index, annotation in enumerate(document.get('frames', [])):
        origin = annotation['position_xyz']
        length = annotation.get('axis_length_m', 0.05)
        for axis, color in enumerate(AXIS_COLORS):
            unit = [0.0, 0.0, 0.0]
            unit[axis] = length
            direction = _rotate(annotation['orientation_xyzw'], unit)
            endpoint = [origin[i] + direction[i] for i in range(3)]
            specs.append(
                dict(
                    action=0,
                    type=0,
                    id=frame_index * 3 + axis,
                    ns='tcp_toolpath_frame_axis',
                    frame_id=frame,
                    scale=[length * 0.05, length * 0.10, length * 0.20],
                    color=color,
                    points=[origin, endpoint],
                )
            )
        specs.append(
            dict(
                action=0,
                type=9,
                id=frame_index,
                ns='tcp_toolpath_frame_text',
                frame_id=frame,
                position=[origin[0], origin[1], origin[2] + length * 0.25],
                scale=[0.0, 0.0, length * 0.22],
                color=[0.9, 0.9, 0.9, 1.0],
                text=annotation['label'],
            )
        )
    failure_index = 0
    for diagnostic in document['diagnostics']:
        if (
            not isinstance(diagnostic, dict)
            or diagnostic.get('kind') != 'motion_failure'
            or 'location_world_xyz' not in diagnostic
        ):
            continue
        location = diagnostic['location_world_xyz']
        specs.append(
            dict(
                action=0,
                type=2,
                id=failure_index,
                ns='tcp_toolpath_failure',
                frame_id=frame,
                position=location,
                scale=[0.012, 0.012, 0.012],
                color=[1.0, 0.08, 0.05, 1.0],
            )
        )
        specs.append(
            dict(
                action=0,
                type=9,
                id=failure_index,
                ns='tcp_toolpath_failure_text',
                frame_id=frame,
                position=[location[0], location[1], location[2] + 0.018],
                scale=[0.0, 0.0, 0.014],
                color=[1.0, 0.75, 0.70, 1.0],
                text=diagnostic['message'],
            )
        )
        failure_index += 1
    return specs


def to_marker_array(document, *, line_width_m=0.001):
    """Create an un-stamped, persistent MarkerArray, without starting a node."""
    from geometry_msgs.msg import Point
    from visualization_msgs.msg import Marker, MarkerArray

    result = MarkerArray()
    for spec in marker_specs(document, line_width_m=line_width_m):
        marker = Marker()
        marker.action = spec['action']
        if marker.action != Marker.DELETEALL:
            marker.header.frame_id = spec['frame_id']
            marker.ns, marker.id, marker.type = (
                spec['ns'],
                spec['id'],
                spec['type'],
            )
            marker.pose.orientation.w = 1.0
            marker.color.r, marker.color.g, marker.color.b, marker.color.a = (
                spec['color']
            )
            if 'points' in spec:
                if 'scale' in spec:
                    marker.scale.x, marker.scale.y, marker.scale.z = spec[
                        'scale'
                    ]
                else:
                    marker.scale.x = spec['width']
                marker.points = [
                    Point(x=x, y=y, z=z) for x, y, z in spec['points']
                ]
            else:
                marker.pose.position = Point(
                    x=spec['position'][0],
                    y=spec['position'][1],
                    z=spec['position'][2],
                )
                marker.scale.x, marker.scale.y, marker.scale.z = spec['scale']
                marker.text = spec.get('text', '')
        result.markers.append(marker)
    return result
