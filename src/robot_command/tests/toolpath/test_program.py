import math
from pathlib import Path

from robot_toolpath.program import parse_simple_program


def test_circle_examples_have_complete_static_motion_paths():
    examples = Path(__file__).parents[2] / 'examples' / 'programs' / 'basic'
    for file, expected_moves in (
        ('02_lines_in_a_circle_movel_example/lines_in_a_circle.py', 300),
        (
            '03_triangles_in_a_circle_movel_example/triangles_in_a_circle.py',
            200,
        ),
    ):
        source = (examples / file).read_text()
        program = parse_simple_program(source, file)
        assert program.complete, program.diagnostics
        assert len(program.moves) == expected_moves


def test_triangle_keeps_local_waypoint_names_for_preview_markers():
    example = (
        Path(__file__).parents[2]
        / 'examples'
        / 'programs'
        / 'basic'
        / '01_basic_triangle_movel_example'
        / 'triangle.py'
    )
    program = parse_simple_program(example.read_text(), str(example))

    assert program.complete, program.diagnostics
    assert [move.target_name for move in program.moves] == [
        'waypoint_1',
        'waypoint_2',
        'waypoint_3',
        'waypoint_1',
    ]


def test_extracts_named_and_inline_moves_in_ros_units_without_execution():
    source = '''
from robot_command.rpl import *
set_units("mm", "deg")
home = j[0, 10, -20, 30, 40, 50]
cut = p[100, 200, 300, 10, 20, 30, "fixture"]

def main():
    movej(home, velocity_scale=0.25)
    movel(cut)
    movel(p[110, 210, 310, 0, 0, 90])
'''
    program = parse_simple_program(source, '/programs/cut.py')

    assert program.complete
    assert not program.diagnostics
    assert [move.kind for move in program.moves] == ['movej', 'movel', 'movel']
    assert program.moves[0].target.kind == 'joints'
    assert program.moves[0].target.values[1] == math.radians(10)
    assert program.moves[0].parameters == {'velocity_scale': 0.25}
    assert program.moves[1].target.kind == 'pose'
    assert program.moves[1].target.values[:3] == (0.1, 0.2, 0.3)
    assert program.moves[1].target.values[3] == math.radians(10)
    assert program.moves[1].target.frame == 'fixture'
    assert program.moves[2].line == 10
    assert program.moves[2].occurrence == 1


def test_local_waypoint_uses_units_at_move_and_frame_command():
    program = parse_simple_program(
        '''
def main():
    point = p[100, 0, 0, 0, 0, 0]
    set_units("mm", "deg")
    set_user_frame("table", point)
    change_user_frame("table")
    movel(point)
    exit()
'''
    )
    assert program.complete, program.diagnostics
    assert program.moves[0].target.values[0] == 0.1
    assert program.moves[0].user_frame_pose.values[0] == 0.1


def test_top_level_pose_constructor_and_shadowed_name():
    program = parse_simple_program(
        '''
point = Pose(x=0.1)
def main():
    movel(point)
    exit()
'''
    )
    assert program.complete
    assert program.moves[0].target.values[0] == 0.1

    shadowed = parse_simple_program(
        '''
point = p[0.1, 0, 0, 0, 0, 0]
def main():
    movel(point)
    point = 5
'''
    )
    assert not shadowed.complete
    assert not shadowed.moves


