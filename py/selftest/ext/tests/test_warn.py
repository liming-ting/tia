from cpkg import other


def test_warn():
    assert other.warn_fn() == 1
