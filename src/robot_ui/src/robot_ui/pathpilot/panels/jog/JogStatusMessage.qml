import QtQuick
import QtQuick.Layouts
import pathpilot.core
import pathpilot.controls
import pathpilot.robot.jog

// Why the last jog was refused or stopped early, e.g. near a singularity.
// Keeps its height when empty so the jog buttons do not move.
PathPilotLabel {
  id: root
  Layout.fillWidth: true
  Layout.preferredWidth: 0
  Layout.minimumHeight: 2 * fontMetrics.lineSpacing + 2
  Layout.preferredHeight: 2 * fontMetrics.lineSpacing + 2
  horizontalAlignment: Text.AlignLeft
  verticalAlignment: Text.AlignTop
  wrapMode: Text.WordWrap
  elide: Text.ElideRight
  maximumLineCount: 2
  color: Colors.orange1
  font.pixelSize: Fonts.jogPanel.size1
  text: jogStatus.jogMessage

  FontMetrics {
    id: fontMetrics
    font: root.font
  }

  JogControlStatus {
    id: jogStatus
  }
}
