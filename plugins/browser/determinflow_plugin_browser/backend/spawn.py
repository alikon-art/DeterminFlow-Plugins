"""Start one detached process, print its pid and exit. Usage: spawn.py <creation flags> <command...>"""

import subprocess
import sys

if __name__ == "__main__":
    process = subprocess.Popen(
        sys.argv[2:], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        close_fds=True, creationflags=int(sys.argv[1]), start_new_session=True,
    )
    print(process.pid, flush=True)
