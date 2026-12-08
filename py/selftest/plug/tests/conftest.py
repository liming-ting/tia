# An initial conftest (loaded at session start, a pytest plugin of the repository) that imports two names.
import pytest

from pkg.mod import used_at_load, used_in_fixture

# load-level use at session start: a change to `used_at_load` may change what every test sees
START = used_at_load(1)


@pytest.fixture
def plus_one():
    # use inside a fixture: a change to `used_in_fixture` reaches the tests that used the fixture
    return used_in_fixture(1)
