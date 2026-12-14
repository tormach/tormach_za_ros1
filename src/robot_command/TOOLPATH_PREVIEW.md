# Robot program toolpath preview

The `toolpath_preview_node` starts with the robot UI. It reads the source of a loaded TRPL program once, extracts deterministic `movej`, `movel`, `movec`, and `run_gcode` calls without executing user Python, and asks the motion planner for TRPL TCP paths. RViz draws planned sections in white, sections that cannot be planned in purple, and unverified moves after G-code in green. Measured program motion is red; measured jog motion is yellow. The Settings > Preview panel shows parse and planning notices; the reason for a missing or partial path, with its line number, is also shown at the top of the Main tab's 3D view. The Jog settings panel clears the two histories.

The first commanded motion starts at the robot's current state. A first `movej` to a joint waypoint is treated as the entry motion and omitted from the path; a first pose target is state dependent and replanned after robot motion. A joint waypoint gives the most repeatable entry. The preview is recalculated after relevant frame or robot-state changes while idle. Changes during execution retain the current drawing until the program stops.

Static extraction stops at program logic whose path depends on runtime state. Side-effect-only calls can be skipped; probing motion and unsupported calls stop the preview at that line. `run_gcode()` draws its programmed TCP path from the same G-code parser execution uses, including arcs and user-frame placement, when the file exists at load time and its path is a fixed string. Programs that generate the file while running cannot be previewed beforehand. The joint move to each operation start is omitted. A move after G-code is shown as unverified green geometry until a `movej` to a joint waypoint establishes a known joint state. G-code geometry is not checked for reachability until execution. Its measured motion is traced in red. A white TRPL path is a planner result for the sampled state and may differ from a later execution plan.

The ROS node publishes `/toolpath_preview/markers`, `/toolpath_preview/progress_markers`, `/toolpath_preview/jog_markers`, and `/toolpath_preview/notice`. The paths use separate RViz displays, so clearing one does not clear the others. `toolpath_preview` is disabled by default in `interpreter_node.launch` and enabled only by non-headless robot UI launches.

Run the focused tests in a built ROS workspace:

```bash
TOOLPATH_CONTROLLER_INCLUDE=/opt/ros/noetic/include \
  python3 -m pytest -q src/robot_command/tests/toolpath
```

The controller header enables the spline comparison test. The remaining tests cover extraction, units, frames, sampling, notices, and trace history.
