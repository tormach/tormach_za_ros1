"""Safe extraction of a motion preview from a TRPL program.

This module deliberately uses :mod:`ast` and never imports or executes the
program. It interprets only bounded numeric expressions, frame changes, and
motion calls whose geometry can be represented without running user code.
"""

import ast
import math
import operator
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


_LINEAR_TO_M = {
    'm': 1.0,
    'meter': 1.0,
    'mm': 0.001,
    'millimeter': 0.001,
    'in': 0.0254,
    'inch': 0.0254,
}
_ANGULAR_TO_RAD = {
    'rad': 1.0,
    'radian': 1.0,
    'deg': math.pi / 180.0,
    'degree': math.pi / 180.0,
}
_PURE_MATH = {
    'sin': math.sin,
    'cos': math.cos,
    'tan': math.tan,
    'radians': math.radians,
    'degrees': math.degrees,
    'sqrt': math.sqrt,
}
_BINARY_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_NON_MOTION_CALLS = {
    'set_digital_out',
    'actuate_gripper',
    'set_machine_frame',
    'sleep',
    'sync',
    'pause',
    'notify',
    'input',
    'get_digital_in',
    'get_gripper_position',
    'get_joint_values',
    'get_pose',
    'get_pathpilot_state',
    'get_user_frame',
    'get_active_user_frame',
    'list_user_frames',
    'get_tool_frame',
    'get_active_tool_frame',
    'list_tool_frames',
    'get_units',
    'get_global_waypoint',
    'get_param',
    'to_local_pose',
    'set_global_waypoint',
    'set_param',
    'delete_param',
    'load_trajectory',
}
_MAX_EXPANDED_STATEMENTS = 5000
_MAX_PREVIEW_MOVES = 500
_RUN_GCODE_ARGS = (
    'path',
    'feed_scale',
    'rapid_velocity',
    'spin',
    'smoothing',
    'blend_tolerance',
    'spin_range',
    'tool_output',
)


class ProgramSubsetError(ValueError):
    """Raised for syntax that cannot safely be represented by this subset."""


@dataclass(frozen=True)
class ProgramTarget:
    kind: str
    values: Tuple[float, ...]
    frame: str = ''


@dataclass(frozen=True)
class ProgramMove:
    kind: str
    target: ProgramTarget
    line: int
    occurrence: int
    parameters: Dict[str, object] = field(default_factory=dict)
    interim: Optional[ProgramTarget] = None
    user_frame: str = ''
    tool_frame: str = ''
    user_frame_pose: Optional[ProgramTarget] = None
    tool_frame_pose: Optional[ProgramTarget] = None
    target_name: str = ''


@dataclass(frozen=True)
class SimpleProgram:
    moves: Tuple[ProgramMove, ...]
    diagnostics: Tuple[dict, ...]
    complete: bool
    loops: bool
    filename: str
    linear_unit: str
    angular_unit: str


def _diagnostic(filename, node, message, kind='unsupported_program'):
    return {
        'kind': kind,
        'message': message,
        'source': {'file': filename, 'line': getattr(node, 'lineno', 1)},
    }


def _number(node, constants=None):
    constants = constants or {}
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        value = float(node.value)
    elif isinstance(node, ast.UnaryOp) and isinstance(
        node.op, (ast.UAdd, ast.USub)
    ):
        value = _number(node.operand, constants)
        if isinstance(node.op, ast.USub):
            value = -value
    elif isinstance(node, ast.Name) and node.id in constants:
        value = constants[node.id]
    elif isinstance(node, ast.Name) and node.id == 'pi':
        value = math.pi
    elif isinstance(node, ast.BinOp) and isinstance(
        node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)
    ):
        left = _number(node.left, constants)
        right = _number(node.right, constants)
        try:
            value = _BINARY_OPS[type(node.op)](left, right)
        except ZeroDivisionError as exc:
            raise ProgramSubsetError('division by zero') from exc
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == 'math'
        and node.func.attr in _PURE_MATH
        and len(node.args) == 1
        and not node.keywords
    ):
        try:
            value = _PURE_MATH[node.func.attr](_number(node.args[0], constants))
        except ValueError as exc:
            raise ProgramSubsetError(str(exc)) from exc
    elif (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == 'math'
        and node.attr == 'pi'
    ):
        value = math.pi
    else:
        raise ProgramSubsetError('expected a numeric literal')
    if not math.isfinite(value):
        raise ProgramSubsetError('numeric values must be finite')
    return value


