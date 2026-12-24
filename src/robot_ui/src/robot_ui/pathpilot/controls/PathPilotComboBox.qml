import QtQuick
import QtQuick.Controls
import QtQuick.Window
import pathpilot.core

ComboBox {
  id: control
  property alias error: textField.error
  property bool readOnly: false
  property int maximumPopupHeight: control.height * 8
  // keep the first entry (e.g. "none") at the top of the popup while the rest scrolls
  property bool pinFirstItem: false
  flat: true
  font.pixelSize: Fonts.controls.textField1
  font.family: Fonts.font2

  delegate: ItemDelegate {
    id: item
    readonly property bool isCurrent: control.currentIndex === index

    width: control.width
    // a pinned first entry is shown above the list instead
    readonly property bool pinned: control.pinFirstItem && index === 0
    height: pinned ? 0 : implicitHeight
    visible: !pinned
    contentItem: Text {
      text: control.textRole ? (Array.isArray(control.model) ? modelData[control.textRole] : model[control.textRole]) : modelData
      color: Colors.black1
      font.family: control.font.family
      font.pixelSize: control.font.pixelSize
      font.bold: item.isCurrent
      elide: Text.ElideRight
      verticalAlignment: Text.AlignVCenter
    }
    background: Item {
      Rectangle {
        anchors.fill: parent
        anchors.margins: Sizes.thickBorder
        color: item.highlighted ? Colors.cyan1 : "transparent"
        radius: 2
      }
    }
    highlighted: control.highlightedIndex === item.index
  }

  indicator: PathPilotTriangleIndicator {
    id: canvas
    x: control.width - width - control.rightPadding
    y: control.topPadding + (control.availableHeight - height) / 2
    z: 10
    color: control.pressed ? Colors.cyan1 : (control.enabled ? Colors.black1 : Colors.gray5)
    rotation: control.popup.visible ? 180 : 0
  }

  contentItem: PathPilotTextField {
    id: textField
    anchors.fill: parent
    horizontalAlignment: Text.AlignLeft
    text: control.editable ? control.editText : metrics.elidedText
    leftPadding: Sizes.singleMargin * 2
    readOnly: !control.editable
    validator: control.validator

    TextMetrics {
      id: metrics
      font: textField.font
      text: control.displayText
      elide: Qt.ElideRight
      elideWidth: textField.width - 25
    }

    MouseArea {
      anchors.fill: !control.editable ? parent : null
      anchors.right: !control.editable ? undefined : parent.right
      anchors.top: !control.editable ? undefined : parent.top
      anchors.bottom: !control.editable ? undefined : parent.bottom
      width: (control.indicator.width + control.spacing) * 3
      onClicked: {
        if (!control.readOnly) {
          control.popup.visible = !control.popup.visible;
        }
      }
    }
  }

  background: Item {
    implicitWidth: implicitHeight * 5
    implicitHeight: Sizes.controlHeight
  }

  popup: Popup {
    id: popup
    // pinFirstItem only: the first entry is shown above the scrolling list
    readonly property real pinnedHeight: pinnedLoader.item ? pinnedLoader.item.height : 0
    // the hidden first list entry would make the list estimate its height as zero:
    // size a pinned list from the row height, in whole rows
    readonly property int pinnedListRows: Math.max(0, Math.min(control.count - 1, Math.floor((control.maximumPopupHeight - pinnedHeight) / Math.max(1, pinnedHeight))))
    property real idealHeight: pinnedLoader.item ? pinnedHeight + pinnedListRows * pinnedHeight : Math.min(control.maximumPopupHeight, listView.contentHeight)
    property real idealWidth: control.width
    y: control.height - 1
    implicitWidth: popup.idealWidth * Sizes.scale
    implicitHeight: popup.idealHeight * Sizes.scale
    padding: 0
    transformOrigin: Item.TopLeft

    // a pinned list shows the current entry with its neighbours, in whole rows
    onOpened: {
      if (pinnedLoader.item) {
        listView.positionViewAtIndex(Math.max(1, control.currentIndex - Math.floor(pinnedListRows / 2)), ListView.Beginning);
      }
    }

    Loader {
      id: pinnedLoader
      active: control.pinFirstItem && control.count > 0
      scale: Sizes.scale
      transformOrigin: Item.TopLeft
      width: popup.idealWidth - Sizes.thickBorder * 2
      x: Sizes.thickBorder
      sourceComponent: ItemDelegate {
        id: pinnedItem
        contentItem: Text {
          text: control.count > 0 ? control.textAt(0) : ""
          color: Colors.black1
          font.family: control.font.family
          font.pixelSize: control.font.pixelSize
          font.bold: control.currentIndex === 0
          elide: Text.ElideRight
          verticalAlignment: Text.AlignVCenter
        }
        background: Rectangle {
          color: Colors.white1

          Rectangle {
            anchors.fill: parent
            anchors.margins: Sizes.thickBorder
            color: pinnedItem.highlighted ? Colors.cyan1 : "transparent"
            radius: 2
          }

          // separates the pinned entry from the scrolling list below
          Rectangle {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            height: Sizes.thinBorder
            color: Colors.gray4
          }
        }
        highlighted: pinnedItem.hovered || control.highlightedIndex === 0

        onClicked: {
          control.currentIndex = 0;
          control.activated(0);
          popup.close();
        }
      }
    }

    ListView {
      id: listView
      scale: Sizes.scale
      transformOrigin: Item.TopLeft
      y: popup.pinnedHeight * Sizes.scale
      height: popup.idealHeight - popup.pinnedHeight
      width: popup.idealWidth - Sizes.thickBorder * 2
      x: Sizes.thickBorder
      clip: true
      model: control.popup.visible ? control.delegateModel : null
      currentIndex: control.highlightedIndex
      interactive: true

      ScrollBar.vertical: ScrollBar {
        snapMode: ScrollBar.SnapAlways
        policy: listView.height < listView.contentHeight ? ScrollBar.AlwaysOn : ScrollBar.AlwaysOff
      }
    }

    background: Rectangle {
      scale: Sizes.scale
      transformOrigin: Item.TopLeft
      height: popup.idealHeight
      width: popup.idealWidth
      color: Colors.white1
      border.color: Colors.gray3
      border.width: Sizes.thickBorder
      radius: Sizes.smallRadius
    }
  }

  function selectByText(text) {
    for (var i = 0; i < model.length; ++i) {
      if (model[i] == text) {
        control.currentIndex = i;
        return;
      }
    }
    control.currentIndex = 0;
  }
}
