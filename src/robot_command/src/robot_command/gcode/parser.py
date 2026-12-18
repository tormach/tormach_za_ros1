"""G-code front end for run_gcode: the motion subset G0/G1/G2/G3.

Supported: G0/G1/G2/G3 in the XY plane (G17) incl. helical arcs, I/J centres (G91.1 incremental,
the default, or G90.1 absolute), G20/G21, G90/G91, F (units/min), comments, N numbers.
Tool vectors (5-axis, an extension: LinuxCNC has no tool-vector words; it follows Fanuc-style
"G1 X Y Z I J K"): on G0 and G1, I J K give the direction of the tool axis from the tool tip back
toward the flange (a tool pointing straight down along the user frame's -Z is 0, 0, 1; only the
direction counts). The vector is modal: it holds for the following G0/G1/G2/G3 moves until the next
I J K on a G0/G1; on G2/G3, I and J stay the arc centre and the arc keeps the tool vector it
inherits (K on an arc is ignored, as before). Move.vec is the tool vector at the end of the move,
None for a move of a program that has not set one (the tool points straight down).
Path control modes, as PathPilot's interpreter: G64 [P] blends corners without stopping, staying within P
of the programmed path (no P, or P0: the default tolerance, PathPilot's 0.002 in); G61 (exact path) stops
at corners; G61.1 (exact stop) stops at the end of every move; G64.1 is treated as G64. The mode is
recorded per move (Move.path_mode); a program that sets none blends with the default tolerance, like
PathPilot (G64 at start-up). G64's Q (naive-CAM), R (contour) and L (smoothing set) words are ignored with
a note.
Output switching, the LinuxCNC words: M3 and M4 (tool on; M4 counts as on, there is no direction)
and M5 (tool off) switch the digital output run_gcode is given as tool_output; M64 P<n> and M65 P<n>
switch digital output n on and off (n as set_digital_out counts the outputs: 1 to their number, not
LinuxCNC's 0-based numbering). Each ends the operation: the robot stops at the end of the move
before the word, the output is switched, and the next operation starts from there. The switch is
recorded in the event (Program.events[...]['io']: dict(kind='tool' | 'output', on, nr), None for
an event without one). M62/M63 (switched during the motion, without a stop) raise GCodeError: the
robot cannot switch within a planned path yet. S with M3/M4 is ignored.
Fanuc-posted 5-axis files: G43.5 (tool center point control with tool vectors) is ignored with a
warning, as run_gcode always moves the tool tip; G43.4 (the same with rotary axis angles A/B/C)
raises GCodeError asking for a tool-vector post.
Ignored with a note: G43/G49 (tool length: use a tool frame), G41.2/G42.2 (PathPilot centerline
compensation, wear only: no tool table on the robot), G54-G59 (the active user frame places
the program), G30 (warning), other M/S/T/D and non-motion words. Anything else that would change
the motion (G18/G19 arcs, R-form arcs, G28, cutter compensation, canned cycles, inverse-time feed,
rotary axes) raises GCodeError rather than being guessed.

Motion starts only once X, Y and Z have all been programmed: a G-code program does not know where the
robot is, so a leading "G0 X Y" is collected as the start position instead of a move at an assumed Z.

Operations: a new operation starts at a Fusion-style section header comment ("N10 (Trace)") or at any
non-motion word (tool change, spindle, coolant, M-code) after motion has started.
"""

import math
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

TOKEN = re.compile(r'([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))')
SECTION = re.compile(r'^\s*N\d+\s*\(([^)]*)\)')
# LinuxCNC interp_tolerances.hh (PathPilot does not override them in its INI)
RADIUS_TOLERANCE_IN = 0.0002  # smaller arcs become lines
SPIRAL_ABS_TOL_IN = (
    1.0  # CENTER_ARC_RADIUS_TOLERANCE: start/end radius difference
)
SPIRAL_REL_TOL = 0.75  # ... relative to the larger radius
SPIRAL_WARN = 0.05  # warn above this fraction of either
CIRCLE_FUZZ = 1e-6  # radians; LinuxCNC (posemath CIRCLE_FUZZ): an arc angle below this is a full circle
_IGNORED_G = {
    '17',
    '40',
    '49',
    '50',
    '80',
    '94',
    '90.1',
    '91.1',
    '90',
    '91',
    '20',
    '21',
    '0',
    '1',
    '2',
    '3',
    '30',
    '43',
    '43.5',
    '54',
    '55',
    '56',
    '57',
    '58',
    '59',
    '61',
    '61.1',
    '64',
    '64.1',
    '41.2',
    '42.2',
}
# path_mode values: ('blend', tol or None = default tolerance), ('exact_path',), ('exact_stop',)
DEFAULT_PATH_MODE = ('blend', None)
# output switches: M word -> (kind, on); 'tool' is the output run_gcode is given as tool_output,
# 'output' the digital output of the P word
IO_M = {
    '3': ('tool', True),
    '4': ('tool', True),
    '5': ('tool', False),
    '64': ('output', True),
    '65': ('output', False),
}


