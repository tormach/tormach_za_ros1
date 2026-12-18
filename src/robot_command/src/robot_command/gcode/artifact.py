"""Planned-artifact identity, cache and conversion for run_gcode.

- context: everything a plan depends on (source file content, frames by pose value, robot model,
  joint limits, planner options and version, software release, controller interpolation). context_hash = sha256 of its
  canonical JSON; it is the cache key (input identity).
- artifact_id: sha256 of the canonical artifact payload itself (content identity), so what is
  displayed and what is executed can be checked to be the same thing.
- cache: per context hash, a JSON file (metadata) and an .npz file (trajectory arrays, named by
  content) in ~/.cache/robot_command/gcode (per robot, survives restarts); the least recently used
  plans are removed when the cache exceeds CACHE_MAX_BYTES.
"""

import glob
import hashlib
import importlib.util
import json
import logging
import os
import pkgutil
import tempfile
import time

import numpy as np

PLANNER_VERSION = 'run_gcode-planner 0.6'  # 0.6: output switches (M3/M4/M5, M64/M65) in the events
# 0.5: tool vectors (G0/G1 I J K), 5-axis operations
# 0.4: path modes (G64 P blending, G61, G61.1)
# 0.3: IK retries, start-configuration search, zero-length guard
CACHE_DIR = os.path.expanduser('~/.cache/robot_command/gcode')
# size budget of the cache, least recently used plans removed first (about 3 MB per minute of motion)
CACHE_MAX_BYTES = 256 * 1024**2
_log = logging.getLogger(__name__)


def _planner_source_hash():
    """Hash of this package's modules, so any planner change invalidates cached plans (no reliance on
    remembering to bump PLANNER_VERSION). Uses each module's source, or its compiled code when the
    installed package has no sources (setup.py removes .py files that have a .pyc).
    """
    pkg = __name__.rpartition('.')[0]
    h = hashlib.sha256()
    for mod in sorted(
        m.name
        for m in pkgutil.iter_modules(
            [os.path.dirname(os.path.abspath(__file__))]
        )
    ):
        spec = importlib.util.find_spec(f'{pkg}.{mod}')
        src = spec.loader.get_source(spec.name)
        h.update(mod.encode())
        h.update(
            src.encode()
            if src is not None
            else open(spec.origin, 'rb').read()[16:]
        )  # pyc: skip header
    return h.hexdigest()


PLANNER_SOURCE_SHA256 = _planner_source_hash()


def _canon(obj):
    return json.dumps(
        obj, sort_keys=True, separators=(',', ':'), default=_jsonable
    )


def _jsonable(o):
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, (np.floating, np.integer)):
        return o.item()
    raise TypeError(f'not serializable: {type(o)}')


def sha256_hex(data: bytes):
    return hashlib.sha256(data).hexdigest()


def round_list(v, nd=9):
    return None if v is None else [round(float(x), nd) for x in v]


def software_version():
    """The installed software release and image (set in the robot's container), so that an upgrade,
    which may change the planner's dependencies too, invalidates cached plans.
    """
    return dict(
        release=os.environ.get('RELEASE_VERSION'),
        image=os.environ.get('IMAGE_VERSION'),
    )


def make_context(
    source_path, user_frame, tool_frame, urdf, joint_names, vlim, alim, options
):
    """user_frame / tool_frame: dict(name, pose=[x, y, z, qx, qy, qz, qw] of the transform used)."""
    return dict(
        schema='run_gcode_context/0',
        planner=PLANNER_VERSION,
        planner_source_sha256=PLANNER_SOURCE_SHA256,
        software=software_version(),
        source_sha256=sha256_hex(open(source_path, 'rb').read()),
        user_frame=dict(
            name=user_frame['name'], pose=round_list(user_frame['pose'])
        ),
        tool_frame=dict(
            name=tool_frame['name'], pose=round_list(tool_frame['pose'])
        ),
        urdf_sha256=sha256_hex(urdf.encode()),
        joint_limits={
            n: dict(v=float(v), a=float(a))
            for n, v, a in zip(joint_names, vlim, alim)
        },
        options=options,
        controller=dict(
            interpolation='quintic (positions, velocities, accelerations at every knot)',
            wrapping='none',
        ),
    )


def context_hash(ctx):
    return sha256_hex(_canon(ctx).encode())


