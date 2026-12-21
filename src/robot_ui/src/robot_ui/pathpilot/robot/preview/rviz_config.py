import os
import shutil
import tempfile
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import (
    QObject,
    Property,
    Signal,
    Slot,
    QStandardPaths,
)
from PySide6.QtQml import QmlElement

import rospy
import ruamel.yaml

QML_IMPORT_NAME = 'pathpilot.robot.preview'
QML_IMPORT_MAJOR_VERSION = 1
QML_IMPORT_MINOR_VERSION = 0


@QmlElement
class RvizConfig(QObject):
    sourceChanged = Signal()
    targetChanged = Signal()

    CONFIG_NAME_SCHEME = "config_{0}.rviz"
    PREVIEW_TOPICS = (
        '/toolpath_preview/markers',
        '/toolpath_preview/progress_markers',
        '/toolpath_preview/jog_markers',
    )

    def __init__(self, parent=None):
        super().__init__(parent)

        self._source = ""
        self._target = ""
        self._user_folder = ""
        self._user_config_path = QStandardPaths.writableLocation(
            QStandardPaths.ConfigLocation
        )

    @Property(str, notify=sourceChanged)
    def source(self):
        return self._source

    @source.setter
    def source(self, value):
        if value == self._source:
            return

        self._source = value
        self.sourceChanged.emit()

    @Property(str, notify=targetChanged)
    def target(self):
        return self._target

    @Slot()
    def createUserConfig(self):
        if not self.source:
            rospy.logerr(self.tr("No source config set"))
            return

        index = 1
        while True:
            config_name = self.CONFIG_NAME_SCHEME.format(index)
            config_path = Path(self._user_config_path) / config_name
            if not config_path.exists():
                break
            index += 1

        source_path = Path(self.source)
        if not source_path.exists():
            rospy.logerr("Source config does not exist")
            return

        try:
            os.makedirs(config_path.parent, exist_ok=True)
        except OSError as e:
            rospy.logerr(
                self.tr("Failed to create config directory: {}").format(e)
            )
            return

        try:
            shutil.copyfile(source_path, config_path)
        except OSError as e:
            rospy.logerr(self.tr("Failed to copy config file: {}").format(e))
            return

        # Modify Preferences/PromptSaveOnExit to true
        try:
            with open(config_path) as f:
                config = ruamel.yaml.load(f, Loader=ruamel.yaml.RoundTripLoader)
                config['Preferences']['PromptSaveOnExit'] = True
            with open(config_path, 'w') as f:
                ruamel.yaml.dump(config, f, Dumper=ruamel.yaml.RoundTripDumper)
        except OSError as e:
            rospy.logerr(self.tr("Failed to modify config file: {}").format(e))
            return

        self._target = config_path.as_posix()
        self.targetChanged.emit()

    @Slot(str, str)
    def ensurePreviewDisplays(self, config_path, default_path):
        if not config_path or config_path == default_path:
            return
        temporary = None
        try:
            with open(config_path) as f:
                config = ruamel.yaml.load(f, Loader=ruamel.yaml.RoundTripLoader)
            displays = config['Visualization Manager']['Displays']
            existing = {item.get('Marker Topic') for item in displays}
            missing = set(self.PREVIEW_TOPICS) - existing
            if not missing:
                return
            with open(default_path) as f:
                defaults = ruamel.yaml.load(
                    f, Loader=ruamel.yaml.RoundTripLoader
                )
            for item in defaults['Visualization Manager']['Displays']:
                if item.get('Marker Topic') in missing:
                    displays.append(deepcopy(item))
                    missing.remove(item['Marker Topic'])
            if missing:
                raise ValueError('default RViz config lacks preview displays')
            with tempfile.NamedTemporaryFile(
                mode='w', dir=str(Path(config_path).parent), delete=False
            ) as f:
                temporary = f.name
                ruamel.yaml.dump(config, f, Dumper=ruamel.yaml.RoundTripDumper)
            os.chmod(temporary, os.stat(config_path).st_mode)
            os.replace(temporary, config_path)
        except (
            OSError,
            KeyError,
            TypeError,
            ValueError,
            ruamel.yaml.YAMLError,
        ) as exc:
            rospy.logwarn(
                'Could not add program preview to RViz config %s: %s. '
                'Recreate the config in Preview Settings.',
                config_path,
                exc,
            )
        finally:
            if temporary and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
