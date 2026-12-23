#!/usr/bin/python3 -Es
"""Root-owned helper for the Legion Control hardware commands."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
import sys

import legion_cli

ARITY = {
    ('profile', 'set'): 3,
    ('graphics', 'pop'): 3,
    ('graphics', 'prime'): 3,
    ('profile', 'apply'): 3,
    ('power', 'sample'): 2,
    ('thermald', 'start'): 2,
    ('thermald', 'stop'): 2,
    ('keyboard', 'get'): 2,
    ('keyboard', 'set'): 3,
    ('keyboard', 'inspect'): 2,
    ('keyboard', 'paint'): 3,
}
MAX_REQUEST = 65536


def handle(line):
    try:
        args = json.loads(line)
    except ValueError:
        return False, 'Invalid hardware request.'
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        return False, 'Invalid hardware request.'
    if ARITY.get(tuple(args[:2])) != len(args):
        return False, 'Unsupported hardware command.'
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            status = legion_cli.main(args)
        except SystemExit as error:
            status = error.code
    return not status, (errors if status else output).getvalue().strip()


def main():
    if os.geteuid() != 0 or len(sys.argv) != 1:
        return 1
    while line := sys.stdin.buffer.readline(MAX_REQUEST + 1):
        if len(line) > MAX_REQUEST:
            return 1
        print(json.dumps(handle(line)), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
