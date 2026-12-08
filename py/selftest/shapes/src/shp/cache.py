_CACHE = {}


def _compute(key):
    return key.upper()


def get(key):
    if key not in _CACHE:
        _CACHE[key] = _compute(key)
    return _CACHE[key]
