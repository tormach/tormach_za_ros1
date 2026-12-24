"""Decide whether a key press belongs to the focused item or may jog."""

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication

TEXT_INPUT_CLASSES = ('QQuickTextInput', 'QQuickTextEdit')
# Items that use the arrow and page keys themselves
NAVIGATION_CLASSES = (
    'QQuickFlickable',
    'QQuickComboBox',
    'QQuickSpinBox',
    'QQuickSlider',
)
NAVIGATION_KEYS = (
    Qt.Key_Left,
    Qt.Key_Right,
    Qt.Key_Up,
    Qt.Key_Down,
    Qt.Key_PageUp,
    Qt.Key_PageDown,
)
COMMAND_MODIFIERS = Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier


def _focus_object():
    return QGuiApplication.focusObject()


def _focus_inherits_any(class_names):
    obj = _focus_object()
    return obj is not None and any(obj.inherits(name) for name in class_names)


def text_input_has_focus():
    """True when an editable text field or text area has the keyboard focus."""
    if not _focus_inherits_any(TEXT_INPUT_CLASSES):
        return False
    return not _focus_object().property('readOnly')


def key_belongs_to_focus(event):
    """True when the key must go to the focused item and never jog.

    Keys typed into a text field always go to the field; Ctrl/Alt/Meta
    combinations are commands.
    """
    if event.modifiers() & COMMAND_MODIFIERS:
        return True
    return text_input_has_focus()


def focus_uses_navigation_key(event):
    """True for an arrow or page key while a list, table, combo box, spin box
    or slider has the keyboard focus. Items that handle these keys in QML
    (e.g. the table views) say so with a usesNavigationKeys property."""
    if event.key() not in NAVIGATION_KEYS:
        return False
    if _focus_inherits_any(NAVIGATION_CLASSES):
        return True
    obj = _focus_object()
    return obj is not None and bool(obj.property('usesNavigationKeys'))


def application_is_active(state):
    """False once the UI has lost the keyboard: key releases no longer
    arrive, so a held jog key must stop."""
    return state == Qt.ApplicationActive
