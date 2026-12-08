import os

from .consts import FACTOR, TABLE

HERE = os.path.dirname(__file__)


def add(a, b):
    return a + b


def sub(a, b):
    return a - b


def scale(x):
    """Multiply by FACTOR."""
    return x * FACTOR


def lookup(key):
    return TABLE[key]


def never():
    return 42


def load_table():
    with open(os.path.join(HERE, "data", "table.txt")) as fh:
        return [line.split() for line in fh if line.strip()]
