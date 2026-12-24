import copy

import pytest
import rospy
from robot_frame_msgs.srv import UpdateFrameResponse
from std_msgs.msg import String

from robot_frame import FrameConflictError, FrameError

from unittest.mock import MagicMock


def patch_rospy():
    import redis_store

    rospy.get_param = lambda key, default=None: []
    rospy.ServiceProxy = MagicMock()
    rospy.Subscriber = MagicMock()
    rospy.wait_for_message = lambda *args, **kwargs: String("")
    redis_store.ConfigClient = MagicMock()
    rospy.set_param = MagicMock()


@pytest.fixture
def client():
    patch_rospy()
    from robot_frame import FrameClient

    client = FrameClient('test_frames')
    return client


def test_set_frame_sets_param_via_config_client(client):
    client.set_frame(
        name="kick",
        pose=[7.87, 163.53, 556.78, 323.37, 72.15, 694.65],
        data={'description': "width shoulder"},
    )

    assert client._config.set_param.call_count == 1
    name = client._config.set_param.call_args.args[0]
    item = client._config.set_param.call_args.args[1]
    assert name == "test_frames/kick"
    assert isinstance(item, dict)
    assert item['pose'] == pytest.approx(
        [7.87, 163.53, 556.78, 323.37, 72.15, 694.65]
    )
    assert item['data'] == {"description": "width shoulder"}


def test_set_frame_reuses_existing_description_if_not_set(client):
    client._subscribed = True
    client._frames = {
        'toward': {
            'pose': [783.92, 999.25, 685.98, 7.52, 593.69, 217.06],
            'data': {'description': "homemade"},
        }
    }

    client.set_frame(
        name='toward',
        pose=[966.24, 538.94, 901.63, 509.14, 792.85, 315.42],
        data={'model_type': "board"},
    )

    assert client._config.set_param.call_count == 1
    item = client._config.set_param.call_args.args[1]
    assert isinstance(item, dict)
    assert item['data'] == {'description': "homemade", 'model_type': "board"}


def test_frames_are_loaded_correctly_from_config(client):
    client._config.get_param = lambda key: {
        'mile': {
            'pose': [684.22, 729.73, 578.80, 531.12, 707.84, 277.28],
            'data': {},
        }
    }

    frames = client.frames

    assert len(frames) == 1


def test_broken_frames_are_ignored(client):
    client._config.get_param = lambda key: {
        'treat': "4Jet44",
        'outline': {
            'pose': [311.39, 999.35, 391.66, 573.02, 516.52, 917.01],
            'data': {'description': "h0sn3W91"},
        },
        'forbid': {'drawer': 574},
    }

    frames = client.frames

    assert len(frames) == 1


class _FakeStore:
    """The config server: set/get/delete by '/'-separated key, as redis_store's ConfigClient."""

    def __init__(self):
        self.data = {}

    def set_param(self, key, value):
        ns, name = key.split('/', 1)
        self.data.setdefault(ns, {})[name] = copy.deepcopy(value)
        return True

    def delete_param(self, key):
        ns, name = key.split('/', 1)
        self.data.get(ns, {}).pop(name, None)
        return True

    def get_param(self, key):
        return self.data.get(key)


@pytest.fixture
def subscribed_client():
    patch_rospy()
    from robot_frame import FrameClient

    client = FrameClient('test_frames', subscribe=True)
    client._config = _FakeStore()
    client._update_frames()
    return client


POSE = [0.1, 0.2, 0.3, 0.0, 0.0, 0.5]


def test_a_set_frame_is_seen_at_once_without_the_update_notice(
    subscribed_client,
):
    """set_user_frame then change_user_frame: the frame must exist before the config server's
    update notice arrives."""
    subscribed_client.set_frame(name='fixture', pose=POSE)

    assert 'fixture' in subscribed_client.frames
    assert subscribed_client.frames['fixture']['pose'] == POSE


def test_a_deleted_frame_is_gone_at_once(subscribed_client):
    subscribed_client._config.set_param('test_frames/fixture', {'pose': POSE})
    subscribed_client._update_frames()  # the frame existed before

    subscribed_client.delete_frame(name='fixture')

    assert 'fixture' not in subscribed_client.frames


