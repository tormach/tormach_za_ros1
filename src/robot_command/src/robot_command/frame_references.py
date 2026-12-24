"""
Static check of the user and tool frame names a robot program uses.

Finds frame names written as string literals in the program source, so that a missing frame can be
reported before the program starts instead of when the robot reaches the line that uses it. Names
that are computed at run time (variables, expressions) cannot be checked and are skipped; a module
level name that is assigned a string literal exactly once (e.g. ``FRAME = "table"``) counts as a
literal.

A frame the program creates itself (set_user_frame / set_tool_frame with a literal name and a
pose) exempts only the references that follow it on the same straight-line path. A reference that
the program may or may not reach with the frame created (a creation in a branch, a loop, another
function, ...) is reported as uncertain.
"""

import ast
from typing import Iterable, List, NamedTuple, Optional, Set, Tuple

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
    # False when the program creates a frame of this name itself, but not certainly before
    # this reference
    certain: bool = True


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


class _Creation(NamedTuple):
    kind: str
    name: str
    scope: int  # id of the function (0: module) whose code creates the frame
    order: int  # in the walk, which follows evaluation order within a function
    loops: frozenset  # ids of the loops around the creation in its scope


class _Use(NamedTuple):
    reference: FrameReference
    scope: int
    order: int
    loops: frozenset
    exempt: bool  # created before on the same straight-line path


class _Scanner:
    """
    Walks a program in execution order, statement by statement, keeping the frames that are
    certainly created on the path walked so far.
    """

    def __init__(self, tree: ast.Module):
        self.uses: List[_Use] = []
        self.creations: List[_Creation] = []
        self._constants = self._find_string_constants(tree)
        self._scopes = 0
        self._loops = 0
        self._order = 0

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

    @classmethod
    def _creates(cls, node: ast.Call) -> bool:
        """
        set_user_frame(name) or with only None poses clears the frame; anything else may set it.
        """
        if any(isinstance(a, ast.Starred) for a in node.args) or any(
            k.arg is None for k in node.keywords
        ):
            return True
        poses = [
            cls._argument(node, index, keyword)
            for index, keyword in (
                (1, 'pose'),
                (2, 'position'),
                (3, 'orientation'),
            )
        ]
        return any(
            p is not None
            and not (isinstance(p, ast.Constant) and p.value is None)
            for p in poses
        )

    # statements

    def scan_module(self, tree: ast.Module):
        created = self._block(tree.body, set(), 0, frozenset())
        # module code runs before the program's functions are called
        for function in self._functions(tree.body):
            self._function(function, created)

    @classmethod
    def _functions(cls, body):
        """
        The functions defined in a block (also in its nested blocks and classes), not those
        defined inside them.
        """
        for statement in body:
            nodes = [statement]
            while nodes:
                node = nodes.pop()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    yield node
                elif isinstance(node, ast.stmt):
                    nodes.extend(
                        child
                        for child in ast.iter_child_nodes(node)
                        if isinstance(child, (ast.stmt, ast.excepthandler))
                    )
                elif isinstance(node, ast.excepthandler):
                    nodes.extend(node.body)

    def _function(self, node, created: Set[Tuple[str, str]]):
        self._scopes += 1
        scope = self._scopes
        self._block(node.body, set(created), scope, frozenset())
        for function in self._functions(node.body):
            # called at an unknown point: only what the module created is certain
            self._function(function, created)

    def _block(self, body, created, scope, loops):
        """
        Walks the statements of a block in order; returns the frames certainly created after it.
        """
        for statement in body:
            created = self._statement(statement, created, scope, loops)
        return created

    def _statement(self, node, created, scope, loops):
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            return created  # scanned on their own
        if isinstance(node, ast.If):
            self._expression(node.test, created, scope, loops)
            body = self._block(node.body, set(created), scope, loops)
            orelse = self._block(node.orelse, set(created), scope, loops)
            return body & orelse
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            header = node.test if isinstance(node, ast.While) else node.iter
            self._expression(header, created, scope, loops)
            self._loops += 1
            inner = loops | {self._loops}
            if isinstance(node, (ast.For, ast.AsyncFor)):
                self._expression(node.target, set(created), scope, inner)
            self._block(node.body, set(created), scope, inner)
            # the body may run zero times; else runs after the loop unless it breaks
            self._block(node.orelse, set(created), scope, loops)
            return created
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self._expression(item.context_expr, created, scope, loops)
            return self._block(node.body, created, scope, loops)
        if isinstance(node, ast.Try):
            body = self._block(node.body, set(created), scope, loops)
            after = self._block(node.orelse, body, scope, loops)
            for handler in node.handlers:
                after = after & self._block(
                    handler.body, set(created), scope, loops
                )
            # finally runs after any of these, with only the frames created before the try
            finally_created = self._block(
                node.finalbody, set(created), scope, loops
            )
            return after | (finally_created - created)
        # simple statements: the expressions in them in evaluation order
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._expression(child, created, scope, loops)
        return created

    # expressions

    def _expression(self, node, created, scope, loops, conditional=False):
        """
        Calls in an expression in evaluation order (arguments before the call). A frame created
        in a part that may not run (conditional) does not count as certainly created.
        """
        if isinstance(node, ast.Lambda):
            # runs at an unknown point, if at all
            self._expression(node.body, created, scope, loops, True)
            return
        if isinstance(node, ast.IfExp):
            self._expression(node.test, created, scope, loops, conditional)
            self._expression(node.body, created, scope, loops, True)
            self._expression(node.orelse, created, scope, loops, True)
            return
        if isinstance(node, ast.BoolOp):
            self._expression(node.values[0], created, scope, loops, conditional)
            for value in node.values[1:]:
                self._expression(value, created, scope, loops, True)
            return
        if isinstance(
            node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
        ):
            for child in ast.iter_child_nodes(node):
                self._expression(child, created, scope, loops, True)
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.expr, ast.comprehension, ast.keyword)):
                self._expression(child, created, scope, loops, conditional)
        if isinstance(node, ast.Call):
            self._call(node, created, scope, loops, conditional)
        elif isinstance(node, ast.Subscript):
            if _function_name(node.value) == 'p':
                elements = _subscript_elements(node)
                if len(elements) > POSE_FRAME_INDEX:
                    self._use(
                        USER,
                        elements[POSE_FRAME_INDEX],
                        node,
                        'waypoint',
                        created,
                        scope,
                        loops,
                    )

    def _call(self, node, created, scope, loops, conditional):
        function = _function_name(node.func)
        if function in FRAME_USING_COMMANDS:
            self._use(
                FRAME_USING_COMMANDS[function],
                self._argument(node, 0, 'name'),
                node,
                function,
                created,
                scope,
                loops,
            )
        elif function in POSE_FACTORIES:
            self._use(
                USER,
                self._argument(node, POSE_FRAME_INDEX, 'frame'),
                node,
                'waypoint',
                created,
                scope,
                loops,
            )
        elif function in FRAME_SETTING_COMMANDS:
            kind = FRAME_SETTING_COMMANDS[function]
            name = self._literal(self._argument(node, 0, 'name'))
            if not name:
                return
            if not self._creates(node):
                created.discard((kind, name))
                return
            self._order += 1
            self.creations.append(
                _Creation(kind, name, scope, self._order, loops)
            )
            if not conditional:
                created.add((kind, name))

    def _use(self, kind, name_node, node, usage, created, scope, loops):
        name = self._literal(name_node)
        if not name:  # '' and None select no frame
            return
        self._order += 1
        self.uses.append(
            _Use(
                FrameReference(kind, name, node.lineno, usage),
                scope,
                self._order,
                loops,
                (kind, name) in created,
            )
        )


