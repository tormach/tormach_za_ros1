import os
import ast

import pytest

from robot_command.program_interpreter import ProgramLoader
import robot_command.program_interpreter.loader


def save_program(tmpdir, source):
    path = os.path.join(str(tmpdir), 'sample_program.py')
    with open(path, 'w') as f:
        f.write(source)
    return path


@pytest.fixture
def sample_program(tmpdir):
    source = '''\
from __future__ import print_function
import time
import os

def main():
    # some movement commands
    movel(p[0, 0, 0, 0, 0, 0])
    movel(p[0, 2.0, 0, 0, 0, 0])
    movel(p[10, 0, 0, 0, 0, 0])
'''
    return save_program(tmpdir, source)


@pytest.fixture
def empty_program(tmpdir):
    source = '''\
def main():
    pass
'''
    return save_program(tmpdir, source)


@pytest.fixture
def endless_program(tmpdir):
    source = '''\
def main():
    while True:
        continue
'''
    return save_program(tmpdir, source)


@pytest.fixture
def while_false_program(tmpdir):
    source = '''\
def main():
    while False:
        break
'''
    return save_program(tmpdir, source)


@pytest.fixture
def for_range_zero_program(tmpdir):
    source = '''\
def main():
    for _ in range(0):
        break
'''
    return save_program(tmpdir, source)


@pytest.fixture
def assignment_program(tmpdir):
    source = '''\
def main():
    x = 10
'''
    return save_program(tmpdir, source)


@pytest.fixture
def exit_program(tmpdir):
    source = '''\
def main():
    movel(p[0, 2.0, 0, 0, 0, 0])
    movel(p[10, 0, 0, 0, 0, 0])
    exit()
    '''
    return save_program(tmpdir, source)


@pytest.fixture
def exotic_program(tmpdir):
    source = '''\
def main():
    if True:
        pass
    else:
        pass
    try:
        pass
    except:
        pass
    else:
        pass
    finally:
        pass
    for _ in range(1):
        pass
    else:
        pass
    while True:
        pass
    else:
        pass
'''
    return save_program(tmpdir, source)


@pytest.fixture
def try_except_program(tmpdir):
    source = '''\
def main():
    try:
        pass
    except:
        pass
'''
    return save_program(tmpdir, source)


def find_helper_calls(parent, function_name):
    count = 0
    iterables = [parent.body]
    if hasattr(parent, 'orelse'):
        iterables.append(parent.orelse)
    if hasattr(parent, 'finalbody'):
        iterables.append(parent.finalbody)
    for container in iterables:
        for node in list(container):
            if hasattr(node, 'body'):
                count += find_helper_calls(node, function_name)
            if hasattr(node, 'handlers'):
                for handler in node.handlers:
                    count += find_helper_calls(handler, function_name)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                func = node.value.func
                if func.id == function_name:
                    count += 1
    return count


def helper_calls_in_program(program, function_name='_query_status_helper'):
    loader = ProgramLoader(interpreter='test')
    loader.load_program(program)
    return find_helper_calls(loader.tree, function_name)


def find_main_node(parent):
    return next(
        (
            node
            for node in parent.body
            if isinstance(node, ast.FunctionDef) and node.name == 'main'
        ),
        None,
    )


def test_program_loader_inserts_helper_function_calls_before_expr(
    sample_program,
):
    assert helper_calls_in_program(sample_program) == 3


def test_program_loader_inserts_helper_function_call_before_pass(empty_program):
    assert helper_calls_in_program(empty_program) == 1


def test_program_loader_inserts_helper_function_calls_in_non_body_branches(
    exotic_program,
):
    assert helper_calls_in_program(exotic_program) == 14


def test_program_loader_inserts_helper_function_call_before_continue(
    endless_program,
):
    assert helper_calls_in_program(endless_program) == 2


def test_program_loader_inserts_helper_function_call_before_while_loop(
    while_false_program,
):
    assert helper_calls_in_program(while_false_program) == 2