def test_reloading_frames_never_empties_the_dict_a_reader_holds(
    subscribed_client,
):
    """The update notice reloads the frames on another thread: a reader must never see the
    frames half loaded (empty)."""
    subscribed_client.set_frame(name='fixture', pose=POSE)
    held = subscribed_client.frames
    seen_while_loading = []

    class Watched(dict):
        def items(self):
            seen_while_loading.append(len(held))
            return super().items()

    store = subscribed_client._config
    store.data['test_frames'] = Watched(store.data['test_frames'])

    subscribed_client._update_frames()

    assert seen_while_loading == [1]
    assert 'fixture' in subscribed_client.frames


FIXTURE1 = {
    'pose': [1.0, 2.0, 3.0, 0.1, 0.2, 0.3],
    'data': {'description': "vise"},
}


@pytest.fixture
def renaming_client(client):
    """A subscribed client on a config store holding fixture1 and other; the frame node
    answers an active frame change with the latched active frame update."""
    client._subscribed = True
    store = _FakeStore()
    store.data['test_frames'] = {
        'fixture1': copy.deepcopy(FIXTURE1),
        'other': {'pose': [0.0] * 6, 'data': {}},
    }
    client._config = MagicMock(wraps=store)
    client._store = store
    client._update_frames()
    client._change_frame_srv.reset_mock()

    def change(req):
        client._active_frame = req.name
        client._active_frame_updated = True

    client._change_frame_srv.side_effect = change
    return client


def stored(client):
    return client._store.data['test_frames']


def test_rename_frame_keeps_pose_and_data(renaming_client):
    client = renaming_client

    client.rename_frame('fixture1', 'fixtureA')

    assert stored(client) == {
        'fixtureA': FIXTURE1,
        'other': {'pose': [0.0] * 6, 'data': {}},
    }
    client._config.delete_param.assert_called_once_with('test_frames/fixture1')
    assert sorted(client.frames) == ['fixtureA', 'other']


def test_rename_active_frame_keeps_it_active(renaming_client):
    client = renaming_client
    client._active_frame = 'fixture1'

    client.rename_frame('fixture1', 'fixtureA')

    names = [c.args[0].name for c in client._change_frame_srv.call_args_list]
    assert names == ['fixtureA']
    assert client.active_frame == 'fixtureA'


def test_rename_inactive_frame_leaves_active_frame_alone(renaming_client):
    client = renaming_client
    client._active_frame = 'other'

    client.rename_frame('fixture1', 'fixtureA')

    client._change_frame_srv.assert_not_called()
    assert client.active_frame == 'other'


def test_rename_active_frame_unsubscribed_client(client):
    store = _FakeStore()
    store.data['test_frames'] = {'fixture1': {'pose': [0.0] * 6, 'data': {}}}
    client._config = store
    active = String("fixture1")
    rospy.wait_for_message = lambda *args, **kwargs: active
    client._change_frame_srv.reset_mock()
    client._change_frame_srv.side_effect = lambda req: setattr(
        active, 'data', req.name
    )

    client.rename_frame('fixture1', 'fixtureA')

    names = [c.args[0].name for c in client._change_frame_srv.call_args_list]
    assert names == ['fixtureA']
    assert list(store.data['test_frames']) == ['fixtureA']


def test_rename_to_existing_name_is_refused(renaming_client):
    with pytest.raises(ValueError):
        renaming_client.rename_frame('fixture1', 'other')
    renaming_client._config.set_param.assert_not_called()
    renaming_client._config.delete_param.assert_not_called()


def test_rename_missing_frame_is_refused(renaming_client):
    with pytest.raises(KeyError):
        renaming_client.rename_frame('nope', 'fixtureA')


def test_rename_active_frame_announces_new_name_before_activating(
    renaming_client,
):
    client = renaming_client
    client._active_frame = 'fixture1'
    events = []
    client.frames_changed.append(
        lambda: events.append(('frames', sorted(client.frames)))
    )
    change = client._change_frame_srv.side_effect

    def record_and_change(req):
        events.append(('active', req.name))
        change(req)

    client._change_frame_srv.side_effect = record_and_change

    client.rename_frame('fixture1', 'fixtureA')

    assert events == [
        ('frames', ['fixture1', 'fixtureA', 'other']),
        ('active', 'fixtureA'),
    ]


