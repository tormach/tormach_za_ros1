import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import pathpilot.core
import pathpilot.controls

PathPilotPopup {
  id: root
  property string message: ""
  signal accepted
  onOpened: cancelButton.forceActiveFocus()

  ColumnLayout {
    spacing: 20
    RowLayout {
      Icon {
        icon: Icons.popup.warning
      }
      PathPilotLabel {
        Layout.maximumWidth: 600
        text: root.message
        wrapMode: Text.Wrap
        font.family: Fonts.font2
        font.pixelSize: Fonts.filePanel.size1
        font.bold: true
      }
    }

    RowLayout {
      HorizontalFiller {
      }
      PathPilotIconButton {
        id: cancelButton
        text: qsTr("Cancel")
        onClicked: root.close()
      }
      PathPilotIconButton {
        labelColor: Colors.red1
        text: qsTr("Apply")
        onClicked: {
          root.close();
          root.accepted();
        }
      }
    }
  }
}
