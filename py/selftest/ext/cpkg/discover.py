import importlib


def find(names):
    return [importlib.import_module(n) for n in names]
