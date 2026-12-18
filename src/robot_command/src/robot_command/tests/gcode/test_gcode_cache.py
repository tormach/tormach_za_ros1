"""Offline tests for the run_gcode plan cache (no ROS master, no robot)."""

import os

import numpy as np
import pytest

from robot_command.gcode import artifact
from robot_command.gcode.parser import Program
from robot_command.gcode.planner import OperationPlan, PlanOptions

FIX = os.path.join(os.path.dirname(__file__), 'fixtures')
NAMES = ['j%d' % i for i in range(6)]
VLIM = [2.0, 3.1, 3.9, 4.4, 5.7, 9.3]
ALIM = [6.0, 10.0, 12.0, 40.0, 48.0, 80.0]


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch):
    d = tmp_path / 'cache'
    monkeypatch.setattr(artifact, 'CACHE_DIR', str(d))
    return d


def _context(tmp_path, k=0):
    src = tmp_path / 'p.nc'
    if not src.exists():
        src.write_text('G21 G90\nG0 X0 Y0 Z5\nG1 Z0 F500\nG1 X10\nG0 Z5\n')
    return artifact.make_context(
        str(src),
        dict(name='table', pose=[k, 0, 0, 0, 0, 0, 1]),
        dict(name='', pose=None),
        '<robot/>',
        NAMES,
        VLIM,
        ALIM,
        PlanOptions().as_dict(),
    )


def _artifact(tmp_path, k=0, n=50, n_ops=2):
    """A complete artifact with synthetic trajectories (n samples per operation)."""
    rng = np.random.default_rng(k)
    plans = []
    for op in range(n_ops):
        t = np.arange(n) * 0.004
        plans.append(
            OperationPlan(
                op=op,
                t=t,
                q=rng.normal(size=(n, 6)),
                qd=rng.normal(size=(n, 6)),
                qdd=rng.normal(size=(n, 6)),
                verification=dict(duration_s=float(t[-1])),
            )
        )
    prog = Program(moves=[], units='mm', op_names={0: 'Op1', 1: 'Op2'})
    ctx = _context(tmp_path, k)
    return artifact.make_artifact(
        ctx, artifact.context_hash(ctx), NAMES, plans, prog, 'p.nc'
    )


def _reid(art):
    """Give a modified artifact its new artifact id."""
    art['artifact_id'] = artifact.sha256_hex(
        artifact._canon(
            {k: v for k, v in art.items() if k != 'artifact_id'}
        ).encode()
    )
    return art


def _size(art):
    return sum(
        os.path.getsize(f)
        for f in (
            artifact.cache_path(art['context_hash']),
            artifact.arrays_path(art['context_hash'], art['artifact_id']),
        )
    )


def _same(a, b):
    assert a['artifact_id'] == b['artifact_id']
    for oa, ob in zip(a['operations'], b['operations']):
        for k in artifact.ARRAYS:
            assert np.array_equal(np.asarray(oa[k]), np.asarray(ob[k]))


# ------------------------------------------------------------------ round trip
def test_round_trip(tmp_path):
    art = _artifact(tmp_path)
    artifact.save_cached(art)
    got = artifact.load_cached(art['context_hash'])
    assert got is not None
    _same(got, art)


def test_miss_when_absent(tmp_path):
    assert artifact.load_cached('0' * 64) is None


# ------------------------------------------------------------------ planner process hand-off
class _ListQueue(list):
    put = list.append


def _run_plan_child(tmp_path):
    PyKDL = pytest.importorskip('PyKDL')
    from robot_command.execution_commands.run_gcode import _plan_child
    from robot_command.gcode.kinematics import Chain
    from robot_command.gcode.parser import parse

    ctx = _context(tmp_path)
    urdf = open(os.path.join(FIX, 'za6.urdf')).read()
    table = PyKDL.Frame(PyKDL.Vector(0.4619248, -0.1108856, 0.3882621))
    q = _ListQueue()
    _plan_child(
        q,
        urdf,
        'p.nc',
        parse(str(tmp_path / 'p.nc')),
        lambda f: table * f,
        ctx,
        artifact.context_hash(ctx),
        Chain(urdf).joint_names,
        VLIM,
        ALIM,
        PlanOptions(spin_deg=-150.0),
    )
    return ctx, q


def test_plan_child_sends_the_artifact(tmp_path):
    ctx, q = _run_plan_child(tmp_path)
    kind, art = q[-1]
    assert kind == 'done', q[-1]
    assert art['context_hash'] == artifact.context_hash(ctx)
    assert artifact.verify_artifact_id(art)
    _same(artifact.load_cached(art['context_hash']), art)


