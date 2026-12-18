import os
import time

from .constants import SLEEP_TIME
from ..rpl import Command


class RunGCode(Command):
    name = 'run_gcode'

    def __init__(
        self,
        path,
        feed_scale=1.0,
        rapid_velocity=None,
        spin=0.0,
        smoothing=0.02,
        blend_tolerance=None,
        spin_range=None,
        tool_output=None,
    ):
        super().__init__()
        self.path = path
        self.tool_output = tool_output

    def steps(self):
        """What the robot would do, in order: for each operation the joint move to its start,
        then the output switches of the file's M3/M4/M5 and M64/M65 words before it (the robot
        at rest at the start), then the operation; the switches after the last operation at the
        end. [(kind, detail)] with kind 'start' | 'output' | 'operation'."""
        from ..gcode.parser import parse

        program = parse(os.path.abspath(os.path.expanduser(self.path)))
        ops = sorted({m.op for m in program.moves})
        out = []

        def switches(events):
            for e in events:
                io = e.get('io')
                if not io:
                    continue
                if io['kind'] == 'tool':
                    if self.tool_output is None:
                        continue  # ignored with a warning, as on the robot
                    nr = self.tool_output
                else:
                    nr = io['nr']
                out.append(('output', (nr, io['on'], e['line'])))

        for op in ops:
            out.append(('start', op))
            switches(e for e in program.events if e['before_op'] == op)
            out.append(('operation', op))
        switches(e for e in program.events if e['before_op'] not in ops)
        return out

    def execute(self):
        print(f'executing run_gcode command: {self.path}')
        for kind, detail in self.steps():
            if kind == 'start':
                print(
                    f'run_gcode: joint move to the start of operation {detail}'
                )
            elif kind == 'output':
                nr, on, line = detail
                print(
                    f'run_gcode: line {line}: digital output {nr} {"on" if on else "off"}'
                )
            else:
                print(f'run_gcode: operation {detail}')
        time.sleep(SLEEP_TIME)

    def __str__(self):
        return f'{self.name}: {self.path}'
