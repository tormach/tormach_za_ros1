"""Fast inverse kinematics for the Tormach ZA6 (drop-in for gcode.kinematics.Chain).

    from ik_za6 import FastChain
    chain = FastChain(Chain(urdf))      # same methods/attributes as Chain

Geometry (read from the KDL chain at q = 0, checked at construction):
    J1 about z through the base origin; J2, J3 about y; J4 about x; J5 about y; J6 about x
    (axes expressed in the base frame at q = 0, all joints of the product-of-exponentials form).
    P = J4-axis x J5-axis intersection (fixed in link3: the arm's "wrist point")
    W = J5-axis x J6-axis intersection (fixed in tool0: W = p + R wt)
    W - P = e * y5, y5 = J5 axis direction, e = 1 mm on the ZA6 (J3 y -1 mm, J5 y +1 mm in the
    URDF). So the wrist is not spherical: J4 and J6 are 1 mm apart along J5.
    The arm also has a 1 mm lateral (shoulder) offset: P lies at y = -1 mm in the J1 frame.

Exact solution (no spherical-wrist approximation), per arm branch (shoulder s_sh, elbow s_el):
    The only unknown that couples arm and wrist is the J5 axis direction y5. It is perpendicular
    to the J6 axis x6 (known from the target), so y5 = cos t u + sin t v for one angle t.
    g(t): P = W - e y5(t) -> q1 (lateral offset), q2, q3 (planar 2R) in closed form
          -> J4 axis x4 = Rz(q1) Ry(q2+q3) x;   g = x4 . y5  (J4 must be perpendicular to J5).
    Root of g by secant iteration (first step quasi-Newton with x4 held fixed), started from the
    seed's y5 (2-3 evaluations for path seeds). Then q4 = angle of y5 in the link3 frame (exact,
    also at J5 = 0) and q5, q6 from Rx(-q4) R03^T R R0^T = Ry(q5) Rx(q6). The two roots t and
    ~t + pi are the two wrist branches. Out-of-reach P (elbow overstretched, P inside the 1 mm
    shoulder offset) is clamped so g stays continuous; a root there is rejected.
    Accuracy: TCP error ~ e |g| (|g| < 1e-11), orientation exact to rounding (< 1e-12 m seen).

Seeded ik(): stage 1 = seed's arm branch, root from the seed's y5 (accepted if accurate, within
max_step, in the limits; ~97 % of planner calls). Seeds at a branch boundary (elbow ~stretched,
wrist point ~over J1, J5 ~ 0) whose stage 1 moved >= 0.01 rad: the nearest of stage 1, the
flipped ambiguous flags and (J5 ~ 0) a few more wrist-root starts. Stage 1 not acceptable: the
nearest acceptable of all 8 analytic solutions. Nothing acceptable, or no analytic solution:
Chain.ik (KDL) decides, so every failure, and KDL's within-tolerance creep through a
singularity, is exactly Chain's. Same 2*pi wrapping as Chain.wrap_into_limits.
diagnose() is Chain's (KDL), except that a pose with exact solutions is never reported out of
reach. Pure python/math (numpy only for the result).

Calibrated robots (robot_calibration.yaml applied to the URDF by za6_robot's robot_description.py):
the joint origins are then slightly shifted and tilted, and the joint zero offsets are rotations in
the origins, so the closed form above no longer fits the chain exactly. If the chain is within
APPROX_AXIS_TOL / APPROX_OFFSET_TOL of the ZA6 form, FastChain solves the closed form on the
nearest exact ZA6 geometry (self.approx = the reason the exact geometry did not fit) and refines
each closed-form solution on the real chain: Newton steps with the chain's (KDL) Jacobian from the
closed-form solution, which is close (millimetre-sized calibrations: 2-3 steps to COMP_TOL), so
the branch chosen from the seed (or each branch of all_solutions) is kept. Seeded solves first
pre-compensate the target with the seed (solve the closed form for F C(seed)^-1 F0(seed), C the
chain's FK, F0 the closed form's, which lands near the chain's own solution), and a seed away from
the branch boundaries is refined directly: the solution it converges to within NEWTON_SEED_JUMP is
the one the closed form's stage 1 gives, found without solving it. Seed, max_step and limit checks
are those of the exact solver, applied to the refined result; a pose the refinement does not reach
goes to Chain.ik (KDL) as above. Near a singularity the refinement, like KDL, accepts a solution
within POS_TOL / ROT_TOL that is not exact (where the exact solver would reject and Chain.ik would
then find the same kind of solution, slowly). On a nominal (uncalibrated) URDF none of this runs.
"""

import math

import numpy as np
import PyKDL as kdl

from .kinematics import WRIST_NEAR_RAD, pose_error

TWO_PI = 2.0 * math.pi
# |sin J5| below this: at the wrist singularity, for diagnose() (as Chain.diagnose)
WRIST_SING_SIN = math.sin(WRIST_NEAR_RAD)
_sqrt, _atan2, _sin, _cos, _hypot = (
    math.sqrt,
    math.atan2,
    math.sin,
    math.cos,
    math.hypot,
)