class GCodeError(Exception):
    """The G-code file uses something run_gcode cannot follow."""


@dataclass
class Move:
    kind: str  # 'rapid' | 'feed' | 'arc'
    start: Tuple[float, float, float]
    end: Tuple[float, float, float]
    feed: Optional[float]  # program units per minute (None for rapids)
    line: int
    op: int
    centre: Optional[Tuple[float, float]] = None
    sweep: Optional[float] = None  # signed radians (+ = counter-clockwise)
    path_mode: tuple = (
        DEFAULT_PATH_MODE  # how this move ends: see DEFAULT_PATH_MODE
    )
    vec: Optional[Tuple[float, float, float]] = (
        None  # tool vector (unit, tip toward flange) at the end; None: straight down
    )
    vec_start: Optional[Tuple[float, float, float]] = None  # ... at the start


@dataclass
class Program:
    moves: List[Move]
    units: str  # 'inch' | 'mm'
    notes: List[dict] = field(default_factory=list)  # {line, level, text}
    events: List[dict] = field(
        default_factory=list
    )  # non-motion words: {before_op, line, text, io} (io: an output switch, see IO_M, or None)
    op_names: dict = field(default_factory=dict)


def _norm_g(v):
    return '%g' % float(v)


def _io_word(words, consumed, n):
    """The output switch of a block's M words (IO_M): dict(kind, on, nr) or None. M62/M63
    (switched during the motion) raise GCodeError; so do M64/M65 without a valid P, and more than
    one switch on a line."""
    ms = [_norm_g(v) for k, v in words if k == 'M']
    for m in ms:
        if m in ('62', '63'):
            raise GCodeError(
                f'line {n}: M{m} is not supported by run_gcode (switching an output during a '
                'move is not possible yet); M64/M65 and M3/M5 stop the robot and switch'
            )
    found = [m for m in ms if m in IO_M]
    if not found:
        return None
    if len(found) > 1:
        raise GCodeError(f'line {n}: one of M3/M4/M5/M64/M65 per line')
    kind, on = IO_M[found[0]]
    if kind == 'tool':
        return dict(kind='tool', on=on, nr=None)
    ps = [float(v) for k, v in words if k == 'P' and 'P' not in consumed]
    if not ps:
        raise GCodeError(
            f'line {n}: M{found[0]} needs P (the digital output number)'
        )
    if ps[0] != int(ps[0]) or ps[0] < 1:
        raise GCodeError(
            f'line {n}: M{found[0]} P must be a digital output number (1 or more)'
        )
    return dict(kind='output', on=on, nr=int(ps[0]))


