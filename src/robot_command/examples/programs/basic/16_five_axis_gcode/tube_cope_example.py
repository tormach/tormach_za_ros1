'''
Example 16: A 5-axis cut from a G-code file the program writes (a tube cope)

The program computes the cut path of a branch tube meeting a header tube (a
"cope" or "fish mouth"), writes it as a 5-axis G-code file (G1 X Y Z I J K: the
tool tip and the direction of the tool axis, the torch switched on with M3 and
off with M5) and runs the file with run_gcode. The planner chooses the rotation
of the tool about its own axis (spin='auto') so that the joints stay inside
their limits, and the torch output named by tool_output is switched where M3
and M5 stand in the file (the robot stops there). Needs the tormach_planner
(ROS parameter /robot_command/tormach_planner).

Geometry (all lengths in mm, angles in degrees): the header tube lies along the
X axis of the user frame "cope"; the branch tube comes in from below (-Z) at the
angle ALPHA, its axis offset by OFFSET along Y. The cut curve is the intersection
of the two tubes, the beam direction lies flush with the header and is tilted
toward the square cut by the groove angle on the toe side.
'''

import math

from robot_command.rpl import *

set_units("mm", "deg")

# tubes: 2" sched 40 header (OD 60.3), 1 1/4" sched 40 branch (OD 42.2)
HEADER_RADIUS = 60.3 / 2
BRANCH_RADIUS = 42.2 / 2
ALPHA = 60.0  # angle between the two tube axes
OFFSET = 5.0  # branch axis offset along the user frame's Y
KERF = 1.5  # the path is shifted half the kerf toward the header (the waste side)
GROOVE_MAX = 45.0  # the groove (bevel) opens with the dihedral angle up to this
FEED = 1200.0  # mm/min along the cut (G-code F)
SECTOR = (180.0, 300.0)  # angles around the branch axis to cut in this run (0 = the toe)
STEP = 1.0  # one point per degree
BLEND = 0.1  # G64 P: the smooth path stays within this of the straight lines between the points
APPROACH = 20.0  # the torch comes in to the first point, and leaves the last, along the beam
GCODE_FILE = "tube_cope.nc"  # written next to this program (run_gcode reads it from there)
TORCH_OUTPUT = "torch"  # the digital output M3/M5 switch (a name from the I/O settings, or a number)


def unit(v):
    n = math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2)
    return [x / n for x in v]


def cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def rotated(v, k, angle):
    """v turned about the unit axis k by angle (degrees)."""
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    kv = cross(k, v)
    kd = dot(k, v)
    return [v[i] * c + kv[i] * s + k[i] * kd * (1 - c) for i in range(3)]


def cope_point(theta):
    """The cut point and the beam direction at the angle theta (degrees) around the branch
    axis: (point [x, y, z], tool vector [i, j, k]) in the "cope" user frame."""
    R, r, e = HEADER_RADIUS, BRANCH_RADIUS, OFFSET
    sa, ca = math.sin(math.radians(ALPHA)), math.cos(math.radians(ALPHA))
    b = [ca, 0.0, sa]  # branch axis
    n1 = [sa, 0.0, -ca]  # toe/heel direction
    n2 = [0.0, 1.0, 0.0]

    def surface(th):
        ct, st = math.cos(math.radians(th)), math.sin(math.radians(th))
        z = (r * ct * ca - math.sqrt(R**2 - (r * st - e) ** 2)) / sa
        return [z * b[i] + r * (ct * n1[i] + st * n2[i]) + (0.0, -e, 0.0)[i] for i in range(3)]

    S = surface(theta)
    tau = unit([a - c for a, c in zip(surface(theta + 0.01), surface(theta - 0.01))])
    ct, st = math.cos(math.radians(theta)), math.sin(math.radians(theta))
    nb = [ct * n1[i] + st * n2[i] for i in range(3)]  # branch outward normal
    nh = unit([0.0, S[1], S[2]])  # header outward normal
    psi = 180.0 - math.degrees(math.acos(max(-1.0, min(1.0, dot(nb, nh)))))  # dihedral angle
    groove = min(max(psi - 90.0, 0.0), GROOVE_MAX)
    w = unit(cross(nh, tau))  # flush with the header, across the curve
    if dot(w, nb) > 0:
        w = [-x for x in w]  # through the wall, into the branch
    square = [-x for x in nb]
    cands = [rotated(w, tau, groove), rotated(w, tau, -groove)]
    beam = max(cands, key=lambda v: dot(v, square))  # tilted toward the square cut
    # kerf: shift the point toward the header along the branch axis, across the beam
    side = unit([b[i] - dot(b, beam) * beam[i] for i in range(3)])
    point = [S[i] + 0.5 * KERF * side[i] for i in range(3)]
    # the beam points into the work; the tool vector points the other way (tip toward flange)
    return point, [-x for x in beam]


def cope_path():
    """[(point, tool vector)] along the cut, one per STEP degrees of SECTOR."""
    points = []
    theta = SECTOR[0]
    while theta <= SECTOR[1] + 1e-9:
        points.append(cope_point(theta))
        theta += STEP
    return points


def block(code, p, v, feed=None):
    """One G-code line: the point and the tool vector (I J K), the feed on a G1."""
    words = f"{code} X{p[0]:.3f} Y{p[1]:.3f} Z{p[2]:.3f} I{v[0]:.5f} J{v[1]:.5f} K{v[2]:.5f}"
    return words + (" F%.0f" % feed if feed is not None else "")


def write_gcode(path, file_name):
    """The cut as a G-code file: the approach along the beam, M3, the points, M5, the retract."""
    (p0, v0), (p1, v1) = path[0], path[-1]
    lines = [
        "(tube cope: branch R%.2f on header R%.2f, %.0f deg, offset %.1f, %d points)"
        % (BRANCH_RADIUS, HEADER_RADIUS, ALPHA, OFFSET, len(path)),
        "G21 G90 G64 P%.3f" % BLEND,
        block("G0", [p0[i] + APPROACH * v0[i] for i in range(3)], v0),  # backed off along the beam
        block("G1", p0, v0, FEED),
        "M3",
    ]
    lines += [block("G1", p, v) for p, v in path[1:]]
    lines += [
        "M5",
        block("G0", [p1[i] + APPROACH * v1[i] for i in range(3)], v1),
    ]
    with open(file_name, "w") as f:
        f.write("\n".join(lines) + "\n")


def on_abort():
    # called when the program is stopped, fails or calls exit(): run_gcode leaves the torch on
    # if the program stops during the cut, so switch it off here
    set_digital_out(TORCH_OUTPUT, False)


def main():
    # the "cope" user frame: the header axis along its X, the branch coming from -Z; the
    # frame is taught on the machine (set_user_frame) and chosen here
    change_user_frame("cope")
    change_tool_frame("torch")
    path = cope_path()
    write_gcode(path, GCODE_FILE)
    notify("Tube cope: %d points from %.0f to %.0f degrees around the branch" % (len(path), *SECTOR))
    movej(j[0, 20, 30, 0, 60, 0])
    # the approach, the cut (torch on at M3, off at M5) and the retract: three operations, each
    # one smooth 5-axis path; the spin is chosen by the planner, and the cut continues from the
    # pose the approach ends in, so the torch does not turn in place while it is on
    run_gcode(GCODE_FILE, spin='auto', tool_output=TORCH_OUTPUT)
    exit()
