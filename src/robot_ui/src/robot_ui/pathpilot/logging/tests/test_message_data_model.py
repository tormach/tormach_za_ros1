import pytest

from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtTest import QAbstractItemModelTester


from robot_ui.pathpilot.logging import MessageDataModel
from robot_ui.pathpilot.logging.logging import LogSeverityLevel
from robot_ui.pathpilot.logging.message import Message


@pytest.fixture
def messages():
    new_message = Message()
    new_message.message = 'sabred'
    new_message.severity = LogSeverityLevel.Debug
    new_message.topics = ['sturgeon']
    msgs = [new_message]
    new_message = Message()
    new_message.message = 'formers'
    new_message.severity = LogSeverityLevel.Info
    new_message.topics = ['sturgeon']
    msgs.append(new_message)
    new_message = Message()
    new_message.message = 'neophron'
    new_message.severity = LogSeverityLevel.Fatal
    new_message.topics = ['aloysius']
    msgs.append(new_message)
    return msgs


@pytest.mark.dependency()
def test_message_data_model_can_be_filled_with_messages(messages):
    model = MessageDataModel()
    model.insert_rows(messages)

    assert model.rowCount() == 3
    index = model.index(2, 0, QModelIndex())
    assert model.data(index, model.Roles.SeverityRole) == LogSeverityLevel.Debug
    assert model.data(index, model.Roles.MessageRole) == 'sabred'
    assert model.data(index, model.Roles.TopicsRole) == ['sturgeon']
    index = model.index(
        2,
        model.Roles.SeverityRole - model.Roles.FirstDataRole - 1,
        QModelIndex(),
    )
    assert model.data(index, Qt.DisplayRole) == 'Debug'
    index = model.index(1, 0, QModelIndex())
    assert model.data(index, model.Roles.SeverityRole) == LogSeverityLevel.Info
    assert model.data(index, model.Roles.MessageRole) == 'formers'
    assert model.data(index, model.Roles.TopicsRole) == ['sturgeon']
    index = model.index(0, 0, QModelIndex())
    assert model.data(index, model.Roles.SeverityRole) == LogSeverityLevel.Fatal
    assert model.data(index, model.Roles.MessageRole) == 'neophron'
    assert model.data(index, model.Roles.TopicsRole) == ['aloysius']


def test_message_limit_is_enforced(messages):
    model = MessageDataModel()

    model.messageLimit = 2
    model.insert_rows(messages)

    assert model.rowCount() == 2
    index = model.index(1, 0, QModelIndex())
    assert model.data(index, model.Roles.MessageRole) == 'formers'
    index = model.index(0, 0, QModelIndex())
    assert model.data(index, model.Roles.MessageRole) == 'neophron'


def test_highest_severity_matches_highest_severity_in_messages(messages):
    model = MessageDataModel()

    model.insert_rows(messages)

    assert model.highestSeverity == LogSeverityLevel.Fatal


def test_highest_severity_is_reset_with_model(messages):
    model = MessageDataModel()
    model.insert_rows(messages)

    model.removeAll()

    assert model.highestSeverity == LogSeverityLevel.Debug


def test_message_data_model_implementation(messages):
    model = MessageDataModel()
    model.insert_rows(messages)
    _ = QAbstractItemModelTester(
        model, QAbstractItemModelTester.FailureReportingMode.Warning
    )


def test_plain_text_gives_time_severity_node_and_full_message():
    from robot_ui.pathpilot.logging.logging import ExtendedMessage

    model = MessageDataModel()
    older = ExtendedMessage()
    older.set_stamp_format('hh:mm:ss.ZZZ (yyyy-MM-dd)')
    older.stamp = (1765000000, 120000000)
    older.severity = LogSeverityLevel.Warn
    older.node = '/move_group'
    older.message = 'Controller reports status FAILED'
    older.extended = ''
    newer = ExtendedMessage()
    newer.set_stamp_format('hh:mm:ss.ZZZ (yyyy-MM-dd)')
    newer.stamp = (1765000001, 0)
    newer.severity = LogSeverityLevel.Error
    newer.node = '/interpreter_worker_node'
    newer.message = 'movej cannot be planned: ' + 'a long cause ' * 20
    newer.extended = 'Traceback ...'
    model.insert_rows([older, newer])

    # row 0 is the newest message
    text = model.plainText([0])
    assert text == (
        f'{newer.get_stamp_string()} Error /interpreter_worker_node: '
        f'{newer.message}\nTraceback ...'
    )
    assert model.plainText([1, 0]) == '\n'.join(
        [
            f'{older.get_stamp_string()} Warn /move_group: '
            'Controller reports status FAILED',
            text,
        ]
    )
    assert model.plainText([5]) == ''
