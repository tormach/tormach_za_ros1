import QtQuick
import QtQuick.Layouts
import pathpilot.core
import pathpilot.controls
import pathpilot.handlers
import pathpilot.robot.preview

Rectangle {
  id: root
  property int mode: PreviewMode.Interactive
  // show why the loaded program has no (or a partial) toolpath preview
  property bool showProgramNotice: false
  color: Colors.black1
  readonly property QtObject _d: QtObject {
    id: d
    function updateMode() {
      if (!Handlers.preview) {
        return;
      }
      switch (root.mode) {
      case PreviewMode.Interactive:
        Handlers.preview.interactiveMode();
        break;
      case PreviewMode.View:
        Handlers.preview.viewMode();
        break;
      }
    }
  }

  // The embedded RViz window covers anything drawn over the 3D view, so the
  // notice gets a strip at its top and the 3D view fills the rest.
  Loader {
    id: noticeLoader
    anchors.left: parent.left
    anchors.right: parent.right
    anchors.top: parent.top
    active: root.showProgramNotice
    visible: (item?.message ?? "") !== ""
    height: visible ? item.implicitHeight : 0
    sourceComponent: Rectangle {
      // only the reasons for a missing or partial path (the lines the preview node
      // starts with "Preview not available", "Preview stops" or "Planning failed")
      readonly property string message: previewNotice.message.split("\n").filter(line => line.startsWith("Preview ") || line.startsWith("Planning failed")).join("\n")
      implicitHeight: noticeLabel.implicitHeight + 2 * Sizes.singleMargin
      color: Colors.gray2

      PreviewNotice {
        id: previewNotice
      }

      PathPilotLabel {
        id: noticeLabel
        anchors.fill: parent
        anchors.margins: Sizes.singleMargin
        text: parent.message
        color: Colors.yellow1
        horizontalAlignment: Text.AlignLeft
        wrapMode: Text.WordWrap
      }
    }
  }

  Item {
    id: viewArea
    anchors.left: parent.left
    anchors.right: parent.right
    anchors.bottom: parent.bottom
    anchors.top: noticeLoader.bottom
  }

  ColumnLayout {
    anchors.centerIn: viewArea
    Layout.preferredWidth: 300
    spacing: Sizes.doubleSpacing

    PathPilotLabel {
      Layout.alignment: Qt.AlignHCenter
      visible: !Handlers.preview.windowCaptured
      text: Handlers.preview.previewEnabled ? qsTr("Robot Preview loading...") : qsTr("Robot Preview disabled")
    }
  }

  onVisibleChanged: {
    if (visible) {
      d.updateMode();
    }
  }
  onModeChanged: d.updateMode()

  GlobalPositionController {
    id: positionController
    source: viewArea
    target: Handlers.preview ? Handlers.preview.globalPositionObject : null
    active: root.visible
  }

  RvizPreviewVisualizationControls {
    id: rvizcontrols
    visible: root.visible && Handlers.preview.previewEnabled && positionController.active
    x: root.Window.window.x + Handlers.preview.globalPositionObject.target.x + Handlers.preview.globalPositionObject.target.width - rvizcontrols.width - Sizes.singleMargin
    y: root.Window.window.y + Handlers.preview.globalPositionObject.target.y + Sizes.singleMargin
    onVisibleChanged: {
      if (visible)
        root.Window.window.requestActivate();
    }
  }
}
