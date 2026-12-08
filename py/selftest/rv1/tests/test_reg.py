from cpkg.registry import REG
import cpkg  # noqa: F401


def test_fast():
    assert REG["fast"](1) == 2
