from pkg.mod import used_in_fixture


def test_direct():
    assert used_in_fixture(2) == 3
