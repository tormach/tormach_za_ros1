import pytest
import traceback
import os

import robot_command.rpl
from robot_command.program_interpreter import InterpreterProcess


def test_format_limited_traceback_limits_traceback_to_internal_modules():
    tb = (
        traceback.FrameSummary("something.py", 5, "cool_function"),
        traceback.FrameSummary(
            os.path.join(
                os.path.dirname(robot_command.rpl.__file__), 'file.py'
            ),
            10,
            "name",
        ),
        traceback.FrameSummary(
            os.path.join(
                os.path.dirname(robot_command.rpl.__file__), 'file2.py'
            ),
            20,
            "name2",
        ),
    )

    output = InterpreterProcess.format_limited_traceback(
        ZeroDivisionError, ZeroDivisionError("foo bar"), tb
    )

    lines = output.split("\n")
    assert len(lines) == 3
    assert 'File "something.py", line 5, in cool_function' in lines[0]
    assert "ZeroDivisionError: foo bar" in lines[1]


@pytest.mark.parametrize(
    "source_method, print_method",
    [
        ("on_abort", "on_abort"),
        ("on_pause", "on_pause"),
        ("<module>", "my_program.py"),
    ],
)
def test_format_limited_traceback_limits_traceback_to_robot_program_level(
    source_method, print_method
):
    tb = (
        traceback.FrameSummary("interpreter.py", 1, "launch_program"),
        traceback.FrameSummary("my_program.py", 2, source_method),
        traceback.FrameSummary("something.py", 5, "cool_function"),
    )

    output = InterpreterProcess.format_limited_traceback(
        ZeroDivisionError, ZeroDivisionError("foo bar"), tb
    )

    lines = output.split("\n")
    assert len(lines) == 4
    assert f'File "my_program.py", line 2, in {print_method}' in lines[0]
    assert 'File "something.py", line 5, in cool_function' in lines[1]
    assert "ZeroDivisionError: foo bar" in lines[2]


def test_format_limited_traceback_limits_traceback_of_interrupts():
    tb = (
        traceback.FrameSummary("interpreter.py", 1, "launch_program"),
        traceback.FrameSummary(
            "interpreter.py", 2, InterpreterProcess._process_interrupts.__name__
        ),
        traceback.FrameSummary("my_program.py", 5, "interrupt_handler"),
        traceback.FrameSummary("something.py", 10, "cool_function"),
    )

    output = InterpreterProcess.format_limited_traceback(
        ZeroDivisionError, ZeroDivisionError("foo bar"), tb
    )

    lines = output.split("\n")
    assert len(lines) == 4
    assert 'File "my_program.py", line 5, in interrupt_handler' in lines[0]
    assert 'File "something.py", line 10, in cool_function' in lines[1]
    assert "ZeroDivisionError: foo bar" in lines[2]


# robot_command-side code called by the program below (this test module is inside robot_command)
def _rc_planning_error():
    raise robot_command.rpl.MovePlanningError(
        'movel cannot be planned: no valid path was found.'
    )


def _rc_bug():
    return None.x  # an unexpected error inside robot_command


def _rc_argument_check(name=None):
    raise TypeError('Frame name must be specified as first argument.')


def _rc_library_error():
    import json

    return json.loads('not json')


class _RcCommand:
    def __init__(self, target):
        pass


def _rc_run_command(*args, **kwargs):  # as the interpreter's command wrapper
    return _RcCommand(*args, **kwargs)


PROGRAM = '''
import json

def division():
    return 1 / 0

def library():
    return json.loads('not json')

def call(f, *args):
    return f(*args)
'''


def _program_error(name, *args):
    """(exception, traceback) of the program's function name, run from a program file."""
    scope = {}
    exec(compile(PROGRAM, '/home/pathpilot/robot_programs/x.py', 'exec'), scope)
    try:
        scope[name](*args)
    except Exception as e:
        return e, e.__traceback__
    raise AssertionError('no error')


@pytest.mark.parametrize(
    'name, args, kind, message',
    [
        ('division', (), 'python', 'ZeroDivisionError: division by zero'),
        ('library', (), 'python', 'JSONDecodeError: Expecting value'),
        (
            'call',
            (_rc_planning_error,),
            'robot',
            'movel cannot be planned: no valid path was found.',
        ),
        (
            'call',
            (_rc_argument_check,),
            'python',
            'TypeError: Frame name must be specified as first argument.',
        ),
        (
            'call',
            (_rc_run_command,),
            'python',
            "TypeError: __init__() missing 1 required positional argument: 'target'",
        ),
        (
            'call',
            (_rc_bug,),
            'internal',
            InterpreterProcess.INTERNAL_ERROR_TEXT,
        ),
        (
            'call',
            (_rc_library_error,),
            'internal',
            InterpreterProcess.INTERNAL_ERROR_TEXT,
        ),
    ],
)
def test_error_message_by_kind_of_error(name, args, kind, message):
    """robot_command's own errors without the class name, Python errors with it, and an
    unexpected error inside robot_command as an internal error (the error is in the details).
    """
    e, tb = _program_error(name, *args)
    assert InterpreterProcess.error_kind(e, tb) == kind
    text = InterpreterProcess.format_error_message(
        e, traceback.extract_tb(tb), kind
    )
    operator, details = text.split('\n-- EXTENDED INFO --\n')
    assert operator.startswith(message)
    assert details.startswith('Traceback')
    if kind == 'internal':
        assert type(e).__name__ in details


def test_robot_error_without_a_message_names_its_class():
    e = robot_command.rpl.RobotProgramError()
    text = InterpreterProcess.format_error_message(e, (), 'robot')
    assert text.startswith('RobotProgramError\n')


def _process_refusing_every_command(state):
    from types import SimpleNamespace

    import fysom

    def refuse(_data):
        raise fysom.FysomError('event not allowed')

    from robot_command.program_interpreter.types import InterpreterCommand

    process = InterpreterProcess.__new__(InterpreterProcess)
    process._fsm = SimpleNamespace(current=state)
    process._command_switch = {c: refuse for c in InterpreterCommand}
    return process


@pytest.mark.parametrize('name', ['Load', 'Unload', 'Start', 'MDI'])
def test_a_requested_command_the_state_machine_refuses_is_logged(
    monkeypatch, name
):
    """E.g. Load after a runtime error (only Stop leaves the error state): it used to be dropped
    without a trace, so the program window and the robot disagreed with no hint why.
    """
    import rospy

    from robot_command.program_interpreter.types import (
        InterpreterCommand,
        ProgramCommand,
    )

    warnings = []
    monkeypatch.setattr(rospy, 'logwarn', warnings.append)
    process = _process_refusing_every_command('errored')

    process._run_queued_command(ProgramCommand(InterpreterCommand[name], None))

    assert warnings == [f'Interpreter: {name} ignored in state errored']


def test_refused_internal_commands_stay_quiet(monkeypatch):
    import rospy

    from robot_command.program_interpreter.types import (
        InterpreterCommand,
        ProgramCommand,
    )

    warnings = []
    monkeypatch.setattr(rospy, 'logwarn', warnings.append)
    process = _process_refusing_every_command('running')

    process._run_queued_command(ProgramCommand(InterpreterCommand.Update, None))

    assert warnings == []
