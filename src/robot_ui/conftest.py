# python_qt_binding (imported by the rviz preview modules) sets QT_API=pyqt for matplotlib, and
# qasync picks its Qt binding from QT_API when it is first imported.  Import qasync before any
# test module, with the image's QT_API (pyside6), so the launcher tests get the binding the UI uses.
import qasync  # noqa: F401

import os  # noqa: E402
from importlib import import_module  # noqa: E402

import pytest  # noqa: E402


def _qml_module_path():
    import robot_ui

    for path in robot_ui.__path__:
        if os.path.exists(os.path.join(path, 'pathpilot')):
            return path
    return robot_ui.__path__[-1]


def pytest_sessionstart(session):
    """Register the application's QML types (the modules that declare QML_IMPORT_NAME).

    Done before any test creates a QML engine: types registered after an engine exists
    can break later engines. Imported under the robot_ui package names the tests use,
    so no type is registered twice.
    """
    module_path = _qml_module_path()
    for root, _dirs, files in os.walk(os.path.join(module_path, 'pathpilot')):
        for file in files:
            if not file.endswith('.py') or '__pycache__' in root:
                continue
            with open(os.path.join(root, file)) as f:
                if 'QML_IMPORT_NAME' not in f.read():
                    continue
            name = os.path.relpath(os.path.join(root, file), module_path)[:-3]
            import_module('robot_ui.' + name.replace('/', '.'))


@pytest.fixture(scope='session')
def qml_engine(qapp):
    """A QML engine that can load the application's own QML components."""
    from PySide6.QtQml import QQmlEngine

    engine = QQmlEngine()
    engine.addImportPath(_qml_module_path())
    yield engine
