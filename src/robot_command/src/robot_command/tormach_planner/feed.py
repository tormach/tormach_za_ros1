"""tormach_planner: does a planned movel/movec hold its programmed feed?

strict_limits makes a move that cannot hold its feed an error; without it, a move with an absolute
velocity= gets a warning (move_commands). The check: the planned TCP speed stays at or above the
feed x (1 - HOLD_TOL) everywhere except where it accelerates out of or decelerates into a stop, or
changes from one move's feed to the next one's. A drop below the feed in the middle of a move or at
a blend corner fails, and so does a stretch where a limit holds the speed below the feed (also
within a ramp). A move (an item of a run between stops) whose speed never reaches the feed fails
too when translation alone would have reached it: the same move timed with only its translation
limits (the feed, its Cartesian acceleration, its corners; reference()) gets there, so the
shortfall comes from the tool's rotation or a joint limit. A short move that only its translation
acceleration keeps below the feed passes (nothing programmed could change that). Pure rotations
and movej pieces have no feed and are not checked.
"""

import numpy as np

from ..gcode import planner as PL

HOLD_TOL = 0.02  # the speed may be this much (relative) below the feed
DIP_TOL = 0.005  # a dip shallower than this (relative to the feed) is numerical, not a drop
BOUND_ACTIVE = 0.9  # the speed is at a limit (topp's velocity limit curve) above this fraction of it

# what a sample's speed cap is (seq/single per-sample codes)
CAP_FEED, CAP_ROTATION, CAP_CORNER = 0, 1, 2
# the piece a sample is on
ON_NONE, ON_LINE, ON_ARC, ON_BLEND = 0, 1, 2, 3

ROTATION = 'the tool turns faster than the rotation limit'
JOINT_SPEED = 'a joint reaches its speed limit'
JOINT_ACCEL = 'a joint reaches its acceleration limit'
ROTATION_ACCEL = 'the tool turns faster than its acceleration limit allows'
CORNER = 'the blend corner is too tight for this speed'
ARC = 'the arc is too tight for the acceleration limit'


def _cause(lbl, cap_why, on):
    """The reason for topp's velocity limit at one sample: its binding label (topp), what the speed
    cap is there and the piece."""
    if lbl == 'speed_cap' and cap_why == CAP_ROTATION:
        return ROTATION
    if lbl.startswith('joint_') and lbl.endswith('_vel'):
        return JOINT_SPEED
    if on == ON_BLEND:
        # the blend's curvature (Cartesian or joint acceleration), its change of rotation, its
        # lateral jerk cap
        return CORNER
    if lbl.startswith('joint_'):
        return JOINT_ACCEL
    if lbl == 'cart_accel_normal':
        return ARC
    # the speed cap lowered by the retries (joint limits between the samples)
    return JOINT_SPEED


_BIG = 1e9


def reference(u, xyz, cap, a_cart, g, opts, smooth_arc=False):
    """The TCP speed (m/s) at the grid u that translation alone reaches: the path timed from rest
    to rest (topp, retime) with the speed cap cap (per unit u: the feed, or a corner's cap) and the
    Cartesian acceleration a_cart (tangential and normal), without joint or rotation limits.
    """
    n = len(u)
    Q = np.zeros((n, 1))
    sdot, _, _ = PL.topp(
        Q, u, xyz, cap, [_BIG], [_BIG], a_cart, g=g, smooth_arc=smooth_arc
    )
    tt, _, _, _, ss = PL.retime(Q, sdot, u, opts)
    v = np.diff(ss) / np.maximum(np.diff(tt), 1e-12)
    return np.interp(u, 0.5 * (ss[:-1] + ss[1:]), v) * g