def test_rename_refused_write_keeps_the_original(renaming_client):
    client = renaming_client
    client._active_frame = 'fixture1'
    before = copy.deepcopy(stored(client))
    client._config.set_param.side_effect = lambda key, item: False

    with pytest.raises(FrameError):
        client.rename_frame('fixture1', 'fixtureA')

    assert stored(client) == before
    client._config.delete_param.assert_not_called()
    client._change_frame_srv.assert_not_called()
    assert client.active_frame == 'fixture1'


def test_rename_write_not_stored_as_sent_keeps_the_original(renaming_client):
    """The write is reported successful but the stored entry is not the frame sent."""
    client = renaming_client
    store = client._store
    client._config.set_param.side_effect = lambda key, item: store.set_param(
        key, {'pose': [0.0] * 6, 'data': {}}
    )

    with pytest.raises(FrameError):
        client.rename_frame('fixture1', 'fixtureA')

    assert stored(client)['fixture1'] == FIXTURE1
    # the entry under the new name is not the one written: it is left alone
    assert 'fixtureA' in stored(client)
    assert 'test_frames/fixture1' not in [
        c.args[0] for c in client._config.delete_param.call_args_list
    ]


def test_rename_activation_timeout_keeps_the_original(
    renaming_client, monkeypatch
):
    client = renaming_client
    client._active_frame = 'fixture1'
    monkeypatch.setattr(client, 'UPDATE_TIMEOUT_S', 0.05)
    monkeypatch.setattr(rospy, 'sleep', lambda _d: None)
    calls = []

    def no_update_for_new_name(req):
        calls.append(req.name)
        if req.name != 'fixtureA':
            client._active_frame = req.name
            client._active_frame_updated = True

    client._change_frame_srv.side_effect = no_update_for_new_name

    with pytest.raises(FrameError):
        client.rename_frame('fixture1', 'fixtureA')

    assert stored(client)['fixture1'] == FIXTURE1
    assert 'fixtureA' not in stored(client)
    assert client.active_frame == 'fixture1'


def test_rename_unrelated_active_update_is_not_a_confirmation(
    renaming_client, monkeypatch
):
    """An active frame update naming another frame (e.g. from another client) does not
    confirm the rename."""
    client = renaming_client
    client._active_frame = 'fixture1'
    monkeypatch.setattr(client, 'UPDATE_TIMEOUT_S', 0.05)
    monkeypatch.setattr(rospy, 'sleep', lambda _d: None)

    def unrelated_update(req):
        client._active_frame = 'other' if req.name == 'fixtureA' else req.name
        client._active_frame_updated = True

    client._change_frame_srv.side_effect = unrelated_update

    with pytest.raises(FrameError):
        client.rename_frame('fixture1', 'fixtureA')

    assert stored(client)['fixture1'] == FIXTURE1
    assert 'fixtureA' not in stored(client)


def test_rename_refused_activation_keeps_the_original(renaming_client):
    client = renaming_client
    client._active_frame = 'fixture1'
    change = client._change_frame_srv.side_effect

    def refuse_new_name(req):
        if req.name == 'fixtureA':
            return UpdateFrameResponse(success=False)
        change(req)

    client._change_frame_srv.side_effect = refuse_new_name

    with pytest.raises(FrameError):
        client.rename_frame('fixture1', 'fixtureA')

    assert stored(client)['fixture1'] == FIXTURE1
    assert 'fixtureA' not in stored(client)
    assert client.active_frame == 'fixture1'


def test_rename_delete_failure_keeps_the_original_and_its_activation(
    renaming_client,
):
    client = renaming_client
    client._active_frame = 'fixture1'
    store = client._store
    client._config.delete_param.side_effect = lambda key: (
        False if key.endswith('/fixture1') else store.delete_param(key)
    )

    with pytest.raises(FrameError):
        client.rename_frame('fixture1', 'fixtureA')

    assert stored(client)['fixture1'] == FIXTURE1
    assert 'fixtureA' not in stored(client)
    assert client.active_frame == 'fixture1'
    names = [c.args[0].name for c in client._change_frame_srv.call_args_list]
    assert names == ['fixtureA', 'fixture1']


