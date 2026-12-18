"""za6_robot/scripts/robot_description.py: the robot description with a kinematic calibration
applied, and unchanged without one (no ROS master; xacro is replaced by a stub, and run for real
where it is installed)."""

import importlib.util
import os
import shutil
import subprocess
import sys

import pytest
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, '..', 'scripts', 'robot_description.py')
XACRO = os.path.join(HERE, '..', '..', 'za6_description', 'urdf', 'za6.xacro')

spec = importlib.util.spec_from_file_location('robot_description', SCRIPT)
RD = importlib.util.module_from_spec(spec)
spec.loader.exec_module(RD)

NOMINAL = {
    'joint_1': [0.0, 0.0, 0.45],
    'joint_2': [0.025, 0.0, 0.0],
    'joint_3': [0.0, -0.001, 0.454],
    'joint_4': [0.0, 0.0, 0.035],
    'joint_5': [0.4195, 0.001, 0.0],
    'joint_6': [0.1175, 0.0, 0.0],
}
URDF = (
    '<?xml version="1.0" ?>\n<robot name="za6">\n'
    + ''.join(
        f'  <joint name="{name}" type="revolute">\n'
        f'    <origin rpy="0.0 0.0 0.0" xyz="{xyz[0]} {xyz[1]} {xyz[2]}"/>\n'
        f'    <parent link="link_{i}"/>\n    <child link="link_{i + 1}"/>\n  </joint>\n'
        for i, (name, xyz) in enumerate(NOMINAL.items())
    )
    + '  <joint name="flange-tool0" type="fixed">\n'
    '    <origin rpy="0 0 0" xyz="0 0 0"/>\n'
    '    <parent link="flange"/>\n    <child link="tool0"/>\n  </joint>\n'
    '</robot>\n'
)


def calibration(**changes):
    """A valid calibration file (dict) against NOMINAL: tiny deviations, with changes applied to
    the top level or (joint_N=dict) merged into a joint's entry."""
    cal = {
        'format': RD.FORMAT,
        'created': '2026-01-01',
        'source': 'test',
        'joints': {
            name: {
                'nominal_xyz': list(xyz),
                'nominal_rpy': [0.0, 0.0, 0.0],
                'xyz': [xyz[0] + 0.0004 * (i + 1), xyz[1] - 0.0002, xyz[2]],
                'rpy': [0.001 * (i + 1), -0.0005, 0.0002],
            }
            for i, (name, xyz) in enumerate(NOMINAL.items())
        },
    }
    for k, v in changes.items():
        if k in cal['joints']:
            cal['joints'][k].update(v)
        else:
            cal[k] = v
    return cal


def origins(urdf):
    import xml.etree.ElementTree as ET

    root = ET.fromstring(urdf)
    return {
        j.get('name'): (
            [float(x) for x in j.find('origin').get('xyz').split()],
            [float(x) for x in j.find('origin').get('rpy').split()],
        )
        for j in root.findall('joint')
        if j.find('origin') is not None
    }


@pytest.fixture
def stub_xacro(monkeypatch):
    """xacro replaced by a stub printing URDF, recording the arguments it was given."""
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        assert cmd[0] == 'xacro' and kw.get('check')
        return subprocess.CompletedProcess(cmd, 0, stdout=URDF)

    monkeypatch.setattr(RD.subprocess, 'run', run)
    return calls


def _main(monkeypatch, capsys, path):
    monkeypatch.setenv('PATHPILOT_ROBOT_CALIBRATION', path)
    rc = RD.main(['mastering:=x', 'file.xacro'])
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_without_a_calibration_file_the_output_is_xacros(
    stub_xacro, monkeypatch, capsys, tmp_path
):
    rc, out, err = _main(monkeypatch, capsys, str(tmp_path / 'absent.yaml'))
    assert rc == 0 and out == URDF and err == ''
    assert stub_xacro == [['xacro', 'mastering:=x', 'file.xacro']]


def test_an_empty_environment_value_turns_calibration_off(
    stub_xacro, monkeypatch, capsys
):
    rc, out, err = _main(monkeypatch, capsys, '')
    assert rc == 0 and out == URDF and err == ''


def test_a_valid_calibration_replaces_the_arm_joint_origins(
    stub_xacro, monkeypatch, capsys, tmp_path
):
    path = tmp_path / 'cal.yaml'
    cal = calibration()
    path.write_text(yaml.safe_dump(cal))
    rc, out, err = _main(monkeypatch, capsys, str(path))
    assert rc == 0
    assert out.startswith(
        '<?xml version="1.0" ?>\n<!-- robot calibration applied: '
    )
    assert str(path) in out.splitlines()[1] and 'created 2026-01-01' in err
    got = origins(out)
    for name, entry in cal['joints'].items():
        assert got[name] == (entry['xyz'], entry['rpy'])
    assert got['flange-tool0'] == (
        [0, 0, 0],
        [0, 0, 0],
    )  # other joints untouched


