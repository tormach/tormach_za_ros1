import textwrap

from robot_command.frame_references import (
    FrameReference,
    find_frame_references,
    find_missing_frames,
)


def refs(source):
    return find_frame_references(textwrap.dedent(source))


def test_finds_literal_frame_names_of_frame_commands():
    source = '''
    from robot_command.rpl import *

    def main():
        change_user_frame("table")
        change_tool_frame('gripper')
        pose = get_user_frame(name="fixture")
        tool = get_tool_frame("probe")
    '''
    assert refs(source) == [
        FrameReference('user', 'table', 5, 'change_user_frame'),
        FrameReference('tool', 'gripper', 6, 'change_tool_frame'),
        FrameReference('user', 'fixture', 7, 'get_user_frame'),
        FrameReference('tool', 'probe', 8, 'get_tool_frame'),
    ]


def test_finds_frames_recorded_with_poses():
    source = '''
    waypoint_1 = p[1, 2, 3, 4, 5, 6, "table"]
    waypoint_2 = p[1, 2, 3, 4, 5, 6, "vise", RUF]
    waypoint_3 = p[1, 2, 3, 4, 5, 6]
    waypoint_4 = p(y=10.0, frame="fixture")
    waypoint_5 = Pose(1, 2, 3, 4, 5, 6, "pallet")
    '''
    assert refs(source) == [
        FrameReference('user', 'table', 2, 'waypoint'),
        FrameReference('user', 'vise', 3, 'waypoint'),
        FrameReference('user', 'fixture', 5, 'waypoint'),
        FrameReference('user', 'pallet', 6, 'waypoint'),
    ]


def test_skips_variables_and_no_frame():
    source = '''
    def main():
        name = "table"
        change_user_frame(name)
        change_user_frame(get_param("frame"))
        change_user_frame(None)
        change_user_frame("")
        change_tool_frame(f"tool{1}")
        movel(p[1, 2, 3, 4, 5, 6, name])
    '''
    assert refs(source) == []


def test_resolves_module_constant_assigned_once():
    source = '''
    FRAME_NAME = "loading_table"

    def main():
        movej(p[1, 2, 3, 4, 5, 6])
        change_user_frame(FRAME_NAME)
    '''
    assert refs(source) == [
        FrameReference('user', 'loading_table', 6, 'change_user_frame'),
    ]


def test_skips_module_name_that_is_assigned_again():
    source = '''
    FRAME_NAME = "a"

    def main():
        global FRAME_NAME
        FRAME_NAME = "b"
        change_user_frame(FRAME_NAME)
    '''
    assert refs(source) == []
    source = '''
    FRAME_NAME = "a"

    def use(FRAME_NAME):
        change_user_frame(FRAME_NAME)
    '''
    assert refs(source) == []


def test_frames_the_program_creates_are_not_reported():
    source = '''
    def main():
        set_user_frame("temp", p[0, 0, 0, 0, 0, 0])
        change_user_frame("temp")
        set_tool_frame("tcp", p[0, 0, 0, 0, 0, 0])
        change_tool_frame("tcp")
    '''
    assert refs(source) == []


def test_program_with_syntax_error_returns_nothing():
    assert refs('change_user_frame("table"\n') == []


def test_find_missing_frames_compares_by_kind():
    source = '''
    def main():
        movej(p[1, 2, 3, 4, 5, 6, "table"])
        change_user_frame("table")
        change_user_frame("loading_table")
        change_tool_frame("table")
        change_tool_frame("gripper")
    '''
    missing = find_missing_frames(
        textwrap.dedent(source),
        user_frames=['table'],
        tool_frames=['gripper'],
    )
    assert missing == [
        FrameReference('user', 'loading_table', 5, 'change_user_frame'),
        FrameReference('tool', 'table', 6, 'change_tool_frame'),
    ]
