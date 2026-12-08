from cpkg import api, other


def test_double():
    assert api.double(2) == 4


def test_triple():
    assert api.triple(2) == 6


def test_plain():
    assert other.plain(2) == 2