def make_artifact(ctx, ctx_hash, joint_names, plans, program, src_file):
    """The plan of a program: its operations with the non-motion words before each (events_before,
    with the output switches among them) and those after the last operation (events_after).
    """
    ops = []
    op_ids = {p.op for p in plans}
    prev_q = None
    for p in plans:
        # the operation starts where the previous one ends (no joint move between them)?
        continues = (
            None
            if p.q is None or prev_q is None
            else bool(np.max(np.abs(np.asarray(p.q[0]) - prev_q)) < 1e-3)
        )
        ops.append(
            dict(
                operation_id=p.op,
                name=program.op_names.get(p.op),
                status='failed' if p.failure else 'complete',
                t=None if p.t is None else np.round(p.t, 6),
                q=p.q,
                qd=p.qd,
                qdd=p.qdd,
                boundary=dict(
                    start=dict(at_rest=True, from_previous=continues),
                    end=dict(at_rest=True),
                    entry_q=None if p.q is None else p.q[0],
                    exit_q=None if p.q is None else p.q[-1],
                ),
                segments=p.segments,
                binding=p.binding,
                checkpoints=p.checkpoints,
                failure=p.failure,
                nominal_remainder_world=p.remainder_world,
                verification=p.verification,
                warnings=getattr(p, 'warnings', []),
                events_before=[
                    e for e in program.events if e['before_op'] == p.op
                ],
            )
        )
        if p.q is not None:
            prev_q = np.asarray(p.q[-1])
    art = dict(
        schema='planned_artifact/1',
        joint_names=joint_names,
        units=dict(t='s', q='rad', qd='rad/s', qdd='rad/s^2', xyz='m'),
        source=dict(file=src_file),
        notes=program.notes,
        status='failed' if any(p.failure for p in plans) else 'complete',
        operations=ops,
        events_after=[
            e for e in program.events if e['before_op'] not in op_ids
        ],
        context=ctx,
        context_hash=ctx_hash,
    )
    art = json.loads(_canon(art))  # plain JSON types
    art['artifact_id'] = sha256_hex(_canon(art).encode())
    return art


def verify_artifact_id(art):
    body = {k: v for k, v in art.items() if k != 'artifact_id'}
    return sha256_hex(_canon(body).encode()) == art.get('artifact_id')


ARRAYS = (
    't',
    'q',
    'qd',
    'qdd',
)  # per-operation trajectory arrays: stored in binary next to the JSON


TMP_PREFIX = (
    '.tmp-'  # writes in progress (hidden: not matched by the entry globs)
)


def cache_path(ctx_hash):
    return os.path.join(CACHE_DIR, ctx_hash + '.json')


def arrays_path(ctx_hash, artifact_id):
    """The .npz file is named by the plan's content: the JSON, renamed into place last, names the
    arrays it was written with, so concurrent writers never pair one's JSON with another's arrays.
    """
    return os.path.join(CACHE_DIR, f'{ctx_hash}.{artifact_id[:16]}.npz')


def load_cached(ctx_hash, log=_log.warning):
    """The complete cached plan for this context, or None. Trajectory arrays come back as numpy arrays.
    The context hash (in the file name and the JSON) identifies the plan; files are written atomically.
    The artifact id is checked against the loaded content, so what runs is exactly what was planned.
    An unusable entry (corrupt or truncated file, wrong content, ...) is a miss: it is removed and the
    reason passed to `log`. Never raises.
    """
    p = cache_path(ctx_hash)
    if not os.path.exists(p):
        return None
    try:
        with open(p) as fh:
            art = json.load(fh)
        if art['context_hash'] != ctx_hash:
            raise ValueError('stored for another context')
        if art['status'] != 'complete':
            # never reuse a failed plan: plan again (the cause may have been fixed)
            raise ValueError('not a complete plan')
        with open(
            arrays_path(ctx_hash, art['artifact_id']), 'rb'
        ) as fh, np.load(fh, allow_pickle=False) as data:
            for i, op in enumerate(art['operations']):
                for k in ARRAYS:
                    op[k] = data[f'{i}_{k}']
        if not verify_artifact_id(art):
            raise ValueError('content does not match its artifact id')
    except Exception as e:  # noqa: BLE001 - never fail the program
        if not os.path.exists(p):
            return None  # removed meanwhile (pruned by another process)
        remove_cached(ctx_hash)
        log(
            f'run_gcode: cached plan {ctx_hash[:12]} unusable ({type(e).__name__}: {e}); '
            'removed, planning again'
        )
        return None
    try:
        os.utime(p)  # most recently used: kept longest by prune_cache
    except OSError:
        pass
    return art


def remove_cached(ctx_hash):
    """Remove the cache entry of this context (the JSON and any arrays). Never raises."""
    _unlink(
        cache_path(ctx_hash),
        *glob.glob(os.path.join(CACHE_DIR, ctx_hash + '.*.npz')),
    )


def _unlink(*paths):
    for f in paths:
        try:
            os.unlink(f)
        except OSError:
            pass


