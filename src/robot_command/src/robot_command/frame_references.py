"""
Static check of the user and tool frame names a robot program uses.

Finds frame names written as string literals in the program source, so that a missing frame can be
reported before the program starts instead of when the robot reaches the line that uses it. Names
that are computed at run time (variables, expressions) cannot be checked and are skipped; a module
level name that is assigned a string literal exactly once (e.g. ``FRAME = "table"``) counts as a
literal.
"""

import ast
from typing import Iterable, List, NamedTuple, Optional

USER = 'user'
TOOL = 'tool'

# rpl commands that need an existing frame: command -> frame kind
FRAME_USING_COMMANDS = {
    'change_user_frame': USER,
    'get_user_frame': USER,
    'change_tool_frame': TOOL,
    'get_tool_frame': TOOL,
}
# rpl commands that create a frame: command -> frame kind
FRAME_SETTING_COMMANDS = {
    'set_user_frame': USER,
    'set_tool_frame': TOOL,
}
POSE_FACTORIES = ('p', 'Pose')
POSE_FRAME_INDEX = 6  # x, y, z, a, b, c, frame


class FrameReference(NamedTuple):
    kind: str  # USER or TOOL
    name: str
    line: int
    usage: str  # the command, or 'waypoint' for the frame recorded with a pose


def _function_name(node: ast.expr) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _subscript_elements(node: ast.Subscript) -> List[ast.expr]:
    slice_ = node.slice
    if isinstance(slice_, ast.Index):  # Python < 3.9
        slice_ = slice_.value
    if isinstance(slice_, ast.Tuple):
        return slice_.elts
    return []


class _Scanner(ast.NodeVisitor):
    def __init__(self, tree: ast.Module):
        self.used: List[FrameReference] = []
        self.set: List[FrameReference] = []
        self._constants = self._find_string_constants(tree)

    @staticmethod
    def _find_string_constants(tree: ast.Module) -> dict:
        """
        Module level names assigned a string literal exactly once and never bound anywhere else.
        """
        bindings = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(
                node.ctx, (ast.Store, ast.Del)
            ):
                bindings[node.id] = bindings.get(node.id, 0) + 1
            elif isinstance(node, ast.arg):
                bindings[node.arg] = bindings.get(node.arg, 0) + 1
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                for name in node.names:
                    bindings[name] = bindings.get(name, 0) + 2
        constants = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            else:
                continue
            if (
                isinstance(target, ast.Name)
                and bindings.get(target.id) == 1
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
            ):
                constants[target.id] = value.value
        return constants

    def _literal(self, node: Optional[ast.expr]) -> Optional[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            return self._constants.get(node.id)
        return None

    @staticmethod
    def _argument(node: ast.Call, index: int, keyword: str):
        if len(node.args) > index and not any(
            isinstance(a, ast.Starred) for a in node.args[: index + 1]
        ):
            return node.args[index]
        return next((k.value for k in node.keywords if k.arg == keyword), None)

    def _add(self, references, kind, name_node, line, usage):
        name = self._literal(name_node)
        if name:  # '' and None select no frame
            references.append(FrameReference(kind, name, line, usage))

    def visit_Call(self, node: ast.Call):
        function = _function_name(node.func)
        if function in FRAME_USING_COMMANDS:
            self._add(
                self.used,
                FRAME_USING_COMMANDS[function],
                self._argument(node, 0, 'name'),
                node.lineno,
                function,
            )
        elif function in FRAME_SETTING_COMMANDS:
            self._add(
                self.set,
                FRAME_SETTING_COMMANDS[function],
                self._argument(node, 0, 'name'),
                node.lineno,
                function,
            )
        elif function in POSE_FACTORIES:
            self._add(
                self.used,
                USER,
                self._argument(node, POSE_FRAME_INDEX, 'frame'),
                node.lineno,
                'waypoint',
            )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript):
        if _function_name(node.value) == 'p':
            elements = _subscript_elements(node)
            if len(elements) > POSE_FRAME_INDEX:
                self._add(
                    self.used,
                    USER,
                    elements[POSE_FRAME_INDEX],
                    node.lineno,
                    'waypoint',
                )
        self.generic_visit(node)


def find_frame_references(source: str) -> List[FrameReference]:
    """
    Returns the literal frame names the program uses, in source order. Frames the program creates
    itself with a literal name (set_user_frame("name", ...)) are left out.
    Returns an empty list for a program that does not parse (the interpreter reports that).
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    scanner = _Scanner(tree)
    scanner.visit(tree)
    created = {(r.kind, r.name) for r in scanner.set}
    return sorted(
        (r for r in scanner.used if (r.kind, r.name) not in created),
        key=lambda r: r.line,
    )


def find_missing_frames(
    source: str, user_frames: Iterable[str], tool_frames: Iterable[str]
) -> List[FrameReference]:
    """
    Returns the references to frames that are not in user_frames or tool_frames.
    """
    existing = {USER: set(user_frames), TOOL: set(tool_frames)}
    return [
        r
        for r in find_frame_references(source)
        if r.name not in existing[r.kind]
    ]