def test_probe_move_and_top_level_side_effect_do_not_draw_false_path():
    probed = parse_simple_program(
        '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    movel(p[1, 0, 0, 0, 0, 0], probe=2)
'''
    )
    assert not probed.complete
    assert len(probed.moves) == 1
    assert 'contact' in probed.diagnostics[0]['message']

    side_effect = parse_simple_program(
        '''
x = movel(p[1, 0, 0, 0, 0, 0])
def main():
    movej(j[0, 0, 0, 0, 0, 0])
'''
    )
    assert not side_effect.complete
    assert not side_effect.moves


def test_loop_closure_stops_when_units_change_between_iterations():
    program = parse_simple_program(
        '''
set_units("mm", "deg")
def main():
    movel(p[100, 0, 0, 0, 0, 0])
    set_units("m", "rad")
'''
    )
    assert not program.complete
    assert not program.loops
    assert len(program.moves) == 1
    assert any(
        'loop iteration 2' in item['message'] for item in program.diagnostics
    )


def test_user_constant_pi_overrides_imported_pi():
    program = parse_simple_program(
        '''
pi = 3
def main():
    movej(j[pi, 0, 0, 0, 0, 0])
    exit()
'''
    )
    assert program.complete
    assert program.moves[0].target.values[0] == 3


def test_stops_at_control_flow_and_returns_an_honest_prefix():
    source = '''
point = p[1, 2, 3, 0, 0, 0]
def main():
    movel(point)
    while condition():
        movel(point)
    movej(j[0, 0, 0, 0, 0, 0])
'''
    program = parse_simple_program(source)

    assert not program.complete
    assert len(program.moves) == 1
    assert program.diagnostics[0]['source']['line'] == 5
    assert 'preview stops here' in program.diagnostics[0]['message']


def test_bounded_math_loop_expands_current_values_without_execution():
    program = parse_simple_program(
        '''
set_units("mm", "deg")
def main():
    angle = 0
    for index in range(3):
        x = math.cos(angle) * 100
        movel(p[x, 0, 0, 0, 0, 0])
        angle = angle + math.radians(90)
    exit()
'''
    )

    assert program.complete
    assert not program.loops
    assert len(program.moves) == 3
    assert [round(move.target.values[0], 3) for move in program.moves] == [
        0.1,
        0.0,
        -0.1,
    ]


def test_unbounded_or_large_loop_keeps_a_source_located_prefix():
    program = parse_simple_program(
        '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    for index in range(100000):
        movel(p[1, 0, 0, 0, 0, 0])
'''
    )

    assert not program.complete
    assert len(program.moves) == 1
    assert program.diagnostics[0]['source']['line'] == 4


def test_unknown_waypoint_is_not_executed_or_guessed():
    source = '''
def dangerous():
    raise RuntimeError("must not run")
def main():
    movel(get_global_waypoint("part"))
'''
    program = parse_simple_program(source, 'unsafe.py')

    assert not program.complete
    assert not program.moves
    assert program.diagnostics[0]['source']['file'] == 'unsafe.py'
    assert 'p[...] or j[...]' in program.diagnostics[0]['message']


def test_syntax_error_is_a_source_located_failure():
    program = parse_simple_program('def main(:\n    pass\n', 'broken.py')

    assert not program.complete
    assert program.diagnostics[0]['kind'] == 'syntax_error'
    assert program.diagnostics[0]['source']['file'] == 'broken.py'


def test_ureg_units_and_pi_are_supported():
    source = '''
set_units(linear=ureg.inch, angular=ureg.rad)
def main():
    movel(p[1, 2, 3, pi, -math.pi, 0])
'''
    program = parse_simple_program(source)

    assert program.complete
    assert program.moves[0].target.values == (
        0.0254,
        0.0508,
        0.07619999999999999,
        math.pi,
        -math.pi,
        0.0,
    )


def test_cartesian_first_waypoint_warns_that_preview_is_state_dependent():
    program = parse_simple_program(
        '''
def main():
    movej(p[0.1, 0.2, 0.3, 0, 0, 0])
    movel(p[0.2, 0.2, 0.3, 0, 0, 0])
''',
        'cartesian_start.py',
    )

    warning = next(
        item
        for item in program.diagnostics
        if item['kind'] == 'state_dependent_start'
    )
    assert warning['severity'] == 'warning'
    assert warning['source']['file'] == 'cartesian_start.py'
    assert 'begin with movej() to a joint waypoint' in warning['message']


