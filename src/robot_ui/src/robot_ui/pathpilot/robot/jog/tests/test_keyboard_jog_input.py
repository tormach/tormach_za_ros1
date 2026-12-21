import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QGuiApplication, QKeyEvent

from robot_ui.pathpilot.robot.jog import (
    CartesianJogKeyboardInput,
    JointJogKeyboardInput,
)
from robot_ui.pathpilot.robot.jog import keyboard_jog_focus


@pytest.fixture(scope="session")
def qapp_cls():
    return QGuiApplication


class FakeFocusItem:
    def __init__(self, class_name, read_only=False, properties=None):
        self._class_name = class_name
        self._properties = dict(properties or {}, readOnly=read_only)

    def inherits(self, class_name):
        return class_name == self._class_name

    def property(self, name):
        return self._properties.get(name)


@pytest.fixture
def focus(mocker):
    state = {'item': None}
    mocker.patch.object(
        keyboard_jog_focus, '_focus_object', lambda: state['item']
    )
    return state


def press(key, modifiers=Qt.NoModifier, auto_repeat=False):
    return QKeyEvent(QEvent.KeyPress, key, modifiers, '', auto_repeat)


def release(key, modifiers=Qt.NoModifier):
    return QKeyEvent(QEvent.KeyRelease, key, modifiers)


@pytest.fixture
def joint_input(qapp, focus):
    return JointJogKeyboardInput()


@pytest.fixture
def cartesian_input(qapp, focus):
    return CartesianJogKeyboardInput()


def test_joint_jog_key_jogs_when_enabled(joint_input):
    joint_input.enabled = True

    assert joint_input.handle_key_press_event(None, press(Qt.Key_0))
    assert joint_input.incrementPressed
    assert joint_input.handle_key_release_event(None, release(Qt.Key_0))
    assert not joint_input.incrementPressed


def test_joint_jog_key_is_refused_when_disabled(joint_input, qtbot):
    with qtbot.waitSignal(joint_input.jogKeyRefused, timeout=100):
        assert not joint_input.handle_key_press_event(None, press(Qt.Key_9))
    assert not joint_input.decrementPressed


def test_other_keys_are_not_refused_when_disabled(joint_input, qtbot):
    with qtbot.assertNotEmitted(joint_input.jogKeyRefused):
        assert not joint_input.handle_key_press_event(None, press(Qt.Key_A))
        assert not joint_input.handle_key_press_event(None, press(Qt.Key_7))


def test_auto_repeat_is_not_refused_again(joint_input, qtbot):
    with qtbot.assertNotEmitted(joint_input.jogKeyRefused):
        joint_input.handle_key_press_event(
            None, press(Qt.Key_0, auto_repeat=True)
        )


@pytest.mark.parametrize('class_name', ['QQuickTextInput', 'QQuickTextEdit'])
def test_keys_typed_into_a_text_field_never_jog(
    joint_input, focus, qtbot, class_name
):
    focus['item'] = FakeFocusItem(class_name)

    joint_input.enabled = True
    assert not joint_input.handle_key_press_event(None, press(Qt.Key_0))
    assert not joint_input.incrementPressed

    joint_input.enabled = False
    with qtbot.assertNotEmitted(joint_input.jogKeyRefused):
        assert not joint_input.handle_key_press_event(None, press(Qt.Key_0))


def test_read_only_text_field_does_not_block_jog(joint_input, focus):
    focus['item'] = FakeFocusItem('QQuickTextInput', read_only=True)
    joint_input.enabled = True

    assert joint_input.handle_key_press_event(None, press(Qt.Key_0))


def test_command_modifiers_never_jog(joint_input, qtbot):
    joint_input.enabled = True
    assert not joint_input.handle_key_press_event(
        None, press(Qt.Key_1, Qt.ControlModifier)
    )

    joint_input.enabled = False
    with qtbot.assertNotEmitted(joint_input.jogKeyRefused):
        joint_input.handle_key_press_event(
            None, press(Qt.Key_1, Qt.AltModifier)
        )


def test_disabling_stops_a_held_jog_key(joint_input):
    joint_input.enabled = True
    joint_input.handle_key_press_event(None, press(Qt.Key_0))

    joint_input.enabled = False

    assert not joint_input.incrementPressed


def test_cartesian_jog_key_jogs_when_enabled(cartesian_input):
    cartesian_input.enabled = True

    assert cartesian_input.handle_key_press_event(None, press(Qt.Key_Right))
    assert cartesian_input.xPlusPressed


def test_cartesian_jog_key_is_refused_when_disabled(cartesian_input, qtbot):
    with qtbot.waitSignal(cartesian_input.jogKeyRefused, timeout=100):
        assert not cartesian_input.handle_key_press_event(
            None, press(Qt.Key_BracketLeft)
        )


def test_cartesian_settings_keys_are_not_refused(cartesian_input, qtbot):
    with qtbot.assertNotEmitted(cartesian_input.jogKeyRefused):
        cartesian_input.handle_key_press_event(None, press(Qt.Key_C))


def test_cartesian_text_field_gets_the_key(cartesian_input, focus):
    focus['item'] = FakeFocusItem('QQuickTextInput')
    cartesian_input.enabled = True

    assert not cartesian_input.handle_key_press_event(None, press(Qt.Key_Left))
    assert not cartesian_input.xMinusPressed


def test_arrow_key_in_a_table_is_not_refused(cartesian_input, focus, qtbot):
    focus['item'] = FakeFocusItem('QQuickFlickable')

    with qtbot.assertNotEmitted(cartesian_input.jogKeyRefused):
        cartesian_input.handle_key_press_event(None, press(Qt.Key_Down))
    with qtbot.waitSignal(cartesian_input.jogKeyRefused, timeout=100):
        cartesian_input.handle_key_press_event(None, press(Qt.Key_Period))


