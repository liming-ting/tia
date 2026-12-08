from cpkg import loader


def test_a():
    assert loader.load("cpkg.plug").LIMIT == 3


def test_b():
    assert loader.load("cpkg.plug").LIMIT == 3
