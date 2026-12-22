import ast
import os
import sys
from importlib.machinery import PathFinder

import pathlib
from robot_command.rpl import (
    rpl_main_program_start,
    rpl_main_program_end,
    rpl_program_start,
)
from .shared import INTERPRETER_PROCESS_NAME
from .internal_exceptions import ProgramExit


# Single block stops before a statement that calls one of these commands: commands that act on
# the robot or the cell (motion, outputs, gripper, other machines), wait, need the operator, or
# save or clear a stored frame. Other settings and data (units, frame selection, blending, params,
# waypoints) and queries take effect at the next of these commands, so single block runs them
# without a stop, like imports, definitions, comments, assignments and other plain Python.
SINGLE_BLOCK_COMMANDS = frozenset(
    (
        'movel',
        'movej',
        'movef',
        'movec',
        'probel',
        'execute_trajectory',
        'run_gcode',
        'set_digital_out',
        'actuate_gripper',
        'sleep',
        'sync',
        'notify',
        'input',
        'pause',
        'pathpilot_mdi',
        'pathpilot_cycle_start',
        'pathpilot_abort',
        'set_user_frame',
        'set_tool_frame',
        'set_work_offset',
        'set_tool_offset',
    )
)

# fields of compound statements that hold statements with their own helper calls
_STATEMENT_FIELDS = ('body', 'orelse', 'finalbody', 'handlers')

RPL_MODULE = 'robot_command.rpl'


def _query_status_helper(process, line_number, filename, step_stop=True):
    process.report_position((line_number, filename))
    process.spin_from_injected(step_stop)


def _root_name(node):
    """The name an attribute, subscript or call chain starts with, or None."""
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else None


