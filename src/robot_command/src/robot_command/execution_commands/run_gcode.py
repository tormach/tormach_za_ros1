import multiprocessing
import os
import sys
import time

import numpy as np
import PyKDL as kdl
import rospy
from tf2_geometry_msgs import transform_to_kdl

from .execute_trajectory import ExecuteTrajectory
from .move_commands import MoveCommand
from ..interfaces.notification_interface import (
    NotificationInterfaceSingleton,
    NotificationResponse,
)
from ..program_interpreter import InterpreterProcess
from ..program_interpreter.interpreter import ProgramPause
from ..rpl import Command
from ..rpl.exceptions import MovePlanningError, RobotProgramError
from ..rpl.units import force_units, ureg

UNIT_M = {'inch': 0.0254, 'mm': 0.001}


class GCodeFileError(RobotProgramError):
    pass


class GCodePlanningError(MovePlanningError):
    def __init__(self, message, failure=None):
        super().__init__(message)
        self.failure = failure


PLAN_S_PER_M = 10.0  # rough planning time per metre of G-code path on the controller PC (for the estimate)
NOTIFY_PLAN_S = (
    10.0  # show a popup while planning when the estimate is at least this long
)


def _plan_child(
    queue,
    urdf,
    name,
    program,
    to_world,
    ctx,
    ctx_hash,
    names,
    vlim,
    alim,
    opts,
    frames=None,
):
    """Runs in a forked child (no ROS calls): plan all operations, cache a complete plan, report progress
    ('op', k, n) and ('warning', message), then ('done', artifact) or ('failed', failure) or
    ('error', message). The artifact is sent to the parent, so running the plan does not depend on the
    cache. frames: (W, Ti) of to_world, for 5-axis operations (gcode.pose_ops).
    """
    from ..gcode import artifact as art_mod
    from ..gcode.kinematics import Chain
    from ..gcode.pose_ops import plan_program

    try:
        chain = Chain(urdf)
        if chain.joint_names != names:
            raise RuntimeError(
                f'robot model joints {chain.joint_names} != planning joints {names}'
            )
        plans = plan_program(
            program,
            UNIT_M[program.units],
            chain,
            to_world,
            frames,
            vlim,
            alim,
            opts,
            name,
            progress=lambda k, n: queue.put(('op', k, n)),
        )
        if plans[-1].failure:
            queue.put(('failed', plans[-1].failure))
            return
        art = art_mod.make_artifact(ctx, ctx_hash, names, plans, program, name)
        art_mod.save_cached(art, log=lambda m: queue.put(('warning', m)))
        queue.put(('done', art))
    except Exception as e:  # noqa: BLE001 - reported to the parent
        queue.put(('error', f'{type(e).__name__}: {e}'))


def _transform_pose(tr):
    t, r = tr.transform.translation, tr.transform.rotation
    return [t.x, t.y, t.z, r.x, r.y, r.z, r.w]