def test_rename_keeps_an_original_changed_meanwhile(renaming_client):
    """Another client edits the original while it is copied: it is not deleted."""
    client = renaming_client
    client._active_frame = 'fixture1'
    store = client._store
    change = client._change_frame_srv.side_effect

    def edit_elsewhere(req):
        if req.name == 'fixtureA':
            store.data['test_frames']['fixture1'] = {
                'pose': [5.0] * 6,
                'data': {'description': "vise"},
            }
        change(req)

    client._change_frame_srv.side_effect = edit_elsewhere

    with pytest.raises(FrameError):
        client.rename_frame('fixture1', 'fixtureA')

    assert stored(client)['fixture1']['pose'] == [5.0] * 6
    assert 'fixtureA' not in stored(client)
    assert client.active_frame == 'fixture1'


def test_set_frame_reports_a_refused_write(subscribed_client):
    subscribed_client._config.set_param = lambda key, item: False

    assert subscribed_client.set_frame(name='fixture', pose=POSE) is False


def test_change_frame_waits_for_the_requested_name(client, monkeypatch):
    client._subscribed = True
    monkeypatch.setattr(client, 'UPDATE_TIMEOUT_S', 0.05)
    monkeypatch.setattr(rospy, 'sleep', lambda _d: None)

    def other_update(req):
        client._active_frame = 'other'
        client._active_frame_updated = True

    client._change_frame_srv.side_effect = other_update

    assert client.change_frame('fixtureA') is False


def test_restore_frames_writes_pose_and_data_exactly(renaming_client):
    client = renaming_client
    stored(client)['fixture1']['data']['model_type'] = "probe"
    client._update_frames()

    client.restore_frames(
        {
            'fixture1': {
                'pose': [9.0, 2.0, 3.0, 0.1, 0.2, 0.3],
                'data': {'description': "vise"},
            }
        }
    )

    assert stored(client)['fixture1'] == {
        'pose': [9.0, 2.0, 3.0, 0.1, 0.2, 0.3],
        'data': {'description': "vise"},
    }
    client._config.delete_param.assert_not_called()
    client._change_frame_srv.assert_not_called()


def test_restore_frames_skips_unchanged_frames(renaming_client):
    client = renaming_client

    client.restore_frames({'other': {'pose': [0.0] * 6, 'data': {}}})

    client._config.set_param.assert_not_called()


def test_restore_frames_removes_frames_that_did_not_exist(renaming_client):
    client = renaming_client

    client.restore_frames({'other': None, 'never_stored': None})

    client._config.delete_param.assert_called_once_with('test_frames/other')
    client._change_frame_srv.assert_not_called()


def test_restore_frames_deactivates_a_removed_active_frame(renaming_client):
    client = renaming_client
    client._active_frame = 'other'

    client.restore_frames({'other': None})

    names = [c.args[0].name for c in client._change_frame_srv.call_args_list]
    assert names == ['']


def test_restore_frames_undoes_a_rename_of_the_active_frame(renaming_client):
    client = renaming_client
    stored(client)['fixtureA'] = stored(client).pop('fixture1')
    client._update_frames()
    client._active_frame = 'fixtureA'
    events = []
    client.frames_changed.append(
        lambda: events.append(('frames', sorted(client.frames)))
    )
    change = client._change_frame_srv.side_effect

    def record_and_change(req):
        events.append(('active', req.name))
        change(req)

    client._change_frame_srv.side_effect = record_and_change

    client.restore_frames(
        {'fixture1': copy.deepcopy(FIXTURE1), 'fixtureA': None},
        active_frame='fixture1',
    )

    assert events == [
        ('frames', ['fixture1', 'fixtureA', 'other']),
        ('active', 'fixture1'),
    ]
    client._config.delete_param.assert_called_once_with('test_frames/fixtureA')
    assert client.active_frame == 'fixture1'
    assert sorted(stored(client)) == ['fixture1', 'other']


