"""Load and persist Legion Control profiles, including legacy overrides."""

import json
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

DEFAULTS = Path(__file__).resolve().parent / 'profiles'
PROFILE_IDS = ('custom', 'super-battery', 'cpu-load', 'gpu-load')
MODES = {
    'low-power': 'Quiet',
    'balanced': 'Balanced',
    'performance': 'Performance',
    'max-power': 'Max Power',
}
MODE_LABELS = {**MODES, 'custom': 'Firmware Custom'}
CAP_MODES = ('low-power', 'balanced')
NEW_PROFILE = {'name': 'New Profile', 'base_mode': 'balanced', 'cpu_cap_w': 0, 'tuning': {}}


def profile_values(values):
    name = values.get('name')
    mode = values.get('base_mode')
    cap = values.get('cpu_cap_w', 0)
    tuning = values.get('tuning', {})
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 40:
        raise ValueError('Enter a profile name between 1 and 40 characters.')
    if not isinstance(mode, str) or mode not in MODE_LABELS:
        raise ValueError('Choose a supported thermal mode.')
    if type(cap) is not int or not 0 <= cap <= 250:
        raise ValueError('Enter a CPU cap from 0 to 250 W.')
    if not isinstance(tuning, dict) or any(type(value) is not int for value in tuning.values()):
        raise ValueError('Enter whole numbers for advanced settings.')
    use_custom_limits = values.get('use_custom_limits', mode == 'max-power' and bool(tuning))
    finish_in_preset = values.get('finish_in_preset', False)
    if mode == 'performance' and 'finish_in_preset' not in values:
        use_custom_limits = False
    if type(use_custom_limits) is not bool or type(finish_in_preset) is not bool:
        raise ValueError('Choose a valid Max Power setting.')
    return {'name': name.strip(), 'base_mode': mode, 'cpu_cap_w': cap, 'tuning': tuning.copy(),
            'use_custom_limits': use_custom_limits, 'finish_in_preset': finish_in_preset}


def activation_mode(profile):
    base = profile['base_mode']
    if not finishes_in_preset(profile) and base in ('performance', 'max-power'):
        if profile.get('use_custom_limits', base == 'max-power' and bool(profile.get('tuning'))):
            return 'custom'
    return base


def finishes_in_preset(profile):
    return profile['base_mode'] in ('performance', 'max-power') and profile.get('finish_in_preset', False)


def write_json(destination, data):
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=destination.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(data, file, indent=2, ensure_ascii=False)
            file.write('\n')
            file.close()
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


class ProfileStore:
    def __init__(self, directory):
        self.directory = directory
        self.defaults = {
            key: self.convert(json.loads((DEFAULTS / f'{key}.json').read_text(encoding='utf-8')))
            for key in PROFILE_IDS
        }

    @staticmethod
    def convert(values):
        if 'tuning' not in values:
            legacy = {'sustained_w': 'ppt_pl1_spl', 'boost_w': 'ppt_pl2_sppt'}
            values = values | {'tuning': {key: values[old] for old, key in legacy.items() if values.get(old)}}
        return profile_values(values)

    def ids(self):
        added = sorted(path.stem for path in self.directory.glob('user-*.json')
                       if re.fullmatch(r'user-[a-f0-9]{32}', path.stem))
        return (*PROFILE_IDS, *added)

    def load(self, key):
        defaults = self.defaults.get(key)
        try:
            values = json.loads((self.directory / f'{key}.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            return profile_values(defaults) if defaults else None
        if values is None:
            return None
        if not isinstance(values, dict):
            raise ValueError('Profile settings must be a JSON object.')
        if defaults:
            defaults = defaults.copy()
            defaults.pop('use_custom_limits')
            if 'sustained_w' in values or 'boost_w' in values:
                defaults.pop('tuning')
            values = defaults | values
        return self.convert(values)

    def save(self, key, values):
        saved = profile_values(values)
        self.directory.mkdir(parents=True, exist_ok=True)
        write_json(self.directory / f'{key}.json', saved)
        return saved

    def add(self, values):
        key = f'user-{uuid4().hex}'
        return key, self.save(key, values)

    def remove(self, key):
        path = self.directory / f'{key}.json'
        if key in self.defaults:
            self.directory.mkdir(parents=True, exist_ok=True)
            write_json(path, None)
        else:
            path.unlink(missing_ok=True)

    def reset(self, key):
        (self.directory / f'{key}.json').unlink(missing_ok=True)
        return profile_values(self.defaults[key])
