import time

import rospy

import redis_store
from robot_frame_msgs.srv import UpdateFrame, UpdateFrameRequest
from std_msgs.msg import String


class FrameError(RuntimeError):
    """A frame change was refused or could not be confirmed."""


class FrameConflictError(FrameError):
    """A frame was changed elsewhere since the state a change was based on."""


class FrameClient:
    DEFAULT_SERVICE_TIMEOUT_S = 10.0
    UPDATE_TIMEOUT_S = 10.0
    WAIT_INTERVAL_S = 0.01

    def __init__(
        self, namespace, subscribe=False, timeout=DEFAULT_SERVICE_TIMEOUT_S
    ):
        self.frames_changed = []
        self.active_frame_changed = []
        self.active_frame_frame_changed = []
        self._namespace = namespace
        self._active_frame = ''
        self._active_frame_frame = ''
        self._frames = {}
        self._subscribed = subscribe
        self._active_frame_updated = False

        self._change_frame_srv = rospy.ServiceProxy(
            f'{namespace}/change', UpdateFrame
        )
        self._update_frame_srv = rospy.ServiceProxy(
            f'{namespace}/update', UpdateFrame
        )
        self._subs = []
        active_topic = f'{namespace}/active'
        active_frame_topic = f'{namespace}/active_frame'
        if subscribe:
            self._subs.append(
                rospy.Subscriber(
                    active_topic, String, self._on_active_update_received
                )
            )
            self._subs.append(
                rospy.Subscriber(
                    active_frame_topic,
                    String,
                    self._on_active_frame_update_received,
                )
            )
        else:
            message = rospy.wait_for_message(
                active_topic, String, timeout=timeout
            )
            self._active_frame = message.data
            message = rospy.wait_for_message(
                active_frame_topic,
                String,
                timeout=timeout,
            )
            self._active_frame_frame = message.data

        self._config = redis_store.ConfigClient(subscribe=subscribe)
        self._config.on_update_received.append(self._on_config_update_received)
        self._config.wait_for_service(timeout=timeout)
        if subscribe:
            self._update_frames()

    @property
    def active_frame(self):
        return self._active_frame

    @property
    def active_frame_frame(self):
        return self._active_frame_frame

    @property
    def frames(self):
        if self._subscribed:
            return self._frames

        data = self._config.get_param(self._namespace)
        frames = {}
        self._load_frame_data(frames, data)
        return frames

    def stop(self):
        for sub in self._subs:
            sub.unregister()
        self._config.stop()

    def change_frame(self, name):
        """Make name the active frame. Returns True when the frame node accepted it and, for a
        subscribed client, the active frame update naming it has arrived."""
        self._active_frame_updated = False
        response = self._change_frame_srv(
            UpdateFrameRequest(name=name, temporary=False)
        )
        if response is not None and not response.success:
            rospy.logerr(f'Active frame change to "{name}" was refused.')
            return False
        if not self._subscribed:
            return True
        # the frame node reports "no active frame" (name None) as ''
        expected = name or ''
        start_time = time.time()
        while not (
            self._active_frame_updated and self._active_frame == expected
        ):
            rospy.sleep(rospy.Duration.from_sec(self.WAIT_INTERVAL_S))
            current_time = time.time()
            runtime = current_time - start_time
            if runtime >= self.UPDATE_TIMEOUT_S:
                rospy.logerr('Did not receive active frame update.')
                return False
        return True

    def set_frame(self, name, pose, data=None, temporary=False):
        """Store a frame. Returns False when the config server refused the write."""
        if self._subscribed and name in self._frames:
            current = self._frames.get(name, {})
            old_data = current.get('data', {}).copy()
        else:
            old_data = {}
        if data is not None:
            old_data.update(data)
        data = old_data
        if not temporary:
            key = f'{self._namespace}/{name}'
            written = self._config.set_param(key, {'pose': pose, 'data': data})
            self._refresh_after_write()
            return bool(written)
        key = f'{self._namespace}_tmp/{name}'
        rospy.set_param(key, pose)
        return True

    def delete_frame(self, name, temporary=False):
        if not temporary:
            key = f'{self._namespace}/{name}'
            self._config.delete_param(key)
            self._refresh_after_write()
        else:
            key = f'{self._namespace}_tmp/{name}'
            rospy.delete_param(key)
        if self._active_frame == name:
            self._change_frame_srv(UpdateFrameRequest(name='', temporary=False))

    def rename_frame(self, old_name, new_name):
        """Rename a stored frame, keeping its pose and data. If it is the active frame it
        stays active under its new name.

        The original entry is removed only after the new entry is confirmed stored and, for
        the active frame, the new name is confirmed active. On any failure the original is
        kept, the changes made so far are undone as far as possible and FrameError is
        raised."""
        if new_name == old_name:
            return
        frames = self._stored_frames()
        if old_name not in frames:
            raise KeyError(f'Frame with name {old_name} does not exist.')
        if new_name in frames:
            raise ValueError(f'Frame with name {new_name} already exists.')
        original = frames[old_name]
        item = {
            'pose': list(original['pose']),
            'data': dict(original.get('data', {})),
        }
        was_active = self._current_active_frame() == old_name
        activated = False
        try:
            written = self._config.set_param(
                f'{self._namespace}/{new_name}', item
            )
            stored = self._stored_frames()
            if not written or stored.get(new_name) != item:
                raise FrameError(
                    f'Could not store frame {new_name}; {old_name} is unchanged.'
                )
            if was_active:
                activated = True
                if not self._activate_written_frame(new_name):
                    raise FrameError(
                        f'Could not make {new_name} the active frame; '
                        f'{old_name} is unchanged.'
                    )
            if self._stored_frames().get(old_name) != original:
                raise FrameError(
                    f'Frame {old_name} was changed during the rename; it is kept.'
                )
            # not delete_frame(): that would deactivate the frame
            if not self._config.delete_param(f'{self._namespace}/{old_name}'):
                raise FrameError(
                    f'Could not remove frame {old_name}; it is kept.'
                )
        except Exception:
            self._undo_rename(old_name, new_name, item, activated)
            raise
        finally:
            self._refresh_after_write()

    def _undo_rename(self, old_name, new_name, item, activated):
        """Best effort: put back the state before a failed rename."""
        try:
            if activated and self._current_active_frame() != old_name:
                self.change_frame(old_name)
            if self._stored_frames().get(new_name) == item:
                self._config.delete_param(f'{self._namespace}/{new_name}')
        except Exception as e:
            rospy.logerr(f'Could not undo the rename of {old_name}: {e}')

    def restore_frames(self, items, active_frame=None, expected=None):
        """Put stored frames back to an earlier state, e.g. to undo an edit.

        items maps frame names to their earlier {'pose': ..., 'data': ...} entry, or to None
        for a frame that did not exist; pose and data are written exactly as given. Frames
        not named in items are left alone. When active_frame is not None it is made the
        active frame ('' for none).

        expected, when given, maps the same names to the entries (or None) the frames must
        have now, e.g. right after the edit being undone. If a frame is neither as expected
        nor already restored, it was changed elsewhere since: nothing is written and
        FrameConflictError is raised. FrameError is raised when a write, delete or
        activation fails."""
        frames = self._stored_frames()
        if expected is not None:
            changed = sorted(
                name
                for name, item in items.items()
                if frames.get(name) not in (expected.get(name), item)
            )
            if changed:
                raise FrameConflictError(
                    f'Frame {", ".join(changed)} was changed since; not restored.'
                )
        try:
            for name, item in items.items():
                if item is None or item == frames.get(name):
                    continue
                if not self._config.set_param(
                    f'{self._namespace}/{name}',
                    {
                        'pose': list(item['pose']),
                        'data': dict(item.get('data', {})),
                    },
                ):
                    raise FrameError(f'Could not restore frame {name}.')
            if (
                active_frame is not None
                and active_frame != self._current_active_frame()
                and not self._activate_written_frame(active_frame)
            ):
                raise FrameError(f'Could not make {active_frame} active.')
            for name, item in items.items():
                if item is None and name in frames:
                    if not self._config.delete_param(
                        f'{self._namespace}/{name}'
                    ):
                        raise FrameError(f'Could not remove frame {name}.')
                    if name == self._current_active_frame():
                        self.change_frame('')
        finally:
            self._refresh_after_write()

    def update_frame(self, name, temporary=False):
        self._update_frame_srv(
            UpdateFrameRequest(name=name, temporary=temporary)
        )

    def clear_frames(self):
        self._config.delete_param(self._namespace)
        try:
            rospy.delete_param(f'{self._namespace}_tmp')
        except KeyError:
            pass

    def _refresh_after_write(self):
        """A subscribed client sees its own write at once: the update notice from the config
        server arrives later on another thread, and a program that sets a frame and then uses it
        must not find it missing."""
        if self._subscribed:
            self._update_frames()

    def _stored_frames(self):
        """The frames as the config server has them now, not as last notified."""
        frames = {}
        self._load_frame_data(frames, self._config.get_param(self._namespace))
        return frames

    def _activate_written_frame(self, name):
        if self._subscribed:
            # listeners must know the frame before it becomes active, or a frame
            # selector that cannot find it falls back to no frame
            self._update_frames()
            for f in self.frames_changed:
                f()
        if not self.change_frame(name):
            return False
        return self._current_active_frame() == name

    def _current_active_frame(self):
        if self._subscribed:
            return self._active_frame
        message = rospy.wait_for_message(
            f'{self._namespace}/active',
            String,
            timeout=self.DEFAULT_SERVICE_TIMEOUT_S,
        )
        return message.data

    def _update_frames(self):
        data = self._config.get_param(self._namespace)
        frames = {}
        self._load_frame_data(frames, data)
        # replace, not refill: a reader on another thread never sees a half-loaded dict
        self._frames = frames

    def _load_frame_data(self, frames, data):
        frames.clear()
        if data is None:
            return
        if not isinstance(data, dict):
            rospy.logerr(f"Cannot load frame data from {self._namespace}")
            return
        for name, item in data.items():
            try:
                pose = item['pose']
                if 'data' not in item:
                    item['data'] = {}
                item_data = item['data']
                if (
                    not isinstance(pose, list)
                    or len(pose) != 6
                    or not isinstance(item_data, dict)
                ):
                    raise KeyError()
            except (KeyError, TypeError):
                rospy.logwarn(f"Cannot unpack frame {name}, ignoring value.")
                continue
            frames[name] = item

    def _on_active_update_received(self, msg):
        self._active_frame = msg.data
        self._active_frame_updated = True
        for f in self.active_frame_changed:
            f(msg.data)

    def _on_active_frame_update_received(self, msg):
        self._active_frame_frame = msg.data
        for f in self.active_frame_frame_changed:
            f(self._active_frame_frame)

    def _on_config_update_received(self, key, _value):
        if key.startswith(self._namespace):
            self._update_frames()
            for f in self.frames_changed:
                f()