def test_restore_frames_refuses_a_frame_replaced_since(renaming_client):
    """Rename fixture1 to fixtureA, another client replaces fixtureA, then undo: the
    replacement is kept and fixture1 is not brought back."""
    client = renaming_client
    client._active_frame = 'fixture1'
    client.rename_frame('fixture1', 'fixtureA')
    after = {'fixture1': None, 'fixtureA': copy.deepcopy(FIXTURE1)}
    replacement = {'pose': [7.0] * 6, 'data': {}}
    client._store.set_param('test_frames/fixtureA', replacement)
    client._config.reset_mock()
    client._change_frame_srv.reset_mock()

    with pytest.raises(FrameConflictError):
        client.restore_frames(
            {'fixture1': copy.deepcopy(FIXTURE1), 'fixtureA': None},
            active_frame='fixture1',
            expected=after,
        )

    assert stored(client)['fixtureA'] == replacement
    assert 'fixture1' not in stored(client)
    client._config.set_param.assert_not_called()
    client._config.delete_param.assert_not_called()
    client._change_frame_srv.assert_not_called()


def test_restore_frames_refuses_a_frame_created_since(renaming_client):
    """Undo of a removal: a frame of the same name was created elsewhere since."""
    client = renaming_client
    created = {'pose': [7.0] * 6, 'data': {}}
    client._store.set_param('test_frames/fixture2', created)

    with pytest.raises(FrameConflictError):
        client.restore_frames(
            {'fixture2': copy.deepcopy(FIXTURE1)},
            expected={'fixture2': None},
        )

    assert stored(client)['fixture2'] == created


def test_restore_frames_expected_state_restores(renaming_client):
    client = renaming_client
    edited = {'pose': [9.0] * 6, 'data': {'description': "vise"}}
    client._store.set_param('test_frames/fixture1', edited)

    client.restore_frames(
        {'fixture1': copy.deepcopy(FIXTURE1)}, expected={'fixture1': edited}
    )

    assert stored(client)['fixture1'] == FIXTURE1


def test_restore_frames_reports_a_refused_write(renaming_client):
    client = renaming_client
    edited = {'pose': [9.0] * 6, 'data': {}}
    client._store.set_param('test_frames/fixture1', edited)
    client._config.set_param.side_effect = lambda key, item: False

    with pytest.raises(FrameError):
        client.restore_frames(
            {'fixture1': copy.deepcopy(FIXTURE1)},
            expected={'fixture1': edited},
        )

    assert stored(client)['fixture1'] == edited


def test_restore_frames_can_be_retried_after_a_partial_failure(
    renaming_client,
):
    """Undo of a rename restores fixture1 but cannot remove fixtureA; a second attempt
    accepts the frames already restored."""
    client = renaming_client
    client.rename_frame('fixture1', 'fixtureA')
    after = {'fixture1': None, 'fixtureA': copy.deepcopy(FIXTURE1)}
    before = {'fixture1': copy.deepcopy(FIXTURE1), 'fixtureA': None}
    store = client._store
    client._config.delete_param.side_effect = lambda key: False

    with pytest.raises(FrameError):
        client.restore_frames(before, expected=after)
    assert sorted(stored(client)) == ['fixture1', 'fixtureA', 'other']

    client._config.delete_param.side_effect = store.delete_param
    client.restore_frames(before, expected=after)

    assert sorted(stored(client)) == ['fixture1', 'other']


def test_change_frame_to_none_is_confirmed_by_the_empty_update(
    renaming_client, monkeypatch
):
    """Deactivating (name None) is confirmed by the frame node's '' update, without
    waiting for the timeout."""
    client = renaming_client
    client._active_frame = 'fixture1'
    monkeypatch.setattr(client, 'UPDATE_TIMEOUT_S', 0.05)
    monkeypatch.setattr(rospy, 'sleep', lambda _d: None)

    def node_change(req):
        client._active_frame = req.name or ''
        client._active_frame_updated = True

    client._change_frame_srv.side_effect = node_change

    assert client.change_frame(None) is True
    assert client.active_frame == ''
