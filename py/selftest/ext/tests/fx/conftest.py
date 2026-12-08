import pytest

from cpkg.api import double, triple

# a load-level use of an imported name: changes to `double` reach every test in this conftest's scope
DOUBLED = double(1)


@pytest.fixture
def tripled():
    # a use inside a fixture: changes to `triple` reach the tests that used this fixture
    return triple(1)
