import io

from pkg.shell import Shell


def test_help():
    out = io.StringIO()
    Shell(stdout=out).onecmd("help greet")
    assert "Greet someone." in out.getvalue()


def test_greet():
    out = io.StringIO()
    Shell(stdout=out).onecmd("greet bob")
    assert "bob" in out.getvalue()
