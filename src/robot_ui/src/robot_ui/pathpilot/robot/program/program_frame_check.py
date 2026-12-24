from PySide6.QtCore import QObject, Slot
from PySide6.QtQml import QmlElement

from robot_command.frame_references import USER, find_missing_frames

QML_IMPORT_NAME = 'pathpilot.robot.program'
QML_IMPORT_MAJOR_VERSION = 1
QML_IMPORT_MINOR_VERSION = 0


@QmlElement
class ProgramFrameCheck(QObject):
    """
    Lists the frames a program file uses by literal name that do not exist, before it is started.
    """

    @Slot(str, 'QStringList', 'QStringList', result='QStringList')
    def missingFrames(self, path, user_frame_names, tool_frame_names):
        try:
            with open(path, encoding='utf-8') as f:
                source = f.read()
        except (OSError, UnicodeDecodeError):
            return []  # the interpreter reports a file it cannot read
        return [
            self._message(r)
            for r in find_missing_frames(
                source, user_frame_names, tool_frame_names
            )
        ]

    def _message(self, reference):
        kind = (
            self.tr("User frame")
            if reference.kind == USER
            else self.tr("Tool frame")
        )
        if reference.usage == 'waypoint':
            message = self.tr(
                "Line {0}: {1} \"{2}\" (recorded with a waypoint)"
            ).format(reference.line, kind, reference.name)
        else:
            message = self.tr("Line {0}: {1} \"{2}\" ({3})").format(
                reference.line, kind, reference.name, reference.usage
            )
        if not reference.certain:
            message += self.tr(
                " - the program creates this frame, maybe not before this line"
            )
        return message
