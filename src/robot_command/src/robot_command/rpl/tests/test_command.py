import pytest

from robot_command.rpl import (
    CommandInterpreter,
    Command,
    AsyncCommand,
    ScopedCommand,
)


@pytest.fixture
def interp():
    return CommandInterpreter()


@pytest.fixture
def sync_command():
    class SomeCommand(Command):
        name = 'sync_command'
        data = []

        def __init__(
            self,
        ):
            super().__init__()
            SomeCommand.data.append('sync_init')

        def execute(self):
            SomeCommand.data.append('sync_executed')

    return SomeCommand


@pytest.fixture
def async_command():
    class SomeAsyncCommand(AsyncCommand):
        name = 'async_command'
        data = []
        is_similar_ = True

        def __init__(self):
            super().__init__()
            SomeAsyncCommand.data.append('async_init')

        def execute(self, sequence=None, last=False):
            SomeAsyncCommand.data.append('async_executed')

        def is_similar(self, other):
            return SomeAsyncCommand.is_similar_

    return SomeAsyncCommand


@pytest.fixture
def scoped_command():
    class SomeScopedCommand(ScopedCommand):
        name = 'scoped_command'
        data = []

        def __init__(self):
            super().__init__()
            SomeScopedCommand.data.append('scoped_init')

        def __enter__(self):
            SomeScopedCommand.data.append('scoped_entered')

        def __exit__(self, type_, value, traceback):
            SomeScopedCommand.data.append('scoped_exited')

    return SomeScopedCommand


@pytest.mark.dependency()
def test_sync_command_is_registered_to_namespace(interp, sync_command):
    namespace = {}

    interp.register_commands('custom', commands=[sync_command])
    interp.register_commands_to_namespace(namespace)

    assert 'sync_command' in namespace


@pytest.mark.dependency()
def test_async_command_is_registered_to_namespace(interp, async_command):
    namespace = {}

    interp.register_commands('custom', commands=[async_command])
    interp.register_commands_to_namespace(namespace)

    assert 'async_command' in namespace


@pytest.mark.dependency()
def test_scoped_command_is_registered_to_namespace(interp, scoped_command):
    namespace = {}

    interp.register_commands('custom', commands=[scoped_command])
    interp.register_commands_to_namespace(namespace)

    assert 'scoped_command' in namespace


@pytest.mark.dependency(
    depends=[
        'test_async_command_is_registered_to_namespace',
        'test_sync_command_is_registered_to_namespace',
    ]
)
def test_async_commands_are_executed_when_sync_command_is_run(
    interp, sync_command, async_command
):
    exec_data = []
    sync_command.data = exec_data
    async_command.data = exec_data
    namespace = {}
    interp.register_commands('custom', commands=[sync_command, async_command])
    interp.register_commands_to_namespace(namespace)

    namespace['async_command']()
    namespace['async_command']()
    namespace['async_command']()
    assert len(exec_data) == 3
    assert exec_data[0] == 'async_init'
    namespace['sync_command']()
    assert len(exec_data) == 8
    assert exec_data[3] == 'async_executed'
    assert exec_data[6] == 'sync_init'
    assert exec_data[-1] == 'sync_executed'


@pytest.mark.dependency(
    depends=[
        'test_async_command_is_registered_to_namespace',
        'test_scoped_command_is_registered_to_namespace',
    ]
)
def test_async_commands_are_executed_when_scoped_command_is_run(
    interp, async_command, scoped_command
):
    exec_data = []
    scoped_command.data = exec_data
    async_command.data = exec_data
    namespace = {}
    interp.register_commands('custom', commands=[scoped_command, async_command])
    interp.register_commands_to_namespace(namespace)

    namespace['async_command']()
    namespace['async_command']()
    assert len(exec_data) == 2
    assert exec_data[0] == 'async_init'
    with namespace['scoped_command']():
        assert len(exec_data) == 6
        assert exec_data[2] == 'async_executed'
        assert exec_data[4] == 'scoped_init'
        assert exec_data[5] == 'scoped_entered'
        namespace['async_command']()
        assert len(exec_data) == 7
    assert exec_data[7] == 'async_executed'
    assert exec_data[-1] == 'scoped_exited'
    assert len(exec_data) == 9


