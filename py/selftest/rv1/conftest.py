# like an editable install of a meson project: the build tool runs when the package is imported
import os
import subprocess

subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "ninja")], check=False)
