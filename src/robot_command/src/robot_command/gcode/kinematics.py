"""Kinematics for run_gcode planning.

URDF -> PyKDL chain (built by hand; kdl_parser_py is not installed in the robot image),
FK, seeded IK, and the user/tool frame transforms with robot_command's semantics:

    world_T_tool0 = world_T_user * user_T_tcp * (tool0_T_tcp)^-1

(execution_commands/move_commands.py _apply_frames_to_pose). Poses use x, y, z plus
a, b, c Euler angles in the static-axes 'sxyz' convention (rpl/pose.py), which equals
KDL Rotation.RPY(a, b, c). Units here are SI (m, rad) unless stated.
"""

import math
import xml.etree.ElementTree as ET

import numpy as np
import PyKDL as kdl


def _floats(s, n=3, default=None, what='vector'):
    """Parse an URDF 'x y z' attribute. Missing -> default (if given); malformed -> error."""
    if s is None:
        if default is None:
            raise ValueError(f'missing {what}')
        return list(default)
    v = [float(x) for x in s.split()]
    if len(v) != n or not all(math.isfinite(x) for x in v):
        raise ValueError(f'malformed {what}: {s!r}')
    return v


def _rot_np(M):
    """kdl.Rotation -> numpy 3x3."""
    return np.array([[M[r, c] for c in range(3)] for r in range(3)])


def rot_axis_batch(axis, angles):
    """Rotations about one unit axis by each angle: (m, 3, 3) (Rodrigues)."""
    K = np.array(
        [[0, -axis[2], axis[1]], [axis[2], 0, -axis[0]], [-axis[1], axis[0], 0]]
    )
    a = np.asarray(angles, dtype=float)[:, None, None]
    return np.eye(3) + np.sin(a) * K + (1 - np.cos(a)) * (K @ K)


def _frame_from_xyz_rpy(xyz, rpy):
    return kdl.Frame(kdl.Rotation.RPY(*rpy), kdl.Vector(*xyz))


