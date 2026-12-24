import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import QtQml.Models
import Qt.labs.qmlmodels
import pathpilot.core
import pathpilot.controls
import pathpilot.robot
import pathpilot.robot.program
import pathpilot.models
import "."

PathPilotTableView {
  id: root
  property WaypointTableModel waypointsModel: null
  readonly property string currentUuid: d.uuidData ? d.uuidData : ""
  property string linearUnit: "m"
  property string angularUnit: "rad"
  // allow typing X..C / J1..J6 values into the cells
  property bool editable: false
  // [min, max] per joint in rad, used to validate joint waypoint values
  property var jointLimits: []
  model: sortFilterModel

  // a cell value was typed in: target is the waypoint's new target in waypoint units
  signal targetEdited(string uuid, string name, var target, bool pose, string frame, var armConfig, var revCount)
  // Undo key pressed in a cell that has no typing of its own to undo
  signal undoRequested
  font.pixelSize: Fonts.waypointTableView.size1

  readonly property QtObject _d: QtObject {
    id: d
    readonly property var uuidData: root.model.data(root.model.index(root.currentRow, 0), WaypointTableModel.UuidRole)
    readonly property real valueFieldWidth: 100
    readonly property real userFrameFieldWidth: 120
    readonly property real typeFieldWidth: 80
    readonly property real warningFieldWidth: 20

    readonly property bool selectedIsPose: root.currentRow == -1 || root.model.data(root.model.index(root.currentRow, 0), WaypointTableModel.TargetTypeRole) == WaypointTableModel.Pose

    function editTarget(model, value) {
      var target = model.target.slice();
      target[model.axis] = value;
      root.targetEdited(model.uuid, model.name, target, model.targetType == WaypointTableModel.Pose, model.frame, model.config, model.rev);
    }

    function jointLimit(model, index) {
      var limits = root.jointLimits[model.axis];
      if (model.targetType == WaypointTableModel.Pose || !limits) {
        return index == 0 ? -Number.MAX_VALUE : Number.MAX_VALUE;
      }
      return Units.fromRos(limits[index], Config.user.angularUnit);
    }

    // A focused text field takes the undo key for its own typing. Once a value is
    // committed the field has nothing left to undo: pass the key on to the program undo.
    function forwardUndo(field, event) {
      if (event.matches(StandardKey.Undo) && !field.canUndo) {
        event.accepted = true;
        field.focus = false;
        root.undoRequested();
      }
    }

    function nextCell(field, event, row, column) {
      event.accepted = true;
      if (!field.error) {
        root.focusCell(row, column + 1);
      }
    }
  }

  function selectWaypointByName(name) {
    var model = root.model;
    for (var i = 0; i < root.rowCount; ++i) {
      var data = model.data(model.index(i, 0), WaypointTableModel.NameRole);
      if (data == name) {
        root.selectRow(i);
        return true;
      }
    }
    return false;
  }

  SortFilterProxyModel {
    id: sortFilterModel
    source: root.waypointsModel
    fields: [WaypointTableModel.NameRole, WaypointTableModel.TargetTypeRole, WaypointTableModel.XRole, WaypointTableModel.YRole, WaypointTableModel.ZRole, WaypointTableModel.ARole, WaypointTableModel.BRole, WaypointTableModel.CRole, WaypointTableModel.ConfigRole, WaypointTableModel.RevCountRole, WaypointTableModel.FrameRole]
    columnWidthOverrides: {
      "type": d.typeFieldWidth,
      "x": d.valueFieldWidth,
      "y": d.valueFieldWidth,
      "z": d.valueFieldWidth,
      "a": d.valueFieldWidth,
      "b": d.valueFieldWidth,
      "c": d.valueFieldWidth,
      "arm_config": d.valueFieldWidth,
      "rev_count": d.valueFieldWidth,
      "frame": d.userFrameFieldWidth
    }
    headerTitles: {
      "name": qsTr("Name"),
      "targetType": qsTr("Type"),
      "frame": qsTr("User Frame"),
      "x": d.selectedIsPose ? qsTr("X") : qsTr("J1"),
      "y": d.selectedIsPose ? qsTr("Y") : qsTr("J2"),
      "z": d.selectedIsPose ? qsTr("Z") : qsTr("J3"),
      "a": d.selectedIsPose ? qsTr("A") : qsTr("J4"),
      "b": d.selectedIsPose ? qsTr("B") : qsTr("J5"),
      "c": d.selectedIsPose ? qsTr("C") : qsTr("J6"),
      "arm_config": qsTr("Config"),
      "rev_count": qsTr("RevCount")
    }
  }

  delegate: DelegateChooser {
    role: "type"

    DelegateChoice {
      roleValue: "linear_number"
      PathPilotTableViewDelegateBase {
        id: item
        table: root

        onClicked: {
          if (root.editable)
            cell.forceActiveFocus();
        }

        PathPilotDroField {
          id: cell
          anchors.fill: parent
          readOnly: !root.editable
          decimals: Config.data.dro.decimals[Config.user.linearUnit]
          font.pixelSize: Fonts.waypointTableView.size1
          color: error ? Colors.red1 : (model.modified ? Colors.green3 : item.textColor)
          background: Item {
          }

          Binding {
            target: cell
            property: "value"
            value: Units.fromTo(model.number, root.linearUnit, Config.user.linearUnit)
          }

          onValueUpdated: function (value) {
            d.editTarget(model, Units.fromTo(value, Config.user.linearUnit, root.linearUnit));
          }
          Keys.onReturnPressed: function (event) {
            d.nextCell(cell, event, row, column);
          }
          Keys.onEnterPressed: function (event) {
            d.nextCell(cell, event, row, column);
          }
          Keys.onTabPressed: function (event) {
            d.nextCell(cell, event, row, column);
          }
          Keys.onBacktabPressed: function (event) {
            event.accepted = true;
            root.focusPreviousCell(row, column);
          }
          Keys.onPressed: function (event) {
            d.forwardUndo(cell, event);
          }
        }
      }
    }

    DelegateChoice {
      roleValue: "angular_number"
      PathPilotTableViewDelegateBase {
        id: item
        table: root

        onClicked: {
          if (root.editable)
            cell.forceActiveFocus();
        }

        PathPilotDroField {
          id: cell
          anchors.fill: parent
          readOnly: !root.editable
          decimals: Config.data.dro.decimals[Config.user.angularUnit]
          from: d.jointLimit(model, 0)
          to: d.jointLimit(model, 1)
          font.pixelSize: Fonts.waypointTableView.size1
          color: error ? Colors.red1 : (model.modified ? Colors.green3 : item.textColor)
          background: Item {
          }

          Binding {
            target: cell
            property: "value"
            value: Units.fromTo(model.number, root.angularUnit, Config.user.angularUnit)
          }

          onValueUpdated: function (value) {
            d.editTarget(model, Units.fromTo(value, Config.user.angularUnit, root.angularUnit));
          }
          Keys.onReturnPressed: function (event) {
            d.nextCell(cell, event, row, column);
          }
          Keys.onEnterPressed: function (event) {
            d.nextCell(cell, event, row, column);
          }
          Keys.onTabPressed: function (event) {
            d.nextCell(cell, event, row, column);
          }
          Keys.onBacktabPressed: function (event) {
            event.accepted = true;
            root.focusPreviousCell(row, column);
          }
          Keys.onPressed: function (event) {
            d.forwardUndo(cell, event);
          }
        }
      }
    }

    DelegateChoice {
      roleValue: "targetType"
      PathPilotTableViewDelegateBase {
        id: item
        table: root

        Text {
          id: cell
          anchors.fill: parent
          text: (model.targetType == WaypointTableModel.Pose) ? qsTr("Pose") : qsTr("Joints")
          font.pixelSize: Fonts.waypointTableView.size1
          verticalAlignment: Text.AlignVCenter
          color: model.modified ? Colors.green3 : item.textColor
        }
      }
    }

    DelegateChoice {
      roleValue: "warning"
      PathPilotTableViewDelegateBase {
        id: item
        table: root

        WarningIndicator {
          id: warningIndicator
          anchors.centerIn: parent
          warnings: model.warning
        }
      }
    }

    DelegateChoice {
      PathPilotTableViewDelegateBase {
        id: item
        table: root

        Text {
          anchors.fill: parent
          anchors.leftMargin: Sizes.singleMargin
          anchors.rightMargin: Sizes.singleMargin
          font: root.font
          verticalAlignment: Text.AlignVCenter
          text: model.display ?? ""
          elide: Text.ElideRight
          color: item.textColor
        }
      }
    }
  }
}