@pytest.mark.dependency(
    depends=['test_async_command_is_registered_to_namespace']
)
def test_async_commands_are_executed_when_async_is_same_condition_is_not_met(
    interp, async_command
):
    exec_data = []
    async_command.data = exec_data
    namespace = {}
    interp.register_commands('custom', commands=[async_command])
    interp.register_commands_to_namespace(namespace)

    namespace['async_command']()
    namespace['async_command']()
    assert len(exec_data) == 2
    assert exec_data[0] == 'async_init'
    async_command.is_similar_ = False
    namespace['async_command']()
    assert len(exec_data) == 5
    assert exec_data[2] == 'async_init'
    assert exec_data[-1] == 'async_executed'
    # the command that ended the batch is queued, and executed with the next
    interp._execute_async_commands()
    assert len(exec_data) == 6
    assert exec_data[-1] == 'async_executed'


@pytest.mark.dependency(
    depends=['test_async_command_is_registered_to_namespace']
)
def test_async_commands_are_executed_instantly_when_async_disabled(
    interp, async_command
):
    exec_data = []
    async_command.data = exec_data
    namespace = {}
    interp.register_commands('custom', commands=[async_command])
    interp.register_commands_to_namespace(namespace)
    interp.async_enabled = False

    namespace['async_command']()
    assert len(exec_data) == 2
    assert exec_data[0] == 'async_init'
    assert exec_data[1] == 'async_executed'
    namespace['async_command']()
    assert len(exec_data) == 4
    assert exec_data[0] == 'async_init'
    assert exec_data[1] == 'async_executed'


# ------------------------------------------------------------------ blend= runs
class _Move(AsyncCommand):
    """A move with blend= as the interpreter sees it: blend, can_join_blend_run, is_similar."""

    name = 'move'
    log = []

    def __init__(self, tag, blend=None, joins=True, similar=True):
        super().__init__()
        self.tag, self.blend, self.can_join_blend_run = tag, blend, joins
        self.similar = similar

    def is_similar(self, other):
        return self.similar

    def execute(self, sequence=None, last=False):
        if sequence is None:
            _Move.log.append(('alone', self.tag))
            return self.tag
        sequence.append(self.tag)
        if last:
            _Move.log.append(
                ('run', list(sequence), getattr(self, 'run_end', None))
            )
        return self.tag


@pytest.fixture
def moves():
    interp = CommandInterpreter()
    interp.rpl_program_start()  # blending off, as at the start of every program
    ns = {}
    interp.register_commands('custom', commands=[_Move])
    interp.register_commands_to_namespace(ns)
    _Move.log = []
    return interp, ns['move']


def test_move_without_blend_runs_at_once(moves):
    interp, move = moves
    assert move('a') == 'a'
    assert _Move.log == [('alone', 'a')]


def test_blend_run_ends_with_the_first_move_without_blend(moves):
    interp, move = moves
    assert move('a', blend=0.01) is None
    assert move('b', blend=0.01) is None
    assert _Move.log == []
    assert (
        move('c') == 'c'
    )  # the stop at the end of the run: returns its own result
    assert _Move.log == [('run', ['a', 'b', 'c'], None)]
    move('d')
    assert _Move.log[-1] == ('alone', 'd')


def test_blend_run_ignores_is_similar(moves):
    """speed changes and movel/movej mixes stay in a blend= run"""
    interp, move = moves
    move('a', blend=0.01, similar=False)
    move('b', blend=0.01, similar=False)
    move('c', similar=False)
    assert _Move.log == [('run', ['a', 'b', 'c'], None)]


