from robot_ui.pathpilot.robot.program.program_frame_check import (
    ProgramFrameCheck,
)

PROGRAM = '''\
from robot_command.rpl import *

FRAME_NAME = "loading_table"
home = p[1, 2, 3, 4, 5, 6, "table"]


def main():
    movej(home)
    change_user_frame(FRAME_NAME)
    change_tool_frame("gripper")
    change_user_frame(get_param("frame"))
'''


def test_lists_missing_frames_with_line(tmpdir):
    program = tmpdir.join('program.py')
    program.write(PROGRAM)

    messages = ProgramFrameCheck().missingFrames(str(program), ['table'], [])

    assert messages == [
        'Line 9: User frame "loading_table" (change_user_frame)',
        'Line 10: Tool frame "gripper" (change_tool_frame)',
    ]


def test_reports_waypoint_frame(tmpdir):
    program = tmpdir.join('program.py')
    program.write(PROGRAM)

    messages = ProgramFrameCheck().missingFrames(
        str(program), ['loading_table'], ['gripper']
    )

    assert messages == ['Line 4: User frame "table" (recorded with a waypoint)']


def test_no_messages_when_all_frames_exist_or_file_is_missing(tmpdir):
    program = tmpdir.join('program.py')
    program.write(PROGRAM)
    check = ProgramFrameCheck()

    assert (
        check.missingFrames(
            str(program), ['table', 'loading_table'], ['gripper']
        )
        == []
    )
    assert check.missingFrames(str(tmpdir.join('none.py')), [], []) == []


def test_marks_frames_the_program_may_create_first(tmpdir):
    program = tmpdir.join('program.py')
    program.write(
        """\
def main():
    if get_digital_in(1):
        set_user_frame("fixture", p[0, 0, 0, 0, 0, 0])
    change_user_frame("fixture")
    change_user_frame("table")
    set_user_frame("table", p[0, 0, 0, 0, 0, 0])
"""
    )

    messages = ProgramFrameCheck().missingFrames(str(program), [], [])

    assert messages == [
        'Line 4: User frame "fixture" (change_user_frame) - the program creates '
        'this frame, maybe not before this line',
        'Line 5: User frame "table" (change_user_frame)',
    ]
