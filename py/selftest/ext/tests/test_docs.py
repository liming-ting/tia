from cpkg import docmod, reg, reg2
from cpkg.other import Color, Thing


def test_thing_helper():
    assert Thing.helper() == 1


def test_thing_other():
    assert Thing().other() == 2


def test_color_name():
    assert Color.RED.label() == "red"


def test_color_other():
    assert Color.RED.value == 1


def test_summary():
    assert reg.SUMMARY == "Hello"


def test_documented_call():
    assert docmod.documented() == 1


def test_unrelated():
    assert reg2.X >= 0
    assert docmod.documented2.__name__ == "documented2"
