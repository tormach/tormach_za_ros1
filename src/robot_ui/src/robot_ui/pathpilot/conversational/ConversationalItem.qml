import QtQuick
import pathpilot.core
import pathpilot.controls

Item {
  id: root
  property bool focused: false
  property Item popupSpace: null
  // marks the root of a conversational form, see ConversationalButtons.inputValid
  readonly property bool conversationalForm: true

  signal forceFocus
  signal releaseFocus

  Rectangle {
    anchors.fill: parent
    color: Colors.white3

    PathPilotBackgroundImage {
      anchors.fill: parent
      anchors.margins: Sizes.thinBorder
    }
  }
}
