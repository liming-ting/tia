from shp import cache


def test_first():
    assert cache.get("x") == "X"


def test_second():
    assert cache.get("x") == "X"


def test_third():
    assert cache.get("x") == "X"