def _may_precede(creation: _Creation, use: _Use) -> bool:
    """
    Whether the program may run the creation before the use, short of certainly doing so.
    """
    if creation.scope != use.scope:
        return True  # another function, or module code and a function
    if creation.order < use.order:
        return True  # earlier, but not on every path to the use
    return bool(creation.loops & use.loops)  # later in a loop around both


def find_frame_references(source: str) -> List[FrameReference]:
    """
    Returns the literal frame names the program uses, in source order. A reference that follows
    the program's own creation of the frame (set_user_frame("name", pose)) on the same
    straight-line path is left out; one that the program may reach before or without creating
    the frame has certain=False.
    Returns an empty list for a program that does not parse (the interpreter reports that).
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    scanner = _Scanner(tree)
    scanner.scan_module(tree)
    references = []
    for use in scanner.uses:
        if use.exempt:
            continue
        reference = use.reference
        uncertain = any(
            (c.kind, c.name) == (reference.kind, reference.name)
            and _may_precede(c, use)
            for c in scanner.creations
        )
        references.append(reference._replace(certain=not uncertain))
    return sorted(references, key=lambda r: r.line)


def find_missing_frames(
    source: str, user_frames: Iterable[str], tool_frames: Iterable[str]
) -> List[FrameReference]:
    """
    Returns the references to frames that are not in user_frames or tool_frames. A reference with
    certain=False is to a frame the program creates itself, possibly before the reference.
    """
    existing = {USER: set(user_frames), TOOL: set(tool_frames)}
    return [
        r
        for r in find_frame_references(source)
        if r.name not in existing[r.kind]
    ]
