import pkg


def test_plus():
    assert pkg.plus(1, 2) == 3


def test_version():
    assert pkg.VERSION == "1"


def test_num(num):
    assert num == 3


def test_other(other):
    assert other == "x"
