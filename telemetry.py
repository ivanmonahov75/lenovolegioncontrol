"""Read the live statistics shown on the Info page."""

import csv
import math
import subprocess
from pathlib import Path
from statistics import mean

from temperatures import number, read_temperatures

CPU_ROOT = Path('/sys/devices/system/cpu')
PROC_STAT = Path('/proc/stat')
GPU_FIELDS = {
    'temperature.gpu': 'temperature',
    'power.draw': 'watts',
    'clocks.gr': 'core_clock',
    'clocks.mem': 'memory_clock',
    'utilization.gpu': 'usage',
    'memory.used': 'memory_used',
    'memory.total': 'memory_total',
}


def cpu_clock_mhz():
    readings = (number(path, 1000) for path in CPU_ROOT.glob('cpu[0-9]*/cpufreq/scaling_cur_freq'))
    clocks = [value for value in readings if value is not None and math.isfinite(value) and value > 0]
    return mean(clocks) if clocks else None


def cpu_times():
    try:
        with PROC_STAT.open() as file:
            label, *fields = file.readline().split()
        if label == 'cpu' and len(fields) >= 8:
            times = [int(value) for value in fields[:8]]
            return sum(times), times[3] + times[4]
    except (OSError, ValueError):
        pass
    return None


def cpu_usage(previous, current):
    if previous is None or current is None:
        return None
    total = current[0] - previous[0]
    idle = current[1] - previous[1]
    if total <= 0 or not 0 <= idle <= total:
        return None
    return 100 * (total - idle) / total


def nvidia_query(*args):
    try:
        result = subprocess.run(['nvidia-smi', *args], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return result.stdout if result.returncode == 0 else ''


def gpu_power_ceiling(report):
    """Read the GPU section, excluding separate memory and module limits."""
    section_indent = None
    for line in report.splitlines():
        text = line.strip()
        indent = len(line) - len(line.lstrip())
        if section_indent is None:
            if text in ('GPU Power Readings', 'Power Readings'):
                section_indent = indent
            continue
        if text and indent <= section_indent:
            break
        label, _, value = text.partition(':')
        if label.strip() not in ('Current Power Limit', 'Enforced Power Limit'):
            continue
        watts, separator, unit = value.strip().partition(' ')
        if not separator or unit != 'W':
            continue
        try:
            ceiling = float(watts)
        except ValueError:
            continue
        if math.isfinite(ceiling) and ceiling > 0:
            return ceiling
    return None


def read_nvidia_power_ceiling():
    return gpu_power_ceiling(nvidia_query('-q', '-d', 'POWER'))


def nvidia_stats():
    query = ','.join(GPU_FIELDS)
    output = nvidia_query(f'--query-gpu={query}', '--format=csv,noheader,nounits')
    fields = next(csv.reader(output.splitlines(), skipinitialspace=True), [])
    if len(fields) != len(GPU_FIELDS):
        return {}
    stats = {}
    for name, value in zip(GPU_FIELDS.values(), fields):
        try:
            numeric = float(value)
        except ValueError:
            continue
        if math.isfinite(numeric) and numeric >= 0:
            stats[name] = numeric
    ceiling = read_nvidia_power_ceiling()
    if ceiling is not None:
        stats['power_limit'] = ceiling
    return stats


def read_live_stats():
    return cpu_times(), cpu_clock_mhz(), read_temperatures(nvidia_fallback=False), nvidia_stats()
