import os
import time


def test_leaves_a_process_behind():
    # like a process pool the test never shuts down: the forked process inherits every open descriptor and lives on
    pid = os.fork()
    if pid == 0:
        time.sleep(600)
        os._exit(0)
    pidfile = os.environ.get("TIA_SELFTEST_PIDFILE")
    if pidfile:   # the self-test checks afterwards that the baseline killed it
        with open(pidfile, "a") as fh:
            fh.write("%d\n" % pid)
    assert pid > 0
