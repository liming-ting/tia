from cpkg.registry import register


def fast(x):
    return x + 1


register("fast", fast)