class RunGCode(Command, MoveCommand):
    name = 'run_gcode'

    def __init__(
        self,
        path: str,
        feed_scale: float = 1.0,
        rapid_velocity=None,
        spin=0.0,
        smoothing: float = 0.02,
        blend_tolerance=None,
        spin_range=None,
        tool_output=None,
    ):
        """
        The robot follows the toolpath in a G-code file. The G-code is not sent to a connected
        CNC machine (see pathpilot_mdi for that).

        The file is placed by the active user frame and moves the active tool frame, like movel.
        Supported: G0, G1, G2, G3 (XY plane, also helical), G20/G21, G90/G91, F, the path modes
        G64 [P], G61 and G61.1, and the output switches M3/M4/M5 and M64/M65 (below). Tool changes,
        other M-codes, G43 and work offsets are ignored; G30 and G43.5 (a Fanuc 5-axis post's tool
        center point control: run_gcode always moves the tool tip) are ignored with a warning;
        G43.4 (rotary axis angles) is an error. The tool points down along the user frame's -Z axis,
        unless the file gives tool vectors.

        Switching a tool or an output from the file: ``M3`` (or ``M4``; the robot has no spindle
        direction) switches the digital output ``tool_output`` on and ``M5`` switches it off, so a
        torch or a tool can be run from the file; ``S`` is ignored. ``M64 P<n>`` and ``M65 P<n>``
        switch digital output ``n`` on and off (``n`` as ``set_digital_out`` counts the outputs, 1
        to their number). Each of these words ends an operation: the robot stops at the end of the
        move before the word, the output is switched, and the next operation starts from there (a
        word before the first move switches before the robot moves to the start). A switch within
        a move, without a stop (``M62``/``M63``), is not possible yet and is an error naming the
        line. Without ``tool_output``, ``M3``/``M4``/``M5`` are ignored with a warning, as other
        M-codes are. The outputs keep their state when the program is stopped or fails: switch
        them off in the program's ``on_abort()`` (called on Stop, on an error and at ``exit()``).

        Tool vectors (5-axis): ``G1 X Y Z I J K`` (also G0) gives, with the point, the direction of
        the tool axis from the tool tip back toward the flange, as CAM systems post it for 5-axis
        machines (a tool pointing straight down is I0 J0 K1; only the direction counts). This is an
        extension: LinuxCNC G-code has no tool-vector words. The vector holds for the following
        moves until the next I J K on a G0/G1; on G2/G3, I and J stay the arc centre and the arc
        keeps the tool vector it inherits. An operation with tool vectors runs as one smooth path
        through its points (the blend tolerance bounds how far it departs from the straight lines
        between them), stopping at corners sharper than 20 degrees and where G61/G61.1 say so. The
        rotation of the tool about its own axis (the spin) is ``spin``: an angle holds it (counted
        from the user frame's X axis, carried along the path without twist); ``'auto'`` lets the
        planner choose it along the path to keep the joints inside their limits and away from the
        singularities, within ``spin_range`` if given. Such operations chain: each continues from
        where the previous one ends (the previous one is planned to end where the next starts
        when needed, so that an output switched between them is switched with the tool at rest);
        where that is not possible, the joint move before the operation turns the tool to the
        start pose the planner chose (a warning says so). Like any joint move it is a straight
        line in joint space: the collision check sees only what is in the collision scene, so
        add the tool and fixtures there to have it checked. Where it flips the wrist (the tool
        swings around on the way) a warning names the line. Where the joints cannot follow the
        tool's turning the speed drops; a warning names the line and point (near the wrist
        singularity too). Needs the tormach_planner's Cartesian limits (the ZA6 has them).

        Corners are handled as on a PathPilot mill: in G64 (the default) the robot rounds corners
        without stopping, staying within the blend tolerance of the programmed path (G64 P sets it,
        in program units); G61 stops at corners; G61.1 stops at the end of every move.

        Each operation in the file runs as one smooth pre-planned trajectory. The plan is computed
        the first time and cached; it is planned again automatically when the file, the frames, the
        robot model or the joint limits change. Before each operation the robot moves to its start
        with a joint move (none when the operation starts where the previous one ends); the output
        switches before the operation happen after that move, with the robot at rest at the
        operation's start, so a tool that is on is never moved or turned in place. The speed slider
        applies as usual. When planning will take a while, a notification says so; Abort there ends
        the program.

        Planning checks reach, joint limits and arm configuration along the whole path and reports
        problems with the G-code line. It does not check for collisions with the planning scene.

        :param path: G-code file, relative to the robot program's folder or absolute.
        :param feed_scale: multiplies the feed rates (F) in the file.
        :param rapid_velocity: speed for G0 moves in program units (default 500 mm/s).
        :param spin: fixed rotation of the tool about its axis, in program angle units, or
            ``'auto'`` for operations with tool vectors (see above).
        :param smoothing: S-curve smoothing time in seconds (0 = off).
        :param blend_tolerance: corner blend tolerance where the file does not give one with G64 P
            (default 0.002 inch, 0.05 mm, as PathPilot).
        :param spin_range: with ``spin='auto'``: ``(low, high)`` angles in program units the spin is
            kept within (counted from the user frame's X axis), e.g. ``(-90, 90)`` to keep a hose
            on one side. When no spin in the range can follow the path, the error names the line
            and point and says which range would work.
        :param tool_output: the digital output ``M3``/``M4`` switch on and ``M5`` switch off: a name
            from the robot's I/O settings or an output number, as ``set_digital_out`` takes it.
            It keeps its state when the program is stopped or fails: switch it off in
            ``on_abort()``.

        **Examples**

        .. code-block:: python

            change_user_frame("table")
            run_gcode("logo.nc")
            run_gcode("pocket.nc", feed_scale=0.5)
            run_gcode("cope.nc", spin='auto', spin_range=(-90, 90))  # 5-axis file with I J K
            run_gcode("cope.nc", spin='auto', tool_output="torch")  # M3/M5 switch the torch
        """
        Command.__init__(self)
        MoveCommand.__init__(self)
        if not isinstance(path, str):
            raise TypeError(
                'run_gcode needs the G-code file path as first argument'
            )
        self.path = path
        self.feed_scale = float(feed_scale)
        if self.feed_scale <= 0:
            raise ValueError('feed_scale must be positive')
        self.rapid_velocity = rapid_velocity
        if isinstance(spin, str) and spin != 'auto':
            raise ValueError("run_gcode: spin must be an angle or 'auto'")
        self.spin = spin
        self.smoothing = float(smoothing)
        self.blend_tolerance = blend_tolerance
        if spin_range is not None:
            if spin != 'auto':
                raise ValueError("run_gcode: spin_range needs spin='auto'")
            try:
                lo, hi = spin_range
            except (TypeError, ValueError) as e:
                raise TypeError(
                    'run_gcode: spin_range must be (low, high) angles'
                ) from e
            if not lo <= hi:
                raise ValueError(
                    'run_gcode: spin_range must be (low, high) with low <= high'
                )
        self.spin_range = spin_range
        if tool_output is not None and (
            isinstance(tool_output, bool)
            or not isinstance(tool_output, (str, int))
        ):
            raise TypeError(
                'run_gcode: tool_output must be the name or number of a digital output'
            )
        self.tool_output = tool_output

    # ------------------------------------------------------------------ helpers
    def _rapid_mps(self):
        if self.rapid_velocity is None:
            return 0.5
        v = force_units(
            self.rapid_velocity,
            f'{self._config.linear_unit} / {self._config.time_unit}',
        )
        return float(v.to(ureg.m / ureg.s).magnitude)

    def _blend_tol_m(self):
        from ..gcode.planner import PlanOptions

        if self.blend_tolerance is None:
            return PlanOptions().blend_tol
        v = float(
            force_units(self.blend_tolerance, self._config.linear_unit)
            .to(ureg.m)
            .magnitude
        )
        if v <= 0:
            raise ValueError('blend_tolerance must be positive')
        return v

    def _deg(self, angle):
        return float(
            force_units(angle, self._config.angular_unit).to(ureg.deg).magnitude
        )

    def _spin_deg(self):
        return 0.0 if self.spin == 'auto' else self._deg(self.spin)

    def _spin_range_deg(self):
        if self.spin_range is None:
            return None
        return tuple(self._deg(x) for x in self.spin_range)

    def _io_commands(self, program, name):
        """The output switches of the file's M3/M4/M5 and M64/M65 words (gcode.parser IO_M), as
        set_digital_out commands by line, checked before the robot moves: an unknown output name
        or number is an error naming the line. Without tool_output, M3/M4/M5 are ignored with a
        warning."""
        from .set_digital_out import SetDigitalOut

        cmds = {}
        for e in program.events:
            io = e.get('io')
            if not io:
                continue
            if io['kind'] == 'tool':
                if self.tool_output is None:
                    rospy.logwarn(
                        f'{name} line {e["line"]}: {e["text"]} ignored (run_gcode has no tool_output)'
                    )
                    continue
                target = self.tool_output
            else:
                target = io['nr']
            try:
                cmds[e['line']] = SetDigitalOut(target, io['on'])
            except (KeyError, ValueError) as err:
                raise GCodeFileError(
                    f'{name} line {e["line"]}: {e["text"]}: '
                    f'{err.args[0] if err.args else err}'
                ) from err
        return cmds

    def _frames(self):
        user = self._user_frames.active_frame or ''
        tool = self._tool_frames.active_frame or ''
        W, Ti = kdl.Frame.Identity(), kdl.Frame.Identity()
        upose, tpose = None, None
        if user:
            tr = self._user_frames.get_transform(user)
            if tr is None:
                raise GCodePlanningError(
                    f'user frame {user!r} cannot be resolved'
                )
            W, upose = transform_to_kdl(tr), _transform_pose(tr)
        if tool:
            tr = self._tool_frames.get_transform(tool, inverse=True)
            if tr is None:
                raise GCodePlanningError(
                    f'tool frame {tool!r} cannot be resolved'
                )
            Ti, tpose = transform_to_kdl(tr), _transform_pose(tr)
        return (
            dict(name=user, pose=upose),
            dict(name=tool, pose=tpose),
            (lambda f: W * f * Ti),
            (W, Ti),
        )

    def _plan(
        self,
        path,
        program,
        to_world,
        ctx,
        ctx_hash,
        names,
        vlim,
        alim,
        opts,
        frames=None,
    ):
        """Plan in a forked child process so that Stop always works and the interpreter stays responsive;
        progress goes to the status screen. Returns the planned artifact, or None when stopped.
        """
        name = os.path.basename(path)
        n_ops = len({m.op for m in program.moves})
        length_m = (
            sum(
                (
                    np.linalg.norm(np.subtract(m.end, m.start))
                    if m.kind != 'arc'
                    else abs(m.sweep)
                    * np.hypot(
                        m.start[0] - m.centre[0], m.start[1] - m.centre[1]
                    )
                )
                for m in program.moves
            )
            * UNIT_M[program.units]
        )
        est_s = max(1.0, length_m * PLAN_S_PER_M)
        est = (
            f'{est_s / 60:.1f} minutes'
            if est_s >= 90
            else f'{est_s:.0f} seconds'
        )
        text = f'Planning {name} ({n_ops} operation(s)): about {est}.'
        notifications = NotificationInterfaceSingleton()
        popup = est_s >= NOTIFY_PLAN_S
        if popup:
            # popup while planning: OK just dismisses it, Abort ends the program; closed when planning ends
            notifications.warning_message(text)
        else:
            rospy.loginfo(f'run_gcode: {text}')
        queue = multiprocessing.get_context('fork').SimpleQueue()
        child = multiprocessing.get_context('fork').Process(
            target=_plan_child,
            daemon=True,
            args=(
                queue,
                rospy.get_param('/robot_description'),
                name,
                program,
                to_world,
                ctx,
                ctx_hash,
                names,
                vlim,
                alim,
                opts,
                frames,
            ),
        )
        child.start()
        result, t0 = None, time.time()
        try:
            while InterpreterProcess.spin_pause():
                try:
                    while result is None and InterpreterProcess.spin_command():
                        response = notifications.message_response
                        if (
                            popup and response == NotificationResponse.ABORT
                        ):  # (an old response may linger)
                            rospy.loginfo(f'run_gcode: planning {name} aborted')
                            sys.exit(
                                0
                            )  # ends the program, like an aborted notify(); the child is killed below
                        if response == NotificationResponse.OK and popup:
                            notifications.deactivate_message()  # OK: close the popup, keep planning
                            popup = False
                        while not queue.empty():
                            msg = queue.get()
                            if msg[0] == 'op':
                                rospy.loginfo(
                                    f'run_gcode: planning {name}: operation {msg[1]} of {msg[2]} '
                                    f'({time.time() - t0:.0f} s)'
                                )
                            elif msg[0] == 'warning':
                                rospy.logwarn(msg[1])
                            else:
                                result = msg
                        if (
                            result is None
                            and not child.is_alive()
                            and queue.empty()
                        ):
                            result = (
                                'error',
                                f'planner process ended unexpectedly (exit code {child.exitcode})',
                            )
                        rospy.sleep(0.1)
                    break
                except ProgramPause:
                    pass  # planning is not motion: it continues while paused
        finally:
            if popup:
                notifications.deactivate_message()
            if child.is_alive():
                child.kill()  # stopped: abandon the plan (SIGKILL: the fork inherits the worker's SIGTERM handling)
                child.join()
        if result is None:
            rospy.loginfo(f'run_gcode: planning {name} stopped')
            return None
        kind, data = result
        if kind == 'failed':
            raise GCodePlanningError(
                f'{name} line {data["source"]["line"]}: {data["message"]}',
                failure=data,
            )
        if kind == 'error':
            raise GCodePlanningError(f'{name}: planning failed: {data}')
        rospy.loginfo(f'run_gcode: planned {name} in {time.time() - t0:.0f} s')
        return data

    # ------------------------------------------------------------------ execute
    def execute(self) -> None:
        # imported here, not at module load: the planner needs scipy, which no other robot program does
        from ..gcode import artifact as art_mod
        from ..gcode.parser import GCodeError, parse
        from ..gcode.planner import PlanOptions

        path = os.path.abspath(os.path.expanduser(self.path))
        rospy.loginfo(f'run_gcode: {path}')
        try:
            program = parse(path)
        except (GCodeError, OSError) as e:
            raise GCodeFileError(f'{os.path.basename(path)}: {e}') from e
        for n in program.notes:
            if n['level'] == 'warning':
                # status screen (rosout warning), not a popup
                rospy.logwarn(
                    f'run_gcode {os.path.basename(path)} line {n["line"]}: {n["text"]}'
                )
        io_cmds = self._io_commands(program, os.path.basename(path))
        user, tool, to_world, frames = self._frames()
        names = list(self._moveit.joint_names)
        jl = rospy.get_param('/robot_description_planning/joint_limits')
        vlim = [jl[n]['max_velocity'] for n in names]
        alim = [jl[n]['max_acceleration'] for n in names]
        opts = PlanOptions(
            rapid_mps=self._rapid_mps(),
            feed_scale=self.feed_scale,
            spin_deg=self._spin_deg(),
            jerk_window=self.smoothing,
            blend_tol=self._blend_tol_m(),
            spin_mode='auto' if self.spin == 'auto' else 'fixed',
            spin_range_deg=self._spin_range_deg(),
        )
        if any(
            m.vec is not None or m.vec_start is not None for m in program.moves
        ):
            # 5-axis operations plan with tormach_planner's Cartesian limits
            from ..tormach_planner import ros_glue

            opts.cart = ros_glue.cartesian_limits()
        ctx = art_mod.make_context(
            path,
            user,
            tool,
            rospy.get_param('/robot_description'),
            names,
            vlim,
            alim,
            opts.as_dict(),
        )
        ctx_hash = art_mod.context_hash(ctx)
        art = art_mod.load_cached(ctx_hash, log=rospy.logwarn)
        if art is None:
            art = self._plan(
                path,
                program,
                to_world,
                ctx,
                ctx_hash,
                names,
                vlim,
                alim,
                opts,
                frames,
            )
            if art is None:
                return  # stopped while planning
        else:
            rospy.loginfo(
                f'run_gcode: using cached plan {art["artifact_id"][:12]}'
            )
        if art['status'] != 'complete':
            f = next(o['failure'] for o in art['operations'] if o['failure'])
            raise GCodePlanningError(
                f'{os.path.basename(path)} line {f["source"]["line"]}: {f["message"]}',
                failure=f,
            )

        def switch(events):
            # the output switches among the non-motion words (the robot is at rest here)
            for e in events:
                cmd = io_cmds.get(e['line'])
                if cmd is None:
                    rospy.loginfo(
                        f'run_gcode: ignored line {e["line"]}: {e["text"]}'
                    )
                    continue
                rospy.loginfo(
                    f'run_gcode: line {e["line"]} {e["text"]}: digital output {cmd.nr} '
                    f'{"on" if cmd.state else "off"}'
                )
                cmd.execute()

        for k, op in enumerate(art['operations']):
            for w in op.get('warnings') or []:
                rospy.logwarn(
                    f'run_gcode {os.path.basename(path)} line {w["line"]}: {w["text"]}'
                )
            if k and op['boundary']['start'].get('from_previous') is False:
                rospy.loginfo(
                    f'run_gcode: operation {op["operation_id"]} starts with a joint move, before '
                    'the outputs are switched'
                )
            rospy.loginfo(
                f'run_gcode: operation {op["operation_id"]} {op["name"] or ""} '
                f'({op["verification"]["duration_s"]:.2f} s)'
            )
            # the joint move to the operation's start first, the switches with the robot at rest
            # there, then the trajectory: a tool that is on is never moved or turned in place
            ExecuteTrajectory(art_mod.to_joint_trajectory(art, k)).execute(
                at_start=lambda events=op['events_before']: switch(events)
            )
        switch(art.get('events_after') or [])

    def __str__(self):
        return f'{self.name}: {self.path}'
