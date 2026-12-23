"""Discover and apply the thermal controls exposed by the Linux drivers."""

import fcntl
import json
import os
from time import monotonic_ns
from pathlib import Path

from user_profiles import CAP_MODES, activation_mode, finishes_in_preset, profile_values, write_json

FIRMWARE = Path('/sys/class/firmware-attributes')
POWERCAP = Path('/sys/class/powercap')
RUNTIME = Path('/run/legion-control')
CPU_FIELDS = {
    'cpu_temp': ('CPU temperature limit', '°C'),
    'ppt_pl1_spl': ('Sustained CPU power (PL1)', 'W'),
    'ppt_pl2_sppt': ('Short-term CPU power (PL2)', 'W'),
    'ppt_pl3_fppt': ('Fast CPU power (PL3)', 'W'),
    'ppt_pl4_ipl': ('Peak CPU power (PL4)', 'W'),
    'ppt_cpu_cl': ('CPU cross-load power', 'W'),
    'ppt_pl1_spl_cl': ('Sustained CPU cross-load power', 'W'),
    'ppt_pl2_sppt_cl': ('Short-term CPU cross-load power', 'W'),
    'ppt_pl3_fppt_cl': ('Fast CPU cross-load power', 'W'),
    'ppt_pl4_ipl_cl': ('Peak CPU cross-load power', 'W'),
    'ppt_pl1_apu_spl': ('APU sustained power', 'W'),
    'ppt_pl1_tau': ('Sustained CPU power time window', 's'),
}
GPU_FIELDS = {
    'gpu_temp': ('GPU temperature limit', '°C'),
    'gpu_nv_ctgp': ('Configurable GPU power (cTGP)', 'W'),
    'gpu_nv_ppab': ('GPU Dynamic Boost (PPAB)', 'W'),
    'gpu_nv_cpu_boost': ('GPU-to-CPU Dynamic Boost', 'W'),
    'gpu_nv_bpl': ('GPU base power', 'W'),
    'gpu_nv_ac_offset': ('GPU AC power offset', 'W'),
}


def writable(path):
    return path.stat().st_mode & 0o222


def firmware_controls():
    controls = {}
    for device in sorted(FIRMWARE.glob('lenovo-wmi-other*')):
        for key in CPU_FIELDS | GPU_FIELDS:
            folder = device / 'attributes' / key
            path = folder / 'current_value'
            try:
                if not writable(path) or (folder / 'type').read_text().strip() != 'integer':
                    continue
                minimum, maximum, step, default = [
                    read_value(folder / name)
                    for name in ('min_value', 'max_value', 'scalar_increment', 'default_value')
                ]
            except (OSError, ValueError):
                continue
            if step > 0 and minimum < maximum and minimum <= default <= maximum:
                controls.setdefault(key, (path, minimum, maximum, step, default))
    return controls


def read_package_sample():
    """Read one energy counter per CPU package, preferring MSR over MMIO."""
    packages = {}
    denied = None
    for driver in ('intel-rapl', 'intel-rapl-mmio'):
        for zone in sorted(POWERCAP.glob(f'{driver}:*')):
            if zone.name.count(':') != 1:
                continue
            try:
                name = (zone / 'name').read_text().strip()
                if not name.startswith('package-') or name in packages:
                    continue
                energy = read_value(zone / 'energy_uj')
                maximum = read_value(zone / 'max_energy_range_uj')
            except PermissionError as error:
                denied = error
                continue
            except (OSError, ValueError):
                continue
            if 0 <= energy < maximum:
                packages[name] = [energy, maximum]
    if packages:
        return {'time_ns': monotonic_ns(), 'packages': packages}
    if denied is not None:
        raise denied
    raise RuntimeError('No CPU package energy counter is available.')


def average_package_watts(previous, current):
    elapsed = current['time_ns'] - previous['time_ns']
    old_packages, new_packages = previous['packages'], current['packages']
    if not 0 < elapsed <= 10_000_000_000 or old_packages.keys() != new_packages.keys():
        return None
    energy_used = 0
    for name, (value, maximum) in new_packages.items():
        old_value, old_maximum = old_packages[name]
        if maximum != old_maximum:
            return None
        energy_used += (value - old_value) % maximum
    return energy_used * 1000 / elapsed


def package_limits():
    limits = []
    for zone in sorted(POWERCAP.glob('*:*')):
        try:
            if not (zone / 'name').read_text().strip().startswith('package-'):
                continue
            for attr in sorted(zone.glob('constraint_*_name')):
                if attr.read_text().strip() in ('long_term', 'short_term'):
                    path = attr.with_name(attr.name.removesuffix('_name') + '_power_limit_uw')
                    if writable(path):
                        limits.append(path)
        except OSError:
            continue
    return limits


def validate_tuning(tuning, controls):
    for key, value in tuning.items():
        if key not in controls:
            label, _ = (CPU_FIELDS | GPU_FIELDS).get(key, ('Saved tuning option', ''))
            raise ValueError(f'{label} has no editable range on this system.')
        _, minimum, maximum, step, default = controls[key]
        if value != default and (not minimum <= value <= maximum or (value - minimum) % step):
            label, unit = (CPU_FIELDS | GPU_FIELDS)[key]
            raise ValueError(f'{label} must be {minimum}–{maximum} {unit} in steps of {step}.')
    pl1, pl2 = 'ppt_pl1_spl', 'ppt_pl2_sppt'
    if pl1 in controls and pl2 in controls:
        if tuning.get(pl1, controls[pl1][-1]) > tuning.get(pl2, controls[pl2][-1]):
            raise ValueError('Short-term CPU power (PL2) must be at least sustained CPU power (PL1).')


