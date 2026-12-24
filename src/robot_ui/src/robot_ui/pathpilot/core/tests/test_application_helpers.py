import pytest

from PySide6.QtCore import QSettings

from robot_ui.pathpilot.core.application_helpers import (
    ApplicationHelpers,
    JUFFED_SETTINGS_ORGANIZATION,
    JUFFED_SETTINGS_APPLICATION,
)


@pytest.fixture
def settings_dir(tmpdir):
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(tmpdir))
    return tmpdir


@pytest.fixture
def helpers(mocker):
    helpers = ApplicationHelpers()
    mocker.patch.object(helpers, 'runSystemCommand')
    return helpers


def juffed_last_dir():
    settings = QSettings(
        QSettings.IniFormat,
        QSettings.UserScope,
        JUFFED_SETTINGS_ORGANIZATION,
        JUFFED_SETTINGS_APPLICATION,
    )
    return settings.value('main/lastOpenDir')


def test_juffed_dialogs_start_in_given_directory(settings_dir, helpers):
    helpers.runCodeEditor('juffed', '/programs/a b.py', '/programs')

    assert juffed_last_dir() == '/programs'
    assert settings_dir.join('juff', 'juffed.ini').check()
    helpers.runSystemCommand.assert_called_once_with(
        "juffed '/programs/a b.py'"
    )


def test_other_editor_settings_are_not_touched(settings_dir, helpers):
    helpers.runCodeEditor('gedit', '/programs/a.py', '/programs')

    assert not settings_dir.join('juff', 'juffed.ini').check()
    helpers.runSystemCommand.assert_called_once_with('gedit /programs/a.py')