class Chain:
    """Serial chain from base_link to tip_link parsed from a URDF string."""

    def __init__(self, urdf_xml, base_link='world', tip_link='tool0'):
        root = ET.fromstring(urdf_xml)
        by_child = {
            j.find('child').get('link'): j for j in root.findall('joint')
        }
        joints = []
        link = tip_link
        while link != base_link:
            j = by_child[link]  # KeyError: tip not connected to base
            joints.append(j)
            link = j.find('parent').get('link')
        joints.reverse()
        self.chain = kdl.Chain()
        # per segment (rotation, translation, unit joint axis or None) for fk_batch
        self._segs = []
        self.joint_names, lo, hi = [], [], []
        for j in joints:
            o = j.find('origin')
            name = j.get('name')
            f = _frame_from_xyz_rpy(
                _floats(
                    o.get('xyz') if o is not None else None,
                    default=[0] * 3,
                    what=f'{name} origin xyz',
                ),
                _floats(
                    o.get('rpy') if o is not None else None,
                    default=[0] * 3,
                    what=f'{name} origin rpy',
                ),
            )
            if j.get('type') in ('revolute', 'continuous'):
                ax = j.find('axis')
                # URDF default axis is (1, 0, 0) when <axis> is omitted
                av = _floats(
                    ax.get('xyz') if ax is not None else None,
                    default=[1, 0, 0],
                    what=f'{name} axis',
                )
                if math.sqrt(sum(x * x for x in av)) < 1e-9:
                    raise ValueError(f'{name}: zero joint axis')
                axis = kdl.Vector(*av)
                self._segs.append(
                    (
                        _rot_np(f.M),
                        np.array(list(f.p)),
                        np.array(av) / np.linalg.norm(av),
                    )
                )
                # KDL joint about `axis` expressed in the joint frame (= f), then f
                kj = kdl.Joint(
                    j.get('name'), f.p, f.M * axis, kdl.Joint.RotAxis
                )
                self.chain.addSegment(
                    kdl.Segment(j.find('child').get('link'), kj, f)
                )
                lim = j.find('limit')
                self.joint_names.append(j.get('name'))
                lo.append(
                    float(lim.get('lower', -math.pi))
                    if lim is not None
                    else -math.pi
                )
                hi.append(
                    float(lim.get('upper', math.pi))
                    if lim is not None
                    else math.pi
                )
            elif j.get('type') == 'fixed':
                self._segs.append((_rot_np(f.M), np.array(list(f.p)), None))
                self.chain.addSegment(
                    kdl.Segment(
                        j.find('child').get('link'),
                        kdl.Joint(j.get("name"), getattr(kdl.Joint, "None")),
                        f,
                    )
                )
            else:
                raise ValueError(
                    f"unsupported joint type {j.get('type')} in chain"
                )
        self.n = self.chain.getNrOfJoints()
        self.lower, self.upper = np.array(lo), np.array(hi)
        self._fk = kdl.ChainFkSolverPos_recursive(self.chain)
        # damped least-squares IK (_dls): KDL's FK and Jacobian, buffers reused per call
        self._jac = kdl.ChainJntToJacSolver(self.chain)
        self._qa, self._f = kdl.JntArray(self.n), kdl.Frame()
        self._J = kdl.Jacobian(self.n)
        self._eye = np.eye(self.n)

    # ------------------------------------------------------------------ FK / IK
    def fk(self, q):
        """q (n,) rad -> kdl.Frame of tip in base."""
        q = np.asarray(q, dtype=float)
        if q.shape != (self.n,) or not np.all(np.isfinite(q)):
            raise ValueError(
                f'fk expects {self.n} finite joint values, got {q!r}'
            )
        a = kdl.JntArray(self.n)
        for i, v in enumerate(q):
            a[i] = float(v)
        f = kdl.Frame()
        if self._fk.JntToCart(a, f) < 0:
            raise RuntimeError('FK failed')
        return f

    def fk_batch(self, Q):
        """Batch FK in numpy: Q (m, n) -> (R (m, 3, 3), p (m, 3)) of the tip, the same poses as fk()
        for every row (one matrix product per joint for all rows instead of a KDL call per row).
        """
        Q = np.atleast_2d(np.asarray(Q, dtype=float))
        if Q.shape[1] != self.n or not np.all(np.isfinite(Q)):
            raise ValueError(
                f'fk_batch expects (m, {self.n}) finite joint values'
            )
        R = np.broadcast_to(np.eye(3), (len(Q), 3, 3)).copy()
        p = np.zeros((len(Q), 3))
        j = 0
        for M, t, axis in self._segs:
            p = p + R @ t
            R = R @ M
            if axis is not None:
                R = R @ rot_axis_batch(axis, Q[:, j])
                j += 1
        return R, p

    def fk_xyz(self, Q):
        """Batch FK: Q (m, n) -> (m, 3) positions."""
        return self.fk_batch(Q)[1]

    def wrap_into_limits(self, q, seed):
        """Revolute joints: add multiples of 2*pi so each angle lies within its limits, choosing the
        equivalent closest to the seed (the IK solver itself does not wrap)."""
        q = np.array(q, dtype=float)
        for j in range(self.n):
            cands = [q[j] + 2 * math.pi * k for k in range(-3, 4)]
            ok = [
                c
                for c in cands
                if self.lower[j] - 1e-9 <= c <= self.upper[j] + 1e-9
            ]
            if ok:
                q[j] = min(ok, key=lambda c: abs(c - seed[j]))
        return q

    def configurations(self, frame, seed, tries=40):
        """Distinct in-limit IK solutions (arm configurations) for frame, nearest to seed first."""
        rng = np.random.default_rng(1)
        sols = []
        for t in range(tries):
            s0 = (
                np.asarray(seed, dtype=float)
                if t == 0
                else rng.uniform(self.lower, self.upper)
            )
            q, rc, err = self.ik_raw(frame, s0)
            if (
                self._accurate(err)
                and np.all(q >= self.lower - 1e-9)
                and np.all(q <= self.upper + 1e-9)
            ):
                if not any(np.max(np.abs(q - s)) < 1e-3 for s in sols):
                    sols.append(q)
        return sols

    # damped least-squares IK (_dls): rotation error weight (m per rad, so 1 mrad counts like
    # 0.1 mm), iteration cap, and the error at which it stops refining
    DLS_ROT_WEIGHT_M = 0.1
    DLS_MAX_ITER = 200
    DLS_DONE = 1e-13
    # a joint the solver stops at its limit stays this far inside (rad), so that the joint spline
    # through IK samples held there does not pass the limit between them
    DLS_LIMIT_MARGIN_RAD = 1e-3

    def _err(self, q, frame):
        """(e, J) at q: e the 6-vector from the tip to frame in the base frame (position in m,
        rotation vector in rad), J the tip Jacobian in the base frame, rows (v, w). Both from
        KDL's FK and Jacobian solvers (closed-form products, the same in every KDL version).
        """
        a = self._qa
        for i, v in enumerate(q):
            a[i] = float(v)
        f = self._f
        self._fk.JntToCart(a, f)
        self._jac.JntToJac(a, self._J)
        dp = frame.p - f.p
        dr = (frame.M * f.M.Inverse()).GetRot()
        e = np.array([dp[0], dp[1], dp[2], dr[0], dr[1], dr[2]])
        J = np.array([list(self._J.getColumn(c)) for c in range(self.n)]).T
        return e, J

    def _dls(self, frame, seed, keep_in_limits=True):
        """Seeded IK by damped least squares (Levenberg-Marquardt) on the chain's FK and Jacobian.
        Every step is the smallest joint change that reduces the pose error, so the solution stays
        next to the seed and does not drift along redundant directions (near a wrist singularity
        J4 and J6 trade off almost freely), and it stays inside the joint limits (_dls_step). It
        depends only on the FK and Jacobian, not on an IK library's internal search. Returns
        (q, converged). keep_in_limits=False solves without the limits (failure diagnosis: which
        joint the pose needs past its limit)."""
        w = np.array([1.0] * 3 + [self.DLS_ROT_WEIGHT_M] * 3)
        q = np.asarray(seed, dtype=float).copy()
        e, J = self._err(q, frame)
        e = e * w
        cost = float(e @ e)
        lam = 1e-6
        for _ in range(self.DLS_MAX_ITER):
            if cost <= self.DLS_DONE**2:
                return q, True
            Jw = J * w[:, None]
            while True:
                if keep_in_limits:
                    dq = self._dls_step(q, Jw, e, lam)
                else:
                    dq = np.linalg.solve(Jw.T @ Jw + lam * self._eye, Jw.T @ e)
                q2 = q + dq
                e2, J2 = self._err(q2, frame)
                e2 = e2 * w
                c2 = float(e2 @ e2)
                if c2 < cost:
                    q, e, J, cost = q2, e2, J2, c2
                    lam = max(lam * 0.1, 1e-12)
                    break
                lam *= 10.0
                if lam > 1e6:
                    return (
                        q,
                        False,
                    )  # no step reduces the error: a local minimum
        return q, cost <= self.DLS_DONE**2

    def _dls_step(self, q, J, e, lam):
        """One damped least-squares step from q, kept inside the joint limits: a joint whose step
        would leave its range stops at the limit and the other joints solve for the rest (near a
        wrist singularity J4 takes the rotation when J6 is at its limit, instead of J6 crossing
        it and wrapping by a full turn)."""
        dq = np.linalg.solve(J.T @ J + lam * self._eye, J.T @ e)
        m = self.DLS_LIMIT_MARGIN_RAD
        if np.all(q + dq >= self.lower + m) and np.all(
            q + dq <= self.upper - m
        ):
            return dq  # the usual case: no joint near its limit
        dq = np.zeros(self.n)
        free = np.ones(self.n, dtype=bool)
        r = e.copy()
        for _ in range(self.n):
            Jf = J[:, free]
            dq[free] = np.linalg.solve(
                Jf.T @ Jf + lam * np.eye(int(free.sum())), Jf.T @ r
            )
            lower = np.minimum(self.lower + self.DLS_LIMIT_MARGIN_RAD, q)
            upper = np.maximum(self.upper - self.DLS_LIMIT_MARGIN_RAD, q)
            lo = free & (q + dq < lower)
            hi = free & (q + dq > upper)
            out = lo | hi
            if not out.any():
                break
            dq[lo] = lower[lo] - q[lo]
            dq[hi] = upper[hi] - q[hi]
            r = r - J[:, out] @ dq[out]
            free &= ~out
            if not free.any():
                break
        return dq

    def ik_raw(self, frame, seed, keep_in_limits=False):
        """Unchecked seeded IK: (q, rc, (pos_err_m, rot_err_rad)), by default without the joint
        limits (for failure diagnosis). rc is 0 when the solver converged, -1 otherwise.
        """
        q, ok = self._dls(frame, seed, keep_in_limits)
        q = self.wrap_into_limits(q, seed)
        return q, (0 if ok else -1), pose_error(self.fk(q), frame)

    def diagnose(self, frame, seed, max_step):
        """Classify why ik(frame, seed) fails. Returns dict(kind, joint, detail, message)."""
        q, rc, err = self.ik_raw(frame, seed)
        if not self._accurate(err):
            # retry from a few other seeds: if none converges, the pose is out of reach / orientation
            best = (err, q)
            for k in range(8):
                s2 = np.array(seed) + np.random.default_rng(k).uniform(
                    -1.0, 1.0, self.n
                )
                q2, rc2, e2 = self.ik_raw(frame, s2)
                if e2[0] + e2[1] < best[0][0] + best[0][1]:
                    best = (e2, q2)
            err, q = best
            if not self._accurate(err):
                if err[0] < 1e-4 and err[1] < np.radians(0.5):
                    msg = 'pose is at the edge of the robot\'s reach (arm fully stretched)'
                else:
                    msg = (
                        f'pose is out of reach (closest solution misses by {err[0] * 1e3:.1f} mm, '
                        f'{np.degrees(err[1]):.1f} deg)'
                    )
                return dict(
                    kind='unreachable',
                    joint=None,
                    detail=dict(
                        position_error_m=round(err[0], 6),
                        orientation_error_rad=round(err[1], 6),
                    ),
                    message=msg,
                )
            return dict(
                kind='configuration_change',
                joint=None,
                detail=dict(q_deg=np.degrees(q).round(2).tolist()),
                message='reachable only in a different arm configuration than the path started in',
            )
        return self.classify(q, seed, max_step)

    def classify(self, q, seed, max_step):
        """diagnose() for an accurate solution q of the pose (wrapped into the limits where it can
        be): a joint limit, a jump between samples (singularity), or unknown."""
        # ik_raw wraps each angle into the limits where it can: a joint that keeps turning past its
        # limit (J6 past +-360 deg) then looks like a full-turn jump. The equivalent nearest the
        # seed shows what the path really needs: if that is a small step out of the limits, the
        # joint is running into its limit.
        seed = np.asarray(seed, dtype=float)
        qn = seed + (q - seed + math.pi) % (2 * math.pi) - math.pi
        out = (qn < self.lower - 1e-9) | (qn > self.upper + 1e-9)
        if out.any() and np.max(np.abs(qn - seed)) <= max_step:
            q = qn
        low, high = q < self.lower - 1e-9, q > self.upper + 1e-9
        if low.any() or high.any():
            j = int(np.argmax(low | high))
            lim = self.lower[j] if low[j] else self.upper[j]
            detail = dict(
                value_deg=round(float(np.degrees(q[j])), 2),
                limit_deg=round(float(np.degrees(lim)), 2),
                side='lower' if low[j] else 'upper',
            )
            return dict(
                kind='joint_limit',
                joint=self.joint_names[j],
                detail=detail,
                message=joint_limit_message(self.joint_names[j], q[j], lim),
            )
        jump = np.abs(q - np.asarray(seed))
        j = int(np.argmax(jump))
        if jump[j] > max_step:
            near = (
                'near the wrist singularity (J5 ~ 0) '
                if abs(q[4]) < WRIST_NEAR_RAD or abs(seed[4]) < WRIST_NEAR_RAD
                else ''
            )
            return dict(
                kind='singularity',
                joint=self.joint_names[j],
                detail=dict(
                    jump_deg=round(float(np.degrees(jump[j])), 2),
                    j5_deg=round(float(np.degrees(q[4])), 2),
                ),
                message=f'{self.joint_names[j]} would jump {np.degrees(jump[j]):.0f} deg between samples {near}'
                '(path passes through a singularity or reconfiguration)',
            )
        return dict(
            kind='unknown',
            joint=None,
            detail={},
            message='IK failed for an unclassified reason',
        )

    POS_TOL, ROT_TOL = (
        1e-6,
        1e-5,
    )  # accepted IK accuracy (m, rad), same in ik() and diagnose()

    def is_accurate(self, err):
        """True if a pose error (pos m, rot rad) is within the IK's accepted accuracy."""
        return self._accurate(err)

    def _accurate(self, err):
        return err[0] <= self.POS_TOL and err[1] <= self.ROT_TOL

    def ik(self, frame, seed, max_step=0.2):
        """Seeded IK (damped least squares, _dls). Returns q (n,) or raises. Rejects solutions that jump more
        than max_step rad on any joint from the seed (a different branch). Near singularities
        (e.g. a fully stretched arm) the solver can stall from the exact seed, so a few slightly
        perturbed seeds are tried before giving up."""
        seed = np.asarray(seed, dtype=float)
        q, rc, err = self.ik_raw(frame, seed, keep_in_limits=True)
        if not self._accurate(err):
            rng = np.random.default_rng(0)
            for k in range(8):
                q2, rc2, e2 = self.ik_raw(
                    frame,
                    seed + rng.uniform(-0.05, 0.05, self.n) * (1 + k),
                    keep_in_limits=True,
                )
                if self._accurate(e2) and (
                    not self._accurate(err)
                    or np.max(np.abs(q2 - seed)) < np.max(np.abs(q - seed))
                ):
                    q, err = q2, e2
                    if np.max(np.abs(q - seed)) <= max_step:
                        break
        if not self._accurate(err):
            raise RuntimeError(f'IK inaccurate: {err}')
        jump = np.max(np.abs(q - np.asarray(seed)))
        if jump > max_step:
            raise RuntimeError(
                f'IK jumped {jump:.3f} rad from seed (branch change?)'
            )
        if np.any(q < self.lower - 1e-9) or np.any(q > self.upper + 1e-9):
            raise RuntimeError(
                f'IK solution outside joint limits: {np.degrees(q).round(2)}'
            )
        return q


