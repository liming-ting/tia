from cpkg import _speed


def test_direct_twice():
    assert _speed.twice(5) == 10