G_TOL = 1e-11  # |x4 . y5| at which the 1-D wrist equation counts as solved (TCP error ~ e * g)
SECANT_ITERS = 30
ALL_SCAN = (
    72  # all_solutions: g(t) samples per arm branch (5 deg) for root bracketing
)
BOUNDARY_ELBOW = (
    0.1  # |sin(elbow angle)| below which the seed's elbow branch is ambiguous
)
BOUNDARY_SHOULDER_M = (
    0.02  # wrist point closer than this to the J1 axis: shoulder ambiguous
)
BOUNDARY_WRIST = 0.05  # |sin q5| below this: several wrist roots close together
BOUNDARY_T_FAN = (
    -0.1,
    -0.03,
    0.03,
    0.1,
)  # extra secant starts for J5 ~ 0 seeds (rad)
BOUNDARY_WRIST_FAN = (
    False  # off: costly, and the 'nearer' KDL answers it chased were inexact
)
BOUNDARY_MIN_JUMP = 0.01  # boundary seeds: stage 1 still accepted at once if it moved less (rad)
# calibrated chains (see the module docstring)
APPROX_AXIS_TOL = 0.05  # max deviation of a joint axis from the ZA6 form (unit-vector components)
APPROX_OFFSET_TOL = 0.02  # m, max offset off the ZA6 form (J1 axis off the origin, J4/J5/J6 apart)
COMP_ITERS = 12  # refinement iterations (Newton; 2-3 from a pre-compensated start or a path seed)
COMP_TOL = (
    1e-9,
    1e-9,
)  # m, rad: refinement stops here (acceptance is Chain's POS_TOL/ROT_TOL)
COMP_DAMP = 1e-6  # damped least squares at singular configurations
COMP_PIVOT = (
    1e-6  # Newton step solved directly above this Jacobian pivot, damped below
)
COMP_CHORD = 1e-2  # rad: the Jacobian is reused (chord steps) after a step smaller than this
NEWTON_SEED_JUMP = 0.05  # rad: a seed away from the boundaries is refined directly if it moves less


def _rot9(M):
    return (
        M[0, 0],
        M[0, 1],
        M[0, 2],
        M[1, 0],
        M[1, 1],
        M[1, 2],
        M[2, 0],
        M[2, 1],
        M[2, 2],
    )


def _mul(A, B):
    a0, a1, a2, a3, a4, a5, a6, a7, a8 = A
    b0, b1, b2, b3, b4, b5, b6, b7, b8 = B
    return (
        a0 * b0 + a1 * b3 + a2 * b6,
        a0 * b1 + a1 * b4 + a2 * b7,
        a0 * b2 + a1 * b5 + a2 * b8,
        a3 * b0 + a4 * b3 + a5 * b6,
        a3 * b1 + a4 * b4 + a5 * b7,
        a3 * b2 + a4 * b5 + a5 * b8,
        a6 * b0 + a7 * b3 + a8 * b6,
        a6 * b1 + a7 * b4 + a8 * b7,
        a6 * b2 + a7 * b5 + a8 * b8,
    )


def _T(A):
    return (A[0], A[3], A[6], A[1], A[4], A[7], A[2], A[5], A[8])


class GeometryError(ValueError):
    pass


