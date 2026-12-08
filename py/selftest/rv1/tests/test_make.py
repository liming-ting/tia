import os
import subprocess


def test_make_check():
    # a test that runs a build tool whose recipe reads a project file (review R7; under xdist also R8)
    tool = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "make")
    assert subprocess.run([tool]).returncode == 0
