import QtQuick
import QtQuick.Layouts
import pathpilot.controls

GridLayout {
  id: root
  property bool editBlockMode: false
  property var blockData: {
    "valid": false
  }
  property bool addUpdateEnabled: true
  property int minimumLevel: 1
  // false while any visible, enabled input of the surrounding form shows an error (red)
  readonly property bool inputValid: !root.hasInvalidInput(root.findForm())

  property alias addButton: addButton
  property alias finishEditingButton: finishEditingButton
  property alias cancelButton: cancelButton

  property alias addButtonTooltipId: addButtonTooltip.itemId
  property alias finishEditingButtonTooltipId: addButtonTooltip.itemId
  property alias cancelButtonTooltipId: addButtonTooltip.itemId

  function findForm() {
    for (var item = root.parent; item; item = item.parent) {
      if (item.conversationalForm === true) {
        return item;
      }
    }
    return root.parent;
  }

  // Walks the visible, enabled items of the form, including the delegates a view has
  // created. Read-only items are no inputs. Inputs this cannot see (in popups, or in view
  // delegates that are not created) must be covered by the form's addUpdateEnabled.
  function hasInvalidInput(item) {
    // skip the buttons themselves, their enabled state depends on this result
    if (!item || item === root || !item.visible || !item.enabled || item.readOnly === true) {
      return false;
    }
    if (item.error === true) {
      return true;
    }
    for (var i = 0; i < item.children.length; ++i) {
      if (root.hasInvalidInput(item.children[i])) {
        return true;
      }
    }
    return false;
  }

  signal addClicked(string uuid)
  signal updateClicked
  signal cancelClicked
  Layout.fillWidth: false
  rows: 1

  PathPilotButton {
    id: addButton
    Layout.fillWidth: true
    Layout.preferredWidth: 180
    visible: !d.editBlockMode
    enabled: root.addUpdateEnabled && root.inputValid
    text: qsTr("Add to program")
    onClicked: root.addClicked((blockData.valid && (blockData.level > root.minimumLevel)) ? blockData.uuid : "")

    PathPilotToolTip {
      id: addButtonTooltip
      itemId: "msg_add_to_program"
      sidePosition: PathPilotToolTip.Side.Left
    }
  }

  PathPilotButton {
    id: finishEditingButton
    Layout.fillWidth: true
    Layout.preferredWidth: 150
    visible: d.editBlockMode
    enabled: root.addUpdateEnabled && root.inputValid
    text: qsTr("Finish Editing")
    onClicked: root.updateClicked()

    PathPilotToolTip {
      id: finishEditingButtonTooltip
      sidePosition: PathPilotToolTip.Side.Left
    }
  }

  PathPilotButton {
    id: cancelButton
    Layout.fillWidth: true
    Layout.preferredWidth: 100
    visible: d.editBlockMode
    text: qsTr("Cancel")
    onClicked: root.cancelClicked()

    PathPilotToolTip {
      id: cancelButtonTooltip
      sidePosition: PathPilotToolTip.Side.Left
    }
  }
}