def test_joint_first_waypoint_is_deterministic():
    program = parse_simple_program(
        '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    movel(p[0.2, 0.2, 0.3, 0, 0, 0])
'''
    )

    assert not any(
        item.get('kind') == 'state_dependent_start'
        for item in program.diagnostics
    )


def test_movec_resolves_interim_and_end_waypoints_in_ros_units():
    program = parse_simple_program(
        '''
set_units("mm", "deg")
via = p[100, 0, 0, 0, 0, 0]
end = j[0, 0, 90, 0, 0, 0]
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    movec(via, end, velocity=250)
'''
    )

    assert program.complete
    arc = program.moves[1]
    assert arc.kind == 'movec'
    assert arc.interim.kind == 'pose'
    assert arc.interim.values[0] == 0.1
    assert arc.target.kind == 'joints'
    assert arc.target.values[2] == math.pi / 2
    assert arc.parameters == {'velocity': 250}


def test_frame_changes_are_snapshotted_without_executing_commands():
    program = parse_simple_program(
        '''
set_units("mm", "deg")
def main():
    set_user_frame("table", position=p[400, 0, 0, 0, 0, 0])
    change_user_frame("table")
    set_tool_frame("tcp", orientation=p[0, 0, 0, 180, 0, 0])
    change_tool_frame("tcp")
    movej(j[0, 0, 0, 0, 0, 0])
    set_user_frame("table", position=p[500, 0, 0, 0, 0, 0])
    movel(p[0, 0, 0, 0, 0, 0])
    exit()
'''
    )

    assert program.complete
    first, second = program.moves
    assert first.user_frame == second.user_frame == 'table'
    assert first.tool_frame == second.tool_frame == 'tcp'
    assert first.user_frame_pose.values[0] == 0.4
    assert second.user_frame_pose.values[0] == 0.5
    assert first.tool_frame_pose.values[3] == math.pi


def test_frame_cleared_in_program_cannot_be_selected_again():
    program = parse_simple_program(
        '''
def main():
    set_user_frame("table", p[0, 0, 0, 0, 0, 0])
    set_user_frame("table")
    change_user_frame("table")
    movel(p[0, 0, 0, 0, 0, 0])
'''
    )

    assert not program.complete
    assert not program.moves
    assert 'was cleared' in program.diagnostics[0]['message']


def test_existing_frame_selection_and_non_motion_call_do_not_erase_path():
    program = parse_simple_program(
        '''
def main():
    change_user_frame("table")
    notify("Ready", warning=True)
    set_digital_out("gripper", True)
    movej(j[0, 0, 0, 0, 0, 0])
    sleep(1)
    movel(p[0.1, 0, 0, 0, 0, 0])
'''
    )

    assert program.complete
    assert len(program.moves) == 2
    assert all(move.user_frame == 'table' for move in program.moves)


def test_dynamic_non_motion_call_remains_an_honest_preview_boundary():
    program = parse_simple_program(
        '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    set_digital_out("gripper", get_state())
    movel(p[0.1, 0, 0, 0, 0, 0])
'''
    )

    assert not program.complete
    assert len(program.moves) == 1


def test_non_motion_calls_and_unit_change_preserve_a_static_path():
    program = parse_simple_program(
        '''
def main():
    set_units("mm", "deg")
    set_machine_frame(p[0, 0, 0, 0, 0, 0])
    actuate_gripper(0.5)
    get_digital_in(1)
    set_param("count", 2)
    pause(optional=True)
    set_path_blending(False)
    sync()
    movej(j[0, 0, 0, 0, 0, 0])
    movel(p[100, 0, 0, 0, 0, 0])
'''
    )

    assert program.complete
    assert program.moves[1].target.values[0] == 0.1


def test_runtime_query_assigned_to_waypoint_stops_preview():
    program = parse_simple_program(
        '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    point = get_pose()
    movel(point)
'''
    )

    assert not program.complete
    assert len(program.moves) == 1


def test_pose_and_joints_constructors_are_evaluated_as_static_waypoints():
    program = parse_simple_program(
        '''
set_units("mm", "deg")
def main():
    home = Joints(j2=90)
    movej(home)
    movel(Pose(x=100, y=20))
    movel(p(z=50, frame="table"))
'''
    )

    assert program.complete
    assert program.moves[0].target.values[1] == math.pi / 2
    assert program.moves[1].target.values[:3] == (0.1, 0.02, 0.0)
    assert program.moves[2].target.frame == 'table'


def test_blending_stops_before_claiming_a_sequential_path():
    program = parse_simple_program(
        '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    set_path_blending(True, 30)
    movel(p[0.1, 0, 0, 0, 0, 0])
'''
    )

    assert not program.complete
    assert len(program.moves) == 1
    assert 'sequence planning' in program.diagnostics[0]['message']


