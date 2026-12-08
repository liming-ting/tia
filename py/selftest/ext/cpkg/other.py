import enum
import warnings


def plain(x):
    """Plain doc."""
    return x


def warn_fn():
    warnings.warn("careful", UserWarning)
    return 1


class Thing:
    """A thing."""

    @staticmethod
    def helper():
        """Helper doc."""
        return 1

    def other(self):
        return 2


@enum.verify(enum.UNIQUE)
class Color(enum.Enum):
    RED = 1

    def label(self):
        """Label doc."""
        return self.name.lower()