def _write_atomic(path, mode, write):
    """Write to a temporary file in the cache directory, flush it to disk, then rename it into place:
    readers see the old file or the complete new one, also after a power loss.
    """
    fd, tmp = tempfile.mkstemp(dir=CACHE_DIR, prefix=TMP_PREFIX)
    try:
        with os.fdopen(fd, mode) as fh:
            write(fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        _unlink(tmp)
        raise


def save_cached(art, log=_log.warning):
    """JSON metadata + .npz arrays; the JSON is written last, so a plan is only found once complete.
    Best effort: any error (full disk, read-only or missing cache directory, ...) is passed to `log`
    and the plan is not cached; nothing is left behind. Returns True when the plan was cached.
    """
    npz = arrays_path(art['context_hash'], art['artifact_id'])
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        meta = dict(
            art,
            operations=[
                {k: v for k, v in op.items() if k not in ARRAYS}
                for op in art['operations']
            ],
        )
        arrays = {
            f'{i}_{k}': np.asarray(op[k], float)
            for i, op in enumerate(art['operations'])
            for k in ARRAYS
        }
        _write_atomic(npz, 'wb', lambda fh: np.savez(fh, **arrays))
        _write_atomic(
            cache_path(art['context_hash']),
            'w',
            lambda fh: json.dump(meta, fh),
        )
    except Exception as e:  # noqa: BLE001 - never fail the program
        _unlink(npz)
        log(
            f'run_gcode: plan not cached ({type(e).__name__}: {e}); it will be planned again next time'
        )
        return False
    if cache_path(art['context_hash']) in prune_cache():
        log(
            f'run_gcode: plan not cached: larger than the cache ({CACHE_MAX_BYTES >> 20} MB)'
        )
        return False
    return True


def _scan_cache():
    """Entries as (last used, JSON path, [array paths], bytes), most recently used first, and the files
    that belong to no entry (writes in progress or interrupted, older formats). Files removed
    meanwhile by another process are skipped."""
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        return [], []
    json_hashes = {n[:-5] for n in names if n.endswith('.json')}
    arrays, others = {}, []
    for n in names:
        h = n.split('.', 1)[0]
        if n.endswith('.npz') and n.count('.') == 2 and h in json_hashes:
            arrays.setdefault(h, []).append(os.path.join(CACHE_DIR, n))
        elif not n.endswith('.json'):
            others.append(os.path.join(CACHE_DIR, n))
    entries = []
    for h in json_hashes:
        p = os.path.join(CACHE_DIR, h + '.json')
        try:
            st = os.stat(p)
            size = st.st_size
            for f in arrays.get(h, []):
                try:
                    size += os.path.getsize(f)
                except OSError:
                    pass
            entries.append((st.st_mtime, p, arrays.get(h, []), size))
        except OSError:
            pass
    entries.sort(key=lambda e: e[0], reverse=True)
    return entries, others


def prune_cache(max_bytes=None, stale_s=3600):
    """Remove the least recently used plans until the cache is within max_bytes (default
    CACHE_MAX_BYTES); a plan larger than that is removed first. Also removes plans without arrays
    (older format) and files of no plan (interrupted writes, older formats) older than stale_s.
    Returns the JSON paths of the removed plans. Never raises."""
    if max_bytes is None:
        max_bytes = CACHE_MAX_BYTES
    now = time.time()
    entries, others = _scan_cache()
    # without arrays, or larger than the whole budget (removing other plans would not help)
    drop = [e for e in entries if not e[2] or e[3] > max_bytes]
    complete = [e for e in entries if e not in drop]
    total = sum(e[3] for e in complete)
    while complete and total > max_bytes:
        e = complete.pop()  # least recently used
        drop.append(e)
        total -= e[3]
    for _, p, npzs, _ in drop:
        _unlink(p, *npzs)
    for f in others:
        try:
            if now - os.path.getmtime(f) > stale_s:
                os.unlink(f)
        except OSError:
            pass
    return [e[1] for e in drop]


def to_joint_trajectory(art, op_index):
    """ROS JointTrajectory for one planned operation (positions, velocities, accelerations)."""
    import rospy
    from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint

    op = art['operations'][op_index]
    jt = JointTrajectory(joint_names=list(art['joint_names']))
    cols = (
        np.asarray(op[k], float).tolist() for k in ARRAYS
    )  # plain floats: fast to build and send
    for t, q, qd, qdd in zip(*cols):
        jt.points.append(
            JointTrajectoryPoint(
                positions=q,
                velocities=qd,
                accelerations=qdd,
                time_from_start=rospy.Duration.from_sec(t),
            )
        )
    if jt.points:
        jt.points[0].time_from_start.nsecs += 1  # like Trajectory.load_from_csv
    return jt
