import copy
from unittest.mock import MagicMock

import pytest
import rospy
from std_msgs.msg import String


NAMESPACE = 'user_frames'


class FakeConfig:
    """In-memory stand-in for the redis config store behind FrameClient."""

    def __init__(self, frames):
        self.store = copy.deepcopy(frames)
        self.client = None
        self.refuse = False

    def get_param(self, key):
        assert key == NAMESPACE
        return copy.deepcopy(self.store)

    def set_param(self, key, item):
        if self.refuse:
            return False
        self.store[key.split('/', 1)[1]] = copy.deepcopy(item)
        self.client._update_frames()
        return True

    def delete_param(self, key):
        if self.refuse:
            return False
        if key == NAMESPACE:
            self.store.clear()
        else:
            self.store.pop(key.split('/', 1)[1], None)
        self.client._update_frames()
        return True


@pytest.fixture
def initial_frames():
    return {
        'fixture1': {
            'pose': [0.4, -0.2, 0.55, 0.0, 0.0, 0.0],
            'data': {'description': "vise"},
        },
        'table': {'pose': [0.7, -0.25, 0.16, 0.0, 0.0, -1.57], 'data': {}},
    }


@pytest.fixture
def frames(initial_frames, monkeypatch):
    import redis_store

    monkeypatch.setattr(rospy, "ServiceProxy", MagicMock())
    monkeypatch.setattr(rospy, "Subscriber", MagicMock())
    monkeypatch.setattr(
        rospy, "wait_for_message", lambda *args, **kwargs: String("")
    )
    monkeypatch.setattr(redis_store, "ConfigClient", MagicMock())

    from robot_frame import FrameClient
    from robot_ui.pathpilot.robot.frame.user_frames import UserFrames

    client = FrameClient(NAMESPACE, subscribe=True)
    config = FakeConfig(initial_frames)
    config.client = client
    client._config = config
    client._update_frames()

    def change(req):
        client._active_frame = req.name
        client._active_frame_updated = True

    client._change_frame_srv.side_effect = change
    client._active_frame = 'fixture1'

    frames = UserFrames()
    frames._client = client
    return frames


def stored(frames):
    return frames._client._config.store


def test_nothing_to_undo_at_start(frames):
    assert not frames.undoPossible
    frames.undo()  # no-op


def test_undo_cell_edit_restores_pose(frames, initial_frames):
    frames.setFrameAxis('fixture1', 0, 0.41)
    assert stored(frames)['fixture1']['pose'][0] == 0.41
    assert frames.undoPossible

    frames.undo()

    assert stored(frames) == initial_frames
    assert not frames.undoPossible


def test_undo_description_edit_removes_added_key(frames, initial_frames):
    frames.setFrame(
        'table', initial_frames['table']['pose'], {'description': "x"}
    )

    frames.undo()

    assert stored(frames)['table'] == initial_frames['table']


def test_undo_update_from_current_position(frames, initial_frames):
    frames.cartesianState = MagicMock()
    frames._cartesian_state.worldPose.toEulerAngles.return_value = [0.5] * 6

    frames.setFrameFromCurrent('table')
    assert stored(frames)['table']['pose'] == [0.5] * 6

    frames.undo()

    assert stored(frames) == initial_frames


def test_undo_remove_of_active_frame_brings_it_back_active(
    frames, initial_frames
):
    frames.deleteFrames(['fixture1', 'table'])
    assert stored(frames) == {}
    assert frames.activeFrame == ''

    frames.undo()

    assert stored(frames) == initial_frames
    assert frames.activeFrame == 'fixture1'
    assert not frames.undoPossible  # removing two frames is one step


def test_undo_rename_of_active_frame(frames, initial_frames):
    frames.renameFrame('fixture1', 'fixtureA')
    assert frames.activeFrame == 'fixtureA'

    frames.undo()

    assert stored(frames) == initial_frames
    assert frames.activeFrame == 'fixture1'


def test_undo_add_frame_removes_it(frames, initial_frames):
    frames.setFrame('new_frame', [0.0] * 6)

    frames.undo()

    assert stored(frames) == initial_frames


def test_undo_clear_frames(frames, initial_frames):
    frames.clearFrames()

    frames.undo()

    assert stored(frames) == initial_frames
    assert frames.activeFrame == 'fixture1'


def test_undo_steps_back_one_change_at_a_time(frames, initial_frames):
    frames.setFrameAxis('table', 2, 0.2)
    after_first = copy.deepcopy(stored(frames))
    frames.setFrameAxis('table', 2, 0.3)

    frames.undo()
    assert stored(frames) == after_first
    frames.undo()
    assert stored(frames) == initial_frames


def test_undo_leaves_other_frames_alone(frames, initial_frames):
    frames.setFrameAxis('table', 2, 0.2)
    # changed elsewhere (e.g. by a program) after the edit
    frames._client.set_frame('fixture1', [1.0] * 6)

    frames.undo()

    assert stored(frames)['table'] == initial_frames['table']
    assert stored(frames)['fixture1']['pose'] == [1.0] * 6


def test_history_is_limited(frames):
    for i in range(frames.MAX_UNDO_STEPS + 5):
        frames.setFrameAxis('table', 0, float(i))

    assert len(frames._undo_history) == frames.MAX_UNDO_STEPS


def test_undo_after_the_renamed_frame_was_replaced_elsewhere(
    frames, initial_frames
):
    """Rename fixture1 to fixtureA, another client replaces fixtureA, then undo: the
    replacement is kept and the step is dropped."""
    frames.renameFrame('fixture1', 'fixtureA')
    replacement = {'pose': [0.1] * 6, 'data': {}}
    stored(frames)['fixtureA'] = copy.deepcopy(replacement)

    frames.undo()

    assert stored(frames)['fixtureA'] == replacement
    assert 'fixture1' not in stored(frames)
    assert frames.activeFrame == 'fixtureA'
    assert not frames.undoPossible


def test_undo_after_a_removed_frame_was_recreated_elsewhere(frames):
    frames.deleteFrames(['table'])
    recreated = {'pose': [0.1] * 6, 'data': {}}
    stored(frames)['table'] = copy.deepcopy(recreated)

    frames.undo()

    assert stored(frames)['table'] == recreated
    assert not frames.undoPossible


def test_failed_undo_keeps_the_step(frames, initial_frames):
    frames.setFrameAxis('table', 2, 0.2)
    frames._client._config.refuse = True

    frames.undo()

    assert stored(frames)['table']['pose'][2] == 0.2
    assert frames.undoPossible

    frames._client._config.refuse = False
    frames.undo()

    assert stored(frames) == initial_frames
    assert not frames.undoPossible


def test_refused_edit_is_not_an_undo_step(frames, initial_frames):
    frames._client._config.refuse = True

    frames.setFrameAxis('table', 2, 0.2)

    assert stored(frames) == initial_frames
    assert not frames.undoPossible


def test_failed_rename_is_not_an_undo_step(frames, initial_frames):
    frames._client._config.refuse = True

    frames.renameFrame('fixture1', 'fixtureA')

    assert stored(frames) == initial_frames
    assert frames.activeFrame == 'fixture1'
    assert not frames.undoPossible


def test_undo_rename_leaves_a_since_chosen_active_frame(frames, initial_frames):
    frames.renameFrame('fixture1', 'fixtureA')
    frames.activeFrame = 'table'

    frames.undo()

    assert stored(frames) == initial_frames
    assert frames.activeFrame == 'table'