def test_plan_child_runs_without_a_writable_cache(tmp_path, cache_dir):
    cache_dir.write_text('not a directory')
    ctx, q = _run_plan_child(tmp_path)
    kinds = [m[0] for m in q]
    assert kinds[-2:] == ['warning', 'done'], q
    assert 'plan not cached' in q[-2][1]
    assert artifact.verify_artifact_id(q[-1][1])


# ------------------------------------------------------------------ best-effort writes
class _Log(list):
    def __call__(self, msg):
        self.append(msg)


def _no_leftovers(d):
    assert not d.exists() or os.listdir(d) == []


@pytest.mark.skipif(os.geteuid() == 0, reason='root ignores permissions')
def test_save_to_read_only_dir(tmp_path, cache_dir):
    cache_dir.mkdir()
    cache_dir.chmod(0o555)
    try:
        log = _Log()
        art = _artifact(tmp_path)
        assert artifact.save_cached(art, log=log) is False
        assert len(log) == 1 and 'PermissionError' in log[0]
        assert artifact.load_cached(art['context_hash']) is None
    finally:
        cache_dir.chmod(0o755)
    _no_leftovers(cache_dir)


def test_save_when_cache_dir_cannot_be_created(tmp_path, cache_dir):
    cache_dir.write_text('a file where the directory should be')
    log = _Log()
    assert artifact.save_cached(_artifact(tmp_path), log=log) is False
    assert len(log) == 1


@pytest.mark.parametrize('stage', ['npz', 'json', 'replace'])
def test_save_on_full_disk_leaves_nothing_behind(
    tmp_path, cache_dir, monkeypatch, stage
):
    def full(*a, **k):
        raise OSError(28, 'No space left on device')

    log = _Log()
    art = _artifact(tmp_path)
    with monkeypatch.context() as m:
        if stage == 'npz':
            m.setattr(artifact.np, 'savez', full)
        elif stage == 'json':
            m.setattr(artifact.json, 'dump', full)
        else:
            real = os.replace
            m.setattr(
                artifact.os,
                'replace',
                lambda a, b: full() if b.endswith('.json') else real(a, b),
            )
        assert artifact.save_cached(art, log=log) is False
    assert len(log) == 1 and 'No space left' in log[0]
    _no_leftovers(cache_dir)
    assert artifact.load_cached(art['context_hash']) is None


