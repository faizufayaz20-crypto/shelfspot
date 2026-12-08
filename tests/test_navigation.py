from app.main import shortest_path


def test_picks_the_shorter_walkable_route():
    edges = [(1, 2, 1.0), (2, 4, 1.0), (1, 3, 1.0), (3, 4, 5.0)]
    assert shortest_path(edges, 1, 4) == [1, 2, 4]


def test_returns_none_when_destination_is_unreachable():
    assert shortest_path([(1, 2, 1.0)], 1, 3) is None


def test_start_equals_destination():
    assert shortest_path([], 5, 5) == [5]
