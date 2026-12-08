from pkg.cli import hello


def test_help():
    assert "Say hello." in hello.invoke(["--help"])
