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


def certainty(source, user_frames=(), tool_frames=()):
    return [
        (r.kind, r.name, r.line, r.certain)
        for r in find_missing_frames(
            textwrap.dedent(source), user_frames, tool_frames
        )
    ]


def test_a_creation_after_the_use_does_not_exempt_it():
    source = '''
    def main():
        movej(p[0, 0, 0, 0, 0, 0])
        change_user_frame("A")
        set_user_frame("A", p[0, 0, 0, 0, 0, 0])
    '''
    assert certainty(source) == [('user', 'A', 4, True)]


def test_clearing_a_frame_does_not_create_it():
    for clear in (
        'set_user_frame("A", None)',
        'set_user_frame("A")',
        'set_user_frame("A", pose=None, position=None)',
    ):
        source = f'''
        def main():
            {clear}
            change_user_frame("A")
        '''
        assert certainty(source) == [('user', 'A', 4, True)], clear


def test_a_creation_in_an_uncalled_helper_is_uncertain():
    source = '''
    def helper():
        set_user_frame("A", p[0, 0, 0, 0, 0, 0])

    def main():
        change_user_frame("A")
    '''
    assert certainty(source) == [('user', 'A', 6, False)]


def test_a_conditional_creation_is_uncertain():
    source = '''
    def main():
        if get_digital_in(1):
            set_user_frame("A", p[0, 0, 0, 0, 0, 0])
        change_user_frame("A")
        x = set_tool_frame("T", p[0, 0, 0, 0, 0, 0]) if False else None
        change_tool_frame("T")
    '''
    assert certainty(source) == [
        ('user', 'A', 5, False),
        ('tool', 'T', 7, False),
    ]


def test_a_creation_on_every_branch_exempts():
    source = '''
    def main():
        if get_digital_in(1):
            set_user_frame("A", p[0, 0, 0, 0, 0, 0])
        else:
            set_user_frame("A", p[1, 0, 0, 0, 0, 0])
        change_user_frame("A")
    '''
    assert certainty(source) == []


def test_a_creation_later_in_a_loop_is_uncertain():
    source = '''
    def main():
        for i in range(3):
            change_tool_frame("T")
            set_tool_frame("T", p[0, 0, i, 0, 0, 0])
        change_tool_frame("T")
    '''
    assert certainty(source) == [
        ('tool', 'T', 4, False),
        ('tool', 'T', 6, False),
    ]


def test_a_creation_inside_try_is_uncertain_after_it():
    source = '''
    def main():
        try:
            set_user_frame("A", p[0, 0, 0, 0, 0, 0])
            change_user_frame("A")
        except Exception:
            pass
        change_user_frame("A")
    '''
    assert certainty(source) == [('user', 'A', 8, False)]


def test_a_prior_creation_exempts_user_and_tool_frames():
    source = '''
    set_user_frame("module_frame", p[0, 0, 0, 0, 0, 0])

    def main():
        set_user_frame("A", p[0, 0, 0, 0, 0, 0])
        set_tool_frame("T", position=p[0, 0, 0, 0, 0, 0])
        with user_frame(p[0, 0, 0, 0, 0, 0]):
            set_user_frame("B", p[0, 0, 0, 0, 0, 0])
        change_user_frame("A")
        change_tool_frame("T")
        change_user_frame("B")
        change_user_frame("module_frame")
        movel(p[0, 0, 0, 0, 0, 0, "A"])
    '''
    assert certainty(source) == []


def test_a_creation_in_a_function_does_not_exempt_its_caller():
    source = '''
    def make():
        set_user_frame("A", p[0, 0, 0, 0, 0, 0])

    def main():
        make()
        change_user_frame("A")
        change_user_frame("B")
    '''
    assert certainty(source) == [
        ('user', 'A', 7, False),
        ('user', 'B', 8, True),
    ]


def test_use_inside_a_creating_call_comes_first():
    source = '''
    def main():
        set_user_frame("A", get_user_frame("A"))
    '''
    assert certainty(source) == [('user', 'A', 3, True)]


def test_existing_frames_are_not_reported_whatever_the_path():
    source = '''
    def main():
        change_user_frame("A")
        set_user_frame("A", p[0, 0, 0, 0, 0, 0])
    '''
    assert certainty(source, user_frames=['A']) == []
