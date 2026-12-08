# Like an editable install of a compiled project, start the build tool at session start (it rebuilds stale
# extension modules). tia-py must not treat this program as a possible reader of every file.
import os
import subprocess

subprocess.run([os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools", "ninja")], check=False)
# and a system-information program (CPU-count helpers and `platform` do this), which reads no project file
subprocess.run(["uname"], check=False, stdout=subprocess.DEVNULL)
