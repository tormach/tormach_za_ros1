"""Sample interpolated trajectories through a supplied TCP FK function."""

from math import ceil, sqrt

from .trajectory import finite_number, vector


def trajectory_chunk(
    trajectory,
    fk,
    *,
    chunk_id,
    motion_kind='joint_trajectory',
    interval_s=0.01,
    max_points=200000,
    sources=(),
    include_feed=False,
    include_knots=True,
    required_times_s=(),
    cancelled=None
):
    """Return a path chunk. fk(names, positions) returns world TCP XYZ in meters.

    Includes every trajectory knot by default. With include_knots=False,
    nearby knots are skipped to limit FK calls; required times are retained.
    The interval limits the time step, not chord error.
    Feed is an optional numerical derivative of interpolated FK, not programmed
    feed or a measured robot speed. Call once per fixed tool/frame context;
    frame changes or unknown sections must create separate chunks.
    """
    interval_s = finite_number(interval_s, 'interval_s')
    if interval_s <= 0 or type(max_points) is not int or max_points < 2:
        raise ValueError('positive interval_s and max_points >= 2 required')
    required = sorted(
        {
            finite_number(value, 'required sample time')
            for value in required_times_s
        }
    )
    first_time = trajectory.points[0].time_s
    last_time = trajectory.points[-1].time_s
    if any(value < first_time or value > last_time for value in required):
        raise ValueError('required sample time lies outside the trajectory')
    counts = [
        max(1, ceil(s.duration / interval_s - 1e-9))
        for s in trajectory.segments
    ]
    times, positions, feeds = [], [], []

    def tcp(segment, t):
        result = vector(
            fk(trajectory.joint_names, segment.sample(t).positions), 'TCP'
        )
        if len(result) != 3:
            raise ValueError('FK must return three TCP coordinates')
        return result

    for index, (segment, count) in enumerate(zip(trajectory.segments, counts)):
        # Assign shared knots to the next segment, matching trajectory.sample().
        stop = count + 1 if index == len(counts) - 1 else count
        segment_times = {
            segment.start.time_s + segment.duration * i / count
            for i in range(stop)
        }
        segment_times.update(
            value
            for value in required
            if segment.start.time_s <= value < segment.end.time_s
            or (index == len(counts) - 1 and value == segment.end.time_s)
        )
        for t in sorted(segment_times):
            if (
                not include_knots
                and t != last_time
                and t not in required
                and times
                and t - times[-1] < interval_s - 1e-9
            ):
                continue
            if len(times) >= max_points:
                raise ValueError('sampling exceeds max_points')
            if cancelled and cancelled():
                raise InterruptedError('path generation cancelled')
            times.append(t)
            positions.extend(tcp(segment, t))
            if include_feed:
                h = min(0.0001, segment.duration * 0.001)
                lo, hi = max(segment.start.time_s, t - h), min(
                    segment.end.time_s, t + h
                )
                if hi <= lo:
                    raise ValueError(
                        'time resolution too small for numerical feed'
                    )
                a, b = tcp(segment, lo), tcp(segment, hi)
                feeds.append(
                    sqrt(sum(((y - x) / (hi - lo)) ** 2 for x, y in zip(a, b)))
                )
    chunk = dict(
        id=chunk_id,
        motion_kind=motion_kind,
        points_xyz=positions,
        time_s=times,
        time_reference='trajectory_start',
        sources=list(sources),
        sampling=dict(
            method='maximum_time_step',
            interval_s=interval_s,
            required_times=len(required),
        ),
    )
    if include_feed:
        chunk.update(
            feed_mps=feeds, feed_method='finite_difference_of_interpolated_tcp'
        )
    return chunk
