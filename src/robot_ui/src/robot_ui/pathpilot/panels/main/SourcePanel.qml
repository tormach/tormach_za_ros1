import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import pathpilot.core
import pathpilot.controls
import pathpilot.robot.program
import pathpilot.handlers

Item {
  id: root
  property bool folded: true
  property bool recentFilesVisible: false
  property bool mdiVisible: false
  Layout.preferredWidth: folded ? 300 : 600

  readonly property QtObject _d: QtObject {
    id: d
    property int runLine: 0 // last line reported while the program was running
    property int stoppedLine: 0 // line the program stopped on, 0 while running or freshly loaded
  }

  ColumnLayout {
    anchors.fill: parent

    PathPilotComboBox {
      id: recentFilesComboBox
      Layout.fillWidth: true
      visible: root.recentFilesVisible
      enabled: Handlers.program.loadProgramAllowed
      model: Handlers.program.info.recentFiles
      displayText: Handlers.program.programLoaded ? (Handlers.conversational.programUnsaved ? qsTr("*unsaved program*") : Handlers.program.info.name) : ""

      onActivated: function (index) {
        var loadProgram = function () {
          Handlers.program.loadProgram(Handlers.program.info.recentPaths[index]);
        };
        if (Handlers.program.programLoaded) {
          Handlers.conversational.commitChanges(loadProgram, qsTr("loading program"));
        } else {
          loadProgram();
        }
      }

      Connections {
        target: Handlers.conversational
        function onProgramUnsavedChanged() {
          if (Handlers.conversational.programUnsaved) {
            // temporary unsaved program has been loaded
            deselectDelayTimer.start();
          }
        }
      }

      Connections {
        target: Handlers.program
        function onProgramLoadedChanged() {
          if (!Handlers.program.programLoaded) {
            // delay unloading since call might come while "onActivated" is running
            deselectDelayTimer.start();
          }
        }
      }

      Timer {
        id: deselectDelayTimer
        interval: 10
        repeat: false
        onTriggered: {
          recentFilesComboBox.currentIndex = -1;
        }
      }
    }

    ProgramCodeListView {
      id: programView
      Layout.fillWidth: true
      Layout.fillHeight: true
      stoppedRow: d.stoppedLine - 1

      model: ProgramCodeListModel {
        id: programCodeModel
        program: Handlers.program.program
      }

      Connections {
        target: Handlers.program.info.positionSync
        function onLineNumberChanged() {
          var line = Handlers.program.info.positionSync.lineNumber;
          programView.selectLine(line);
          if (line <= 0) {
            // program loaded, reloaded or unloaded
            d.runLine = 0;
            d.stoppedLine = 0;
          } else if (Handlers.program.programRunning) {
            d.runLine = line;
            d.stoppedLine = 0;
          } else if (d.stoppedLine > 0) {
            d.stoppedLine = line; // late position update after the stop
          }
        }
      }

      Connections {
        target: Handlers.program
        function onProgramRunningChanged() {
          // Stop, runtime error or end of program: the next Cycle Start runs from the top,
          // so do not leave the last line looking like a resume point.
          if (!Handlers.program.programRunning && d.runLine > 0) {
            d.stoppedLine = d.runLine;
            d.runLine = 0;
          }
        }
      }

      Text {
        id: emptyLabel
        text: qsTr("No program loaded")
        anchors.centerIn: parent
        visible: !Handlers.program.programLoaded
        font.family: Fonts.font2
        font.pixelSize: Fonts.programTreeView.size1
        color: Colors.black1
      }
    }

    Rectangle {
      Layout.fillWidth: true
      implicitHeight: stoppedLabel.implicitHeight + 2 * Sizes.singleMargin
      visible: d.stoppedLine > 0 && Handlers.program.programLoaded
      color: Colors.gray4

      Text {
        id: stoppedLabel
        anchors.fill: parent
        anchors.margins: Sizes.singleMargin
        text: (Handlers.program.programError ? qsTr("Error at line %1.") : qsTr("Stopped at line %1.")).arg(d.stoppedLine) + " " + qsTr("Cycle Start runs the program from the top.")
        wrapMode: Text.WordWrap
        verticalAlignment: Text.AlignVCenter
        font.family: Fonts.font2
        font.pixelSize: Fonts.programTreeView.size1
        color: Colors.black1
      }
    }

    RowLayout {
      id: mdiRow
      visible: root.mdiVisible

      MdiInputField {
        Layout.fillWidth: true
        implicitHeight: foldButton.height
      }

      FoldUnfoldButton {
        id: foldButton
        checked: true
        onClicked: {
          root.folded = !root.folded;
          checked = !root.folded;
        }
      }
    }
  }
}