def parse(path) -> Program:
    text = open(path, errors='replace').read().splitlines()
    moves, notes, events, op_names = [], [], [], {}
    units, absolute, arc_abs, motion, feed = None, True, False, None, None
    pos = [None, None, None]
    op, op_has_motion = 0, False
    path_mode = DEFAULT_PATH_MODE
    vec = None  # the modal tool vector (unit), None until a G0/G1 gives I J K
    for n, raw in enumerate(text, 1):
        up = raw.upper()
        sec = SECTION.match(up)
        if sec:
            if op_has_motion:
                op += 1
                op_has_motion = False
            op_names[op] = SECTION.match(raw).group(1).strip()
        line = re.sub(r'\([^)]*\)', '', up).split(';')[0].strip()
        if not line or line == '%':
            continue
        words = TOKEN.findall(line)
        gs = [_norm_g(v) for k, v in words if k == 'G']
        if '43.4' in gs:
            raise GCodeError(
                f'line {n}: G43.4 (tool center point control with rotary axis angles) is not '
                'supported by run_gcode: post the toolpath with tool vectors (G43.5 style, '
                'G1 X Y Z I J K)'
            )
        for g in gs:
            if g not in _IGNORED_G:
                raise GCodeError(
                    f'line {n}: G{g} is not supported by run_gcode'
                )
        if '20' in gs:
            units = 'inch'
        if '21' in gs:
            units = 'mm'
        if '90' in gs:
            absolute = True
        if '91' in gs:
            absolute = False
        if '90.1' in gs:
            arc_abs = True
        if '91.1' in gs:
            arc_abs = False
        if '30' in gs:
            notes.append(
                dict(
                    line=n,
                    level='warning',
                    text='G30 (go to predefined position) ignored',
                )
            )
            continue  # its XYZ words are an intermediate point: skip the block
        consumed = set()
        if '43.5' in gs:
            notes.append(
                dict(
                    line=n,
                    level='warning',
                    text='G43.5 (tool center point control) ignored: run_gcode always moves the '
                    'tool tip, the tool length comes from the tool frame',
                )
            )
            consumed |= {'H'}
        if '43' in gs or '49' in gs:
            notes.append(
                dict(
                    line=n,
                    level='info',
                    text='tool length offset ignored (use a tool frame)',
                )
            )
            consumed |= {'H'}
        if any(g in gs for g in ('54', '55', '56', '57', '58', '59')):
            notes.append(
                dict(
                    line=n,
                    level='info',
                    text='work offset ignored (the active user frame is used)',
                )
            )
        if '41.2' in gs or '42.2' in gs:
            # PathPilot centerline compensation: the path is the tool centre, only tool-table wear is
            # applied - the robot has no tool table, so the path is followed as programmed
            notes.append(
                dict(
                    line=n,
                    level='info',
                    text='centerline cutter compensation (wear only) ignored',
                )
            )
            consumed |= {'D'}
        if '61' in gs:
            path_mode = ('exact_path',)
        if '61.1' in gs:
            path_mode = ('exact_stop',)
        if '64' in gs or '64.1' in gs:
            consumed |= {'P', 'Q', 'R', 'L'}
            pw = {k: float(v) for k, v in words if k in 'PQRL'}
            if pw.get('P', 0.0) < 0:
                raise GCodeError(
                    f'line {n}: G64 P (blend tolerance) cannot be negative'
                )
            if pw.get('P', 0.0) > 0:
                path_mode = ('blend', pw['P'])
            else:
                path_mode = ('blend', None)
                if 'P' in pw:
                    notes.append(
                        dict(
                            line=n,
                            level='info',
                            text='G64 P0 (no tolerance limit) uses the default '
                            'blend tolerance',
                        )
                    )
            extra = [k for k in 'QRL' if k in pw]
            if extra or '64.1' in gs:
                notes.append(
                    dict(
                        line=n,
                        level='info',
                        text=('G64.1 treated as G64; ' if '64.1' in gs else '')
                        + (
                            'ignored: '
                            + ', '.join(f'{k}{pw[k]:g}' for k in extra)
                            if extra
                            else ''
                        ),
                    )
                )
        if 'R' in consumed:
            words = [(k, v) for k, v in words if k != 'R']
        other = [
            f'{k}{v}' for k, v in words if k in 'MSTDHLPQ' and k not in consumed
        ]
        if other:
            if op_has_motion:
                op += 1
                op_has_motion = False
            events.append(
                dict(
                    before_op=op,
                    line=n,
                    text=' '.join(other),
                    io=_io_word(words, consumed, n),
                )
            )
        for k, v in words:
            if k in 'ABCUVW':
                raise GCodeError(
                    f'line {n}: axis word {k} is not supported yet'
                )
            if k == 'R':
                raise GCodeError(
                    f'line {n}: R-form arcs are not supported yet (use I/J)'
                )
            if k == 'F':
                feed = float(v)
                if feed <= 0:
                    raise GCodeError(f'line {n}: feed must be positive')
        for g in gs:
            if g in ('0', '1', '2', '3'):
                motion = g
        w = {k: float(v) for k, v in words if k in 'XYZIJK'}
        if not any(k in w for k in 'XYZ'):
            continue
        if units is None:
            raise GCodeError(f'line {n}: motion before G20/G21 (units unknown)')
        if motion is None:
            raise GCodeError(
                f'line {n}: coordinates without a motion mode (G0/G1/G2/G3)'
            )
        new = list(pos)
        for i, k in enumerate('XYZ'):
            if k in w:
                new[i] = w[k] if absolute or pos[i] is None else pos[i] + w[k]
        vec_start = vec
        if motion in ('0', '1') and any(k in w for k in 'IJK'):
            v = [w.get(k, 0.0) for k in 'IJK']
            norm = math.sqrt(sum(x * x for x in v))
            if norm < 1e-9:
                raise GCodeError(
                    f'line {n}: the tool vector I J K must not be zero'
                )
            vec = tuple(x / norm for x in v)
        if None in pos:
            if motion != '0':
                raise GCodeError(
                    f'line {n}: feed move before X, Y and Z of the start are known'
                )
            pos = new
            continue
        if motion in ('0', '1'):
            if motion == '1' and feed is None:
                raise GCodeError(f'line {n}: G1 without a feed rate')
            moves.append(
                Move(
                    'rapid' if motion == '0' else 'feed',
                    tuple(pos),
                    tuple(new),
                    None if motion == '0' else feed,
                    n,
                    op,
                    path_mode=path_mode,
                    vec=vec,
                    vec_start=vec_start,
                )
            )
        else:
            if feed is None:
                raise GCodeError(f'line {n}: arc without a feed rate')
            if 'I' not in w and 'J' not in w:
                raise GCodeError(f'line {n}: arc needs I and/or J')
            ci = w.get('I', 0.0) + (0.0 if arc_abs else pos[0])
            cj = w.get('J', 0.0) + (0.0 if arc_abs else pos[1])
            r0, r1 = math.hypot(pos[0] - ci, pos[1] - cj), math.hypot(
                new[0] - ci, new[1] - cj
            )
            # LinuxCNC (arc_data_ijk): start and end radius may differ (the arc becomes a spiral)
            inch = 1.0 if units == 'inch' else 25.4
            err, rel = abs(r0 - r1), abs(r0 - r1) / max(
                r0, r1, RADIUS_TOLERANCE_IN * inch
            )
            if err > SPIRAL_ABS_TOL_IN * inch or rel > SPIRAL_REL_TOL:
                raise GCodeError(
                    f'line {n}: radius differs too much between start and end of arc '
                    f'({r0:.4f} vs {r1:.4f})'
                )
            if (
                err > SPIRAL_WARN * SPIRAL_ABS_TOL_IN * inch
                or rel > SPIRAL_WARN * SPIRAL_REL_TOL
            ):
                notes.append(
                    dict(
                        line=n,
                        level='warning',
                        text=f'arc radius changes from {r0:.4f} to {r1:.4f}',
                    )
                )
            if max(r0, r1) < RADIUS_TOLERANCE_IN * inch:
                notes.append(
                    dict(
                        line=n,
                        level='warning',
                        text='arc radius too small, converted to a line',
                    )
                )
                moves.append(
                    Move(
                        'feed',
                        tuple(pos),
                        tuple(new),
                        feed,
                        n,
                        op,
                        path_mode=path_mode,
                        vec=vec,
                        vec_start=vec_start,
                    )
                )
                op_has_motion, pos = True, new
                continue
            a0, a1 = math.atan2(pos[1] - cj, pos[0] - ci), math.atan2(
                new[1] - cj, new[0] - ci
            )
            ccw = motion == '3'
            sweep = ((a1 - a0) if ccw else (a0 - a1)) % (2 * math.pi)
            if sweep < CIRCLE_FUZZ:
                sweep += (
                    2 * math.pi
                )  # as LinuxCNC's CircleAngle: implicit full turn
            moves.append(
                Move(
                    'arc',
                    tuple(pos),
                    tuple(new),
                    feed,
                    n,
                    op,
                    (ci, cj),
                    sweep if ccw else -sweep,
                    path_mode=path_mode,
                    vec=vec,
                    vec_start=vec_start,
                )
            )
        op_has_motion = True
        pos = new
    if units is None:
        raise GCodeError('no G20/G21: units unknown')
    if not moves:
        raise GCodeError('no motion found')
    for k in {m.op for m in moves}:
        op_names.setdefault(k, None)
    return Program(moves, units, notes, events, op_names)


def arc_points(m: Move, chord_tol, max_step_rad=math.radians(0.5)):
    """Points along an XY (helical) arc, excluding the start, spaced for chord error <= chord_tol and
    at most max_step_rad apart (so a chord's direction is within half of that of the arc's tangent).
    A start/end radius difference is spread linearly over the angle (a spiral, as LinuxCNC).
    """
    (x0, y0, z0), (x1, y1, z1), (cx, cy) = m.start, m.end, m.centre
    r = math.hypot(x0 - cx, y0 - cy)
    r1 = math.hypot(x1 - cx, y1 - cy)
    a0 = math.atan2(y0 - cy, x0 - cx)
    step = min(
        2 * math.acos(max(-1.0, 1 - chord_tol / max(r, 1e-12))), max_step_rad
    )
    n = max(2, int(math.ceil(abs(m.sweep) / max(step, 1e-6))))
    pts = [
        (
            cx + (r + (r1 - r) * k / n) * math.cos(a0 + m.sweep * k / n),
            cy + (r + (r1 - r) * k / n) * math.sin(a0 + m.sweep * k / n),
            z0 + (z1 - z0) * k / n,
        )
        for k in range(1, n + 1)
    ]
    pts[-1] = (x1, y1, z1)
    return pts
