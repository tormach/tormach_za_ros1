from PySide6.QtCore import QObject, Property, Signal, Slot
from PySide6.QtQml import QmlElement

import rospy
from std_msgs.msg import String

from ...qt_helpers import ensure_cleanup

QML_IMPORT_NAME = 'pathpilot.robot.preview'
QML_IMPORT_MAJOR_VERSION = 1
QML_IMPORT_MINOR_VERSION = 0


@QmlElement
class PreviewNotice(QObject):
    messageChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._message = ''
        self._subscriber = rospy.Subscriber(
            '/toolpath_preview/notice', String, self._on_message, queue_size=1
        )
        ensure_cleanup(self._unsubscribe)

    @Slot()
    def _unsubscribe(self):
        self._subscriber.unregister()

    @Property(str, notify=messageChanged)
    def message(self):
        return self._message

    def _on_message(self, message):
        if message.data != self._message:
            self._message = message.data
            self.messageChanged.emit()
