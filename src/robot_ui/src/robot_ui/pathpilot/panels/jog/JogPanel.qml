import QtQuick
import QtQuick.Window
import pathpilot.core
import pathpilot.handlers

JogPanelBase {
  id: root
  title: qsTr("Jog")

  JogPanelControl {
    jogEnabled: Handlers.app.jogAllowed
    anchors.fill: parent
    anchors.margins: Sizes.doubleSpacing
  }
}