class FastChain:
    """Chain with an analytic ZA6 IK. Unknown attributes (fk, lower, upper, n, joint_names,
    wrap_into_limits, diagnose, _accurate, POS_TOL, ...) are those of the wrapped Chain.
    """

    def __init__(self, chain, check_kdl=False, kdl_on_reject=True):
        self._c = chain
        self.check_kdl = check_kdl  # True: verify every fast result with KDL FK (slower, paranoid)
        # True (default): when every exact solution jumps more than max_step or leaves the limits,
        # Chain.ik decides (its seeded solver may still return a within-tolerance, inexact solution near a
        # singularity: keeps planner behaviour and diagnose() messages identical). False: raise.
        self.kdl_on_reject = kdl_on_reject
        self.stats = dict(
            fast=0,
            boundary=0,
            all_branches=0,
            kdl_on_reject=0,
            reject=0,
            kdl_fallback=0,
        )
        self._lo = [float(x) for x in chain.lower]
        self._hi = [float(x) for x in chain.upper]
        # None: the closed form is exact for this chain. Else the reason it is not: a calibrated
        # chain, solved on the nearest ZA6 geometry and refined (module docstring)
        self.approx = None
        try:
            self._geometry()
        except GeometryError as e:
            try:
                self._geometry(approx=True)
            except GeometryError as e2:
                raise GeometryError(
                    f'{e}; not a calibrated ZA6 either: {e2}'
                ) from None
            self.approx = str(e)
            self.stats['refined'] = 0
            # the chain's KDL solvers and their reused arguments (refinement only)
            self._jac = kdl.ChainJntToJacSolver(chain.chain)
            self._jq, self._F, self._J = (
                kdl.JntArray(6),
                kdl.Frame(),
                kdl.Jacobian(6),
            )
        self._self_test()

    def __getattr__(self, name):
        if name == '_c':
            raise AttributeError(name)
        return getattr(self._c, name)

    # ---------------------------------------------------------------- geometry
    def _geometry(self, approx=False):
        """The closed form's geometry from the chain at q = 0. approx: the nearest exact ZA6
        geometry of a chain within APPROX_AXIS_TOL / APPROX_OFFSET_TOL of the ZA6 form (axes
        snapped to the ZA6 axes, J1 axis through the base origin, J4/J5/J6 axes intersecting).
        """
        c = self._c
        if c.n != 6:
            raise GeometryError('not a 6-joint chain')
        F = kdl.Frame()
        O, A = [], []
        ch = c.chain
        for i in range(ch.getNrOfSegments()):
            seg = ch.getSegment(i)
            jt = seg.getJoint()
            if jt.getTypeName() != 'None':
                o, a = F * jt.JointOrigin(), F.M * jt.JointAxis()
                O.append(np.array(list(o)))
                A.append(np.array(list(a)) / a.Norm())
            F = F * seg.pose(0.0)
        want = [
            (0, 0, 1),
            (0, 1, 0),
            (0, 1, 0),
            (1, 0, 0),
            (0, 1, 0),
            (1, 0, 0),
        ]
        atol = APPROX_AXIS_TOL if approx else 1e-12
        for k, (a, w) in enumerate(zip(A, want)):
            if np.max(np.abs(a - w)) > atol:
                raise GeometryError(f'joint {k + 1} axis {a} is not {w}')
        O1, O2, O3, O4, O5, O6 = O
        tol = APPROX_OFFSET_TOL if approx else 1e-12
        if abs(O1[0]) > tol or abs(O1[1]) > tol:
            raise GeometryError('J1 axis not through the base origin')
        if abs(O5[2] - O4[2]) > tol or abs(O6[2] - O5[2]) > tol:
            raise GeometryError('J4/J5/J6 axes do not intersect pairwise')
        if (
            approx
        ):  # nearest exact form: only O (not A) enters the geometry below
            O1 = np.array([0.0, 0.0, O1[2]])
            O5 = np.array([O5[0], O5[1], O4[2]])
            O6 = np.array([O6[0], O6[1], O4[2]])
        P0 = np.array([O5[0], O4[1], O4[2]])  # J4 x J5
        W0 = np.array([O5[0], O6[1], O5[2]])  # J5 x J6
        self.e = float(O6[1] - O4[1])  # wrist offset along J5 (W - P = e y5)
        self.yoff = float(P0[1])  # P's lateral offset in the J1 frame
        self.x2, self.z2 = float(O2[0]), float(
            O2[2]
        )  # J2 axis in the J1 xz plane
        # planar links as complex numbers z + i x (rotation about y by q = multiply by e^{iq})
        self.w2 = complex(O3[2] - O2[2], O3[0] - O2[0])
        self.w3 = complex(P0[2] - O3[2], P0[0] - O3[0])
        self.L2, self.L3 = abs(self.w2), abs(self.w3)
        self.dph = math.atan2(self.w2.imag, self.w2.real) - math.atan2(
            self.w3.imag, self.w3.real
        )
        self.ph2, self.ph3 = math.atan2(self.w2.imag, self.w2.real), math.atan2(
            self.w3.imag, self.w3.real
        )
        Ft = F  # tip at q = 0
        self.R0 = _rot9(Ft.M)
        self.R0T = _T(self.R0)
        p0 = np.array(list(Ft.p))
        R0 = np.array(self.R0).reshape(3, 3)
        self.wt = tuple(
            float(x) for x in R0.T @ (W0 - p0)
        )  # W in the tip frame
        self.geometry = dict(
            e_m=self.e,
            shoulder_offset_m=self.yoff,
            x2=self.x2,
            z2=self.z2,
            L2=self.L2,
            L3=self.L3,
            P0=P0.tolist(),
            W0=W0.tolist(),
            W_in_tool0=list(self.wt),
        )

    def _self_test(self, n=200):
        rng = np.random.default_rng(12345)
        if self.approx is not None:
            # calibrated chain: the refined IK must return random poses' own joints (seeded
            # there: refined from the seed) and reach them from a seed further away (refined
            # from the closed form on the pre-compensated target)
            lo, hi = np.array(self._lo) * 0.9, np.array(self._hi) * 0.9
            for k in range(n // 4):
                q = rng.uniform(lo, hi)
                f = self._c.fk(q)
                r = self._nearest(f, q, None)
                if (
                    r is None
                    or r[0] == 'reject'
                    or np.max(np.abs(np.array(r[0]) - q)) > 1e-6
                ):
                    raise GeometryError(
                        'refined IK does not reproduce the chain'
                    )
                if k % 4 == 0:
                    r = self._nearest(f, q + 2 * NEWTON_SEED_JUMP, None)
                    if r is None or not self._c._accurate(
                        pose_error(self._c.fk(np.array(r[0])), f)
                    ):
                        raise GeometryError(
                            'refined IK does not reach the chain'
                        )
            return
        for _ in range(n):
            q = rng.uniform(self._c.lower, self._c.upper)
            R, p = self.fk_fast(q)
            f = self._c.fk(q)
            err = max(
                np.max(np.abs(np.array(R) - np.array(_rot9(f.M)))),
                np.max(np.abs(np.array(p) - np.array(list(f.p)))),
            )
            if err > 1e-12:
                raise GeometryError(f'analytic FK differs from KDL by {err:g}')

    # ------------------------------------------------------------------ FK
    def _arm(self, q1, q2, q3):
        """P (wrist point) in base and the J3 point, from q1..q3."""
        e2 = complex(_cos(q2), _sin(q2))
        t2 = e2 * self.w2
        T = t2 + e2 * complex(_cos(q3), _sin(q3)) * self.w3
        x1, z = self.x2 + T.imag, self.z2 + T.real
        c1, s1, y = _cos(q1), _sin(q1), self.yoff
        P = (c1 * x1 - s1 * y, s1 * x1 + c1 * y, z)
        x3, z3 = self.x2 + t2.imag, self.z2 + t2.real
        J3 = (c1 * x3, s1 * x3, z3)
        return P, J3

    def fk_fast(self, q):
        """(R 9-tuple row-major, p 3-tuple) of the tip, pure math."""
        q1, q2, q3, q4, q5, q6 = (float(x) for x in q)
        P, _ = self._arm(q1, q2, q3)
        R = self._rot(q1, q2 + q3, q4, q5, q6)
        y5 = self._y5(q1, q2 + q3, q4)
        e, wt = self.e, self.wt
        W = (P[0] + e * y5[0], P[1] + e * y5[1], P[2] + e * y5[2])
        p = tuple(
            W[i]
            - (R[3 * i] * wt[0] + R[3 * i + 1] * wt[1] + R[3 * i + 2] * wt[2])
            for i in range(3)
        )
        return R, p

    @staticmethod
    def _y5(q1, q23, q4):
        s4 = _sin(q4)
        x, y, z = s4 * _sin(q23), _cos(q4), s4 * _cos(q23)
        c1, s1 = _cos(q1), _sin(q1)
        return (c1 * x - s1 * y, s1 * x + c1 * y, z)

    def _rot(self, q1, q23, q4, q5, q6):
        def rz(a):
            c, s = _cos(a), _sin(a)
            return (c, -s, 0.0, s, c, 0.0, 0.0, 0.0, 1.0)

        def ry(a):
            c, s = _cos(a), _sin(a)
            return (c, 0.0, s, 0.0, 1.0, 0.0, -s, 0.0, c)

        def rx(a):
            c, s = _cos(a), _sin(a)
            return (1.0, 0.0, 0.0, 0.0, c, -s, 0.0, s, c)

        R = _mul(rz(q1), ry(q23))
        R = _mul(R, rx(q4))
        R = _mul(R, ry(q5))
        R = _mul(R, rx(q6))
        return _mul(R, self.R0)

    # ------------------------------------------------------------------ IK core
    @staticmethod
    def _target(frame):
        M, p = frame.M, frame.p
        return _rot9(M), (p[0], p[1], p[2])

    def _prep(self, R, p):
        """A = R R0^T, W."""
        A = _mul(R, self.R0T)
        wt = self.wt
        W = tuple(
            p[i]
            + R[3 * i] * wt[0]
            + R[3 * i + 1] * wt[1]
            + R[3 * i + 2] * wt[2]
            for i in range(3)
        )
        return A, W

    def _g(self, t, W, x6u, x6v, s_sh, s_el):
        """Residual of the 1-D wrist equation at angle t of y5 about the J6 axis:
        g = x4 . y5 (J4 axis must be perpendicular to J5). Returns (g, q1, q2, q3, y5, over) or
        None; over > 0: P beyond the arm's reach by that much in cos(elbow) (clamped).
        """
        ct, st = _cos(t), _sin(t)
        u, v = x6u, x6v
        y5 = (
            ct * u[0] + st * v[0],
            ct * u[1] + st * v[1],
            ct * u[2] + st * v[2],
        )
        e, yoff = self.e, self.yoff
        Px, Py, Pz = W[0] - e * y5[0], W[1] - e * y5[1], W[2] - e * y5[2]
        r2 = Px * Px + Py * Py - yoff * yoff
        over = 0.0
        if (
            r2 < 0.0
        ):  # P closer to the J1 axis than the shoulder offset: clamp, flag
            over = -r2
            r2 = 0.0
        x1 = s_sh * _sqrt(r2)
        q1 = _atan2(Py, Px) - _atan2(yoff, x1)
        Tr, Ti = Pz - self.z2, x1 - self.x2
        L2, L3 = self.L2, self.L3
        c = (Tr * Tr + Ti * Ti - L2 * L2 - L3 * L3) / (2.0 * L2 * L3)
        if (
            c > 1.0 or c < -1.0
        ):  # P out of reach for this t: clamp (keeps g continuous), flag
            over += abs(c) - 1.0
            c = 1.0 if c > 0 else -1.0
        q3 = s_el * math.acos(c) + self.dph
        v3 = self.w2 + complex(_cos(q3), _sin(q3)) * self.w3
        q2 = _atan2(Ti, Tr) - _atan2(v3.imag, v3.real)
        q23 = q2 + q3
        c1, s1, c23, s23 = _cos(q1), _sin(q1), _cos(q23), _sin(q23)
        x4 = (c1 * c23, s1 * c23, -s23)
        g = x4[0] * y5[0] + x4[1] * y5[1] + x4[2] * y5[2]
        # dg/dt with x4 held fixed (the P-dependence of x4 is O(e / reach) smaller)
        gd = (
            x4[0] * (ct * v[0] - st * u[0])
            + x4[1] * (ct * v[1] - st * u[1])
            + x4[2] * (ct * v[2] - st * u[2])
        )
        return g, q1, q2, q3, y5, over, gd

    def _wrist(self, A, q1, q2, q3, y5):
        """q4 from y5 (exact, no singularity), then q5, q6 from Rx(-q4) R03^T A = Ry(q5) Rx(q6)."""
        a0, a1, a2, a3, a4, a5, a6, a7, a8 = A
        c1, s1 = _cos(q1), _sin(q1)
        q23 = q2 + q3
        c23, s23 = _cos(q23), _sin(q23)
        X, Y, Z = c1 * y5[0] + s1 * y5[1], -s1 * y5[0] + c1 * y5[1], y5[2]
        q4 = _atan2(s23 * X + c23 * Z, Y)
        b0 = c1 * a0 + s1 * a3
        b3, b4, b5 = -s1 * a0 + c1 * a3, -s1 * a1 + c1 * a4, -s1 * a2 + c1 * a5
        m00 = c23 * b0 - s23 * a6
        m20 = s23 * b0 + c23 * a6
        m21 = s23 * (c1 * a1 + s1 * a4) + c23 * a7
        m22 = s23 * (c1 * a2 + s1 * a5) + c23 * a8
        c4, s4 = _cos(q4), _sin(q4)
        n20 = -s4 * b3 + c4 * m20
        n11 = c4 * b4 + s4 * m21
        n12 = c4 * b5 + s4 * m22
        q5 = _atan2(-n20, m00)
        q6 = _atan2(-n12, n11)
        return [q1, q2, q3, q4, q5, q6]

    def _basis(self, A):
        """Orthonormal u, v perpendicular to the J6 axis x6 = A x (first column of A)."""
        x = (A[0], A[3], A[6])
        # pick the world axis least aligned with x6
        k = min(range(3), key=lambda i: abs(x[i]))
        ref = [0.0, 0.0, 0.0]
        ref[k] = 1.0
        u = (
            x[1] * ref[2] - x[2] * ref[1],
            x[2] * ref[0] - x[0] * ref[2],
            x[0] * ref[1] - x[1] * ref[0],
        )
        n = _sqrt(u[0] ** 2 + u[1] ** 2 + u[2] ** 2)
        u = (u[0] / n, u[1] / n, u[2] / n)
        v = (
            x[1] * u[2] - x[2] * u[1],
            x[2] * u[0] - x[0] * u[2],
            x[0] * u[1] - x[1] * u[0],
        )
        return u, v

    def _root(self, W, u, v, s_sh, s_el, t):
        """Root of g(t) from t: first step quasi-Newton (dg/dt with x4 fixed), then secant.
        Returns the _g tuple at the root or None."""
        r = self._g(t, W, u, v, s_sh, s_el)
        if r is None:
            return None
        g = r[0]
        tp = gp = None
        for _ in range(SECANT_ITERS):
            if -G_TOL < g < G_TOL:
                return r
            if gp is not None and g != gp:
                slope = (g - gp) / (t - tp)
            else:
                slope = r[6]
            if slope == 0.0:
                return None
            step = -g / slope
            if step > 0.5:
                step = 0.5
            elif step < -0.5:
                step = -0.5
            tp, gp = t, g
            t += step
            r = self._g(t, W, u, v, s_sh, s_el)
            if r is None:
                return None
            g = r[0]
        return r if -G_TOL < g < G_TOL else None

    def _err(self, q, R, p):
        """(pos m, rot rad) error of analytic FK(q) vs target."""
        Rq, pq = self.fk_fast(q)
        dp = _sqrt(sum((pq[i] - p[i]) ** 2 for i in range(3)))
        D = _mul(_T(Rq), R)  # relative rotation
        s = 0.5 * _sqrt(
            (D[7] - D[5]) ** 2 + (D[2] - D[6]) ** 2 + (D[3] - D[1]) ** 2
        )
        cth = 0.5 * (D[0] + D[4] + D[8] - 1.0)
        return dp, _atan2(s, cth)

    def _wrap(self, q, seed):
        """Like Chain.wrap_into_limits: the in-limit 2*pi equivalent nearest the seed; joints
        without an in-limit equivalent: the equivalent nearest the seed."""
        out = []
        lo, hi = self._lo, self._hi
        for j in range(6):
            v, s = q[j], seed[j]
            k = round((s - v) / TWO_PI)
            c = v + TWO_PI * k  # nearest equivalent overall
            if lo[j] - 1e-9 <= c <= hi[j] + 1e-9:
                out.append(c)
                continue
            best = None
            for kk in (k - 1, k + 1, k - 2, k + 2, k - 3, k + 3):
                c2 = v + TWO_PI * kk
                if lo[j] - 1e-9 <= c2 <= hi[j] + 1e-9 and (
                    best is None or abs(c2 - s) < abs(best - s)
                ):
                    best = c2
            out.append(c if best is None else best)
        return out

    def _accurate_fast(self, err):
        return err[0] <= self._c.POS_TOL and err[1] <= self._c.ROT_TOL

    def _solve(self, A, W, s_sh, s_el, t0, u, v):
        """Exact solution on arm branch (s_sh, s_el) whose y5 angle is the root of g reached from
        t0 (the wrist sign follows from the root), or None."""
        r = self._root(W, u, v, s_sh, s_el, t0)
        if r is None:
            return None
        g, q1, q2, q3, y5, over, _ = r
        if over > 1e-12:
            return None
        return self._wrist(A, q1, q2, q3, y5)

    def branch_of(self, q):
        """(shoulder, elbow, wrist) signs of a joint vector: shoulder = sign of the wrist point's
        reach in the J1 frame, elbow = sign of the 2R elbow angle, wrist = sign of q5.
        """
        q2, q3 = float(q[1]), float(q[2])
        e2 = complex(_cos(q2), _sin(q2))
        T = e2 * (self.w2 + complex(_cos(q3), _sin(q3)) * self.w3)
        x1 = self.x2 + T.imag
        el = _sin(q3 - self.dph)
        return (
            1 if x1 >= 0 else -1,
            1 if el >= 0 else -1,
            1 if _sin(float(q[4])) >= 0 else -1,
        )

    ARM_BRANCHES = [(1, 1), (1, -1), (-1, 1), (-1, -1)]

    def _t_of(self, y, u, v):
        return _atan2(
            y[0] * v[0] + y[1] * v[1] + y[2] * v[2],
            y[0] * u[0] + y[1] * u[1] + y[2] * u[2],
        )

    def _bracket_root(self, W, u, v, s_sh, s_el, a, ga, b, gb):
        """Illinois regula falsi for g on [a, b] with ga * gb < 0. Returns the _g tuple or None."""
        side = 0
        r = None
        for _ in range(60):
            t = (a * gb - b * ga) / (gb - ga)
            r = self._g(t, W, u, v, s_sh, s_el)
            g = r[0]
            if -G_TOL < g < G_TOL:
                return r
            if (g > 0) == (gb > 0):
                b, gb = t, g
                if side == -1:
                    ga *= 0.5
                side = -1
            else:
                a, ga = t, g
                if side == 1:
                    gb *= 0.5
                side = 1
            if b - a < 1e-15:
                break
        return r if r is not None and abs(r[0]) < 1e-12 else None

    def all_solutions(self, frame, n_scan=ALL_SCAN):
        """All analytic solutions; on a calibrated chain each one refined (module docstring)."""
        if self.approx is None:
            return self._all_solutions_exact(frame, n_scan)
        out = []
        Rt, pt = self._target(frame)
        for q0 in self._all_solutions_exact(frame, n_scan):
            q = self._refine(Rt, pt, q0)
            if q is None:
                continue
            q = [math.remainder(x, TWO_PI) for x in q]
            if not any(
                max(abs(math.remainder(q[j] - o[j], TWO_PI)) for j in range(6))
                < 1e-9
                for o in out
            ):
                out.append(q)
        return out

    def _all_solutions_exact(self, frame, n_scan=ALL_SCAN):
        """All analytic solutions, principal angles (not wrapped into limits): every root of g(t)
        on each of the 4 arm branches, found by scanning g at n_scan angles for sign changes and
        refining each bracket. Normally 8 (2 wrist roots per arm branch); near the singularities
        the 1 mm offsets make the ZA6 a general 6R arm and extra close-by solutions appear
        (up to 16), which a 8-solution spherical-wrist enumeration would miss.
        """
        R, p = self._target(frame)
        A, W = self._prep(R, p)
        u, v = self._basis(A)
        out = []
        step = TWO_PI / n_scan
        for s_sh, s_el in self.ARM_BRANCHES:
            ts = [k * step for k in range(n_scan + 1)]
            gs = [self._g(t, W, u, v, s_sh, s_el)[0] for t in ts[:-1]]
            gs.append(gs[0])
            for k in range(n_scan):
                ga, gb = gs[k], gs[k + 1]
                if ga == 0.0:
                    r = self._g(ts[k], W, u, v, s_sh, s_el)
                elif ga * gb < 0:
                    r = self._bracket_root(
                        W, u, v, s_sh, s_el, ts[k], ga, ts[k + 1], gb
                    )
                else:
                    continue
                if r is None or r[5] > 1e-12:
                    continue
                q = self._wrist(A, *r[1:5])
                if not any(
                    max(
                        abs(math.remainder(q[j] - o[j], TWO_PI))
                        for j in range(6)
                    )
                    < 1e-9
                    for o in out
                ):
                    out.append(q)
        return out

    def _boundary(self, sd):
        """Which of the seed's branch flags are ambiguous: (shoulder, elbow, wrist) booleans for
        a wrist point nearly over J1, an elbow nearly stretched, J5 nearly 0. There several exact
        solutions lie close together (the 1 mm wrist offset also splits the J5 = 0 singularity
        into nearby roots), and the seed's own branch/root need not be the nearest one.
        """
        q2, q3 = sd[1], sd[2]
        T = complex(_cos(q2), _sin(q2)) * (
            self.w2 + complex(_cos(q3), _sin(q3)) * self.w3
        )
        return (
            abs(self.x2 + T.imag) < BOUNDARY_SHOULDER_M,
            abs(_sin(q3 - self.dph)) < BOUNDARY_ELBOW,
            abs(_sin(sd[4])) < BOUNDARY_WRIST,
        )

    # ------------------------------------------------------- calibrated chains
    def _fk_chain(self, q):
        """(R 9-tuple, p 3-tuple) of the chain's (KDL) FK at q."""
        jq = self._jq
        for j in range(6):
            jq[j] = q[j]
        self._c._fk.JntToCart(jq, self._F)
        F = self._F
        return _rot9(F.M), (F.p[0], F.p[1], F.p[2])

    def _jac_chain(self, q):
        """Columns of the chain's (KDL) Jacobian at q (base frame, at the tip), q as in _fk_chain
        just before (the joint array is reused)."""
        self._jac.JntToJac(self._jq, self._J)
        J = self._J
        return [tuple(J[r, c] for r in range(6)) for c in range(6)]

    @staticmethod
    def _residual(R, p, Rt, pt):
        """(twist from (R, p) to the target (Rt, pt): dp 3, rotation vector 3), |dp|, angle."""
        D = _mul(Rt, _T(R))
        w0, w1, w2 = (
            0.5 * (D[7] - D[5]),
            0.5 * (D[2] - D[6]),
            0.5 * (D[3] - D[1]),
        )
        sw = _sqrt(w0 * w0 + w1 * w1 + w2 * w2)
        ang = _atan2(sw, 0.5 * (D[0] + D[4] + D[8] - 1.0))
        if sw > 0.0:
            f = ang / sw
            w0, w1, w2 = w0 * f, w1 * f, w2 * f
        d0, d1, d2 = pt[0] - p[0], pt[1] - p[1], pt[2] - p[2]
        return (d0, d1, d2, w0, w1, w2), _sqrt(d0 * d0 + d1 * d1 + d2 * d2), ang

    @staticmethod
    def _lu(cols):
        """LU factors (rows, with the multipliers below the diagonal; row permutation) of J given
        by its columns, Gaussian elimination with partial pivoting; None when a pivot is below
        COMP_PIVOT (a singular configuration: damp instead)."""
        A = [[cols[j][i] for j in range(6)] for i in range(6)]
        perm = list(range(6))
        for c in range(6):
            piv, best = c, abs(A[c][c])
            for r in range(c + 1, 6):
                v = abs(A[r][c])
                if v > best:
                    best, piv = v, r
            if best < COMP_PIVOT:
                return None
            if piv != c:
                A[c], A[piv] = A[piv], A[c]
                perm[c], perm[piv] = perm[piv], perm[c]
            rowc = A[c]
            d = rowc[c]
            for r in range(c + 1, 6):
                rowr = A[r]
                f = rowr[c] / d
                rowr[c] = f
                if f != 0.0:
                    for k in range(c + 1, 6):
                        rowr[k] -= f * rowc[k]
        return A, perm

    @staticmethod
    def _lu_solve(lu, e):
        """dq with J dq = e from J's LU factors."""
        A, perm = lu
        y = [0.0] * 6
        for i in range(6):
            row = A[i]
            s = e[perm[i]]
            for k in range(i):
                s -= row[k] * y[k]
            y[i] = s
        x = [0.0] * 6
        for i in range(5, -1, -1):
            row = A[i]
            s = y[i]
            for k in range(i + 1, 6):
                s -= row[k] * x[k]
            x[i] = s / row[i]
        return x

    def _refine(self, Rt, pt, q, max_jump=None):
        """Refinement on the calibrated chain from q, a solution close to the one wanted (a
        closed-form solution, or a seed near the chain's own): Newton steps with the chain's
        Jacobian, so q stays on its branch. After a step below COMP_CHORD the Jacobian (its LU
        factors) is reused (chord steps: no Jacobian, a back-substitution for the step; they
        contract by the step size, so from a near start the quadratic step is not worth its
        Jacobian), and damped least squares replaces them at singular configurations. max_jump:
        give up (None) when the first step, which predicts how far the solution is, is clearly
        further than that. The joints at which the chain reaches the target (Rt, pt) (accurate
        per Chain._accurate), or None."""
        q = [float(x) for x in q]
        fresh = True
        cols = lu = None
        for k in range(COMP_ITERS):
            R, p = self._fk_chain(q)
            e, dp, ang = self._residual(R, p, Rt, pt)
            if dp <= COMP_TOL[0] and ang <= COMP_TOL[1]:
                return q
            if fresh:
                cols = self._jac_chain(q)
                lu = self._lu(cols)
            if lu is None:
                Jm = np.array(cols).T
                dq = Jm.T @ np.linalg.solve(
                    Jm @ Jm.T + COMP_DAMP * np.eye(6), np.array(e)
                )
                fresh = True
            else:
                dq = self._lu_solve(lu, e)
                fresh = max(abs(x) for x in dq) > COMP_CHORD
            if k == 0 and max_jump is not None and fresh:
                if max(abs(x) for x in dq) > 2.0 * max_jump:
                    return None
            q = [q[j] + dq[j] for j in range(6)]
        R, p = self._fk_chain(q)
        e, dp, ang = self._residual(R, p, Rt, pt)
        return q if dp <= self._c.POS_TOL and ang <= self._c.ROT_TOL else None

    def _precompensated(self, Rt, pt, q):
        """The target (kdl.Frame) the closed form needs near q for the chain to reach (Rt, pt)
        there: F C(q)^-1 F0(q), C the chain's FK, F0 the closed form's."""
        Rc, pc = self._fk_chain(q)
        R0, p0 = self.fk_fast(q)
        M = _mul(Rt, _T(Rc))
        d = (p0[0] - pc[0], p0[1] - pc[1], p0[2] - pc[2])
        return kdl.Frame(
            kdl.Rotation(*_mul(M, R0)),
            kdl.Vector(
                pt[0] + M[0] * d[0] + M[1] * d[1] + M[2] * d[2],
                pt[1] + M[3] * d[0] + M[4] * d[1] + M[5] * d[2],
                pt[2] + M[6] * d[0] + M[7] * d[1] + M[8] * d[2],
            ),
        )

    def _nearest(self, frame, seed, max_step=None):
        """_nearest_exact on a calibrated chain: its solution refined, then checked against the
        seed, max_step and the limits as there. A seed away from the branch boundaries is refined
        directly first: the solution within NEWTON_SEED_JUMP (and max_step, the limits) of it is
        the one stage 1 of the closed form gives, so the closed form is only solved (on the
        pre-compensated target) when that fails."""
        if self.approx is None:
            return self._nearest_exact(frame, seed, max_step)
        sd = [float(x) for x in seed]
        Rt, pt = self._target(frame)
        lo, hi = self._lo, self._hi
        if not any(self._boundary(sd)):
            q = self._refine(Rt, pt, sd, NEWTON_SEED_JUMP)
            if q is not None:
                q = self._wrap(q, sd)
                jump = max(abs(q[j] - sd[j]) for j in range(6))
                if (
                    jump <= NEWTON_SEED_JUMP
                    and (max_step is None or jump <= max_step)
                    and all(
                        lo[j] - 1e-9 <= q[j] <= hi[j] + 1e-9 for j in range(6)
                    )
                ):
                    self.stats['refined'] += 1
                    return q, 'fast'
        r = self._nearest_exact(self._precompensated(Rt, pt, sd), sd, max_step)
        if r is None or r[0] == 'reject':
            return r  # Chain.ik (KDL, exact for this chain) decides, as for the exact solver
        q = self._refine(Rt, pt, r[0])
        if q is None:
            return None
        q = self._wrap(q, sd)
        self.stats['refined'] += 1
        if max_step is None:
            return q, r[1]
        jump = max(abs(q[j] - sd[j]) for j in range(6))
        inside = all(lo[j] - 1e-9 <= q[j] <= hi[j] + 1e-9 for j in range(6))
        if inside and jump <= max_step:
            return q, r[1]
        return 'reject', jump

    def _nearest_exact(self, frame, seed, max_step=None):
        """Seeded analytic solve. Returns (q, stage) when accepted (accurate, within max_step of
        the seed, inside the limits), ('reject', jump) when accurate solutions exist but none is
        acceptable, None when there is no analytic solution. Stages:
          'fast'         seed's arm branch, wrist root reached from the seed's J5 axis; accepted
                         at once unless the seed is at a branch boundary and it moved >= 0.01 rad
          'boundary'     nearest acceptable of: stage 1, the flipped ambiguous branch flags, and
                         (J5 ~ 0) a fan of start angles for the wrist root
          'all_branches' stage 1 not acceptable: nearest acceptable of all 8 solutions
        max_step None (ik_raw): the nearest solution, regardless of jump/limits.
        """
        R, p = self._target(frame)
        A, W = self._prep(R, p)
        u, v = self._basis(A)
        sd = [float(x) for x in seed]
        lo, hi = self._lo, self._hi

        def check(q):
            q = self._wrap(q, sd)
            jump, ok = 0.0, max_step is not None
            for j in range(6):
                d = abs(q[j] - sd[j])
                if d > jump:
                    jump = d
                if not lo[j] - 1e-9 <= q[j] <= hi[j] + 1e-9:
                    ok = False
            return jump, q, ok and jump <= max_step

        b0 = self.branch_of(sd)
        t_seed = self._t_of(self._y5(sd[0], sd[1] + sd[2], sd[3]), u, v)
        cands = []  # (jump, q, acceptable)
        q = self._solve(A, W, b0[0], b0[1], t_seed, u, v)
        c1 = None
        if q is not None:
            c1 = check(q)
            cands.append(c1)
        bsh, bel, bwr = self._boundary(sd)
        bwr = bwr and BOUNDARY_WRIST_FAN
        if (bsh or bel or bwr) and not (
            c1 is not None and c1[2] and c1[0] < BOUNDARY_MIN_JUMP
        ):
            shs = (b0[0], -b0[0]) if bsh else (b0[0],)
            els = (b0[1], -b0[1]) if bel else (b0[1],)
            ts = (t_seed,) + (
                tuple(t_seed + d for d in BOUNDARY_T_FAN) if bwr else ()
            )
            for s_sh in shs:
                for s_el in els:
                    for t0 in ts:
                        if (s_sh, s_el) == b0[:2] and t0 == t_seed:
                            continue
                        q2 = self._solve(A, W, s_sh, s_el, t0, u, v)
                        if q2 is not None:
                            cands.append(check(q2))
            good = [c for c in cands if c[2]]
            if good:
                best = min(good, key=lambda c: c[0])
                return best[1], 'fast' if best is c1 else 'boundary'
        elif c1 is not None and c1[2]:
            return c1[1], 'fast'
        for s_sh, s_el in self.ARM_BRANCHES:
            for t0 in (t_seed, t_seed + math.pi):
                if (s_sh, s_el) == b0[:2] and t0 == t_seed:
                    continue
                q2 = self._solve(A, W, s_sh, s_el, t0, u, v)
                if q2 is not None:
                    cands.append(check(q2))
        good = [c for c in cands if c[2]]
        if good:
            return min(good, key=lambda c: c[0])[1], 'all_branches'
        if not cands:
            return None
        best = min(cands, key=lambda c: c[0])
        if max_step is None:
            return best[1], 'all_branches'
        return 'reject', best[0]

    # ------------------------------------------------------------------ Chain API
    def ik(self, frame, seed, max_step=0.2):
        """Same contract as Chain.ik: q (n,) accurate, inside the limits and within max_step of the
        seed (its branch), else RuntimeError. No analytic solution (unreachable pose): Chain.ik
        decides. Exact solutions exist but all jump / leave the limits: Chain.ik decides too
        (kdl_on_reject, default) or RuntimeError."""
        r = self._nearest(frame, seed, max_step)
        if r is not None and r[0] != 'reject' and self.check_kdl:
            if not self._c._accurate(
                pose_error(self._c.fk(np.array(r[0])), frame)
            ):
                r = None
        if r is None or (r[0] == 'reject' and self.kdl_on_reject):
            self.stats['kdl_fallback' if r is None else 'kdl_on_reject'] += 1
            return self._c.ik(
                frame, np.asarray(seed, dtype=float), max_step=max_step
            )
        if r[0] == 'reject':
            self.stats['reject'] += 1
            raise RuntimeError(
                f'IK jumped {r[1]:.3f} rad from seed or left the joint limits '
                '(branch change?)'
            )
        self.stats[r[1]] += 1
        return np.array(r[0])

    def diagnose(self, frame, seed, max_step):
        """Chain.diagnose, except where KDL does not converge on a pose that has exact solutions
        (near a singularity): that pose is not out of reach. From a seed at the wrist singularity
        it is that singularity; else it is classified (Chain.classify) with the exact solution on
        the seed's arm branch nearest the seed, or as a configuration change when there is none
        on that branch."""
        d = self._c.diagnose(frame, seed, max_step)
        if d['kind'] != 'unreachable':
            return d
        sols = self.all_solutions(frame)
        if not sols:
            return d
        seed = np.asarray(seed, dtype=float)
        if abs(_sin(float(seed[4]))) < WRIST_SING_SIN:
            # right at the wrist singularity neither KDL nor the closed form (whose wrist root is
            # degenerate there) follows the path: it is the singularity, not the reach
            return dict(
                kind='singularity',
                joint=self.joint_names[3],
                detail=dict(j5_deg=round(float(np.degrees(seed[4])), 2)),
                message='no IK solution continues the path at the wrist singularity (J5 ~ 0) '
                '(path passes through a singularity)',
            )
        near = [
            seed + (np.asarray(q, float) - seed + math.pi) % TWO_PI - math.pi
            for q in sols
        ]
        arm = self.branch_of(seed)[:2]
        same = [q for q in near if self.branch_of(q)[:2] == arm]
        if not same:
            q = min(near, key=lambda q: float(np.max(np.abs(q - seed))))
            return dict(
                kind='configuration_change',
                joint=None,
                detail=dict(q_deg=np.degrees(q).round(2).tolist()),
                message='reachable only in a different arm configuration than the path '
                'started in',
            )
        q = min(same, key=lambda q: float(np.max(np.abs(q - seed))))
        return self._c.classify(
            self._c.wrap_into_limits(q, seed), seed, max_step
        )

    def ik_raw(self, frame, seed):
        """Like Chain.ik_raw: (q, rc, (pos_err, rot_err)), q nearest the seed (wrapped)."""
        r = self._nearest(frame, seed, None)
        if r is None:
            return self._c.ik_raw(frame, seed)
        q = np.array(r[0])
        return q, 0, pose_error(self._c.fk(q), frame)

    def configurations(self, frame, seed, tries=None):
        """All distinct in-limit solutions (every branch, every in-limit 2*pi equivalent, e.g. J6
        at q6 and q6 -/+ 2 pi), nearest to the seed first (max |dq|)."""
        seed = np.asarray(seed, dtype=float)
        sols = []
        for q in self.all_solutions(frame):
            choices = []
            for j in range(6):
                cs = [
                    q[j] + TWO_PI * k
                    for k in range(-3, 4)
                    if self._lo[j] - 1e-9
                    <= q[j] + TWO_PI * k
                    <= self._hi[j] + 1e-9
                ]
                if not cs:
                    break
                choices.append(cs)
            else:
                for combo in (
                    np.array(np.meshgrid(*choices, indexing='ij'))
                    .reshape(6, -1)
                    .T
                ):
                    if not self._c._accurate(
                        pose_error(self._c.fk(combo), frame)
                    ):
                        continue
                    if not any(np.max(np.abs(combo - s)) < 1e-3 for s in sols):
                        sols.append(combo)
        sols.sort(key=lambda s: float(np.max(np.abs(s - seed))))
        return sols


LABELS_NOTE = (
    'FANUC-style labels (N/F wrist, U/D elbow, T/B shoulder) are not mapped here: the '
    'movej_ik_server convention (opw + reorder_shoulder_solutions, tool-dependent T/B) '
    'was not verified offline; use branch_of() tuples.'
)
