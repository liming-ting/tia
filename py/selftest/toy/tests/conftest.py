import pytest

import pkg


@pytest.fixture
def num():
    return 3


@pytest.fixture
def other():
    return "x"


@pytest.fixture(autouse=True)
def add_pkg(doctest_namespace):
    doctest_namespace["pkg"] = pkg
