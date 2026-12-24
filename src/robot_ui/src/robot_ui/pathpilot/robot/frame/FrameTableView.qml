import QtQuick
import QtQuick.Controls
import pathpilot.core
import pathpilot.controls
import pathpilot.robot
import pathpilot.robot.frame
import pathpilot.models
import Qt.labs.qmlmodels

PathPilotTableView {
  id: root
  property QtObject frames: null // Frames type, prevent type conflict
  property bool modelTypeVisible: false

  signal updateFrameModelTypeRequested(string name, var pose, string modelType)
  // Undo key pressed in a cell that has no typing of its own to undo
  signal undoRequested
  model: sortFilterModel
  font.pixelSize: Fonts.frameTableView.size1
  fillColumn: 1

  readonly property QtObject _d: QtObject {
    id: d
    readonly property real valueFieldWidth: 90
    readonly property real nameFieldWidth: 150
    readonly property real modelTypeFieldWidth: 100

    function isActive(name) {
      return root.frames !== null && name === root.frames.activeFrame;
    }

    function renameFrame(oldName, newName) {
      frames.renameFrame(oldName, newName);
    }

    function setFrameAxis(name, axisIndex, value) {
      frames.setFrameAxis(name, axisIndex, value);
    }

    function setFrameDescription(name, pose, description) {
      frames.setFrame(name, pose, {
          "description": description
        });
    }

    function updateFrameModelType(name, pose, modelType) {
      root.updateFrameModelTypeRequested(name, pose, modelType);
    }

    // A focused text field takes the undo key for its own typing. Once a value is
    // committed the field has nothing left to undo: pass the key on to the frames undo.
    function forwardUndo(field, event) {
      if (event.matches(StandardKey.Undo) && !field.canUndo) {
        event.accepted = true;
        field.focus = false;
        root.undoRequested();
      }
    }
  }

  SortFilterProxyModel {
    id: sortFilterModel
    source: framesModel

    fields: {
      var data = [FrameTableModel.NameRole, FrameTableModel.DescriptionRole, FrameTableModel.XRole, FrameTableModel.YRole, FrameTableModel.ZRole, FrameTableModel.ARole, FrameTableModel.BRole, FrameTableModel.CRole];
      if (root.modelTypeVisible) {
        data.splice(2, 0, FrameTableModel.ModelTypeRole);
      }
      return data;
    }
    columnWidthOverrides: {
      "name": d.nameFieldWidth,
      "x": d.valueFieldWidth,
      "y": d.valueFieldWidth,
      "z": d.valueFieldWidth,
      "a": d.valueFieldWidth,
      "b": d.valueFieldWidth,
      "c": d.valueFieldWidth,
      "modelType": d.modelTypeFieldWidth
    }
    headerTitles: {
      "name": qsTr("Name"),
      "description": qsTr("Description"),
      "modelType": qsTr("Tool Model")
    }
  }

  FrameTableModel {
    id: framesModel
    frames: root.frames
  }

  delegate: DelegateChooser {
    role: "type"

    DelegateChoice {
      roleValue: "linear_number"
      PathPilotTableViewDelegateBase {
        id: item
        table: root
        highlighted: d.isActive(model.name)
        onClicked: droField.forceActiveFocus()

        PathPilotDroField {
          id: droField
          anchors.fill: parent

          Binding {
            target: droField
            property: "value"
            value: Units.fromRos(Number(model.number), Config.user.linearUnit)
          }
          decimals: Config.data.dro.decimals[Config.user.linearUnit]
          color: error ? Colors.red1 : item.textColor
          background: Item {
          }

          onValueUpdated: function (value) {
            d.setFrameAxis(model.name, model.axis, Units.toRos(value, Config.user.linearUnit));
          }
          Keys.onReturnPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onEnterPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onTabPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onBacktabPressed: function (event) {
            event.accepted = true;
            root.focusPreviousCell(row, column);
          }
          Keys.onPressed: function (event) {
            d.forwardUndo(droField, event);
          }
        }
      }
    }

    DelegateChoice {
      roleValue: "angular_number"
      PathPilotTableViewDelegateBase {
        id: item
        table: root
        highlighted: d.isActive(model.name)
        onClicked: droField.forceActiveFocus()

        PathPilotDroField {
          id: droField
          anchors.fill: parent

          Binding {
            target: droField
            property: "value"
            value: Units.fromRos(Number(model.number), Config.user.angularUnit)
          }
          decimals: Config.data.dro.decimals[Config.user.angularUnit]
          color: error ? Colors.red1 : item.textColor
          background: Item {
          }

          onValueUpdated: function (value) {
            d.setFrameAxis(model.name, model.axis, Units.toRos(value, Config.user.angularUnit));
          }
          Keys.onReturnPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onEnterPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onTabPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onBacktabPressed: function (event) {
            event.accepted = true;
            root.focusPreviousCell(row, column);
          }
          Keys.onPressed: function (event) {
            d.forwardUndo(droField, event);
          }
        }
      }
    }

    DelegateChoice {
      roleValue: "description"
      PathPilotTableViewDelegateBase {
        id: item
        table: root
        highlighted: d.isActive(model.name)
        onClicked: textField.forceActiveFocus()

        PathPilotTextField {
          id: textField
          anchors.fill: parent
          text: model.display
          font: root.font
          horizontalAlignment: Text.AlignLeft
          color: item.textColor
          background: Item {
          }

          onEditingFinished: {
            if (text !== model.display) {
              d.setFrameDescription(model.name, model.pose, text);
            }
          }
          Keys.onReturnPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onEnterPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onTabPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onBacktabPressed: function (event) {
            event.accepted = true;
            root.focusPreviousCell(row, column);
          }
          Keys.onPressed: function (event) {
            d.forwardUndo(textField, event);
          }
        }
      }
    }

    DelegateChoice {
      roleValue: "name"
      PathPilotTableViewDelegateBase {
        id: item
        table: root
        highlighted: d.isActive(model.name)
        onClicked: textField.forceActiveFocus()

        PathPilotTextField {
          id: textField
          anchors.fill: parent
          font: root.font
          horizontalAlignment: Text.AlignLeft
          // While not editing, the field scrolls to the end of a long name and
          // hides its start; show an elided copy that keeps the start instead.
          color: activeFocus ? (error ? Colors.red1 : item.textColor) : "transparent"
          background: Item {
          }

          Binding {
            target: textField
            property: "text"
            value: model.display
          }

          Text {
            id: nameLabel
            anchors.fill: parent
            anchors.leftMargin: textField.leftPadding
            anchors.rightMargin: textField.rightPadding
            visible: !textField.activeFocus
            text: model.display
            font: root.font
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
            color: textField.error ? Colors.red1 : item.textColor

            HoverHandler {
              id: nameHover
            }

            ToolTip.toolTip.scale: Sizes.scale
            ToolTip.delay: 500
            ToolTip.visible: nameHover.hovered && nameLabel.truncated
            ToolTip.text: model.display
          }

          NameValidator {
            id: frameNameValidator
            names: frames.frameNames
            ignoredName: model.display
          }

          validator: FrameNameValidator {
          }

          function validate() {
            error = !frameNameValidator.validate(text, 0);
          }

          onTextEdited: {
            text = text.replace(/\s/g, '_');
            validate();
          }

          onEditingFinished: {
            if (error) {
              text = model.display;
              return;
            }
            if (text == model.display) {
              return;
            }
            d.renameFrame(model.display, text);
          }
          Keys.onReturnPressed: function (event) {
            event.accepted = true;
            if (!error)
              root.focusCell(row, column + 1);
          }
          Keys.onEnterPressed: function (event) {
            event.accepted = true;
            if (!error)
              root.focusCell(row, column + 1);
          }
          Keys.onTabPressed: function (event) {
            event.accepted = true;
            root.focusCell(row, column + 1);
          }
          Keys.onBacktabPressed: function (event) {
            event.accepted = true;
            root.focusPreviousCell(row, column);
          }
          Keys.onPressed: function (event) {
            d.forwardUndo(textField, event);
          }
        }
      }
    }

    DelegateChoice {
      roleValue: "modelType"
      PathPilotTableViewDelegateBase {
        id: item
        table: root
        highlighted: d.isActive(model.name)
        onClicked: d.updateFrameModelType(model.name, model.pose, model.modelType)

        Text {
          id: textField
          anchors.fill: parent
          text: model.display
          font: root.font
          verticalAlignment: Text.AlignVCenter
          elide: Text.ElideRight
          color: item.textColor
        }
      }
    }

    DelegateChoice {
      PathPilotTableViewDelegateBase {
        id: item
        table: root
        highlighted: d.isActive(model.name)

        Text {
          anchors.fill: parent
          anchors.leftMargin: Sizes.singleMargin
          anchors.rightMargin: Sizes.singleMargin
          font: root.font
          verticalAlignment: Text.AlignVCenter
          text: model.display
          elide: Text.ElideRight
          color: item.textColor
        }
      }
    }
  }
}