def test_exit_terminates_a_complete_non_looping_program():
    program = parse_simple_program(
        '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    exit()
'''
    )

    assert program.complete
    assert not program.loops
    assert len(program.moves) == 1


def test_sequential_main_without_exit_loops():
    program = parse_simple_program(
        '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
'''
    )

    assert program.complete
    assert program.loops


def test_unsupported_reassignment_does_not_reuse_a_stale_waypoint():
    program = parse_simple_program(
        '''
point = p[0, 0, 0, 0, 0, 0]
point = get_global_waypoint("point")
def main():
    movel(point)
'''
    )

    assert not program.complete
    assert not program.moves
    assert (
        'unsupported top-level assignment' in program.diagnostics[0]['message']
    )


def test_numeric_reassignment_does_not_leave_a_stale_local_waypoint():
    program = parse_simple_program(
        '''
def main():
    point = p[0, 0, 0, 0, 0, 0]
    point = 1
    movel(point)
'''
    )

    assert not program.complete
    assert not program.moves
    assert (
        'not a static p[...] or j[...] assignment'
        in program.diagnostics[0]['message']
    )


def test_local_waypoint_and_numeric_assignments_are_resolved_in_order():
    source = '''
set_units("mm", "deg")
def main():
    x = 125
    point = p[x, 0, 20, 0, 0, 90]
    movel(point)
'''
    program = parse_simple_program(source)

    assert program.complete
    assert program.moves[0].target.values == (
        0.125,
        0.0,
        0.02,
        0.0,
        0.0,
        math.pi / 2,
    )


def test_top_level_side_effects_and_forward_references_are_not_guessed():
    side_effect = '''
configure_fixture()
def main():
    movej(j[0, 0, 0, 0, 0, 0])
'''
    program = parse_simple_program(side_effect)
    assert not program.complete
    assert not program.moves
    assert 'top-level' in program.diagnostics[0]['message']

    forward_reference = '''
point = p[x, 0, 0, 0, 0, 0]
x = 100
def main():
    movel(point)
'''
    program = parse_simple_program(forward_reference)
    assert not program.complete
    assert not program.moves
    assert 'numeric literal' in program.diagnostics[0]['message']


def test_frame_name_from_a_module_string_constant():
    program = parse_simple_program(
        '''
set_units("mm", "deg")
FRAME_NAME = "loading_table"
corner = p[0, 0, 0, 0, 0, 0, FRAME_NAME]
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    change_user_frame(FRAME_NAME)
    movel(corner)
    movel(Pose(x=10, frame=FRAME_NAME))
    exit()
'''
    )

    assert program.complete, program.diagnostics
    assert [move.target.frame for move in program.moves[1:]] == [
        'loading_table',
        'loading_table',
    ]
    assert program.moves[1].user_frame == 'loading_table'


def test_frame_name_from_a_string_assigned_in_main_before_use():
    program = parse_simple_program(
        '''
def main():
    table = "fixture"
    other = table
    set_user_frame(table, p[0.4, 0, 0, 0, 0, 0])
    change_user_frame(other)
    notify(table)
    movej(j[0, 0, 0, 0, 0, 0])
    movel(p[0.1, 0, 0, 0, 0, 0, table])
'''
    )

    assert program.complete, program.diagnostics
    last = program.moves[-1]
    assert last.user_frame == 'fixture'
    assert last.user_frame_pose.values[0] == 0.4
    assert last.target.frame == 'fixture'


def test_frame_name_that_is_only_known_at_run_time_is_not_guessed():
    reassigned_in_main = '''
FRAME = "table"
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    change_user_frame(FRAME)
    FRAME = input("Frame?")
'''
    computed = '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    name = get_param("frame")
    movel(p[0, 0, 0, 0, 0, 0, name])
'''
    replaced_by_number = '''
FRAME = "table"
FRAME = 3
corner = p[0, 0, 0, 0, 0, 0, FRAME]
def main():
    movel(corner)
'''
    for source, line in (
        (reassigned_in_main, 5),
        (computed, 4),
        (replaced_by_number, 4),
    ):
        program = parse_simple_program(source)
        assert not program.complete
        assert program.diagnostics[0]['source']['line'] == line, source
    program = parse_simple_program(replaced_by_number)
    assert 'frame name' in program.diagnostics[0]['message']
