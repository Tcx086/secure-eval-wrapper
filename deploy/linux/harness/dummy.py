"""Idle parent, session-escaping child, and grandchild; no network or market code."""
import json
import os
from pathlib import Path
import signal
import sys
import time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        role = 'grandchild'
    else:
        role = 'child'
else:
    role = 'parent'
Path(sys.argv[1], role + '.json').write_text(json.dumps(dict(pid=os.getpid(),
    pgid=os.getpgrp(), sid=os.getsid(0), monotonic=time.monotonic(),
    cgroup=Path('/proc/self/cgroup').read_text().strip())))
while True:
    time.sleep(1)
