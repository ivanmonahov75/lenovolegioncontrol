"""Use the installed distribution tools to configure graphics for the next boot."""

import os
import subprocess
from pathlib import Path

POP = Path('/usr/bin/system76-power')
PRIME = Path('/usr/bin/prime-select')
BACKENDS = {
    'pop': ('Pop!_OS', POP, ('graphics',),
            {'integrated': 'integrated', 'hybrid': 'hybrid', 'compute': 'compute', 'nvidia': 'nvidia'}),
    'prime': ('Regular Linux · NVIDIA PRIME', PRIME, (),
              {'integrated': 'intel', 'hybrid': 'on-demand', 'nvidia': 'nvidia'}),
}
MODES = {
    'integrated': ('Integrated', 'Use the integrated GPU for graphics'),
    'hybrid': ('Hybrid', 'Use the integrated GPU by default and offload apps to NVIDIA'),
    'compute': ('Compute', 'Use integrated graphics and keep NVIDIA available for compute'),
    'nvidia': ('Discrete (dGPU)', 'Use NVIDIA for graphics'),
}


def unavailable(backend):
    _, binary, _, _ = BACKENDS[backend]
    if not binary.is_file():
        return f'{binary.name} is not installed.'
    if backend == 'prime' and BACKENDS['pop'][1].is_file():
        return 'System76 Power is installed and manages the same PRIME configuration.'
    return None


def query_or_switch(backend, *args, timeout=8):
    _, binary, command, _ = BACKENDS[backend]
    result = subprocess.run(
        [str(binary), *command, *args], capture_output=True, text=True, timeout=timeout,
        env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'},
    )
    if result.returncode:
        output = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(output.splitlines()[0] if output else f'{binary.name} failed.')
    return result.stdout.strip()


def require_switchable():
    if query_or_switch('pop', 'switchable').lower() != 'switchable':
        raise RuntimeError('System76 Power reports that graphics switching is unavailable.')


def graphics_mode(backend):
    if message := unavailable(backend):
        raise RuntimeError(message)
    if backend == 'pop':
        require_switchable()
    args = () if backend == 'pop' else ('query',)
    value = query_or_switch(backend, *args).lower()
    for mode, setting in BACKENDS[backend][3].items():
        if value == setting:
            return mode
    raise RuntimeError(f'Graphics mode could not be read ({value or "empty response"}).')


def set_graphics_mode(backend, mode):
    if mode not in BACKENDS[backend][3]:
        raise ValueError(f'{mode} is unavailable through {BACKENDS[backend][0]}.')
    if message := unavailable(backend):
        raise RuntimeError(message)
    if os.geteuid() != 0:
        raise PermissionError('Configuring graphics requires administrator access.')
    if backend == 'pop':
        require_switchable()
    query_or_switch(backend, BACKENDS[backend][3][mode], timeout=None)
    if backend == 'prime' and graphics_mode(backend) != mode:
        raise RuntimeError('NVIDIA PRIME did not report the requested configuration.')
    return f'{MODES[mode][0]} selected. Restart to apply.'