# |J5| below this: the wrist counts as at its singularity in the diagnosis texts
WRIST_NEAR_RAD = math.radians(5.0)
# the singularities by name, for log texts (near= of joint_limit_message)
SINGULARITY_TEXT = dict(
    wrist='the wrist singularity (J5 ~ 0)',
    elbow='the elbow singularity (arm fully stretched)',
    shoulder='the shoulder singularity (wrist point over the J1 axis)',
)


def joint_limit_message(joint, value, limit, near=None, up_to=False):
    """Log text of a joint-limit diagnosis: 'joint_1 would need [up to] 176.3 deg (limit 169.6)'
    (value, limit in rad), with ' near the wrist singularity (J5 ~ 0)' etc. for near='wrist',
    'elbow' or 'shoulder' (SINGULARITY_TEXT)."""
    tail = f' near {SINGULARITY_TEXT[near]}' if near else ''
    return (
        f'{joint} would need {"up to " if up_to else ""}{math.degrees(value):.1f} deg '
        f'(limit {math.degrees(limit):.1f}){tail}'
    )


# ---------------------------------------------------------------------- frames
def frame_from_pose(x, y, z, a, b, c):
    """robot_command Pose (SI, sxyz Euler) -> kdl.Frame."""
    return kdl.Frame(kdl.Rotation.RPY(a, b, c), kdl.Vector(x, y, z))


def pose_error(f1, f2):
    """(translation m, rotation rad) between two frames."""
    d = kdl.diff(f1, f2)
    return (d.vel.Norm(), d.rot.Norm())
