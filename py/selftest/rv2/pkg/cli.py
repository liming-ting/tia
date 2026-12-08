import clicklike

cli = clicklike.Group()


@cli.command()
def hello():
    """Say hello."""
    return "hi"
