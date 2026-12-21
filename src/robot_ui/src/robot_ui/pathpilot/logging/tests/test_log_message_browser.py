import os

import pytest
from PySide6.QtCore import QMetaObject, QObject, QUrl, Q_ARG
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlComponent

from robot_ui.pathpilot.logging.logging import ExtendedMessage, LogSeverityLevel

STAMP_FORMAT = 'hh:mm:ss.ZZZ (yyyy-MM-dd)'


def make_message(text, seconds):
    msg = ExtendedMessage()
    msg.set_stamp_format(STAMP_FORMAT)
    msg.stamp = (1765000000 + seconds, 0)
    msg.severity = int(LogSeverityLevel.Error)
    msg.node = '/test_node'
    msg.message = text
    msg.extended = ''
    return msg


def plain(msg):
    return f'{msg.get_stamp_string()} Error /test_node: {msg.message}'


@pytest.fixture
def browser(qml_engine, qtbot):
    component = QQmlComponent(qml_engine)
    component.setData(
        b'''import QtQuick
import QtQuick.Window
import pathpilot.logging
Window {
  width: 800
  height: 600
  visible: true
  LogMessageBrowser {
    objectName: "browser"
    anchors.fill: parent
  }
}''',
        QUrl.fromLocalFile(os.path.join(os.path.dirname(__file__), 'test.qml')),
    )
    window = component.create()
    assert window is not None, [e.toString() for e in component.errors()]
    browser = window.findChild(QObject, 'browser')
    assert browser is not None
    qtbot.waitExposed(window)
    yield browser
    window.deleteLater()
    qtbot.wait(1)


def proxy_of(browser):
    return browser.property('model')


def insert(browser, qtbot, *msgs):
    proxy_of(browser).sourceModel().insert_rows(list(msgs))
    qtbot.wait(20)  # the table restores its selection after inserts


def detail(browser):
    return browser.property('detailText')


def test_detail_is_empty_without_messages(browser):
    assert detail(browser) == ''


def test_detail_shows_newest_message_without_selection(browser, qtbot):
    older, newer = make_message('older', 1), make_message('newer', 2)

    insert(browser, qtbot, older, newer)

    assert detail(browser) == plain(newer)


def test_detail_skips_messages_hidden_by_the_filter(browser, qtbot):
    older, newer = make_message('older', 1), make_message('newer', 2)
    insert(browser, qtbot, older, newer)
    proxy = proxy_of(browser)
    proxy.setFilterRole(proxy.sourceModel().Roles.MessageRole)

    proxy.setFilterFixedString('older')
    qtbot.wait(1)

    assert detail(browser) == plain(older)


def test_detail_is_cleared_when_the_filter_hides_all_messages(browser, qtbot):
    insert(browser, qtbot, make_message('older', 1), make_message('newer', 2))
    proxy = proxy_of(browser)
    proxy.setFilterRole(proxy.sourceModel().Roles.MessageRole)

    proxy.setFilterFixedString('nothing matches')
    qtbot.wait(1)

    assert detail(browser) == ''


def test_detail_is_cleared_when_all_messages_are_removed(browser, qtbot):
    insert(browser, qtbot, make_message('older', 1))

    QMetaObject.invokeMethod(browser, 'removeAll')
    qtbot.wait(1)

    assert detail(browser) == ''


def test_detail_follows_the_selected_message(browser, qtbot):
    older, newer = make_message('older', 1), make_message('newer', 2)
    insert(browser, qtbot, older, newer)

    # rows are sorted newest first: row 1 is the older message
    QMetaObject.invokeMethod(
        browser, 'selectRow', Q_ARG('QVariant', 1), Q_ARG('QVariant', 0)
    )
    qtbot.wait(1)

    assert detail(browser) == plain(older)


def test_context_menu_copies_the_clicked_message_after_new_messages(
    browser, qtbot
):
    older, newer = make_message('older', 1), make_message('newer', 2)
    insert(browser, qtbot, older, newer)
    QGuiApplication.clipboard().clear()

    # right-click the newest message (row 0), then a message arrives while the menu is open
    QMetaObject.invokeMethod(browser, 'rightClicked', Q_ARG(int, 0))
    insert(browser, qtbot, make_message('arrived while open', 3))
    copy_item = browser.findChild(QObject, 'copyMessageMenuItem')
    assert copy_item is not None
    QMetaObject.invokeMethod(copy_item, 'clicked')
    qtbot.wait(1)

    assert QGuiApplication.clipboard().text() == plain(newer)


def test_copy_without_selection_copies_visible_messages_in_table_order(
    browser, qtbot
):
    older, newer = make_message('older', 1), make_message('newer', 2)
    insert(browser, qtbot, older, newer)
    QGuiApplication.clipboard().clear()

    QMetaObject.invokeMethod(browser, 'copySelected')
    qtbot.wait(1)

    assert QGuiApplication.clipboard().text() == '\n'.join(
        [plain(newer), plain(older)]
    )
