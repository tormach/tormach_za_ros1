import pytest
import rospy
from std_msgs.msg import String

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
        self.data.setdefault(ns, {})[name] = value

    def delete_param(self, key):
        ns, name = key.split('/', 1)
        self.data.get(ns, {}).pop(name, None)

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
