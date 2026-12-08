from pkg import core


def test_add():
    assert core.add(1, 2) == 3


def test_sub():
    assert core.sub(3, 1) == 2


def test_scale():
    assert core.scale(2) == 4


def test_lookup():
    assert core.lookup("b") == 2


def test_table():
    assert core.load_table() == [["a", "1"], ["b", "2"]]
