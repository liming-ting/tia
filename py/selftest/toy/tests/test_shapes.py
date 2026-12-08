from pkg.shapes import Circle, Shape


def test_shape_sides():
    assert Shape().describe() == "Shape with 4 sides"


def test_circle():
    assert Circle().describe() == "Circle with 0 sides"