def _text(node, texts=None):
    """Return a frame name given as a string literal or a known text name."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and texts and node.id in texts:
        return texts[node.id]
    raise ProgramSubsetError(
        'the frame name is not a fixed text; it is only known '
        'while the program runs'
    )


def _known_text(node, texts):
    """Return the string a literal or text name holds, else None."""
    try:
        return _text(node, texts)
    except ProgramSubsetError:
        return None


def _literal(node, constants=None):
    if isinstance(node, ast.Constant) and type(node.value) in (
        bool,
        int,
        float,
        str,
    ):
        return node.value
    return _number(node, constants)


def _static_argument(node, constants=None):
    if isinstance(node, ast.Constant) and node.value is None:
        return None
    if isinstance(node, (ast.Tuple, ast.List)):
        return tuple(_static_argument(item, constants) for item in node.elts)
    return _literal(node, constants)


def _unit(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == 'ureg'
    ):
        return node.attr
    if isinstance(node, ast.Constant) and node.value is None:
        return None
    raise ProgramSubsetError('unit must be a string, ureg attribute, or None')


def _subscript_elements(node):
    if not isinstance(node, ast.Subscript) or not isinstance(
        node.value, ast.Name
    ):
        raise ProgramSubsetError('target must be a p[...] or j[...] waypoint')
    contents = node.slice
    # Python 3.8 wraps the slice in Index; newer versions do not.
    if hasattr(ast, 'Index') and isinstance(contents, ast.Index):
        contents = contents.value
    if isinstance(contents, (ast.Tuple, ast.List)):
        return node.value.id, list(contents.elts)
    return node.value.id, [contents]


def _target(node, constants=None, texts=None):
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ('Pose', 'p', 'Joints', 'j')
    ):
        pose = node.func.id in ('Pose', 'p')
        names = (
            ('x', 'y', 'z', 'a', 'b', 'c', 'frame')
            if pose
            else ('j1', 'j2', 'j3', 'j4', 'j5', 'j6')
        )
        if len(node.args) > len(names) or (
            node.func.id in ('p', 'j') and node.args and len(node.args) < 6
        ):
            raise ProgramSubsetError('unsupported waypoint arguments')
        values = {name: 0.0 for name in names[:6]}
        if pose:
            values['frame'] = ''
        for name, arg in zip(names, node.args):
            values[name] = arg
        for keyword in node.keywords:
            if (
                keyword.arg not in names
                or keyword.arg in names[: len(node.args)]
            ):
                raise ProgramSubsetError('unsupported waypoint argument')
            values[keyword.arg] = keyword.value
        frame = values.get('frame', '')
        if frame:
            frame = _text(frame, texts)
        numbers = [
            _number(value, constants) if isinstance(value, ast.AST) else value
            for value in (values[name] for name in names[:6])
        ]
        return ProgramTarget(
            'pose' if pose else 'joints',
            tuple(numbers),
            frame if pose else '',
        )
    prefix, elements = _subscript_elements(node)
    if prefix == 'j':
        if len(elements) != 6:
            raise ProgramSubsetError(
                'joint waypoint must contain exactly 6 values'
            )
        return ProgramTarget(
            'joints',
            tuple(_number(item, constants) for item in elements),
        )
    if prefix != 'p':
        raise ProgramSubsetError('target must use p[...] or j[...]')
    if len(elements) not in (6, 7):
        raise ProgramSubsetError(
            'pose waypoint must contain 6 values and an optional frame name'
        )
    frame = ''
    if len(elements) == 7:
        frame = _text(elements[-1], texts)
    return ProgramTarget(
        'pose', tuple(_number(item, constants) for item in elements[:6]), frame
    )


def _set_units(call, units):
    names = ('linear', 'angular', 'time')
    values = dict(units)
    if len(call.args) > 3:
        raise ProgramSubsetError(
            'set_units accepts at most three positional arguments'
        )
    for name, node in zip(names, call.args):
        value = _unit(node)
        if value is not None:
            values[name] = value
    for keyword in call.keywords:
        if keyword.arg not in names or keyword.arg is None:
            raise ProgramSubsetError('unsupported set_units keyword')
        value = _unit(keyword.value)
        if value is not None:
            values[keyword.arg] = value
    return values


def parse_simple_program(
    source,
    filename='<memory>',
    *,
    default_linear_unit='m',
    default_angular_unit='rad',
    default_time_unit='s',
    default_user_frame='',
    default_tool_frame='',
):
    """Parse the previewable motion subset without executing *source*.

    Coordinates are returned in ROS units (meters and radians).  When an
    unsupported statement is encountered inside ``main``, the preview remains
    a valid prefix but ``complete`` is false and a source-located diagnostic is
    included.
    """
    try:
        module = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        node = type('SyntaxLocation', (), {'lineno': exc.lineno or 1})()
        diagnostic = _diagnostic(filename, node, exc.msg, 'syntax_error')
        return SimpleProgram(
            (),
            (diagnostic,),
            False,
            False,
            filename,
            default_linear_unit,
            default_angular_unit,
        )

    units = dict(
        linear=default_linear_unit,
        angular=default_angular_unit,
        time=default_time_unit,
    )
    waypoints = {}
    constants = {}
    # Names that hold a string, e.g. FRAME = "table", usable as frame names.
    texts = {}
    main = None
    diagnostics = []

    for statement in module.body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(statement, ast.Expr) and isinstance(
            statement.value, ast.Call
        ):
            call = statement.value
            if isinstance(call.func, ast.Name) and call.func.id == 'set_units':
                try:
                    units = _set_units(call, units)
                except ProgramSubsetError as exc:
                    diagnostics.append(
                        _diagnostic(filename, statement, str(exc))
                    )
                continue
        if (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
        ):
            name = statement.targets[0].id
            text = _known_text(statement.value, texts)
            texts.pop(name, None)
            if text is not None:
                texts[name] = text
                constants.pop(name, None)
                waypoints.pop(name, None)
                continue
            try:
                waypoints[name] = _target(statement.value, constants, texts)
                constants.pop(name, None)
            except ProgramSubsetError as target_error:
                try:
                    constants[name] = _number(statement.value, constants)
                    waypoints.pop(name, None)
                except ProgramSubsetError:
                    if isinstance(statement.value, ast.Subscript):
                        diagnostics.append(
                            _diagnostic(filename, statement, str(target_error))
                        )
                    elif any(
                        isinstance(node, ast.Call)
                        for node in ast.walk(statement.value)
                    ):
                        diagnostics.append(
                            _diagnostic(
                                filename,
                                statement,
                                'a value set outside main() is only known while the '
                                'program runs',
                            )
                        )
                    constants.pop(name, None)
                    waypoints.pop(name, None)
            continue
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if statement.name == 'main':
                main = statement
            continue
        # A module docstring and harmless constants do not affect motion.
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        ):
            continue
        diagnostics.append(
            _diagnostic(
                filename,
                statement,
                'code outside main() cannot be previewed',
            )
        )

    if units['linear'] not in _LINEAR_TO_M:
        diagnostics.append(
            _diagnostic(
                filename,
                main or module,
                f"unsupported linear unit {units['linear']!r}",
            )
        )
    if units['angular'] not in _ANGULAR_TO_RAD:
        diagnostics.append(
            _diagnostic(
                filename,
                main or module,
                f"unsupported angular unit {units['angular']!r}",
            )
        )
    if main is None:
        diagnostics.append(
            _diagnostic(filename, module, 'program has no main() function')
        )
    if diagnostics:
        return SimpleProgram(
            (),
            tuple(diagnostics),
            False,
            False,
            filename,
            units['linear'],
            units['angular'],
        )

    linear_scale = _LINEAR_TO_M[units['linear']]
    angular_scale = _ANGULAR_TO_RAD[units['angular']]
    moves: List[ProgramMove] = []
    occurrences = {}
    local_names = {
        target.id
        for statement in ast.walk(main)
        for target in (
            statement.targets
            if isinstance(statement, ast.Assign)
            else (statement.target,) if isinstance(statement, ast.For) else ()
        )
        if isinstance(target, ast.Name)
    }
    for name in local_names:
        constants.pop(name, None)
        waypoints.pop(name, None)
        texts.pop(name, None)
    frame_poses = {'user': {}, 'tool': {}}
    active_frames = {
        'user': default_user_frame,
        'tool': default_tool_frame,
    }
    complete = True
    exited = False
    first_move_state = None

    def scaled(target):
        scales = (
            (linear_scale,) * 3 + (angular_scale,) * 3
            if target.kind == 'pose'
            else (angular_scale,) * 6
        )
        return ProgramTarget(
            target.kind,
            tuple(value * scale for value, scale in zip(target.values, scales)),
            target.frame,
        )

    def resolve_target(node):
        if isinstance(node, ast.Name):
            if node.id not in waypoints:
                raise ProgramSubsetError(
                    f'waypoint {node.id!r} is not a static p[...] or j[...] '
                    'assignment'
                )
            return scaled(waypoints[node.id])
        return scaled(_target(node, constants, texts))

    def frame_name(node):
        if isinstance(node, ast.Constant) and node.value is None:
            return ''
        return _text(node, texts)

    def frame_command(call):
        command = call.func.id
        frame_kind = 'user' if 'user' in command else 'tool'
        if command.startswith('change_'):
            if len(call.args) != 1 or call.keywords:
                raise ProgramSubsetError(f'{command} requires one frame name')
            name = frame_name(call.args[0])
            if (
                name
                and name in frame_poses[frame_kind]
                and (frame_poses[frame_kind][name] is None)
            ):
                raise ProgramSubsetError(f'frame {name!r} was cleared')
            active_frames[frame_kind] = name
            return
        if not 1 <= len(call.args) <= 2:
            raise ProgramSubsetError(f'{command} requires a frame name')
        name = frame_name(call.args[0])
        if not name:
            raise ProgramSubsetError('frame definition requires a name')
        if name == ('world' if frame_kind == 'user' else 'none'):
            raise ProgramSubsetError(f'frame name {name!r} is reserved')
        parts = {'pose': call.args[1]} if len(call.args) == 2 else {}
        for keyword in call.keywords:
            if keyword.arg not in ('pose', 'position', 'orientation'):
                raise ProgramSubsetError('unsupported frame argument')
            if keyword.arg in parts:
                raise ProgramSubsetError('duplicate frame argument')
            parts[keyword.arg] = keyword.value
        if not parts or all(
            isinstance(node, ast.Constant) and node.value is None
            for node in parts.values()
        ):
            frame_poses[frame_kind][name] = None
            if active_frames[frame_kind] == name:
                active_frames[frame_kind] = ''
            return
        values = [0.0] * 6
        for part in ('pose', 'position', 'orientation'):
            node = parts.get(part)
            if node is None or (
                isinstance(node, ast.Constant) and node.value is None
            ):
                continue
            target = resolve_target(node)
            if target.kind != 'pose':
                raise ProgramSubsetError('frame definition requires p[...]')
            if part == 'position':
                values[:3] = target.values[:3]
            elif part == 'orientation':
                values[3:] = target.values[3:]
            else:
                values[:] = target.values
        frame_poses[frame_kind][name] = ProgramTarget('pose', tuple(values))

    def pure_argument(node):
        if isinstance(node, ast.Name) and node.id in texts:
            return texts[node.id]
        try:
            return _literal(node, constants)
        except ProgramSubsetError:
            return resolve_target(node)

    statements = list(main.body)
    index = 0
    while index < len(statements):
        statement = statements[index]
        index += 1
        if isinstance(statement, tuple):
            name, value = statement
            waypoints.pop(name, None)
            texts.pop(name, None)
            constants[name] = value
            continue
        if isinstance(statement, ast.For):
            try:
                if (
                    not isinstance(statement.target, ast.Name)
                    or not isinstance(statement.iter, ast.Call)
                    or not isinstance(statement.iter.func, ast.Name)
                    or statement.iter.func.id != 'range'
                    or statement.iter.keywords
                    or statement.orelse
                    or not 1 <= len(statement.iter.args) <= 3
                ):
                    raise ProgramSubsetError(
                        'only bounded range() loops are supported'
                    )
                bounds = [
                    _number(arg, constants) for arg in statement.iter.args
                ]
                if any(not value.is_integer() for value in bounds):
                    raise ProgramSubsetError('range() bounds must be integers')
                values = range(*map(int, bounds))
                if (
                    len(statements) + len(values) * (len(statement.body) + 1)
                    > _MAX_EXPANDED_STATEMENTS
                ):
                    raise ProgramSubsetError(
                        'preview loop expansion is too large'
                    )
                expanded = []
                for value in values:
                    expanded.append((statement.target.id, float(value)))
                    expanded.extend(statement.body)
                statements[index:index] = expanded
            except (ProgramSubsetError, ValueError, OverflowError) as exc:
                diagnostics.append(_diagnostic(filename, statement, str(exc)))
                complete = False
                break
            continue
        if isinstance(statement, ast.Pass):
            continue
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        ):
            continue
        if (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
        ):
            name = statement.targets[0].id
            text = _known_text(statement.value, texts)
            texts.pop(name, None)
            if text is not None:
                texts[name] = text
                waypoints.pop(name, None)
                constants.pop(name, None)
                continue
            try:
                target = (
                    waypoints[statement.value.id]
                    if isinstance(statement.value, ast.Name)
                    and statement.value.id in waypoints
                    else _target(statement.value, constants, texts)
                )
                waypoints[name] = target
                constants.pop(name, None)
                continue
            except ProgramSubsetError:
                try:
                    value = _number(statement.value, constants)
                    constants[name] = value
                    waypoints.pop(name, None)
                    continue
                except ProgramSubsetError:
                    waypoints.pop(name, None)
                    constants.pop(name, None)
                    diagnostics.append(
                        _diagnostic(
                            filename,
                            statement,
                            'this value is only known while the program runs',
                        )
                    )
                    complete = False
                    break
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Name)
            and statement.value.func.id == 'exit'
            and not statement.value.args
            and not statement.value.keywords
        ):
            exited = True
            break
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Name)
            and statement.value.func.id == 'set_units'
        ):
            try:
                units = _set_units(statement.value, units)
                if units['linear'] not in _LINEAR_TO_M:
                    raise ProgramSubsetError(
                        f"unsupported linear unit {units['linear']!r}"
                    )
                if units['angular'] not in _ANGULAR_TO_RAD:
                    raise ProgramSubsetError(
                        f"unsupported angular unit {units['angular']!r}"
                    )
                linear_scale = _LINEAR_TO_M[units['linear']]
                angular_scale = _ANGULAR_TO_RAD[units['angular']]
            except ProgramSubsetError as exc:
                diagnostics.append(_diagnostic(filename, statement, str(exc)))
                complete = False
                break
            continue
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Name)
            and statement.value.func.id
            in (
                'set_user_frame',
                'change_user_frame',
                'set_tool_frame',
                'change_tool_frame',
            )
        ):
            try:
                frame_command(statement.value)
            except ProgramSubsetError as exc:
                diagnostics.append(_diagnostic(filename, statement, str(exc)))
                complete = False
                break
            continue
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Name)
            and statement.value.func.id == 'set_path_blending'
        ):
            call = statement.value
            try:
                if (
                    len(call.args) != 1
                    or call.keywords
                    or _literal(call.args[0], constants) is not False
                ):
                    raise ProgramSubsetError(
                        'blended motion requires sequence planning'
                    )
            except ProgramSubsetError as exc:
                diagnostics.append(_diagnostic(filename, statement, str(exc)))
                complete = False
                break
            continue
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Name)
            and statement.value.func.id in _NON_MOTION_CALLS
        ):
            try:
                for node in statement.value.args:
                    pure_argument(node)
                for keyword in statement.value.keywords:
                    if keyword.arg is None:
                        raise ProgramSubsetError(
                            'expanded keyword arguments are unsupported'
                        )
                    pure_argument(keyword.value)
            except ProgramSubsetError as exc:
                diagnostics.append(_diagnostic(filename, statement, str(exc)))
                complete = False
                break
            continue
        if not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Call)
            and isinstance(statement.value.func, ast.Name)
            and statement.value.func.id
            in ('movej', 'movel', 'movec', 'run_gcode')
        ):
            diagnostics.append(
                _diagnostic(
                    filename,
                    statement,
                    'only moves, frame changes and range() loops can be '
                    'previewed',
                )
            )
            complete = False
            break
        call = statement.value
        kind = call.func.id
        if kind == 'run_gcode':
            try:
                if len(call.args) > len(_RUN_GCODE_ARGS):
                    raise ProgramSubsetError('run_gcode has too many arguments')
                path_nodes = list(call.args[:1]) + [
                    keyword.value
                    for keyword in call.keywords
                    if keyword.arg == 'path'
                ]
                if len(path_nodes) != 1:
                    raise ProgramSubsetError('run_gcode requires a file path')
                try:
                    path = _literal(path_nodes[0], constants)
                except ProgramSubsetError as exc:
                    raise ProgramSubsetError(
                        'run_gcode path must be a fixed string'
                    ) from exc
                if not isinstance(path, str):
                    raise ProgramSubsetError(
                        'run_gcode path must be a fixed string'
                    )
                for arg in call.args[1:]:
                    _static_argument(arg, constants)
                for keyword in call.keywords:
                    if (
                        keyword.arg not in _RUN_GCODE_ARGS
                        or keyword.arg in _RUN_GCODE_ARGS[: len(call.args)]
                    ):
                        raise ProgramSubsetError(
                            'unsupported run_gcode argument'
                        )
                    if keyword.arg != 'path':
                        _static_argument(keyword.value, constants)
            except ProgramSubsetError as exc:
                diagnostics.append(_diagnostic(filename, statement, str(exc)))
                complete = False
                break
            if len(moves) >= _MAX_PREVIEW_MOVES:
                diagnostics.append(
                    _diagnostic(
                        filename, statement, 'preview move limit reached'
                    )
                )
                complete = False
                break
            occurrences[statement.lineno] = (
                occurrences.get(statement.lineno, 0) + 1
            )
            moves.append(
                ProgramMove(
                    kind,
                    ProgramTarget('gcode', ()),
                    statement.lineno,
                    occurrences[statement.lineno],
                    parameters={'path': path},
                    user_frame=active_frames['user'],
                    tool_frame=active_frames['tool'],
                    user_frame_pose=frame_poses['user'].get(
                        active_frames['user']
                    ),
                    tool_frame_pose=frame_poses['tool'].get(
                        active_frames['tool']
                    ),
                )
            )
            if first_move_state is None:
                first_move_state = (
                    dict(units),
                    dict(active_frames),
                    moves[0].user_frame_pose,
                    moves[0].tool_frame_pose,
                )
            continue
        expected_targets = 2 if kind == 'movec' else 1
        if len(call.args) != expected_targets:
            diagnostics.append(
                _diagnostic(
                    filename,
                    statement,
                    f'{kind} requires exactly {expected_targets} '
                    f'target{"s" if expected_targets == 2 else ""}',
                )
            )
            complete = False
            break
        try:
            targets = [resolve_target(node) for node in call.args]
            interim, target = targets if kind == 'movec' else (None, targets[0])
            parameters = {}
            for keyword in call.keywords:
                if keyword.arg is None:
                    raise ProgramSubsetError(
                        'expanded keyword arguments are unsupported'
                    )
                parameters[keyword.arg] = _literal(keyword.value, constants)
            if parameters.get('probe', 0):
                raise ProgramSubsetError(
                    'a probing move ends on contact, so the path after it '
                    'is not known'
                )
        except ProgramSubsetError as exc:
            diagnostics.append(_diagnostic(filename, statement, str(exc)))
            complete = False
            break
        occurrences[statement.lineno] = occurrences.get(statement.lineno, 0) + 1
        if len(moves) >= _MAX_PREVIEW_MOVES:
            diagnostics.append(
                _diagnostic(filename, statement, 'preview move limit reached')
            )
            complete = False
            break
        moves.append(
            ProgramMove(
                kind,
                target,
                statement.lineno,
                occurrences[statement.lineno],
                parameters=parameters,
                interim=interim,
                user_frame=active_frames['user'],
                tool_frame=active_frames['tool'],
                user_frame_pose=frame_poses['user'].get(active_frames['user']),
                tool_frame_pose=frame_poses['tool'].get(active_frames['tool']),
                target_name=(
                    call.args[-1].id
                    if isinstance(call.args[-1], ast.Name)
                    else ''
                ),
            )
        )
        if first_move_state is None:
            first_move_state = (
                dict(units),
                dict(active_frames),
                moves[0].user_frame_pose,
                moves[0].tool_frame_pose,
            )

    if (
        complete
        and not exited
        and moves
        and first_move_state
        != (
            dict(units),
            dict(active_frames),
            frame_poses['user'].get(active_frames['user']),
            frame_poses['tool'].get(active_frames['tool']),
        )
    ):
        diagnostics.append(
            _diagnostic(
                filename,
                main,
                'loop iteration 2 starts with different units or frames; '
                'loop closure is not previewed',
            )
        )
        complete = False

    if moves and moves[0].target.kind == 'pose':
        diagnostics.append(
            {
                'kind': 'state_dependent_start',
                'severity': 'warning',
                'message': (
                    'For a repeatable path, begin with movej() to a joint '
                    'waypoint. A Cartesian first waypoint can select a different '
                    'robot configuration after jogging, so its preview is '
                    'conditional.'
                ),
                'source': {
                    'file': filename,
                    'line': moves[0].line,
                    'occurrence': moves[0].occurrence,
                },
            }
        )

    return SimpleProgram(
        tuple(moves),
        tuple(diagnostics),
        complete,
        complete and not exited,
        filename,
        units['linear'],
        units['angular'],
    )
