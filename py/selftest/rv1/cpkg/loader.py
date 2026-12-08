import importlib

_CACHE = {}


def load(name):
    if name not in _CACHE:
        _CACHE[name] = importlib.import_module(name)
    return _CACHE[name]
