"""Geometry preview for run_gcode uses the same parser as execution."""

import importlib.machinery
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import pytest

pytest.importorskip('rospy')

from robot_toolpath.program import parse_simple_program  # noqa: E402
from robot_command_msgs.msg import InterpreterState  # noqa: E402


script = Path(__file__).parents[2] / 'scripts' / 'toolpath_preview_node'
module = importlib.machinery.SourceFileLoader(
    'toolpath_preview_node_gcode_test', str(script)
).load_module()


def test_run_gcode_keeps_program_order_and_frame(tmp_path):
    source = '''
def main():
    movej(j[0, 0, 0, 0, 0, 0])
    change_user_frame("table")
    run_gcode("part.nc", spin="auto", tool_output=None)
    movej(j[1, 0, 0, 0, 0, 0])
    exit()
'''
    program = parse_simple_program(source, str(tmp_path / 'part.py'))

    assert program.complete, program.diagnostics
    assert [move.kind for move in program.moves] == [
        'movej',
        'run_gcode',
        'movej',
    ]
    assert program.moves[1].parameters == {'path': 'part.nc'}
    assert program.moves[1].user_frame == 'table'


def test_dynamic_gcode_path_has_actionable_notice():
    program = parse_simple_program(
        '''
def main():
    run_gcode(part_name())
'''
    )

    assert not program.complete
    assert program.diagnostics[0]['message'] == (
        'run_gcode path must be a fixed string'
    )


def test_gcode_preview_draws_feeds_rapids_and_arcs_in_program_units(tmp_path):
    path = tmp_path / 'part.nc'
    path.write_text(
        '''G21 G90
G0 X0 Y0 Z0
G1 X10 Y0 Z0 F100
G2 X10 Y10 I0 J5 F100
'''
    )
    source = 'def main():\n    run_gcode("part.nc")\n'
    move = parse_simple_program(source, str(tmp_path / 'part.py')).moves[0]
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)

    chunks, first, last = node._gcode_chunks(move, str(tmp_path / 'part.py'), 0)

    assert first == pytest.approx((0, 0, 0))
    assert last == pytest.approx((0.01, 0.01, 0))
    assert chunks[0]['motion_kind'] == 'movel'
    assert len(chunks[0]['points_xyz']) > 9  # arc is tessellated

    path.write_text(
        '''G20 G90
G0 X0 Y0 Z0
G1 X1 Y0 Z0 F10
'''
    )
    chunks, _, last = node._gcode_chunks(move, str(tmp_path / 'part.py'), 0)
    assert last == pytest.approx((0.0254, 0, 0))


def test_gcode_preview_uses_frame_defined_in_program(tmp_path):
    (tmp_path / 'part.nc').write_text(
        '''G21 G90
G0 X0 Y0 Z0
G1 X10 Y0 Z0 F100
'''
    )
    source = '''
set_units("mm", "deg")
def main():
    set_user_frame("table", p[100, 0, 0, 0, 0, 0])
    change_user_frame("table")
    run_gcode(path="part.nc")
    exit()
'''
    move = parse_simple_program(source, str(tmp_path / 'part.py')).moves[0]
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._user_frames = object()

    _, first, last = node._gcode_chunks(move, str(tmp_path / 'part.py'), 0)

    assert first == pytest.approx((0.1, 0, 0))
    assert last == pytest.approx((0.11, 0, 0))


def test_gcode_parse_error_names_gcode_file(tmp_path):
    (tmp_path / 'bad.nc').write_text(
        '''G21 G90
G0 X0 Y0 Z0
G2 X10 Y10 F100
'''
    )
    move = parse_simple_program(
        'def main():\n    run_gcode("bad.nc")\n',
        str(tmp_path / 'part.py'),
    ).moves[0]
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)

    with pytest.raises(ValueError, match=r'bad\.nc: line 3:'):
        node._gcode_chunks(move, str(tmp_path / 'part.py'), 0)


def test_generation_continues_after_gcode_with_unverified_connector(
    tmp_path, monkeypatch
):
    (tmp_path / 'part.nc').write_text(
        '''G21 G90
G0 X0 Y0 Z0
G1 X10 Y0 Z0 F100
'''
    )
    source = '''def main():
    run_gcode("part.nc")
    movej(j[0, 0, 0, 0, 0, 0])
    exit()
'''
    monkeypatch.setattr(
        module.rospy, 'get_param', lambda name, default: default
    )
    node = module.ToolpathPreviewNode.__new__(module.ToolpathPreviewNode)
    node._lock = Lock()
    node._trace_lock = Lock()
    node._revision = 1
    node._state = InterpreterState.STATE_STOPPED
    node._loaded_source = source
    node._user_frames = SimpleNamespace(active_frame='')
    node._tool_frames = SimpleNamespace(active_frame='')
    node.world_frame = 'world'
    node.line_width = 0.001
    node._check_cancelled = lambda revision: None
    node._joint_start_state = lambda positions: None
    node._target_xyz = lambda target, move: (0.02, 0, 0)
    node._waypoint_markers = lambda moves: []
    markers = []
    notices = []
    node._markers = SimpleNamespace(publish=markers.append)
    node._notice = SimpleNamespace(publish=lambda msg: notices.append(msg.data))

    node._generate(str(tmp_path / 'part.py'), 1)

    assert node._preview_ready
    assert len(markers) == 1
    assert any(marker.ns == 'tcp_toolpath' for marker in markers[0].markers)
    assert 'unverified' in notices[0]
    assert 'Planning failed' not in notices[0]
    assert any(
        marker.color.g == pytest.approx(0.9)
        and marker.color.b == pytest.approx(0.48)
        for marker in markers[0].markers
        if marker.ns == 'tcp_toolpath'
    )
