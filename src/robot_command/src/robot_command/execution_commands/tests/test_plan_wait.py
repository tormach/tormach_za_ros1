"""_wait_for_planning: a planner that never answers must not hang the program or the Stop button,
and Pause while planning pauses the program after planning instead of ending it with an error."""

import types

import pytest

from robot_command.execution_commands import constants
from robot_command.execution_commands import move_commands as mc
from robot_command.program_interpreter import ProgramExit
from robot_command.program_interpreter.interpreter import ProgramPause
from robot_command.rpl import MovePlanningError


class FakeMoveIt:
    def __init__(self, answers_cancel=True, finish_after=None):
        self.planning_active = True
        self.answers_cancel = answers_cancel
        self.finish_after = (
            finish_after  # planning finishes after this many spins
        )
        self.stopped = self.abandoned = False
        self.spins = 0

    def spun(self):
        self.spins += 1
        if self.finish_after is not None and self.spins >= self.finish_after:
            self.planning_active = False

    def stop(self):
        self.stopped = True
        if self.answers_cancel:
            self.planning_active = False

    def abandon_planning(self):
        self.abandoned = True
        self.planning_active = False


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(mc, 'plan_timeout', lambda n=1: 0.05)
    monkeypatch.setattr(mc, 'STOP_PLANNING_WAIT_S', 0.05)
    monkeypatch.setattr(mc.rospy, 'sleep', lambda s: None)
    monkeypatch.setattr(mc.rospy, 'logwarn', lambda *a, **k: None)
    monkeypatch.setattr(mc.rospy, 'loginfo', lambda *a, **k: None)


def _cmd(moveit):
    return types.SimpleNamespace(_moveit=moveit)


def _interp(monkeypatch, m, spin, spin_pause=None):
    def spin_command():
        m.spun()
        return spin()

    monkeypatch.setattr(
        mc.InterpreterProcess, 'spin_command', staticmethod(spin_command)
    )
    pauses = []

    def sp():
        pauses.append(m.planning_active)
        if spin_pause is not None:
            spin_pause()
        return True

    monkeypatch.setattr(mc.InterpreterProcess, 'spin_pause', staticmethod(sp))
    return pauses


def test_planner_that_never_answers_times_out(fast, monkeypatch):
    m = FakeMoveIt()
    _interp(monkeypatch, m, lambda: True)
    with pytest.raises(MovePlanningError, match='did not finish'):
        mc.MoveCommand._wait_for_planning(_cmd(m), 'move')
    assert m.abandoned and not m.planning_active


def test_stop_returns_when_planner_confirms_cancel(fast, monkeypatch):
    def spin():
        raise ProgramExit()

    m = FakeMoveIt(answers_cancel=True)
    _interp(monkeypatch, m, spin)
    with pytest.raises(ProgramExit):
        mc.MoveCommand._wait_for_planning(_cmd(m), 'move')
    assert m.stopped and not m.abandoned


def test_stop_returns_when_planner_never_confirms_cancel(fast, monkeypatch):
    """move_group stuck: Stop must not wait forever for planning_active to clear."""

    def spin():
        raise ProgramExit()

    m = FakeMoveIt(answers_cancel=False)
    _interp(monkeypatch, m, spin)
    with pytest.raises(ProgramExit):
        mc.MoveCommand._wait_for_planning(_cmd(m), 'move')
    assert m.stopped and m.abandoned and not m.planning_active


def test_normal_completion(fast, monkeypatch):
    m = FakeMoveIt(finish_after=4)
    pauses = _interp(monkeypatch, m, lambda: True)
    mc.MoveCommand._wait_for_planning(_cmd(m), 'move')
    assert not m.abandoned and not m.stopped and pauses == []


def test_pause_while_planning_pauses_after_planning(fast, monkeypatch):
    """Pause (spin_command raises ProgramPause until the program pauses): planning is not
    cancelled, and the program pauses (spin_pause) once planning has finished, before returning.
    """

    def spin():
        raise ProgramPause('Pause button')

    m = FakeMoveIt(finish_after=5)
    pauses = _interp(monkeypatch, m, spin)
    mc.MoveCommand._wait_for_planning(_cmd(m), 'sequence', 10)
    assert not m.stopped and not m.abandoned
    assert pauses == [False]  # paused once, after planning finished


def test_stop_while_paused_after_planning(fast, monkeypatch):
    def spin():
        raise ProgramPause('Pause button')

    def stop_while_paused():
        raise ProgramExit()

    m = FakeMoveIt(finish_after=3)
    _interp(monkeypatch, m, spin, stop_while_paused)
    with pytest.raises(ProgramExit):
        mc.MoveCommand._wait_for_planning(_cmd(m), 'move')
    assert not m.stopped  # planning had finished: nothing to cancel


def test_pause_then_timeout_pauses_before_the_error(fast, monkeypatch):
    """The error must not be raised while a pause is pending (the interpreter would then fail
    to switch to its error state and the program process would die)."""

    def spin():
        raise ProgramPause('Pause button')

    m = FakeMoveIt()
    pauses = _interp(monkeypatch, m, spin)
    with pytest.raises(MovePlanningError):
        mc.MoveCommand._wait_for_planning(_cmd(m), 'move')
    assert m.abandoned and pauses == [False]


def test_timeout_grows_with_sequence_length():
    assert constants.plan_timeout(1) >= constants.PLAN_TIMEOUT_S
    assert (
        constants.plan_timeout(120) >= 240
    )  # long Pilz sequences plan in tens of seconds
    assert constants.plan_timeout(120) > constants.plan_timeout(1)
