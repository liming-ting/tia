"""Stands for an installed CLI library (click/typer): help text is taken from the docstring at decoration time."""
import inspect


class Command:
    def __init__(self, f):
        self.f = f
        self.help = inspect.getdoc(f)

    def invoke(self, args):
        if "--help" in args:
            return self.help
        return self.f()


class Group:
    def __init__(self):
        self.cmds = {}

    def command(self):
        def deco(f):
            c = self.cmds[f.__name__] = Command(f)
            return c
        return deco
