import QtQuick
import QtQuick.Window
import QtQuick.Controls
import QtQuick.Layouts
import pathpilot.core
import pathpilot.controls
import pathpilot.logging
import pathpilot.models
import Qt.labs.qmlmodels

PathPilotTableView {
  id: root
  property alias logFilter: messageLogger.filter
  property alias highestSeverity: messageDataModel.highestSeverity
  // full text of the selected message, or of the newest one if none is selected
  readonly property alias detailText: d.detailText
  readonly property alias detailSeverity: d.detailSeverity
  model: sortFilterModel
  fillColumn: 1
  sortIndicatorColumn: 2
  sortIndicatorOrder: Qt.DescendingOrder

  function removeAll() {
    messageDataModel.removeAll();
  }

  // the selected messages (all if none is selected) in table order, with time, severity and node
  function selectedText() {
    let rows = root.selectedRows.slice();
    if (rows.length === 0) {
      for (let i = 0; i < root.rowCount; ++i) {
        rows.push(i);
      }
    }
    rows.sort((a, b) => a - b);
    return messageDataModel.plainText(rows.map(d.sourceRow));
  }

  function copySelected() {
    d.copyToClipboard(root.selectedText());
  }

  onCopyRequested: root.copySelected()

  rowHeightProvider: function (row) {
    return Math.max(sortFilterModel.rowHeight(row, MessageDataModel.MessageRole, root.font) + 10, root.rowHeight);
  }

  onSelectedRowsChanged: d.updateDetail()

  readonly property QtObject _d: QtObject {
    id: d

    property string detailText: ""
    property int detailSeverity: LogLevel.Debug

    function sourceRow(row) {
      return sortFilterModel.mapToSource(sortFilterModel.index(row, 0)).row;
    }

    // the newest message the table shows (the first source row that passes the filter), or -1
    function newestVisibleSourceRow() {
      for (let row = 0; row < messageDataModel.rowCount(); ++row) {
        if (sortFilterModel.mapFromSource(messageDataModel.index(row, 0)).valid) {
          return row;
        }
      }
      return -1;
    }

    function updateDetail() {
      if (root.selectedRows === undefined) {
        return; // still being created
      }
      let selected = root.selectedRows.length > 0 ? root.selectedRows[0] : -1;
      let row = (selected >= 0 && selected < sortFilterModel.rowCount()) ? d.sourceRow(selected) : d.newestVisibleSourceRow();
      if (row < 0 || row >= messageDataModel.rowCount()) {
        d.detailText = "";
        d.detailSeverity = LogLevel.Debug;
        return;
      }
      d.detailText = messageDataModel.plainText([row]);
      d.detailSeverity = messageDataModel.data(messageDataModel.index(row, 0), MessageDataModel.SeverityRole);
    }

    property string severityString: ""
    // text copied by the context menu, taken when the menu opens: rows can move while it is open
    property string clickedText: ""
    property string message: ""
    property string extendedInfo: ""
    property bool hasExtendedInfo: extendedInfo.length > 0

    readonly property Timer delayTimer: Timer {
      property var cb: function () {}
      onTriggered: cb()
    }

    function delay(delayTime, cb) {
      var timer = d.delayTimer;
      timer.interval = delayTime;
      timer.repeat = false;
      timer.cb = cb;
      timer.start();
    }

    function extractRowData(row) {
      d.clickedText = messageDataModel.plainText([d.sourceRow(row)]);
      // note: column may change if reordered by user
      let severityCol = sortFilterModel.fields.indexOf(MessageDataModel.SeverityRole);
      d.severityString = root.model.data(root.model.index(row, severityCol), Qt.DisplayRole);
      d.message = root.model.data(root.model.index(row, 0), MessageDataModel.MessageRole);
      d.extendedInfo = root.model.data(root.model.index(row, 0), MessageDataModel.ExtendedInfoRole);
    }

    function copyToClipboard(text) {
      clipboardHelper.text = text;
      clipboardHelper.selectAll();
      clipboardHelper.copy();
    }

    readonly property TextInput clipboardHelper: TextInput {
      visible: false
    }
  }

  MessageDataModel {
    id: messageDataModel
  }

  SortFilterProxyModel {
    id: sortFilterModel
    source: messageDataModel
    fields: [MessageDataModel.SeverityRole, MessageDataModel.MessageRole, MessageDataModel.TimestampRole, MessageDataModel.NodeRole]
    columnWidthOverrides: {
      "severity": 80,
      "node": 250,
      "timestamp": 250
    }
    headerTitles: {
      "message": qsTr("Message"),
      "severity": qsTr("Severity"),
      "node": qsTr("Node"),
      "timestamp": qsTr("Timestamp"),
      "topics": qsTr("Topics"),
      "location": qsTr("Location"),
      "id": qsTr("Id")
    }
    onModelReset: d.updateDetail()
    onRowsRemoved: d.updateDetail()
    onLayoutChanged: d.updateDetail()
    onRowsInserted: {
      d.updateDetail();
      if (root.sortIndicatorOrder === Qt.AscendingOrder) {
        d.delay(10, root.moveToEnd);
      } else {
        d.delay(10, root.moveToStart);
      }
    }
  }

  MessageLogger {
    id: messageLogger
    topics: ["rosout_agg"]
    ready: true
    model: messageDataModel

    filter.severityThreshold: LogLevel.Error
  }

  Menu {
    id: contextMenu

    MenuItem {
      objectName: "copyMessageMenuItem"
      text: qsTr("Copy to clipboard")
      onClicked: d.copyToClipboard(d.clickedText)
    }

    MenuItem {
      text: qsTr("Show more details...")
      visible: d.hasExtendedInfo
      height: visible ? implicitHeight : 0
      onClicked: {
        extendedInfoPopup.open();
      }
    }

    Connections {
      target: root

      function onRightClicked(row) {
        d.extractRowData(row);
        contextMenu.popup();
      }
      function onDoubleClicked(row) {
        d.extractRowData(row);
        if (d.hasExtendedInfo) {
          extendedInfoPopup.open();
        }
      }
    }
  }

  LogMessagePopup {
    id: extendedInfoPopup
    severityString: d.severityString
    message: d.message
    extendedInfo: d.extendedInfo
  }

  delegate: DelegateChooser {
    role: "type"

    DelegateChoice {
      roleValue: "message"
      PathPilotTableViewDelegateBase {
        id: item
        readonly property int index: row
        readonly property string severity: model.severity
        readonly property string extendedInfo: model.extended
        property bool extendedVisible: false
        table: root

        Label {
          anchors.fill: parent
          anchors.leftMargin: Sizes.singleMargin
          anchors.rightMargin: Sizes.singleMargin
          font: root.font
          verticalAlignment: Text.AlignVCenter
          text: item.extendedInfo ? model.message + " ..." : model.message
          elide: Text.ElideRight
          wrapMode: Text.WordWrap
          color: (item.severity >= LogLevel.Error ? Colors.red1 : (item.severity == LogLevel.Warn ? Colors.orange1 : item.textColor))
        }
      }
    }

    DelegateChoice {
      PathPilotTableViewDelegateBase {
        id: item
        readonly property string severity: model.severity
        table: root

        Text {
          anchors.fill: parent
          anchors.leftMargin: Sizes.singleMargin
          anchors.rightMargin: Sizes.singleMargin
          font: root.font
          verticalAlignment: Text.AlignVCenter
          text: model.display
          elide: Text.ElideRight
          wrapMode: Text.WordWrap
          color: (item.severity >= LogLevel.Error ? Colors.red1 : (item.severity == LogLevel.Warn ? Colors.orange1 : item.textColor))
        }
      }
    }
  }
}