def read_value(path):
    return int(path.read_text())


def write_value(path, value):
    path.write_text(f'{value}\n')
    if read_value(path) != value:
        raise RuntimeError(f'{path.parent.name}/{path.name} rejected {value} on readback.')


def live_cpu_limit_targets(tuning, limits):
    """Match explicit PL1/PL2 overrides to the Intel MMIO package limits."""
    keys = {'long_term': 'ppt_pl1_spl', 'short_term': 'ppt_pl2_sppt'}
    targets = {}
    for path in limits:
        if not path.parent.name.startswith('intel-rapl-mmio:'):
            continue
        name = path.name.removesuffix('_power_limit_uw') + '_name'
        key = keys.get(path.with_name(name).read_text().strip())
        if key in tuning:
            targets[path] = tuning[key] * 1_000_000
    return targets


def apply_profile(profile, available, current, switch, user_profile=True):
    finish_in_preset = False
    if user_profile:
        profile = profile_values(profile)
        mode = activation_mode(profile)
        finish_in_preset = finishes_in_preset(profile)
        tuning = profile['tuning'] if mode == 'custom' or finish_in_preset else {}
        if finish_in_preset:
            tuning = {key: value for key, value in tuning.items() if key in CPU_FIELDS}
            if not tuning:
                raise ValueError('Enable at least one CPU override before using custom CPU limits with this preset.')
        cap = profile['cpu_cap_w'] if mode in CAP_MODES else 0
    else:
        mode, tuning, cap = profile['base_mode'], {}, 0
    choices = available()
    if mode not in choices:
        raise ValueError(f'Thermal mode {mode} is unavailable.')
    if finish_in_preset and 'custom' not in choices:
        raise ValueError('Firmware Custom is required to set CPU limits before switching modes.')
    controls = firmware_controls() if user_profile and (mode == 'custom' or finish_in_preset) else {}
    if finish_in_preset:
        controls = {key: control for key, control in controls.items() if key in CPU_FIELDS}
    if controls or tuning:
        validate_tuning(tuning, controls)
    limits = package_limits()
    if cap and not limits:
        raise ValueError('No editable CPU package power limits were found.')
    if os.geteuid() != 0:
        raise PermissionError('Applying a profile requires root access.')

    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    if RUNTIME.is_symlink() or RUNTIME.stat().st_uid != 0 or RUNTIME.stat().st_mode & 0o077:
        raise RuntimeError('The Legion Control runtime directory must be private and owned by root.')
    with (RUNTIME / 'power.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        apply_settings(mode, cap, tuning, controls, limits, current, switch, finish_in_preset)
    return mode


def apply_settings(mode, cap, tuning, controls, limits, current, switch, finish_in_preset=False):
    state = RUNTIME / 'cpu-cap.json'
    try:
        old_cap = json.loads(state.read_text())
    except FileNotFoundError:
        old_cap = {}
    previous_mode = current()
    write_mode = 'custom' if finish_in_preset else mode
    live_targets = live_cpu_limit_targets(tuning, limits)
    if finish_in_preset and {'ppt_pl1_spl', 'ppt_pl2_sppt'} & tuning.keys() and not live_targets:
        raise RuntimeError('No Intel MMIO CPU power limits are available to verify this preset.')
    original_live = {path: read_value(path) for path in live_targets}
    released = {}
    applied = {}
    new_cap = {}

    def change(path, before, after, snapshot):
        if before != after:
            snapshot[path] = before
            write_value(path, after)

    try:
        for path in limits:
            saved = old_cap.get(str(path))
            if saved and read_value(path) == saved['limit']:
                change(path, saved['limit'], saved['original'], released)
        if write_mode != previous_mode:
            switch(write_mode)
        # A user profile owns the editable values for this activation.
        for key, (path, _, _, _, default) in controls.items():
            change(path, read_value(path), tuning.get(key, default), applied)
        if finish_in_preset:
            switch(mode)
        # Mirror explicit, firmware-validated PL1/PL2 overrides once the final mode is active.
        for path, expected in live_targets.items():
            before = read_value(path)
            if before != expected:
                new_cap[str(path)] = {'original': before, 'limit': expected}
                write_value(path, expected)
        if cap:
            for path in limits:
                before = read_value(path)
                after = min(before, cap * 1_000_000) if before > 0 else cap * 1_000_000
                change(path, before, after, applied)
                if after != before:
                    new_cap[str(path)] = {'original': before, 'limit': after}
        if current() != mode:
            raise RuntimeError('The thermal mode changed while applying the profile.')
        for path, expected in live_targets.items():
            if read_value(path) != expected:
                raise RuntimeError(f'{path.name} changed before the profile could finish applying.')
        if new_cap or old_cap:
            write_json(state, new_cap)
    except (OSError, RuntimeError, ValueError) as error:
        failures = []
        if applied and write_mode == 'custom':
            try:
                if current() != write_mode:
                    switch(write_mode)
            except (OSError, RuntimeError, ValueError) as restore_error:
                failures.append(str(restore_error))
        for path, value in reversed(applied.items()):
            try:
                if read_value(path) != value:
                    write_value(path, value)
            except (OSError, RuntimeError, ValueError) as restore_error:
                failures.append(str(restore_error))
        try:
            if current() != previous_mode:
                switch(previous_mode)
        except (OSError, RuntimeError, ValueError) as restore_error:
            failures.append(str(restore_error))
        for path, value in (released | original_live).items():
            try:
                if read_value(path) != value:
                    write_value(path, value)
            except (OSError, RuntimeError, ValueError) as restore_error:
                failures.append(str(restore_error))
        if failures:
            raise RuntimeError(f'{error} Restoration also failed: {"; ".join(failures)}') from error
        raise
