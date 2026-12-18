"""tormach_planner: motion planner for movel/movec/movej (opt-in).

Used when the ROS parameter /robot_command/tormach_planner is true (default false); otherwise moves are
planned by Pilz as before. Plans single moves (duration= included) and sequences of them with blends (set_path_blending, blend=) with the timing core of the G-code planner
(robot_command.gcode): time-optimal within the joint and Cartesian limits, checked against the joint
limits as the controller interpolates the trajectory and against the planning scene. Dense pose paths
(5-axis tool vectors with a free spin about the tool axis, or full orientations) plan as one move
through the same timing (pose_path, spin).
"""
