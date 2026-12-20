# python_qt_binding (imported by the rviz preview modules) sets QT_API=pyqt for matplotlib, and
# qasync picks its Qt binding from QT_API when it is first imported.  Import qasync before any
# test module, with the image's QT_API (pyside6), so the launcher tests get the binding the UI uses.
import qasync  # noqa: F401
