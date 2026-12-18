"""Read execution trajectory data without importing or initializing ROS."""

import csv
from math import radians

from .trajectory import JointTrajectory, TrajectoryPoint, finite_number


def from_ros_trajectory(message):
    """Accept a trajectory_msgs/JointTrajectory (or equivalent Python object).

    Times, unwrapped joint positions and derivatives must already describe the
    trajectory sent to the controller. No approach or transition is invented.
    """
    return JointTrajectory(
        message.joint_names,
        [
            TrajectoryPoint(
                p.time_from_start.to_sec(),
                p.positions,
                p.velocities if len(p.velocities) else None,
                p.accelerations if len(p.accelerations) else None,
            )
            for p in message.points
        ],
    )


def load_csv_trajectory(path, *, apply_loader_time_offset=True):
    """Read the six-axis TRPL CSV format (seconds, degrees, deg/s, deg/s^2).

    Match load_trajectory's one-nanosecond adjustment to its first time by
    default. Reject partial derivative blocks and unknown column names instead
    of silently dropping columns. Blank lines and # comments are allowed.
    """
    names = tuple(f'joint_{i + 1}' for i in range(6))
    header = ['Time'] + [
        f'Joint {i + 1} {field}'
        for field in ('Pos', 'Vel', 'Acc')
        for i in range(6)
    ]
    points = []
    width = None
    with open(path, newline='') as source:
        lines = (
            line
            for line in source
            if line.strip() and not line.lstrip().startswith('#')
        )
        for row in csv.reader(lines):
            if width is None:
                width = len(row)
                if width not in (7, 13, 19) or row != header[:width]:
                    raise ValueError('unsupported TRPL trajectory CSV header')
                continue
            if len(row) != width:
                raise ValueError('CSV row width does not match header')
            values = [float(value) for value in row]
            t = finite_number(values[0], 'CSV time')
            if t < 0:
                raise ValueError('CSV time must be nonnegative')
            if not points and apply_loader_time_offset:
                t += 1e-9
            points.append(
                TrajectoryPoint(
                    t,
                    tuple(radians(v) for v in values[1:7]),
                    (
                        tuple(radians(v) for v in values[7:13])
                        if width >= 13
                        else None
                    ),
                    (
                        tuple(radians(v) for v in values[13:19])
                        if width == 19
                        else None
                    ),
                )
            )
    return JointTrajectory(names, points)
