import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import pathpilot.core
import pathpilot.controls

PathPilotPopup {
  id: root
  property alias text: textInput.text
  // preselect only the base name (without extension) so typing keeps the extension
  property bool selectBaseName: false
  property string title: ""

  signal accepted(string name)

  onOpened: textInput.forceActiveFocus()

  PathPilotLabel {
    visible: root.title !== ""
    text: root.title
    font.family: Fonts.font2
    font.pixelSize: Fonts.filePanel.size1
    font.bold: true
  }

  RowLayout {
    PathPilotLabel {
      font.family: Fonts.font2
      font.pixelSize: Fonts.filePanel.size1
      font.bold: true
      text: qsTr("Name:")
    }
    PathPilotTextField {
      id: textInput
      Layout.fillWidth: true
      implicitWidth: 300

      Keys.onReturnPressed: okButton.forceActiveFocus()
      Keys.onEnterPressed: okButton.forceActiveFocus()

      onActiveFocusChanged: {
        if (activeFocus && root.selectBaseName) {
          // after the text field's own select all
          Qt.callLater(textInput.selectBaseName);
        }
      }

      function selectBaseName() {
        var extensionStart = textInput.text.lastIndexOf(".");
        if (extensionStart > 0) {
          textInput.select(0, extensionStart);
        }
      }
    }
  }

  RowLayout {
    HorizontalFiller {
    }

    PathPilotButton {
      id: cancelButton
      text: qsTr("Cancel")
      onClicked: root.close()
    }

    PathPilotIconButton {
      id: okButton
      enabled: root.text !== ""
      text: qsTr("OK")
      icon_: Icons.filepanel.rename
      onClicked: {
        root.close();
        root.accepted(textInput.text);
      }
    }
  }
}
