#!/usr/bin/env python3
"""Back up current package power limits and cap sustained/boost power at 20 W."""
import json
import os
from datetime import datetime
from pathlib import Path

if os.geteuid() != 0:
    raise SystemExit('Run this script with sudo.')

paths = [Path('/sys/class/powercap') / zone / f'constraint_{n}_power_limit_uw'
         for zone in ('intel-rapl:0', 'intel-rapl-mmio:0') for n in (0, 1)]
original = {str(p): int(p.read_text()) for p in paths}
backup = Path(__file__).resolve().parent / (
    'cpu-limits-before-20w-' + datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.json')
backup.write_text(json.dumps(original, indent=2) + '\n')
print('Saved original limits:', backup, flush=True)
try:
    for path in paths:
        path.write_text('20000000\n')
        actual = int(path.read_text())
        print(path.parent.name, path.name, f'{actual / 1e6:g} W', flush=True)
        if actual != 20000000:
            raise RuntimeError('Power limit readback mismatch')
except Exception:
    for path in paths:
        try:
            path.write_text(str(original[str(path)]) + '\n')
        except OSError as error:
            print('Could not restore', path, error, flush=True)
    raise
