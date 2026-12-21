"""SimpleActionClient without the send_goal / callback race.

actionlib's SimpleActionClient.send_goal() publishes the goal (inside ActionClient.send_goal) and only
then stores the new goal handle in self.gh. If the action server answers before that assignment (a
planner that needs a few milliseconds, a busy machine that preempts the caller right after publishing),
_handle_transition() sees a goal handle it is "not tracking", drops the DONE transition, and done_cb is
never called; the goal's comm state has already moved to DONE, so later status messages do not repeat
it. Callers waiting for done_cb then wait forever.

Here a lock is held from publishing the goal until self.gh is set, and the transition/feedback handlers
take the same lock, so they always see the new handle. ActionClient invokes these handlers outside its own
list mutex, so the lock order is the same everywhere (no deadlock).
"""

import threading

import actionlib


class RaceFreeSimpleActionClient(actionlib.SimpleActionClient):
    def __init__(self, ns, action_spec):
        self._send_lock = threading.RLock()
        super().__init__(ns, action_spec)

    def send_goal(self, goal, done_cb=None, active_cb=None, feedback_cb=None):
        with self._send_lock:
            super().send_goal(goal, done_cb, active_cb, feedback_cb)

    def _handle_transition(self, gh):
        with self._send_lock:
            super()._handle_transition(gh)

    def _handle_feedback(self, gh, feedback):
        with self._send_lock:
            super()._handle_feedback(gh, feedback)