def test_blend_run_ends_at_a_statement_that_is_not_a_move(moves, sync_command):
    interp, move = moves
    ns = {}
    interp.register_commands('custom', commands=[sync_command])
    interp.register_commands_to_namespace(ns)
    sync_command.data = []
    move('a', blend=0.01)
    move('b', blend=0.01)
    ns['sync_command']()
    assert _Move.log == [
        ('run', ['a', 'b'], None)
    ]  # run_end None: "the next statement is not a move"
    assert sync_command.data == ['sync_init', 'sync_executed']


def test_blend_run_ends_at_end_of_main(moves):
    interp, move = moves
    move('a', blend=0.01)
    interp.rpl_main_program_end()
    assert _Move.log == [('run', ['a'], 'main() ends here')]


def test_move_that_cannot_join_ends_the_run_and_runs_alone(moves):
    interp, move = moves
    move('a', blend=0.01)
    assert move('p', joins=False) == 'p'
    assert _Move.log == [
        ('run', ['a'], 'the next move uses probe= or duration='),
        ('alone', 'p'),
    ]


def test_blend_run_is_cut_at_the_length_limit(moves):
    interp, move = moves
    interp.BLEND_RUN_MAX_MOVES = 3
    for t in 'abcde':
        move(t, blend=0.01)
    move('f')
    assert _Move.log == [
        ('run', ['a', 'b', 'c'], 'a blended run is limited to 3 moves'),
        ('run', ['d', 'e', 'f'], None),
    ]


def test_failed_run_is_not_kept(moves):
    interp, move = moves

    class Boom(_Move):
        def execute(self, sequence=None, last=False):
            raise RuntimeError('planning failed')

    interp._add_async_command(_Move('a', blend=0.01))
    interp._blend_run = True
    with pytest.raises(RuntimeError):
        interp._blend_run_command(Boom('b'), 0.0)
    assert interp._async_commands == [] and not interp._blend_run


def test_set_path_blending_queue_unchanged(moves):
    """with set_path_blending on, moves queue as before and blend= only sets their radius"""
    interp, move = moves
    interp.async_enabled = True
    move('a', blend=0.01)
    move('b')  # blend 0 does not end a set_path_blending sequence
    assert _Move.log == []
    interp._execute_async_commands()
    assert _Move.log == [('run', ['a', 'b'], None)]


def _run_program_call(interp, ns, program, name, loop=False):
    """Run program's function name the way InterpreterProcess starts a program or subprogram."""
    from robot_command.program_interpreter.interpreter import (
        InterpreterProcess,
    )

    ns['rpl_program_call_end'] = interp.rpl_program_call_end
    exec(program, ns)
    with pytest.raises(SystemExit):
        exec(InterpreterProcess.program_call_source(name, loop), ns)


def test_blend_run_ends_at_end_of_subprogram(moves):
    """A subprogram has no injected end hook: its open blend= run still runs when it returns."""
    interp, move = moves
    program = '''\
def approach():
    move('a', blend=0.01)
    move('b', blend=0.01)
'''
    _run_program_call(interp, {'move': move}, program, 'approach')
    assert _Move.log == [('run', ['a', 'b'], 'approach() ends here')]
    assert interp._async_commands == [] and not interp._blend_run


def test_blend_run_ends_at_exit_outside_main(moves):
    interp, move = moves
    program = '''\
def leave():
    exit()

def main():
    move('a', blend=0.01)
    leave()
    move('never')
'''
    _run_program_call(interp, {'move': move}, program, 'main', loop=True)
    assert _Move.log == [('run', ['a'], 'exit()')]


def test_blend_run_does_not_carry_into_the_next_loop_pass(moves):
    """an early return in a looping main(): the run ends with the pass, not inside the next one"""
    interp, move = moves
    program = '''\
passes = []

def main():
    passes.append(1)
    if len(passes) == 3:
        exit()
    move(len(passes), blend=0.01)
    if len(passes) == 1:
        return
'''
    _run_program_call(interp, {'move': move}, program, 'main', loop=True)
    assert _Move.log == [
        ('run', [1], 'main() ends here'),
        ('run', [2], 'main() ends here'),
    ]
