import os

import pytest
from PySide6.QtCore import QMetaObject, QObject, QUrl, Q_RETURN_ARG
from PySide6.QtQml import QQmlComponent

# A conversational form with the kinds of inputs the forms use: a plain field,
# a field in a view's delegate, a hidden field, a disabled field and a read-only field.
FORM = b'''import QtQuick
import QtQuick.Window
import pathpilot.controls
import pathpilot.conversational

Window {
  id: window
  width: 800
  height: 600
  visible: true
  property bool addEnabled: buttons.addButton.enabled
  property string delegateText: "1"

  function delegateError() {
    return list.itemAtIndex(0).error;
  }

  ConversationalItem {
    anchors.fill: parent

    QtObject {
      id: d
      property bool editBlockMode: false
    }

    Column {
      PathPilotTextField {
        objectName: "plainField"
        validator: IntValidator {
          bottom: 0
        }
        text: "1"
      }

      ListView {
        id: list
        width: 200
        height: 100
        model: 1
        delegate: PathPilotTextField {
          validator: IntValidator {
            bottom: 0
          }
          text: window.delegateText
        }
      }

      PathPilotTextField {
        objectName: "hiddenField"
        visible: false
        error: true
      }

      PathPilotTextField {
        objectName: "disabledField"
        enabled: false
        error: true
      }

      PathPilotTextField {
        objectName: "readOnlyField"
        readOnly: true
        error: true
      }

      ConversationalButtons {
        id: buttons
      }
    }
  }
}'''


@pytest.fixture
def form(qml_engine, qtbot):
    component = QQmlComponent(qml_engine)
    component.setData(
        FORM,
        QUrl.fromLocalFile(os.path.join(os.path.dirname(__file__), 'f.qml')),
    )
    window = component.create()
    assert window is not None, [e.toString() for e in component.errors()]
    qtbot.waitExposed(window)
    yield window
    window.deleteLater()
    qtbot.wait(1)


def item(form, name):
    found = form.findChild(QObject, name)
    assert found is not None, name
    return found


def delegate_error(form):
    return QMetaObject.invokeMethod(
        form, 'delegateError', Q_RETURN_ARG('QVariant')
    )


def add_enabled(form):
    return form.property('addEnabled')


def test_add_is_enabled_when_only_hidden_disabled_or_read_only_fields_are_invalid(
    form,
):
    assert add_enabled(form) is True


def test_invalid_plain_field_blocks_add_until_corrected(form, qtbot):
    field = item(form, 'plainField')

    field.setProperty('text', '-5')  # red: outside the validator's range
    qtbot.wait(1)
    assert field.property('error') is True
    assert add_enabled(form) is False

    field.setProperty('text', '5')
    qtbot.wait(1)
    assert add_enabled(form) is True


def test_invalid_field_in_a_view_delegate_blocks_add_until_corrected(
    form, qtbot
):
    form.setProperty('delegateText', '-5')  # red: outside the validator's range
    qtbot.wait(1)
    assert delegate_error(form) is True
    assert add_enabled(form) is False

    form.setProperty('delegateText', '5')
    qtbot.wait(1)
    assert add_enabled(form) is True


def test_hidden_invalid_field_blocks_add_once_shown(form, qtbot):
    item(form, 'hiddenField').setProperty('visible', True)
    qtbot.wait(1)

    assert add_enabled(form) is False


def test_disabled_invalid_field_blocks_add_once_enabled(form, qtbot):
    item(form, 'disabledField').setProperty('enabled', True)
    qtbot.wait(1)

    assert add_enabled(form) is False
