import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import pathpilot.core
import pathpilot.controls

PathPilotPopup {
  id: root
  property var names: []
  property string frameKind: "user" // "user" or "tool"

  signal accepted

  onOpened: cancelButton.forceActiveFocus()

  RowLayout {
    Icon {
      id: image
      icon: Icons.popup.warning
    }

    PathPilotLabel {
      text: {
        var maxListed = 5;
        var quoted = root.names.slice(0, maxListed).map(function (name) {
            return "'" + name + "'";
          }).join(", ");
        if (root.names.length > maxListed) {
          quoted += " " + qsTr("and %1 more").arg(root.names.length - maxListed);
        }
        if (root.frameKind == "tool") {
          return root.names.length > 1 ? qsTr("Remove %1 tool frames %2?").arg(root.names.length).arg(quoted) : qsTr("Remove tool frame %1?").arg(quoted);
        }
        return root.names.length > 1 ? qsTr("Remove %1 user frames %2?").arg(root.names.length).arg(quoted) : qsTr("Remove user frame %1?").arg(quoted);
      }
      wrapMode: Text.Wrap
      Layout.maximumWidth: 600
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
      id: okButton
      labelColor: Colors.red1
      text: qsTr("OK")
      icon_: Icons.filepanel.delete_
      onClicked: {
        root.close();
        root.accepted();
      }
    }
  }
}
