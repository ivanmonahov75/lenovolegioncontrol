"""Keep an authenticated pipe to the installed hardware helper for this app run."""

import json
import select
import subprocess
from threading import Lock
from pathlib import Path

HELPER = Path('/usr/local/lib/legion-control/privileged_helper.py')


class HardwareSession:
    def __init__(self):
        self.process = None
        self.lock = Lock()

    def run(self, args):
        with self.lock:
            return self._run(args)

    def read_power_if_ready(self):
        if not self.lock.acquire(blocking=False):
            return None
        try:
            return self._run(('power', 'sample'), allow_start=False)
        finally:
            self.lock.release()

    def _run(self, args, allow_start=True):
        starting = self.process is None or self.process.poll() is not None
        if starting and not allow_start:
            return False, 'Start monitoring again to authorize CPU power readings.'
        if starting:
            if not HELPER.is_file():
                raise RuntimeError('Run install-desktop.sh to install the Legion Control hardware helper.')
            self.process = subprocess.Popen(
                ['/usr/bin/pkexec', '--disable-internal-agent', str(HELPER)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
        process = self.process
        try:
            process.stdin.write(json.dumps(args) + '\n')
            process.stdin.flush()
            timeout = 120 if starting else 30
            if args[0] == 'graphics':
                timeout += 300
            if not select.select([process.stdout], [], [], timeout)[0]:
                if args[0] == 'graphics':
                    raise RuntimeError('Graphics switching timed out. Check the system mode before restarting.')
                raise RuntimeError('Authentication or the hardware command timed out.')
            line = process.stdout.readline()
            if not line:
                raise RuntimeError('Authentication was declined or the hardware helper exited.')
            success, message = json.loads(line)
            return success, message
        except (OSError, ValueError, RuntimeError):
            self.process = None
            try:
                process.stdin.close()
            except OSError:
                pass
            process.stdout.close()
            raise
