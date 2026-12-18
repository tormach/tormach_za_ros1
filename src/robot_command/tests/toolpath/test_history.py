from robot_toolpath.history import TraceHistory


def test_trace_filters_small_moves_and_starts_new_strips():
    history = TraceHistory(minimum_distance_m=0.01, maximum_points=10)

    history.begin((0, 0, 0))
    assert not history.add((0.005, 0, 0))
    assert history.add((0.02, 0, 0))
    history.begin((1, 0, 0))
    assert history.add((1.02, 0, 0))

    assert history.snapshot() == [
        [(0.0, 0.0, 0.0), (0.02, 0.0, 0.0)],
        [(1.0, 0.0, 0.0), (1.02, 0.0, 0.0)],
    ]


def test_trace_is_bounded_and_clearable():
    history = TraceHistory(minimum_distance_m=0.001, maximum_points=3)
    history.begin()
    for x in range(5):
        history.add((x, 0, 0))

    assert history.snapshot() == [
        [
            (2.0, 0.0, 0.0),
            (3.0, 0.0, 0.0),
            (4.0, 0.0, 0.0),
        ]
    ]
    history.clear()
    assert history.snapshot() == []


def test_begin_rejects_a_non_xyz_point():
    history = TraceHistory()

    try:
        history.begin((1, 2))
    except ValueError as exc:
        assert 'XYZ triple' in str(exc)
    else:
        raise AssertionError('invalid point was accepted')
