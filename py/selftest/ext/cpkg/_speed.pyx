# The extension module cpkg._speed. The self-test builds the module from an equivalent C file outside the repository
# (no Cython needed); tia-py only reads this source to decide what a change can reach.
from cpkg.helpers cimport clamp

cdef extern from "lib.h":
    int lib_scale(int x)

CONST = 1


cdef int _twice_c(int x):
    return 2 * x


def twice(x):
    """Twice x."""
    return _twice_c(clamp(x))


def thrice(x):
    return 3 * x
