import pytest

from pkg import state


@pytest.fixture
def thing():
    state.FLAG.append(1)
    return 1
