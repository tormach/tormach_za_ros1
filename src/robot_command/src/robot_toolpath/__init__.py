"""Trajectory interpolation and TCP path data for robot previews.

Importing this package does not initialize ROS or connect to robot services.
Joint values use radians (meters for prismatic joints), time uses seconds,
and TCP positions use meters. Input joint positions must already be unwrapped.
"""

from .trajectory import (
    JointState,
    TrajectoryPoint,
    SplineSegment,
    JointTrajectory,
)
from .document import (
    make_document,
    validate_document,
    load_document,
    save_document,
)
from .sampling import trajectory_chunk
from .adapters import from_ros_trajectory, load_csv_trajectory
from .program import (
    ProgramMove,
    ProgramTarget,
    SimpleProgram,
    parse_simple_program,
)
from .history import TraceHistory

__all__ = [
    'JointState',
    'TrajectoryPoint',
    'SplineSegment',
    'JointTrajectory',
    'make_document',
    'validate_document',
    'load_document',
    'save_document',
    'trajectory_chunk',
    'from_ros_trajectory',
    'load_csv_trajectory',
    'ProgramMove',
    'ProgramTarget',
    'SimpleProgram',
    'parse_simple_program',
    'TraceHistory',
]
