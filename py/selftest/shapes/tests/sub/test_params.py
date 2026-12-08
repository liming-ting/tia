import pytest

from shp import cache


@pytest.mark.parametrize("v", ["a b", "ü", "x[1]", "a::b", "a/b"], ids=lambda v: v)
def test_odd(v, base):
    assert base == 20 and isinstance(v, str)


def test_extra(extra):
    assert extra == 1


def test_cache_again():
    assert cache.get("x") == "X"
