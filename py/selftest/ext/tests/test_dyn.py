from cpkg import discover


def test_discover():
    mods = discover.find(["cpkg.other"])
    assert mods[0].Thing().other() == 2


def test_discover_other():
    # the same dynamic-import site, importing another module
    mods = discover.find(["cpkg.docmod"])
    assert mods[0].documented() == 1
