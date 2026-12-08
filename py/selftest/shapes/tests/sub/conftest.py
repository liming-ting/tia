import pytest


@pytest.fixture
def base():
    return 20


@pytest.fixture
def extra():
    return 1
