cdef inline int clamp(int x):
    return x if x < 1000 else 1000