def drops(
    t,
    P,
    s_out,
    u,
    feed,
    g,
    xmax,
    xmax_lbl,
    cap_why,
    on,
    v_ref=None,
    spans=(),
    rot_acc=None,
):
    """Where the planned speed drops below the feed.

    t, P, s_out: output samples (times, TCP positions, path parameter u). On topp's grid u (n,):
    feed (TCP feed, m/s; NaN where not checked), g (TCP speed per unit u), xmax and xmax_lbl
    (topp's velocity limit curve, (du/dt)^2, and its binding labels), cap_why (CAP_*) and on
    (ON_*). v_ref (reference()), spans (list of (u0, u1): the moves) and rot_acc (bool (n,): the
    tangential acceleration is capped by the rotation limit): a move on which the speed never
    reaches the feed although v_ref does is a finding too (peak=True: speed is the highest TCP
    speed on it), unless it has one already. Returns a list of dict(u, speed, feed, cause[, peak]),
    one per stretch below the feed on one piece (speed: the lowest TCP speed there, m/s).
    """
    v = np.linalg.norm(np.diff(P, axis=0), axis=1) / np.maximum(
        np.diff(t), 1e-12
    )
    um = 0.5 * (s_out[:-1] + s_out[1:])
    checked = np.interp(um, u, np.isfinite(feed).astype(float)) > 0.999
    if not checked.any():
        return []
    F = np.interp(um, u, np.where(np.isfinite(feed), feed, 0.0))
    vb = np.interp(um, u, np.sqrt(np.maximum(xmax, 0.0)) * g)
    low = checked & (v < (1 - HOLD_TOL) * F)
    near = np.clip(np.searchsorted(u, um), 0, len(u) - 1)
    piece = np.asarray(on)[near]  # line, arc or blend: findings are per piece
    # A: a limit holds the speed below the feed (the speed is at topp's velocity limit there)
    bad = low & (vb < (1 - HOLD_TOL) * F) & (v >= BOUND_ACTIVE * vb)
    # B: a dip, the speed falls and rises again within a stretch below the feed (ramps out of and
    # into a stop, and changes between feeds, are monotonic); its bottom is the drop (the falling
    # and rising sides only follow from it)
    edges = np.flatnonzero(np.diff(np.concatenate([[0], low.astype(int), [0]])))
    for i0, i1 in zip(edges[::2], edges[1::2]):
        a, b = max(i0 - 1, 0), min(i1 + 1, len(v))
        w = v[a:b]
        depth = (
            np.minimum(
                np.maximum.accumulate(w), np.maximum.accumulate(w[::-1])[::-1]
            )
            - w
        )
        m = int(np.argmax(depth))
        if depth[m] <= DIP_TOL * F[a + m]:
            continue
        lo, hi, pm = m, m + 1, piece[a + m]
        while (
            lo > 0
            and depth[lo - 1] >= 0.9 * depth[m]
            and piece[a + lo - 1] == pm
        ):
            lo -= 1
        while (
            hi < len(w) and depth[hi] >= 0.9 * depth[m] and piece[a + hi] == pm
        ):
            hi += 1
        bad[a + lo : a + hi] |= low[a + lo : a + hi]
    # one finding per stretch on one piece (a line, an arc, a blend); its cause at the sample where
    # the limit curve is lowest relative to the feed
    out = []
    cut = np.concatenate([[True], piece[1:] != piece[:-1]])
    starts = np.flatnonzero(bad & (cut | ~np.concatenate([[False], bad[:-1]])))
    for i0 in starts:
        i1 = i0 + 1
        while i1 < len(v) and bad[i1] and not cut[i1]:
            i1 += 1
        # the stretch below the feed around it on the same piece (a dip's cause can be next to
        # its lowest point)
        lo, hi = i0, i1
        while lo > 0 and low[lo - 1] and piece[lo - 1] == piece[i0]:
            lo -= 1
        while hi < len(v) and low[hi] and piece[hi] == piece[i0]:
            hi += 1
        k = lo + int(np.argmin(vb[lo:hi] / np.maximum(F[lo:hi], 1e-12)))
        j = min(int(np.searchsorted(u, um[k])), len(u) - 1)
        if j > 0 and um[k] - u[j - 1] < u[j] - um[k]:
            j -= 1
        m = i0 + int(np.argmin(v[i0:i1]))
        out.append(
            dict(
                u=float(um[m]),
                speed=float(v[m]),
                feed=float(F[m]),
                cause=_cause(xmax_lbl[j], cap_why[j], on[j]),
            )
        )
    if v_ref is None:
        return out
    # C: a move that never reaches its feed, where translation alone would: the shortfall comes
    # from the rotation or the joints, through the limit curve where that is below the feed, else
    # through the acceleration
    vbg = np.sqrt(np.maximum(xmax, 0.0)) * g
    for ua, ub in spans:
        m = checked & (um >= ua) & (um <= ub)
        k = np.isfinite(feed) & (u >= ua) & (u <= ub)
        if (
            not m.any()
            or not k.any()
            or any(ua <= d['u'] <= ub for d in out)
            or not low[m].all()
            or not (v_ref[k] >= (1 - HOLD_TOL) * feed[k]).any()
        ):
            continue
        i = np.flatnonzero(m)[int(np.argmax(v[m]))]
        if v[i] >= (1 - HOLD_TOL) * v_ref[k].max():
            continue
        j = np.flatnonzero(k)[int(np.argmin(vbg[k] / feed[k]))]
        if vbg[j] < (1 - HOLD_TOL) * feed[j]:
            cause = _cause(xmax_lbl[j], cap_why[j], on[j])
        elif rot_acc is not None and rot_acc[k].any():
            cause = ROTATION_ACCEL
        else:
            cause = JOINT_ACCEL
        out.append(
            dict(
                u=float(um[i]),
                speed=float(v[i]),
                feed=float(F[i]),
                cause=cause,
                peak=True,
            )
        )
    return out
