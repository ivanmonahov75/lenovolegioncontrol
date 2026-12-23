"""Read temperatures in Celsius; unavailable sensors remain None."""
from pathlib import Path
import subprocess


def number(path, divisor=1000):
    try:
        return float(path.read_text().strip()) / divisor
    except (OSError, ValueError):
        return None


def read_temperatures(nvidia_fallback=True):
    result = {'CPU': None, 'GPU': None}
    ssds = []
    for chip in sorted(Path('/sys/class/hwmon').glob('hwmon*')):
        try:
            name = (chip / 'name').read_text().strip().lower()
        except OSError:
            continue
        if name == 'nvme':
            ssds.append(number(chip / 'temp1_input'))
        elif name in ('coretemp', 'k10temp'):
            value = number(chip / 'temp1_input')
            if value is not None:
                result['CPU'] = max(result['CPU'], value) if result['CPU'] is not None else value
        elif name in ('amdgpu', 'nouveau', 'nvidia'):
            result['GPU'] = number(chip / 'temp1_input')
    for index, value in enumerate(ssds, 1):
        result[f'SSD {index}'] = value
    if not ssds:
        result['SSD'] = None
    if nvidia_fallback and result['GPU'] is None:
        try:
            proc = subprocess.run(['nvidia-smi', '--query-gpu=temperature.gpu',
                                   '--format=csv,noheader,nounits'],
                                  capture_output=True, text=True, timeout=3)
            if proc.returncode == 0:
                values = [float(line) for line in proc.stdout.splitlines() if line.strip()]
                if values:
                    result['GPU'] = max(values)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return result