def test_save_never_raises(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('unexpected')

    monkeypatch.setattr(artifact.np, 'savez', boom)
    log = _Log()
    assert artifact.save_cached(_artifact(tmp_path), log=log) is False
    assert 'RuntimeError' in log[0]


# ------------------------------------------------------------------ atomic and concurrent writes
def test_writes_are_flushed_and_leave_no_temp_files(
    tmp_path, cache_dir, monkeypatch
):
    synced = []
    real = os.fsync
    monkeypatch.setattr(
        artifact.os, 'fsync', lambda fd: (synced.append(fd), real(fd))
    )
    art = _artifact(tmp_path)
    assert artifact.save_cached(art)
    assert len(synced) == 2  # arrays and JSON reach the disk before the rename
    assert sorted(os.listdir(cache_dir)) == sorted(
        os.path.basename(f)
        for f in (
            artifact.cache_path(art['context_hash']),
            artifact.arrays_path(art['context_hash'], art['artifact_id']),
        )
    )


def test_json_is_paired_with_its_own_arrays(tmp_path, cache_dir):
    # two writers of the same key with different content: the JSON written last wins, and only ever
    # with its own arrays
    a = _artifact(tmp_path)
    b = _artifact(tmp_path)
    b['operations'][0]['q'][0][0] += 1.0
    _reid(b)
    assert a['context_hash'] == b['context_hash']
    assert artifact.save_cached(a)
    assert artifact.save_cached(b)
    got = artifact.load_cached(a['context_hash'])
    assert got['artifact_id'] == b['artifact_id']
    assert got['operations'][0]['q'][0][0] == b['operations'][0]['q'][0][0]
    # B's JSON without B's arrays (B's writer interrupted after A completed): a miss, never A's arrays
    os.unlink(artifact.arrays_path(b['context_hash'], b['artifact_id']))
    assert artifact.save_cached(a)
    meta = cache_dir / os.path.basename(artifact.cache_path(a['context_hash']))
    meta.write_text(
        meta.read_text().replace(a['artifact_id'], b['artifact_id'])
    )
    assert artifact.load_cached(a['context_hash']) is None


def test_concurrent_writers_and_readers(tmp_path):
    import threading

    arts = [_artifact(tmp_path, n=2000) for _ in range(3)]
    for k, a in enumerate(arts[1:], 1):  # same key, different content
        a['operations'][0]['q'][0][0] += k
        _reid(a)
    by_id = {a['artifact_id']: a for a in arts}
    key, errors, stop = arts[0]['context_hash'], [], threading.Event()

    def write(a):
        while not stop.is_set():
            if not artifact.save_cached(a, log=errors.append):
                return

    def read():
        hits = 0
        while hits < 30 and not errors:
            got = artifact.load_cached(key)
            if got is not None:
                hits += 1
                try:
                    _same(got, by_id[got['artifact_id']])
                except AssertionError as e:
                    errors.append(f'inconsistent plan: {e}')
        stop.set()

    threads = [threading.Thread(target=write, args=(a,)) for a in arts]
    threads += [threading.Thread(target=read)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    stop.set()
    assert not errors


def test_prune_removes_stale_leftovers_only(tmp_path, cache_dir):
    art = _artifact(tmp_path)
    assert artifact.save_cached(art)
    old = [
        cache_dir / ('a' * 64 + '.npz'),  # older format
        cache_dir / ('b' * 64 + '.0123456789abcdef.npz'),  # arrays of no plan
        cache_dir / (artifact.TMP_PREFIX + 'old'),  # interrupted write
    ]
    fresh = cache_dir / (artifact.TMP_PREFIX + 'new')  # write in progress
    for f in old + [fresh]:
        f.write_bytes(b'x')
    for f in old:
        os.utime(f, (0, 0))
    artifact.prune_cache()
    assert not any(f.exists() for f in old)
    assert fresh.exists()
    assert artifact.load_cached(art['context_hash']) is not None


def test_prune_tolerates_files_removed_meanwhile(
    tmp_path, cache_dir, monkeypatch
):
    arts = [_artifact(tmp_path, k) for k in range(3)]
    for a in arts:
        assert artifact.save_cached(a)
    gone = artifact.cache_path(arts[0]['context_hash'])
    real = os.path.getmtime

    def getmtime(p):
        if p == gone:
            raise FileNotFoundError(p)  # removed by another process
        return real(p)

    monkeypatch.setattr(artifact.os.path, 'getmtime', getmtime)
    os.utime(artifact.cache_path(arts[1]['context_hash']), (0, 0))
    artifact.prune_cache(max_bytes=_size(arts[2]))
    assert artifact.load_cached(arts[1]['context_hash']) is None
    assert artifact.load_cached(arts[2]['context_hash']) is not None


# ------------------------------------------------------------------ corrupt entries
def _paths(art):
    return (
        artifact.cache_path(art['context_hash']),
        artifact.arrays_path(art['context_hash'], art['artifact_id']),
    )


def _truncate(path):
    data = open(path, 'rb').read()
    open(path, 'wb').write(data[: len(data) // 2])


def _write(path, data):
    open(path, 'wb').write(data)


def _savez(path, **arrays):
    with open(path, 'wb') as fh:
        np.savez(fh, **arrays)


def _edit_json(path, edit):
    import json

    meta = json.load(open(path))
    meta = edit(meta)
    json.dump(meta, open(path, 'w'))


CORRUPTIONS = {
    'npz truncated': lambda j, z: _truncate(z),
    'npz empty': lambda j, z: _write(z, b''),
    'npz garbage': lambda j, z: _write(z, os.urandom(4096)),
    'npz is a pickle': lambda j, z: _write(
        z, __import__('pickle').dumps({'0_t': [0.0]})
    ),
    'npz object array (pickled)': lambda j, z: _savez(
        z,
        **{
            f'{i}_{k}': np.array([None, 1], dtype=object)
            for i in range(2)
            for k in artifact.ARRAYS
        },
    ),
    'npz missing an array': lambda j, z: _savez(z, **{'0_t': np.zeros(3)}),
    'npz missing': lambda j, z: os.unlink(z),
    'json truncated': lambda j, z: _truncate(j),
    'json empty': lambda j, z: _write(j, b''),
    'json binary garbage': lambda j, z: _write(j, b'\xff\xfe\x00' * 100),
    'json not an object': lambda j, z: _write(j, b'[1, 2]'),
    'json without operations': lambda j, z: _edit_json(
        j, lambda m: {k: v for k, v in m.items() if k != 'operations'}
    ),
    'json other context': lambda j, z: _edit_json(
        j, lambda m: dict(m, context_hash='0' * 64)
    ),
    'json failed plan': lambda j, z: _edit_json(
        j, lambda m: dict(m, status='failed')
    ),
}


# numpy's NpzFile.__del__ fails on a file that is not a valid zip (after load_cached closed the file)
@pytest.mark.filterwarnings('ignore::pytest.PytestUnraisableExceptionWarning')
@pytest.mark.parametrize('corrupt', sorted(CORRUPTIONS))
def test_corrupt_entry_is_a_miss_and_removed(tmp_path, cache_dir, corrupt):
    art = _artifact(tmp_path)
    assert artifact.save_cached(art)
    other = _artifact(tmp_path, k=1)
    assert artifact.save_cached(other)
    CORRUPTIONS[corrupt](*_paths(art))
    log = _Log()
    assert artifact.load_cached(art['context_hash'], log=log) is None
    assert len(log) == 1 and art['context_hash'][:12] in log[0]
    assert not any(os.path.exists(f) for f in _paths(art))
    _same(artifact.load_cached(other['context_hash']), other)  # untouched
    # and the cache works again for this plan
    assert artifact.save_cached(art)
    _same(artifact.load_cached(art['context_hash'], log=log), art)
    assert len(log) == 1


@pytest.mark.skipif(os.geteuid() == 0, reason='root ignores permissions')
def test_unreadable_entry_is_a_miss(tmp_path):
    art = _artifact(tmp_path)
    assert artifact.save_cached(art)
    os.chmod(_paths(art)[1], 0)
    log = _Log()
    assert artifact.load_cached(art['context_hash'], log=log) is None
    assert 'PermissionError' in log[0]


def test_plain_miss_is_not_logged(tmp_path):
    log = _Log()
    assert (
        artifact.load_cached(_artifact(tmp_path)['context_hash'], log=log)
        is None
    )
    assert log == []


# ------------------------------------------------------------------ artifact id check
def _resave_npz(path, edit):
    with np.load(path) as d:
        arrays = {k: d[k] for k in d.files}
    edit(arrays)
    _savez(path, **arrays)


ID_MISMATCHES = {
    'trajectory value changed': lambda j, z: _resave_npz(
        z, lambda a: a['1_q'].__setitem__((3, 2), a['1_q'][3, 2] + 1e-9)
    ),
    'trajectory arrays of another operation': lambda j, z: _resave_npz(
        z, lambda a: a.update({'0_q': a['1_q'], '1_q': a['0_q']})
    ),
    'metadata changed': lambda j, z: _edit_json(
        j, lambda m: dict(m, joint_names=m['joint_names'][::-1])
    ),
    'stored id changed': lambda j, z: (
        _edit_json(j, lambda m: dict(m, artifact_id='0' * 64)),
        os.rename(z, z.replace(os.path.basename(z).split('.')[1], '0' * 16)),
    ),
}


@pytest.mark.parametrize('mismatch', sorted(ID_MISMATCHES))
def test_artifact_id_mismatch_is_a_miss(tmp_path, cache_dir, mismatch):
    art = _artifact(tmp_path)
    assert artifact.save_cached(art)
    ID_MISMATCHES[mismatch](*_paths(art))
    log = _Log()
    assert artifact.load_cached(art['context_hash'], log=log) is None
    assert len(log) == 1 and 'artifact id' in log[0]
    assert os.listdir(cache_dir) == []


def test_loaded_plan_has_its_artifact_id(tmp_path):
    art = _artifact(tmp_path, n=500)
    assert artifact.save_cached(art)
    got = artifact.load_cached(art['context_hash'])
    assert artifact.verify_artifact_id(got)
    assert got['artifact_id'] == art['artifact_id']


# ------------------------------------------------------------------ software version in the key
def test_software_version_is_part_of_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv('RELEASE_VERSION', '3.2.7')
    monkeypatch.setenv('IMAGE_VERSION', '263+7d26772e')
    ctx = _context(tmp_path)
    assert ctx['software'] == dict(release='3.2.7', image='263+7d26772e')
    art = _artifact(tmp_path)
    assert artifact.save_cached(art)
    assert artifact.load_cached(art['context_hash']) is not None
    for var, value in (
        ('RELEASE_VERSION', '3.2.8'),
        ('IMAGE_VERSION', '264+00000000'),
    ):
        with monkeypatch.context() as m:
            m.setenv(
                var, value
            )  # upgraded: a new key, the old plan is not used
            key = artifact.context_hash(_context(tmp_path))
            assert key != art['context_hash']
            assert artifact.load_cached(key) is None
    assert artifact.context_hash(_context(tmp_path)) == art['context_hash']


def test_software_version_unset(tmp_path, monkeypatch):
    monkeypatch.delenv('RELEASE_VERSION', raising=False)
    monkeypatch.delenv('IMAGE_VERSION', raising=False)
    art = _artifact(tmp_path)
    assert art['context']['software'] == dict(release=None, image=None)
    assert artifact.save_cached(art)
    _same(artifact.load_cached(art['context_hash']), art)


# ------------------------------------------------------------------ size budget
def _cached(art):
    return os.path.exists(artifact.cache_path(art['context_hash']))


def test_default_budget():
    assert artifact.CACHE_MAX_BYTES == 256 * 1024**2


def test_budget_evicts_least_recently_used(tmp_path, monkeypatch):
    arts = [_artifact(tmp_path, k) for k in range(5)]
    size = _size_of_one(tmp_path, arts[0])
    monkeypatch.setattr(artifact, 'CACHE_MAX_BYTES', 3 * size + size // 2)
    for k, a in enumerate(arts[:3]):
        assert artifact.save_cached(a)
        os.utime(artifact.cache_path(a['context_hash']), (k, k))
    # use the oldest: now the most recently used
    assert artifact.load_cached(arts[0]['context_hash']) is not None
    assert artifact.save_cached(arts[3])  # over budget: arts[1] goes
    assert [_cached(a) for a in arts[:4]] == [True, False, True, True]
    assert artifact.save_cached(arts[4])  # then arts[2]
    assert [_cached(a) for a in arts] == [True, False, False, True, True]
    total = sum(
        os.path.getsize(os.path.join(artifact.CACHE_DIR, f))
        for f in os.listdir(artifact.CACHE_DIR)
    )
    assert total <= artifact.CACHE_MAX_BYTES


def _size_of_one(tmp_path, art):
    assert artifact.save_cached(art)
    size = _size(art)
    artifact.remove_cached(art['context_hash'])
    return size


def test_budget_counts_bytes_not_plans(tmp_path, monkeypatch):
    small = [_artifact(tmp_path, k, n=20) for k in range(4)]
    big = _artifact(tmp_path, 9, n=4000)
    big_size, small_size = (_size_of_one(tmp_path, a) for a in (big, small[0]))
    assert big_size > 10 * small_size
    # room for the big plan and one small one, or for all small ones
    monkeypatch.setattr(
        artifact, 'CACHE_MAX_BYTES', big_size + small_size + small_size // 2
    )
    for k, a in enumerate(small):
        assert artifact.save_cached(a)
        os.utime(artifact.cache_path(a['context_hash']), (k, k))
    assert all(_cached(a) for a in small)  # many small plans fit
    assert artifact.save_cached(
        big
    )  # the big one pushes out the oldest small ones
    assert [_cached(a) for a in small + [big]] == [False] * 3 + [True] * 2


def test_plan_larger_than_the_budget_is_not_kept(tmp_path, monkeypatch):
    keep = _artifact(tmp_path, 1, n=20)
    big = _artifact(tmp_path, 2, n=4000)
    assert artifact.save_cached(keep)
    monkeypatch.setattr(artifact, 'CACHE_MAX_BYTES', _size(keep) * 2)
    log = _Log()
    assert artifact.save_cached(big, log=log) is False
    assert len(log) == 1 and 'larger than the cache' in log[0]
    assert not _cached(big) and _cached(keep)
    assert not os.path.exists(
        artifact.arrays_path(big['context_hash'], big['artifact_id'])
    )


def test_budget_ignores_writes_in_progress(tmp_path, cache_dir, monkeypatch):
    art = _artifact(tmp_path)
    assert artifact.save_cached(art)
    monkeypatch.setattr(artifact, 'CACHE_MAX_BYTES', _size(art))
    (cache_dir / (artifact.TMP_PREFIX + 'big')).write_bytes(b'x' * 10**6)
    artifact.prune_cache()
    assert _cached(art)
    assert (cache_dir / (artifact.TMP_PREFIX + 'big')).exists()
