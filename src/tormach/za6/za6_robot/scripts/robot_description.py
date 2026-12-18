#!/usr/bin/env python3
"""Print the ZA6 robot description (URDF): xacro's output, with the robot's kinematic calibration
applied to the arm's joint origins when a calibration file is present.

Usage (as roslaunch <param command=...>): robot_description.py [xacro args...] XACRO_FILE

Without a calibration file the output is xacro's output, unchanged. The file is
~/.pathpilot/robot_calibration.yaml, or $PATHPILOT_ROBOT_CALIBRATION if set (an empty value
turns calibration off). Format:

    format: za6_joint_origins/1
    created: 2026-11-27            # free text, for the record
    source: calib_model_all6w.json # free text, for the record
    joints:
      joint_1:
        nominal_xyz: [0, 0, 0.45]  # the origin the calibration was made against (m)
        nominal_rpy: [0, 0, 0]     # (rad)
        xyz: [...]                 # the calibrated origin (m), in the parent link frame
        rpy: [...]                 # the calibrated origin rotation (rad, URDF roll-pitch-yaw); it
                                   # includes the joint's zero offset as a rotation about its axis

A joint's calibrated origin replaces the URDF's only if the URDF still has the nominal origin the
calibration was made against and the change is plausible (at most MAX_SHIFT_M and MAX_TILT_RAD).
Otherwise the file is not applied at all: the nominal description is printed and the reason goes
to stderr (the roslaunch log), so a stale or broken file never yields a half-calibrated robot.
An applied calibration is recorded in a comment at the top of the description.
"""
import hashlib
import math
import os
import subprocess
import sys
import xml.etree.ElementTree as ET

import yaml

FORMAT = 'za6_joint_origins/1'
ARM_JOINTS = ['joint_%d' % i for i in range(1, 7)]
MAX_SHIFT_M = (
    0.02  # a calibrated origin moves at most this far from the nominal one
)
MAX_TILT_RAD = math.radians(
    5.0
)  # ... and turns at most this much (tilts and zero offset)
NOMINAL_TOL = 1e-6  # the URDF's origin must equal the calibration's nominal origin this closely


class CalibrationError(Exception):
    pass


def calibration_path():
    path = os.environ.get('PATHPILOT_ROBOT_CALIBRATION')
    if path is None:
        path = os.path.expanduser('~/.pathpilot/robot_calibration.yaml')
    return path or None


def _rpy_matrix(r, p, y):
    """URDF rpy: R = Rz(y) Ry(p) Rx(r)."""
    cr, sr, cp, sp, cy, sy = (
        math.cos(r),
        math.sin(r),
        math.cos(p),
        math.sin(p),
        math.cos(y),
        math.sin(y),
    )
    return [
        [cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr],
        [sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr],
        [-sp, cp * sr, cp * cr],
    ]


def _angle_between(Ra, Rb):
    """Rotation angle of Ra^T Rb."""
    tr = sum(Ra[k][i] * Rb[k][i] for i in range(3) for k in range(3))
    return math.acos(max(-1.0, min(1.0, (tr - 1.0) / 2.0)))


def _floats(text, n=3):
    v = [float(x) for x in (text or '').split()]
    if len(v) != n:
        raise CalibrationError(f'bad origin value {text!r}')
    return v


def _vec(value, what):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise CalibrationError(f'{what} must be a list of 3 numbers')
    try:
        return [float(x) for x in value]
    except (TypeError, ValueError):
        raise CalibrationError(f'{what} must be a list of 3 numbers')


def _fmt(v):
    return ' '.join(repr(float(x)) for x in v)


def apply_calibration(urdf, cal):
    """urdf (str) with the calibrated arm joint origins of cal (the parsed file). Raises
    CalibrationError, leaving nothing applied, if the file does not fit this URDF.
    """
    if not isinstance(cal, dict) or cal.get('format') != FORMAT:
        raise CalibrationError(f'not a {FORMAT} calibration file')
    joints = cal.get('joints')
    if not isinstance(joints, dict) or sorted(joints) != sorted(ARM_JOINTS):
        raise CalibrationError(
            'the file must give exactly the joints ' + ', '.join(ARM_JOINTS)
        )
    root = ET.fromstring(urdf)
    by_name = {j.get('name'): j for j in root.findall('joint')}
    new = {}
    for name in ARM_JOINTS:
        entry = joints[name]
        if not isinstance(entry, dict):
            raise CalibrationError(f'{name}: not a mapping')
        joint = by_name.get(name)
        if joint is None:
            raise CalibrationError(f'{name}: not in the robot description')
        origin = joint.find('origin')
        if origin is None:
            raise CalibrationError(
                f'{name}: has no origin in the robot description'
            )
        xyz0 = _floats(origin.get('xyz', '0 0 0'))
        rpy0 = _floats(origin.get('rpy', '0 0 0'))
        nxyz = _vec(entry.get('nominal_xyz'), f'{name}.nominal_xyz')
        nrpy = _vec(entry.get('nominal_rpy'), f'{name}.nominal_rpy')
        if (
            max(abs(a - b) for a, b in zip(xyz0 + rpy0, nxyz + nrpy))
            > NOMINAL_TOL
        ):
            raise CalibrationError(
                f'{name}: the robot description has origin xyz {xyz0} rpy {rpy0}, the '
                f'calibration was made against xyz {nxyz} rpy {nrpy}'
            )
        xyz = _vec(entry.get('xyz'), f'{name}.xyz')
        rpy = _vec(entry.get('rpy'), f'{name}.rpy')
        if not all(math.isfinite(x) for x in xyz + rpy):
            raise CalibrationError(f'{name}: not finite')
        shift = math.sqrt(sum((a - b) ** 2 for a, b in zip(xyz, nxyz)))
        tilt = _angle_between(_rpy_matrix(*nrpy), _rpy_matrix(*rpy))
        if shift > MAX_SHIFT_M or tilt > MAX_TILT_RAD:
            raise CalibrationError(
                f'{name}: the calibrated origin is {shift * 1000:.1f} mm and '
                f'{math.degrees(tilt):.2f} deg from nominal (limits {MAX_SHIFT_M * 1000:g} mm, '
                f'{math.degrees(MAX_TILT_RAD):g} deg)'
            )
        new[name] = (origin, xyz, rpy)
    for origin, xyz, rpy in new.values():
        origin.set('xyz', _fmt(xyz))
        origin.set('rpy', _fmt(rpy))
    return ET.tostring(root, encoding='unicode')


def main(argv):
    urdf = subprocess.run(
        ['xacro'] + argv,
        check=True,
        stdout=subprocess.PIPE,
        universal_newlines=True,
    ).stdout
    path = calibration_path()
    if not path or not os.path.exists(path):
        sys.stdout.write(urdf)
        return 0
    try:
        raw = open(path, 'rb').read()
        cal = yaml.safe_load(raw)
        out = apply_calibration(urdf, cal)
    except (CalibrationError, ET.ParseError, yaml.YAMLError, OSError) as e:
        sys.stderr.write(
            f'robot_description: calibration {path} NOT applied, using the nominal '
            f'kinematics: {e}\n'
        )
        sys.stdout.write(urdf)
        return 0
    note = (
        f'robot calibration applied: {path} sha256 {hashlib.sha256(raw).hexdigest()[:16]} '
        f'created {cal.get("created", "?")} source {cal.get("source", "?")}'
    )
    sys.stderr.write(f'robot_description: {note}\n')
    sys.stdout.write(f'<?xml version="1.0" ?>\n<!-- {note} -->\n{out}\n')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