# --- a focused control keeps its keys; a held jog key always stops ---

NAVIGATION_CLASSES = ['QQuickFlickable', 'QQuickSlider', 'QQuickComboBox']


@pytest.mark.parametrize('class_name', NAVIGATION_CLASSES)
@pytest.mark.parametrize('key', [Qt.Key_Down, Qt.Key_PageUp])
def test_navigation_key_in_a_focused_control_never_jogs(
    cartesian_input, focus, qtbot, class_name, key
):
    focus['item'] = FakeFocusItem(class_name)
    cartesian_input.enabled = True

    assert not cartesian_input.handle_key_press_event(None, press(key))
    assert not (cartesian_input.yMinusPressed or cartesian_input.zPlusPressed)


def test_arrow_key_in_a_focused_pathpilot_table_never_jogs(
    cartesian_input, focus
):
    # the table views are plain QML items that handle the arrow keys
    focus['item'] = FakeFocusItem(
        'QQuickRectangle', properties={'usesNavigationKeys': True}
    )
    cartesian_input.enabled = True

    assert not cartesian_input.handle_key_press_event(None, press(Qt.Key_Down))
    assert not cartesian_input.yMinusPressed


def test_arrow_key_jogs_while_another_item_has_the_focus(
    cartesian_input, focus
):
    focus['item'] = FakeFocusItem('QQuickRectangle')
    cartesian_input.enabled = True

    assert cartesian_input.handle_key_press_event(None, press(Qt.Key_Down))
    assert cartesian_input.yMinusPressed


def test_rotation_key_jogs_while_a_table_has_the_focus(cartesian_input, focus):
    focus['item'] = FakeFocusItem('QQuickFlickable')
    cartesian_input.enabled = True

    assert cartesian_input.handle_key_press_event(
        None, press(Qt.Key_BracketLeft)
    )
    assert cartesian_input.cMinusPressed


@pytest.mark.parametrize('class_name', ['QQuickTextInput', 'QQuickFlickable'])
def test_cartesian_jog_stops_when_released_after_focus_moved(
    cartesian_input, focus, class_name
):
    cartesian_input.enabled = True
    assert cartesian_input.handle_key_press_event(None, press(Qt.Key_Right))

    focus['item'] = FakeFocusItem(class_name)

    assert cartesian_input.handle_key_release_event(None, release(Qt.Key_Right))
    assert not cartesian_input.xPlusPressed


def test_joint_jog_stops_when_released_after_focus_moved(joint_input, focus):
    joint_input.enabled = True
    assert joint_input.handle_key_press_event(None, press(Qt.Key_9))

    focus['item'] = FakeFocusItem('QQuickTextInput')

    assert joint_input.handle_key_release_event(None, release(Qt.Key_9))
    assert not joint_input.decrementPressed


def test_disabling_stops_a_held_cartesian_jog_key(cartesian_input):
    cartesian_input.enabled = True
    cartesian_input.handle_key_press_event(None, press(Qt.Key_PageDown))

    cartesian_input.enabled = False

    assert not cartesian_input.zMinusPressed


@pytest.mark.parametrize(
    'state', [Qt.ApplicationInactive, Qt.ApplicationHidden]
)
def test_held_jog_key_stops_when_the_ui_loses_the_keyboard(
    joint_input, cartesian_input, state
):
    joint_input.enabled = True
    cartesian_input.enabled = True
    joint_input.handle_key_press_event(None, press(Qt.Key_0))
    cartesian_input.handle_key_press_event(None, press(Qt.Key_Left))

    # no release arrives once another window has the keyboard
    joint_input._on_application_state_changed(state)
    cartesian_input._on_application_state_changed(state)

    assert not joint_input.incrementPressed
    assert not cartesian_input.xMinusPressed


def test_held_jog_key_keeps_jogging_while_the_ui_is_active(cartesian_input):
    cartesian_input.enabled = True
    cartesian_input.handle_key_press_event(None, press(Qt.Key_Left))

    cartesian_input._on_application_state_changed(Qt.ApplicationActive)

    assert cartesian_input.xMinusPressed


def test_auto_repeat_release_of_other_keys_is_not_taken(
    joint_input, cartesian_input
):
    joint_input.enabled = True
    cartesian_input.enabled = True
    repeat = QKeyEvent(
        QEvent.KeyRelease, Qt.Key_Backspace, Qt.NoModifier, '', True
    )

    assert not joint_input.handle_key_release_event(None, repeat)
    assert not cartesian_input.handle_key_release_event(None, repeat)


class RecordingHandler:
    def __init__(self):
        self.pressed, self.released = [], []

    def handle_key_press_event(self, _obj, event):
        self.pressed.append(event.key())
        return False

    def handle_key_release_event(self, _obj, event):
        self.released.append(event.key())
        return False


def test_release_in_a_text_field_reaches_the_jog_handlers(qapp):
    from PySide6.QtCore import QObject

    from robot_ui.pathpilot.core.global_shortcuts import GlobalShortcuts

    shortcuts = GlobalShortcuts()
    handler = RecordingHandler()
    shortcuts.register_shortcut_handler(handler)
    field = QObject()
    field.setObjectName('textField')

    shortcuts.eventFilter(field, press(Qt.Key_Right))
    shortcuts.eventFilter(field, release(Qt.Key_Right))
    shortcuts.eventFilter(
        field,
        QKeyEvent(QEvent.KeyRelease, Qt.Key_A, Qt.NoModifier, '', True),
    )

    assert handler.pressed == []  # typing into the field never jogs
    assert handler.released == [Qt.Key_Right]
