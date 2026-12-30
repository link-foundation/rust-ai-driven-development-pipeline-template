#!/usr/bin/env python3
"""Run selected GitHub CLI commands with bounded retries for transient errors."""
import os
import re
import subprocess
import sys
import time

MAX_ATTEMPTS = 4
TRANSPORT_ERROR = re.compile(
    r'\bhttp(?:/\d(?:\.\d)?)?\s+5\d{2}\b|\bconnection (?:reset|refused|aborted)\b|broken pipe',
    re.IGNORECASE,
)
READ_ERROR = re.compile(
    r'\bhttp(?:/\d(?:\.\d)?)?\s+429\b|\b(?:timeout|timed out|unexpected end of json input)\b',
    re.IGNORECASE,
)


def retryable_command(args):
    if args[:2] in (('run', 'view'), ('run', 'list'), ('release', 'view')):
        return 'read'
    if args[:2] == ('run', 'rerun'):
        return 'rerun'
    if args[:1] == ('api',):
        methods = [args[i + 1].upper() for i, arg in enumerate(args[:-1])
                   if arg in ('-X', '--method')]
        methods.extend(arg.split('=', 1)[1].upper() for arg in args if arg.startswith('--method='))
        if methods:
            return 'read' if methods == ['GET'] else None
        if not any(arg.startswith(('-X', '-f', '-F', '--method', '--field', '--raw-field', '--input'))
                   for arg in args[1:]):
            return 'read'
    return None


def run_gh(*args, trace=lambda message: None, before_retry=None):
    command = [os.environ.get('GH_BIN', 'gh'), *args]
    operation = retryable_command(args)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if attempt > 1 and before_retry is not None:
            before_retry()
        trace(f'gh {" ".join(args[:2])}: attempt {attempt}')
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=15)
        except subprocess.TimeoutExpired:
            result = subprocess.CompletedProcess(command, 124, '', 'GitHub CLI command timed out')
        if result.returncode == 0:
            return result
        transient = (operation and TRANSPORT_ERROR.search(result.stderr)
                     or operation == 'read' and READ_ERROR.search(result.stderr))
        if not transient or attempt == MAX_ATTEMPTS:
            return result
        trace(f'transient GitHub CLI error: {result.stderr.strip()}')
        time.sleep(2 ** (attempt - 1))


if __name__ == '__main__':
    response = run_gh(*sys.argv[1:])
    sys.stdout.write(response.stdout)
    sys.stderr.write(response.stderr)
    sys.exit(response.returncode)