@pytest.mark.parametrize(
    'broken, reason',
    [
        (dict(format='something/9'), 'not a za6_joint_origins/1'),
        (
            dict(joint_3=dict(nominal_xyz=[0.0, -0.001, 0.46])),
            'joint_3: the robot description',
        ),
        (
            dict(joint_2=dict(xyz=[0.06, 0.0, 0.0])),
            'joint_2: the calibrated origin is',
        ),
        (
            dict(joint_5=dict(rpy=[0.2, 0.0, 0.0])),
            'joint_5: the calibrated origin is',
        ),
        (
            dict(joint_4=dict(xyz=[0.0, 0.0])),
            'joint_4.xyz must be a list of 3 numbers',
        ),
        (dict(joint_6=dict(rpy=[0.0, 'nan', 0.0])), 'joint_6: not finite'),
        (dict(joints={'joint_1': {}}), 'exactly the joints'),
    ],
)
def test_a_stale_implausible_or_malformed_file_is_not_applied(
    stub_xacro, monkeypatch, capsys, tmp_path, broken, reason
):
    """Nothing is applied (the nominal description is printed, the reason goes to stderr), so a
    file that does not fit this robot never yields a half-calibrated one."""
    path = tmp_path / 'cal.yaml'
    cal = calibration(**broken)
    if 'joint_6' in broken:
        cal['joints']['joint_6']['rpy'][1] = float('nan')
    path.write_text(yaml.safe_dump(cal))
    rc, out, err = _main(monkeypatch, capsys, str(path))
    assert rc == 0 and out == URDF
    assert 'NOT applied' in err and reason in err


def test_an_unreadable_file_is_not_applied(
    stub_xacro, monkeypatch, capsys, tmp_path
):
    path = tmp_path / 'cal.yaml'
    path.write_text('joints: [not: valid: yaml')
    rc, out, err = _main(monkeypatch, capsys, str(path))
    assert rc == 0 and out == URDF and 'NOT applied' in err


def test_the_default_location_is_the_pathpilot_directory(monkeypatch):
    monkeypatch.delenv('PATHPILOT_ROBOT_CALIBRATION', raising=False)
    assert RD.calibration_path() == os.path.expanduser(
        '~/.pathpilot/robot_calibration.yaml'
    )
    monkeypatch.setenv('PATHPILOT_ROBOT_CALIBRATION', '/x/y.yaml')
    assert RD.calibration_path() == '/x/y.yaml'


@pytest.mark.skipif(
    shutil.which('xacro') is None or not os.path.exists(XACRO),
    reason='xacro and the za6 description are needed',
)
def test_with_real_xacro_the_nominal_output_is_identical(tmp_path):
    """The script as roslaunch runs it: without a file its output is xacro's, byte for byte;
    with one, xacro's with the six arm joint origins replaced."""
    args = ['mastering:=false', 'tool:=none', 'stand:=none', XACRO]
    env = dict(os.environ, PATHPILOT_ROBOT_CALIBRATION='')
    try:
        want = subprocess.run(
            ['xacro'] + args,
            check=True,
            stdout=subprocess.PIPE,
            universal_newlines=True,
        ).stdout
    except subprocess.CalledProcessError:
        pytest.skip(
            'xacro cannot process the za6 description here (no ROS environment)'
        )
    got = subprocess.run(
        [sys.executable, SCRIPT] + args,
        check=True,
        stdout=subprocess.PIPE,
        universal_newlines=True,
        env=env,
    ).stdout
    assert got == want
    nominal = origins(want)
    path = tmp_path / 'cal.yaml'
    cal = {
        'format': RD.FORMAT,
        'joints': {
            name: {
                'nominal_xyz': nominal[name][0],
                'nominal_rpy': nominal[name][1],
                'xyz': [
                    nominal[name][0][0] + 0.001,
                    nominal[name][0][1],
                    nominal[name][0][2],
                ],
                'rpy': [
                    nominal[name][1][0],
                    nominal[name][1][1] + 0.002,
                    nominal[name][1][2],
                ],
            }
            for name in RD.ARM_JOINTS
        },
    }
    path.write_text(yaml.safe_dump(cal))
    env['PATHPILOT_ROBOT_CALIBRATION'] = str(path)
    got = subprocess.run(
        [sys.executable, SCRIPT] + args,
        check=True,
        stdout=subprocess.PIPE,
        universal_newlines=True,
        env=env,
    ).stdout
    assert got.splitlines()[1].startswith('<!-- robot calibration applied: ')
    calibrated = origins(got)
    for name in RD.ARM_JOINTS:
        assert calibrated[name] == (
            cal['joints'][name]['xyz'],
            cal['joints'][name]['rpy'],
        )
    for name in nominal:
        if name not in RD.ARM_JOINTS:
            assert calibrated[name] == nominal[name]
