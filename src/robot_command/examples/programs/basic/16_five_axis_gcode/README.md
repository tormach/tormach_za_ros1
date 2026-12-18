# Example 16: A 5-axis cut from a G-code file the program writes (tube cope)

A 5-axis toolpath is a G-code file with tool vectors: `G1 X Y Z I J K` gives, with the
point, the direction of the tool axis from the tool tip back toward the flange, as CAM
systems post it for 5-axis machines (a tool pointing straight down is `I0 J0 K1`). The file
leaves the rotation of the tool about its own axis (the spin) to the planner:
`run_gcode(file, spin='auto')`.

A program does not need a CAM system for that: it can compute the path, write the file and
run it. The example computes the cut path of a branch tube meeting a header tube (a cope),
writes `tube_cope.nc` next to the program and runs it:

```python
write_gcode(path, "tube_cope.nc")
run_gcode("tube_cope.nc", spin='auto', tool_output="torch")
```

The file switches the torch with the LinuxCNC words:

```
G21 G90 G64 P0.100
G0 X... Y... Z... I... J... K...     (approach, backed off along the beam)
G1 X... Y... Z... I... J... K... F1200
M3                                   (torch on)
G1 X... Y... Z... I... J... K...
...
M5                                   (torch off)
G0 X... Y... Z... I... J... K...     (retract)
```

* `tool_output` names the digital output `M3` (or `M4`) switches on and `M5` switches off: a
  name from the robot's I/O settings or an output number, as `set_digital_out` takes it. Each
  of these words ends an operation: the robot stops at the end of the move before it, the
  output is switched, and the next operation starts from there. `M64 P<n>` / `M65 P<n>` switch
  digital output `n` the same way. Without `tool_output`, `M3`/`M5` are ignored with a warning.
  The outputs keep their state when the program is stopped or fails: the example switches the
  torch off in `on_abort()`, which runs on Stop, on an error and at `exit()`.
* An operation with tool vectors runs as one smooth path through its points; `G64 P` bounds
  how far it may depart from the straight lines between them. The cut continues from the pose
  the approach ends in, so the torch does not turn in place while it is on.
* `spin_range=(low, high)` keeps `'auto'` within a range of angles (for a hose or a cable);
  when no spin in the range can follow the path, the error names the line and the point and
  says which range would work.
* Where the robot's joints cannot follow the tool's turning the speed drops; a warning names
  the line and the point.
* Where one operation cannot continue from the previous one, a joint move between them turns
  the tool. It is checked for collisions like any joint move, against what is in the collision
  scene: add the tool and fixtures there. A warning names the line where that move flips the
  wrist, since the tool then swings around on the way.

Needs the tormach_planner (ROS parameter `/robot_command/tormach_planner`).
