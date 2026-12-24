import QtQuick
import pathpilot.controls
import pathpilot.robot.frame

PathPilotComboBox {
  id: root
  property QtObject frames: null // Frames type, prevent type conflict
  property string defaultFrameName: "world"
  property var frameModel: [defaultFrameName].concat(frames.frameNames)
  pinFirstItem: true

  readonly property QtObject _d: QtObject {
    id: d
    property bool remoteUpdate: false

    function activateFrame(name) {
      if (d.remoteUpdate) {
        return;
      }
      if (name == defaultFrameName) {
        name = "";
      }
      root.frames.activeFrame = name;
    }

    // Show the active frame without writing it back. If the frame is not listed yet
    // (its name arrives after the active frame update) the box shows the default
    // entry until the list follows; selecting that must not clear the active frame.
    function showActiveFrame() {
      var wasRemoteUpdate = d.remoteUpdate;
      d.remoteUpdate = true;
      root.selectByText(root.frames.activeFrame);
      d.remoteUpdate = wasRemoteUpdate;
    }
  }

  onFrameModelChanged: {
    d.remoteUpdate = true;
    root.model = root.frameModel;
    d.remoteUpdate = false;
  }

  onModelChanged: d.showActiveFrame()
  onCurrentIndexChanged: d.activateFrame(model[currentIndex])

  Connections {
    target: root.frames

    // ignoreUnknownSignals: true // might need to reactivate with Qt6
    function onActiveFrameChanged() {
      d.showActiveFrame();
    }
  }
}