def _dotted_path(node):
    """'a.b.c' for an attribute chain of names, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return '.'.join(reversed(parts))


class SingleBlockClassifier:
    """Decides which statements of a program are single block stops.

    A statement is a stop if it calls a single block command or passes one to a call (as in
    map(movel, targets)). Commands are found by their RPL name and by the other names a program
    can call them by: imports from the rpl module under another name (from robot_command.rpl
    import movej as go), attributes of the rpl module under any name it is imported as
    (rpl.movej, robot_command.rpl.movej) and names assigned anything that holds a command
    (go = movej; moves = [movel, movej] makes moves[0](p) a stop). Names are resolved for the
    whole program regardless of scope and order: a name that holds a command anywhere is a
    command everywhere.

    Of a compound statement (if, while, for, with, def) only its own expressions count, the
    statements in its body have their own helper calls. A statement is one stop however many
    commands it calls: single block pauses before it and Cycle Start runs all of it.

    A call of code imported from another file in the program's folder (a module that the
    interpreter finds only there) is a stop too, as are calls through names assigned its
    results: the commands in that code have no stops of their own. Functions defined in the
    program are not, their bodies have their own stops.
    """

    def __init__(self, tree, program_dir=None):
        self._program_dir = (
            os.path.abspath(program_dir) if program_dir else None
        )
        # top-level module name -> found only in the program folder
        self._user_modules = {}
        # names that are or hold commands, names bound by imports -> full dotted path
        self._commands = set(SINGLE_BLOCK_COMMANDS)
        self._imports = {}
        self._parents = {}
        self._collect(tree)

    def _collect(self, tree):
        assignments = []
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                self._parents[child] = node
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self._imports[alias.asname] = alias.name
                    else:
                        top = alias.name.split('.')[0]
                        self._imports[top] = top
            elif isinstance(node, ast.ImportFrom) and not node.level:
                for alias in node.names:
                    if alias.name != '*':
                        name = alias.asname or alias.name
                        self._imports[name] = f'{node.module}.{alias.name}'
                    elif self._is_user_module(node.module):
                        for name in self._module_names(node.module):
                            self._imports[name] = f'{node.module}.{name}'
            elif isinstance(node, ast.Assign):
                assignments.append((node.targets, node.value))
            elif isinstance(
                node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)
            ):
                assignments.append(([node.target], node.value))
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                assignments.append(([node.target], node.iter))
        changed = True
        while changed:  # until aliases of aliases are found
            changed = False
            for targets, value in assignments:
                if value is None or not self._holds_command(value):
                    continue
                for target in targets:
                    for sub in ast.walk(target):
                        if (
                            isinstance(sub, ast.Name)
                            and sub.id not in self._commands
                        ):
                            self._commands.add(sub.id)
                            changed = True

    def _is_user_module(self, module):
        top = module.partition('.')[0]
        if top not in self._user_modules:
            other_paths = [
                path
                for path in sys.path
                if path and os.path.abspath(path) != self._program_dir
            ]
            self._user_modules[top] = (
                self._program_dir is not None
                and top not in sys.builtin_module_names
                and PathFinder.find_spec(top, [self._program_dir]) is not None
                and PathFinder.find_spec(top, other_paths) is None
            )
        return self._user_modules[top]

    def _module_names(self, module):
        """Top-level names of a module in the program folder, for a star import."""
        path = os.path.join(self._program_dir, *module.split('.'))
        for file_name in (path + '.py', os.path.join(path, '__init__.py')):
            try:
                tree = ast.parse(pathlib.Path(file_name).read_text())
            except (OSError, SyntaxError, ValueError):
                continue
            names = set()
            for node in tree.body:
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    names.add(node.name)
                elif isinstance(node, (ast.Assign, ast.Import, ast.ImportFrom)):
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Name):
                            names.add(sub.id)
                        elif isinstance(sub, ast.alias) and sub.name != '*':
                            names.add((sub.asname or sub.name).split('.')[0])
            return names
        return set()

    def _refers_to_user_code(self, node):
        """True if a name or attribute chain is code imported from the program folder."""
        path = _dotted_path(node)
        if path is None:
            return False
        root = path.partition('.')[0]
        return root in self._imports and self._is_user_module(
            self._imports[root]
        )

    def _refers_to_command(self, node):
        """True if a name or attribute chain is a command, holds one or is the rpl module."""
        path = _dotted_path(node)
        if path is not None:
            root, _, rest = path.partition('.')
            if root in self._imports:
                path = '.'.join(filter(None, (self._imports[root], rest)))
                module, _, command = path.rpartition('.')
                if (
                    path == RPL_MODULE
                    or RPL_MODULE.startswith(path + '.')
                    or (
                        module == RPL_MODULE
                        and command in SINGLE_BLOCK_COMMANDS
                    )
                ):
                    return True
        return _root_name(node) in self._commands

    def _holds_command(self, expr):
        """True if the value of an expression may be or contain a command: it refers to one
        other than by calling it (in a lambda, calls count too)."""
        for sub in ast.walk(expr):
            if not isinstance(sub, (ast.Name, ast.Attribute)):
                continue
            parent = self._parents.get(sub)
            if isinstance(parent, ast.Attribute):
                continue  # part of a longer chain, which is checked itself
            if self._refers_to_user_code(sub):
                return True  # its results too: objects with methods that move
            if (
                isinstance(parent, ast.Call)
                and parent.func is sub
                and not self._in_lambda(sub, expr)
            ):
                continue
            if self._refers_to_command(sub):
                return True
        return False

    def _in_lambda(self, node, top):
        while node is not top and node in self._parents:
            node = self._parents[node]
            if isinstance(node, ast.Lambda):
                return True
        return False

    def _is_command_call(self, call):
        func = call.func
        if isinstance(func, (ast.Name, ast.Attribute)) and (
            self._refers_to_command(func) or self._refers_to_user_code(func)
        ):
            return True
        if (
            isinstance(func, ast.Subscript)
            and _root_name(func) in self._commands
        ):
            return True  # moves[0](p)
        arguments = call.args + [keyword.value for keyword in call.keywords]
        return any(self._holds_command(argument) for argument in arguments)

    def is_stop(self, node):
        """True if single block stops before the statement."""
        for field, value in ast.iter_fields(node):
            if field in _STATEMENT_FIELDS:
                continue
            for item in value if isinstance(value, list) else [value]:
                if not isinstance(item, ast.AST):
                    continue
                if self._calls_command(item):
                    return True
        return False

    def _calls_command(self, node):
        if isinstance(node, ast.Call) and self._is_command_call(node):
            return True
        if isinstance(node, ast.Lambda):
            return False  # runs when it is called, which is checked
        return any(
            self._calls_command(child) for child in ast.iter_child_nodes(node)
        )


def _update_reload_required_helper(process):
    process.update_reload_required()


class ProgramLoader:
    """Loads and prepares Python RPL programs for execution with the interpreter."""

    HANDLER_METHOD_NAMES = ('on_abort', 'on_pause')

    def __init__(self, interpreter='simulation'):
        self._source_code = ''
        self._tree = None
        self._path = ''
        self._program_name = ''
        self._interpreter = interpreter

    def load_program(self, path):
        abs_path = os.path.abspath(path)
        self._path = abs_path
        self._program_name, _ = os.path.splitext(os.path.basename(self._path))

        self._source_code = pathlib.Path(abs_path).read_text()
        self._tree = self._prepare_program(self._source_code, self._path)

    @staticmethod
    def load_mdi_command(command):
        template = f'''def main():\n  {command}\n'''
        return ProgramLoader._prepare_program(template, '_mdi_command_')

    def unload_program(self):
        self._path = ''
        self._program_name = None
        self._tree = None

    @property
    def tree(self):
        return self._tree

    @property
    def path(self):
        return self._path

    @staticmethod
    def _extract_program_node(tree):
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == 'main':
                return node
        raise AttributeError('missing main program main()')

    @staticmethod
    def _prepare_program(source_code, path):
        tree = ast.parse(source_code, filename=path)
        program_node = ProgramLoader._extract_program_node(tree)
        ProgramLoader._insert_helper_function_calls(tree, program_node, path)
        ProgramLoader._ensure_raising_program_exit_from_try_except(tree)
        ProgramLoader._insert_start_and_end_program(tree, program_node)
        ProgramLoader._insert_register_on_abort_handler(tree, program_node)
        return tree

    @staticmethod
    def _recurse_tree(parent, method, level=0):
        iterables = [parent.body]
        if hasattr(parent, 'orelse'):  # if, try, try *, for, async for, while,
            iterables.append(parent.orelse)
        if hasattr(parent, 'finalbody'):  # try, try *
            iterables.append(parent.finalbody)
        for container in iterables:
            for node in list(container):
                if hasattr(node, 'body'):
                    ProgramLoader._recurse_tree(node, method, level=level + 1)
                if hasattr(node, 'handlers'):  # try, try *
                    for handler in node.handlers:
                        ProgramLoader._recurse_tree(
                            handler, method, level=level + 1
                        )
                method(node, container, level)

    @staticmethod
    def _ensure_raising_program_exit_from_try_except(tree):
        def recurse_method(node_, _container, level):
            if not isinstance(node_, ast.Try):
                return
            handler = ast.ExceptHandler(
                type=ast.Name(id=ProgramExit.__name__, ctx=ast.Load()),
                body=[ast.Raise()],
            )
            ast.copy_location(handler, node_)
            ast.fix_missing_locations(handler)
            node_.handlers.insert(0, handler)

        ProgramLoader._recurse_tree(tree, recurse_method)

    @staticmethod
    def _insert_start_and_end_program(tree, program_node):
        # robot program start
        program_start_call = ast.Call(
            func=ast.Name(id=rpl_program_start.__name__, ctx=ast.Load()),
            args=[],
            keywords=[],
        )
        newnode = ProgramLoader._insert_expr(program_start_call, tree.body[0])
        tree.body.insert(0, newnode)

        # main program start
        main_start_call = ast.Call(
            func=ast.Name(id=rpl_main_program_start.__name__, ctx=ast.Load()),
            args=[],
            keywords=[],
        )
        newnode = ProgramLoader._insert_expr(
            main_start_call, program_node.body[0]
        )
        program_node.body.insert(0, newnode)

        # main program end
        main_end_call = ast.Call(
            func=ast.Name(id=rpl_main_program_end.__name__, ctx=ast.Load()),
            args=[],
            keywords=[],
        )
        newnode = ProgramLoader._insert_expr(
            main_end_call, program_node.body[-1]
        )
        program_node.body.append(newnode)

        # main program end on exit
        def recurse_method(node_, container, level):
            if not (
                isinstance(node_, ast.Expr)
                and isinstance(node_.value, ast.Call)
                and isinstance(node_.value.func, ast.Name)
            ):
                return
            if node_.value.func.id != 'exit':
                return
            index = container.index(node_)
            newnode = ProgramLoader._insert_expr(main_end_call, node_)
            container.insert(index, newnode)

        ProgramLoader._recurse_tree(program_node, recurse_method)

    @staticmethod
    def _insert_expr(call, node):
        result = ast.Expr(value=call)
        ast.copy_location(result, node)
        ast.fix_missing_locations(result)
        return result

    @staticmethod
    def _insert_helper_function_calls(tree, program_node, path):
        classifier = SingleBlockClassifier(tree, os.path.dirname(path))
        import_from = ast.ImportFrom(
            module=__name__,
            names=[
                ast.alias(_query_status_helper.__name__, None),
                ast.alias(_update_reload_required_helper.__name__, None),
            ],
        )
        ast.copy_location(import_from, program_node)
        ast.fix_missing_locations(import_from)
        insert_pos = len(tree.body)
        # insert import on on first line which is not an import
        for i, node in enumerate(tree.body):
            if not isinstance(node, (ast.ImportFrom, ast.Import)):
                insert_pos = i
                break
        tree.body.insert(insert_pos, import_from)

        def insert_helper_call(node_, container, level):
            if level == 0 and not isinstance(
                node_, (ast.Assign, ast.Expr, ast.While, ast.For, ast.Pass)
            ):
                return
            call = ast.Call(
                func=ast.Name(id=_query_status_helper.__name__, ctx=ast.Load()),
                args=[
                    ast.Name(id=INTERPRETER_PROCESS_NAME, ctx=ast.Load()),
                    ast.Num(n=node_.lineno),
                    ast.Str(s=path),
                    ast.Constant(value=classifier.is_stop(node_)),
                ],
                keywords=[],
            )
            newnode = ast.Expr(value=call)
            ast.copy_location(newnode, node_)
            ast.fix_missing_locations(newnode)
            index = container.index(node_)
            container.insert(index, newnode)

        ProgramLoader._recurse_tree(tree, insert_helper_call)

        # insert reload update call after last import
        insert_pos = -1
        for i, node in enumerate(tree.body):
            if isinstance(node, (ast.ImportFrom, ast.Import)):
                insert_pos = i
        if insert_pos >= 0:
            call = ast.Call(
                func=ast.Name(
                    id=_update_reload_required_helper.__name__, ctx=ast.Load()
                ),
                args=[ast.Name(id=INTERPRETER_PROCESS_NAME, ctx=ast.Load())],
                keywords=[],
            )
            newnode = ast.Expr(value=call)
            oldnode = tree.body[insert_pos]
            ast.copy_location(newnode, oldnode)
            ast.fix_missing_locations(newnode)
            tree.body.insert(insert_pos + 1, newnode)

    @staticmethod
    def _insert_register_on_abort_handler(tree, program_node):
        code = (
            'if "{name}" in globals().keys() and callable({name}):\n'
            '  {process}.{name}_handler = {name}\n'
            'else:'
            '  {process}.{name}_handler = lambda : None'
        )
        append_node = program_node
        for handler in ProgramLoader.HANDLER_METHOD_NAMES:
            if_node = ast.parse(
                code.format(process=INTERPRETER_PROCESS_NAME, name=handler)
            ).body[0]
            ast.copy_location(if_node, append_node)
            ast.fix_missing_locations(if_node)
            tree.body.append(if_node)
            append_node = if_node
