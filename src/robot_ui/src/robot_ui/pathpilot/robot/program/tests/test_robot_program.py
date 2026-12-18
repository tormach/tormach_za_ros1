import sys

import pytest

from robot_ui.pathpilot.robot.program.robot_program import RobotProgram


@pytest.fixture
def long_unit_names_program(tmpdir):
    program = tmpdir.join('long_unit_names_program.py')
    program.write(
        '''\
from robot_command.rpl import *
set_units("inch", "degree", "second")

def main():
    movel(p[0, 0, 0, 0, 0, 0])
'''
    )
    return str(program)


def test_program_units_use_short_names(long_unit_names_program):
    # the UI config only knows short names: 'inch' would break unit lookups
    program = RobotProgram()
    program.read_from_file(long_unit_names_program)

    assert program.linearUnit == 'in'
    assert program.angularUnit == 'deg'
    assert program.timeUnit == 's'


def test_setting_same_unit_by_short_name_does_not_reset_program(
    long_unit_names_program,
):
    program = RobotProgram()
    program.read_from_file(long_unit_names_program)
    resets = []
    program.reset.connect(lambda: resets.append(True))

    program.linearUnit = 'in'
    program.angularUnit = 'deg'
    program.timeUnit = 's'

    assert not resets
    assert program.linear_unit == 'inch'  # the program code is unchanged


def test_setting_other_unit_resets_program(long_unit_names_program):
    program = RobotProgram()
    program.read_from_file(long_unit_names_program)

    program.linearUnit = 'mm'

    assert program.linearUnit == 'mm'


@pytest.mark.parametrize('property_', ['linear', 'angular'])
def test_unit_decimals_binding_to_undefined_resets_to_default(
    qapp, monkeypatch, property_
):
    # e.g. Config.data.dro.decimals[unit] for a unit missing from the config
    from PySide6.QtQml import QQmlComponent, QQmlEngine
    from robot_ui.pathpilot.robot.program import ProgramManipulator  # noqa

    errors = []
    monkeypatch.setattr(sys, 'excepthook', lambda *args: errors.append(args))
    engine = QQmlEngine()
    component = QQmlComponent(engine)
    component.setData(
        f'''\
import QtQuick
import pathpilot.robot.program
ProgramManipulator {{
  property var decimals: ({{"in": 4, "deg": 3, "mm": 3, "rad": 4}})
  property string unit: "mm"
  modifiedProgram {{ {property_}UnitDecimals: decimals[unit] }}
}}'''.encode(),
        'test.qml',
    )
    manipulator = component.create()
    assert manipulator is not None, component.errors()
    program = manipulator.modifiedProgram
    default = getattr(
        RobotProgram, f'DEFAULT_{property_.upper()}_UNIT_DECIMALS'
    )

    manipulator.setProperty('unit', 'unknown')

    assert not errors
    assert program.property(f'{property_}UnitDecimals') == default
