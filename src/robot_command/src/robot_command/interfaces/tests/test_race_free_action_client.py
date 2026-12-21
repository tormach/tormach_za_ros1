"""The SimpleActionClient send_goal / result race (2026-11-13 movej hang) and its fix."""

import threading
import time

import actionlib
from actionlib.action_client import CommState
from actionlib.simple_action_client import SimpleGoalState

from robot_command.interfaces.race_free_action_client import (
    RaceFreeSimpleActionClient,
)


class FakeGoalHandle:
    def get_comm_state(self):
        return CommState.DONE

    def get_goal_status(self):
        return 3  # SUCCEEDED

    def get_result(self):
        return 'result'


class InstantServer:
    """An ActionClient whose server answers before send_goal() returns (the race window)."""

    ns = "/fake_action"

    def send_goal(self, goal, transition_cb, feedback_cb):
        gh = FakeGoalHandle()
        t = threading.Thread(target=transition_cb, args=(gh,))
        t.start()
        t.join(
            0.2
        )  # the result arrives while the caller is still inside send_goal
        return gh


def _client(cls):
    c = cls.__new__(
        cls
    )  # no ROS node: set up what send_goal/_handle_transition use
    if cls is RaceFreeSimpleActionClient:
        c._send_lock = threading.RLock()
    c.action_client = InstantServer()
    c.gh = None
    c.simple_state = SimpleGoalState.DONE
    c.done_condition = threading.Condition()
    return c


def _send(c):
    done = []
    c.send_goal(
        'goal', done_cb=lambda status, result: done.append((status, result))
    )
    for _ in range(100):
        if done:
            break
        time.sleep(0.01)
    return done


def test_stock_client_drops_an_instant_result():
    """Documents the actionlib bug this module works around."""
    assert _send(_client(actionlib.SimpleActionClient)) == []


def test_race_free_client_delivers_an_instant_result():
    c = _client(RaceFreeSimpleActionClient)
    assert _send(c) == [(3, 'result')]
    assert c.simple_state == SimpleGoalState.DONE