def test_program_loader_inserts_helper_function_call_before_for_loop(
    for_range_zero_program,
):
    assert helper_calls_in_program(for_range_zero_program) == 2


def test_program_loader_inserts_helper_function_call_before_assignment(
    assignment_program,
):
    assert helper_calls_in_program(assignment_program) == 1


@pytest.mark.dependency()
def test_program_loader_inserts_single_reload_required_helper_function_call(
    sample_program,
):
    assert (
        helper_calls_in_program(
            sample_program, '_update_reload_required_helper'
        )
        == 1
    )


@pytest.mark.dependency(
    depends=[
        'test_program_loader_inserts_single_reload_required_helper_function_call'
    ]
)
def test_program_loader_inserts_reload_required_helper_function_call_after_other_imports(
    sample_program,
):
    loader = ProgramLoader(interpreter='test')

    loader.load_program(sample_program)

    node = loader.tree.body[5]
    assert isinstance(node, ast.Expr)
    assert node.value.func.id == '_update_reload_required_helper'


def test_program_loader_inserts_start_and_end_program_calls(sample_program):
    loader = ProgramLoader(interpreter='rich')

    loader.load_program(sample_program)

    assert isinstance(loader.tree.body[0], ast.Expr)
    assert loader.tree.body[0].value.func.id == 'rpl_program_start'

    main = find_main_node(loader.tree)
    assert main is not None
    assert isinstance(main.body[0], ast.Expr)
    assert main.body[0].value.func.id == 'rpl_main_program_start'
    assert isinstance(main.body[-1], ast.Expr)
    assert main.body[-1].value.func.id == 'rpl_main_program_end'


def test_program_loader_inserts_end_program_call_before_exit(exit_program):
    loader = ProgramLoader(interpreter='tempt')

    loader.load_program(exit_program)

    main = find_main_node(loader.tree)
    assert main is not None
    assert isinstance(main.body[-3], ast.Expr)
    assert main.body[-3].value.func.id == 'rpl_main_program_end'


def test_program_loader_inserts_helper_function_import_after_other_imports(
    sample_program,
):
    loader = ProgramLoader(interpreter='test')

    loader.load_program(sample_program)

    assert isinstance(loader.tree.body[4], ast.ImportFrom)
    assert (
        loader.tree.body[4].module
        == robot_command.program_interpreter.loader.__name__
    )


def test_program_loader_inserts_registering_methods_for_on_abort_handlers(
    sample_program,
):
    loader = ProgramLoader(interpreter='test')

    loader.load_program(sample_program)

    def find_if_and_check(index, name):
        result = loader.tree.body[index]
        assert isinstance(result, ast.If)
        assert result.test.values[0].left.s == name

    find_if_and_check(-1, 'on_pause')
    find_if_and_check(-2, 'on_abort')


def test_program_loader_fails_if_file_does_not_exist():
    loader = ProgramLoader(interpreter='test')
    with pytest.raises(IOError):
        loader.load_program('does_not_exist.py')


def test_program_loader_adds_exception_handler_to_try_except(
    try_except_program,
):
    loader = ProgramLoader(interpreter='test')

    loader.load_program(try_except_program)

    main = find_main_node(loader.tree)
    assert main is not None
    try_node = next(
        (node for node in main.body if isinstance(node, ast.Try)),
        None,
    )
    assert try_node is not None
    assert isinstance(try_node.handlers[0], ast.ExceptHandler)


@pytest.fixture
def single_block_program(tmpdir):
    source = '''\
"""Docstring"""
from robot_command.rpl import *

set_units("mm", "deg")
SPEED = 100


def setup():
    # comment
    change_user_frame("table")
    set_digital_out(1, True)


def main():
    """Docstring"""
    setup()
    waypoint = p[0, 0, 0, 0, 0, 0]
    for target in [waypoint, p[1, 0, 0, 0, 0, 0]]:
        movel(target, velocity=SPEED)
    if input("Continue?"):
        sleep(0.5)
    with user_frame("table"):
        movej(waypoint)
    x = notify("done")
'''
    return save_program(tmpdir, source)


