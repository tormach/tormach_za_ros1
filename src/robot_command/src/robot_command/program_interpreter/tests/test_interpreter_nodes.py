import os
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from unittest import mock

import pytest
import rospy

from robot_command.program_interpreter import ProgramProcessDied

SCRIPTS_PATH = os.path.join(
    os.path.dirname(__file__), '..', '..', '..', '..', 'scripts'
)


def load_script(name):
    loader = SourceFileLoader(name, os.path.join(SCRIPTS_PATH, name))
    module = module_from_spec(spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


@pytest.fixture
def mock_rospy():
    # keep the real exception classes, mock everything that talks to ROS
    with mock.patch.multiple(
        rospy,
        init_node=mock.DEFAULT,
        get_param=mock.DEFAULT,
        is_shutdown=mock.DEFAULT,
        logerr=mock.DEFAULT,
        logwarn=mock.DEFAULT,
        signal_shutdown=mock.DEFAULT,
    ) as mocks:
        mocks['is_shutdown'].return_value = False
        mocks['get_param'].side_effect = lambda _name, default=None: default
        yield mocks


@pytest.fixture
def interpreter_node(mock_rospy):
    module = load_script('interpreter_node')
    node = module.InterpreterNode()
    node._worker_process = mock.Mock()
    node._start_worker_process = mock.Mock(
        side_effect=lambda: setattr(
            node, '_worker_load_program_srv', mock.Mock()
        )
    )
    return node


def test_interpreter_node_restarts_ended_worker_and_reloads_program(
    interpreter_node,
):
    old_worker = interpreter_node._worker_process
    old_worker.poll.return_value = 0
    interpreter_node._current_program_path = '/path/program.py'

    interpreter_node._check_worker_process(None)

    old_worker.terminate.assert_called_once()
    interpreter_node._start_worker_process.assert_called_once()
    request = interpreter_node._worker_load_program_srv.call_args[0][0]
    assert request.path == '/path/program.py'


def test_interpreter_node_leaves_running_worker_alone(interpreter_node):
    interpreter_node._worker_process.poll.return_value = None

    interpreter_node._check_worker_process(None)

    interpreter_node._start_worker_process.assert_not_called()


def test_interpreter_node_does_not_restart_worker_in_a_tight_loop(
    interpreter_node,
):
    interpreter_node._worker_process.poll.return_value = 1
    interpreter_node._check_worker_process(None)
    interpreter_node._worker_process = mock.Mock()
    interpreter_node._worker_process.poll.return_value = 1

    interpreter_node._check_worker_process(None)

    interpreter_node._start_worker_process.assert_called_once()


def test_interpreter_node_does_not_restart_worker_on_shutdown(
    interpreter_node, mock_rospy
):
    interpreter_node._worker_process.poll.return_value = 0
    mock_rospy['is_shutdown'].return_value = True

    interpreter_node._check_worker_process(None)

    interpreter_node._start_worker_process.assert_not_called()


@pytest.fixture
def worker_node(mock_rospy):
    module = load_script('worker_node')
    with mock.patch.object(module, 'ProgramInterpreter'), mock.patch.object(
        module.threading, 'Timer'
    ) as timer:
        yield module.WorkerNode(), timer


@pytest.mark.parametrize(
    'died, expected',
    [
        (
            ProgramProcessDied(1, 'fysom.FysomError: event x inappropriate'),
            'fysom.FysomError: event x inappropriate (exit code 1)',
        ),
        (ProgramProcessDied(-9, None), 'killed by SIGKILL'),
    ],
)
def test_worker_node_reports_dead_program_process_and_exits(
    worker_node, mock_rospy, died, expected
):
    node, timer = worker_node

    node._on_status_update(died)

    message = mock_rospy['logerr'].call_args[0][0]
    assert message.startswith('The program process stopped unexpectedly')
    assert expected in message
    function, args = timer.call_args[0][1], timer.call_args[1]['args']
    function(*args)
    mock_rospy['signal_shutdown'].assert_called_once()


def test_worker_node_ignores_dead_program_process_on_shutdown(
    worker_node, mock_rospy
):
    node, timer = worker_node
    mock_rospy['is_shutdown'].return_value = True

    node._on_status_update(ProgramProcessDied(0, None))

    mock_rospy['logerr'].assert_not_called()
    timer.assert_not_called()