def single_block_flags(program):
    """(line number, single block stop flag) of each helper call."""
    loader = ProgramLoader(interpreter='test')
    loader.load_program(program)
    return [
        (node.args[1].n, node.args[3].value)
        for node in ast.walk(loader.tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == '_query_status_helper'
    ]


def single_block_stops(program):
    """Line numbers of the helper calls, each with its single block stop flag."""
    return dict(single_block_flags(program))


def test_single_block_stops_only_before_commands_with_effects(
    single_block_program,
):
    stops = single_block_stops(single_block_program)

    assert sorted(line for line, stop in stops.items() if stop) == [
        11,  # set_digital_out
        19,  # movel
        20,  # if input(...)
        21,  # sleep
        23,  # movej
        24,  # x = notify(...)
    ]
    # docstrings, settings, assignments, calls of program functions and loops, with blocks
    assert not any(stops[line] for line in (1, 4, 5, 10, 15, 16, 17, 18, 22))


def stops_in(tmpdir, source):
    """Line numbers of the single block stops of a program; source is the body of main()."""
    lines = source.splitlines()
    header = [line for line in lines if not line.startswith('    ')]
    body = [line for line in lines if line.startswith('    ')]
    program = '\n'.join(header + ['def main():'] + body) + '\n'
    offset = len(header) + 1
    stops = single_block_stops(save_program(tmpdir, program))
    return [line - offset for line, stop in sorted(stops.items()) if stop]


def test_single_block_stop_finds_nested_calls_by_rpl_name(tmpdir):
    source = """\
import time
    print(movel(p))
    time.sleep(1)
    [movel(t) for t in targets]
    set_path_blending(True, 0.01)
    movel_target = get_pose()
    while True:
        movel(p)
"""
    # lines counted from 1 in main(): 1 print(movel), 3 comprehension, 7 movel in the loop
    assert stops_in(tmpdir, source) == [1, 3, 7]


@pytest.mark.parametrize(
    'imports, call',
    [
        ('from robot_command import rpl', 'rpl.movej(pose)'),
        ('import robot_command.rpl as r', 'r.movej(pose)'),
        ('import robot_command.rpl', 'robot_command.rpl.movej(pose)'),
        ('import robot_command', 'robot_command.rpl.set_digital_out(1, True)'),
        ('from robot_command.rpl import movej as go', 'go(pose)'),
        (
            'from robot_command.rpl import set_digital_out as out',
            'out(1, True)',
        ),
        ('from robot_command.rpl import *', 'movej(pose)'),
        ('from robot_command import rpl', 'rpl.actuate_gripper(0)'),
        ('from robot_command import rpl', 'rpl.notify("text")'),
        ('from robot_command import rpl', 'rpl.sleep(1)'),
        ('from robot_command import rpl', 'getattr(rpl, "movej")(pose)'),
    ],
)
def test_single_block_stops_at_commands_under_other_names(
    tmpdir, imports, call
):
    source = f"""\
{imports}
    x = 1
    {call}
"""
    assert stops_in(tmpdir, source) == [2]


@pytest.mark.parametrize(
    'alias, call',
    [
        ('go = movej', 'go(pose)'),
        ('go = rpl.movej', 'go(pose)'),
        ('go = movej\n    go2 = go', 'go2(pose)'),
        ('wait = rpl.input', 'answer = wait("Continue?")'),
        ('moves = [movel, movej]', 'moves[1](pose)'),
        ('moves = {"line": rpl.movel}', 'moves["line"](pose)'),
        ('go = lambda target: movej(target)', 'go(pose)'),
        ('pass', 'list(map(movej, targets))'),
        ('pass', 'run(rpl.movel, pose)'),
    ],
)
def test_single_block_stops_at_aliases_of_commands(tmpdir, alias, call):
    source = f"""\
import functools
from robot_command import rpl
    {alias}
    x = 1
    {call}
"""
    stops = stops_in(tmpdir, source)
    assert stops[-1] == source.splitlines()[2:].index(f'    {call}') + 1
    assert len(stops) == 1  # defining an alias is no stop, calling it is


def test_single_block_stops_at_partial_commands(tmpdir):
    source = """\
import functools
    go = functools.partial(movej, velocity=10)
    x = 1
    go(pose)
"""
    # passing a command to a call is a stop: the callee may run it
    assert stops_in(tmpdir, source) == [1, 3]


def test_single_block_no_stop_at_other_calls(tmpdir):
    source = """\
import time
import rpl_tools
from robot_command import rpl
from robot_command.rpl import Pose, p
    pose = rpl.p[0, 0, 0, 0, 0, 0]
    pose = Pose(x=1)
    other = pose.copy()
    answer = input("Continue?")
    answer.strip()
    time.sleep(1)
    rpl_tools.movej(pose)
    print(rpl.get_pose())
"""
    assert stops_in(tmpdir, source) == [4]  # input; rpl_tools is not rpl


def test_single_block_one_stop_per_statement(tmpdir):
    source = """\
    movel(a) or movel(b)
    movel(a); movel(b)
"""
    # two commands in one statement: one stop before it, Cycle Start runs both;
    # statements separated by a semicolon are two statements
    flags = single_block_flags(save_program(tmpdir, 'def main():\n' + source))
    assert sorted(flags) == [(2, True), (3, True), (3, True)]


def test_single_block_stops_at_stored_frame_changes(tmpdir):
    source = """\
from robot_command import rpl
    set_user_frame("table", p[0, 0, 0, 0, 0, 0])
    set_tool_frame("tool")
    rpl.set_user_frame("table")
    change_user_frame("table")
    change_tool_frame("tool")
    with user_frame("table"):
        pass
    frame = get_user_frame("table")
"""
    # saving or clearing a stored frame stops, selecting the active frame does not
    assert stops_in(tmpdir, source) == [1, 2, 3]


@pytest.mark.parametrize(
    'imports, call',
    [
        ('import cell_moves', 'cell_moves.load_part()'),
        ('import cell_moves as moves', 'moves.load_part()'),
        ('from cell_moves import load_part', 'load_part()'),
        ('from cell_moves import load_part as load', 'load()'),
        ('from cell_moves import *', 'load_part()'),
        ('from cell_moves import Gripper', 'gripper.open()'),
        ('from cell_lib import cell_moves', 'cell_moves.load_part()'),
        ('import cell_lib.cell_moves', 'cell_lib.cell_moves.load_part()'),
    ],
)
def test_single_block_stops_at_calls_of_other_program_files(
    tmpdir, imports, call
):
    code = 'class Gripper:\n    def open(self):\n        pass\n\n\ndef load_part():\n    pass\n'
    tmpdir.join('cell_moves.py').write(code)
    tmpdir.mkdir('cell_lib').join('__init__.py').write('')
    tmpdir.join('cell_lib', 'cell_moves.py').write(code)
    source = f"""\
{imports}
    x = 1
    {call}
"""
    if 'gripper' in call:
        source = source.replace('x = 1', 'gripper = Gripper()')
        assert stops_in(tmpdir, source) == [1, 2]  # creating it may move too
    else:
        assert stops_in(tmpdir, source) == [2]


def test_single_block_no_stop_at_calls_of_program_functions_and_libraries(
    tmpdir,
):
    tmpdir.join('json.py').write('def dumps(value):\n    pass\n')
    source = """\
import json
import os.path
from math import sqrt


def local_helper():
    movel(p)


def main():
    json.dumps({})
    os.path.join("a", "b")
    sqrt(2.0)
    local_helper()
"""
    # json: the standard library module comes first on the path, not the file in the folder;
    # local_helper has its own stop at movel
    stops = single_block_stops(save_program(tmpdir, source))
    assert [line for line, stop in sorted(stops.items()) if stop] == [7]
