#!/usr/bin/env python3
"""Legion power profile control using the Linux platform-profile interface."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

BASE = Path('/sys/firmware/acpi')
PLATFORM_PROFILES = Path('/sys/class/platform-profile')
ALIASES = {'quiet': 'low-power'}


def profile_nodes():
    for device in sorted(PLATFORM_PROFILES.glob('platform-profile-*')):
        try:
            name = (device / 'name').read_text().strip()
        except OSError:
            continue
        if name == 'lenovo-wmi-gamezone':
            return device / 'profile', device / 'choices'
    return BASE / 'platform_profile', BASE / 'platform_profile_choices'


def available():
    _, choices = profile_nodes()
    return choices.read_text().split()


def current():
    profile, _ = profile_nodes()
    return profile.read_text().strip()


def set_profile(requested):
    target = ALIASES.get(requested, requested)
    profile, choices = profile_nodes()
    names = choices.read_text().split()
    if target not in names:
        raise ValueError(f"Profile {requested!r} is unavailable. Available: {', '.join(names)}")
    profile.write_text(target + '\n')
    actual = profile.read_text().strip()
    if actual != target:
        raise RuntimeError(f'Requested {target}, but kernel reports {actual}.')
    return actual


def thermald_state():
    result = subprocess.run(
        ['/usr/bin/systemctl', '--no-pager', 'show', '--property=LoadState,ActiveState', 'thermald.service'],
        capture_output=True, text=True, timeout=5,
    )
    properties = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if properties.get('LoadState') == 'not-found':
        return 'unavailable'
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'Cannot read thermald status.')
    return properties.get('ActiveState', 'unavailable')


def set_thermald(action):
    expected = {'start': 'active', 'stop': 'inactive'}.get(action)
    if expected is None:
        raise ValueError('Choose Start or Stop for thermald.')
    if os.geteuid() != 0:
        raise PermissionError('Starting or stopping thermald requires administrator access.')
    result = subprocess.run(
        ['/usr/bin/systemctl', '--no-pager', action, 'thermald.service'],
        capture_output=True, text=True, timeout=20,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f'Could not {action} thermald.')
    actual = thermald_state()
    if actual != expected:
        raise RuntimeError(f'Thermald reported {actual} after the {action} request.')
    return 'Thermald started.' if action == 'start' else 'Thermald stopped.'


def dynamic_boost_state():
    result = subprocess.run(
        ['/usr/bin/systemctl', '--no-pager', 'show',
         '--property=LoadState,ActiveState,UnitFileState', 'nvidia-powerd.service'],
        capture_output=True, text=True, timeout=5,
    )
    properties = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'Cannot read nvidia-powerd status.')
    return tuple(properties.get(name) for name in ('LoadState', 'ActiveState', 'UnitFileState'))


def restart_dynamic_boost():
    """Restart nvidia-powerd so Dynamic Boost re-reads the power source and the new profile."""
    load, active, enabled = dynamic_boost_state()
    running = (load, active) == ('loaded', 'active')
    failed = (load, active, enabled) == ('loaded', 'failed', 'enabled')
    if not (running or failed):
        return ''
    # systemd rate-limits starts and leaves a limited unit failed, so clear that first.
    for action in ('reset-failed', 'restart'):
        result = subprocess.run(
            ['/usr/bin/systemctl', '--no-pager', action, 'nvidia-powerd.service'],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f'Could not {action} nvidia-powerd.')
    if dynamic_boost_state()[1] != 'active':
        raise RuntimeError('nvidia-powerd is not active after the restart request.')
    return ' Dynamic Boost daemon restarted.'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    profile = commands.add_parser('profile', help='show or switch the power profile')
    actions = profile.add_subparsers(dest='action')
    actions.add_parser('list', help='list available profiles')
    actions.add_parser('get', help='show the current profile')
    setter = actions.add_parser('set', help='switch profile (quiet aliases low-power)')
    setter.add_argument('name', help='quiet, balanced, performance, custom, or another advertised profile')
    apply = actions.add_parser('apply', help='activate a saved user profile with its hardware limits')
    apply.add_argument('settings', help='user profile as JSON')
    keyboard = commands.add_parser('keyboard', help='switch saved keyboard lighting presets')
    lighting = keyboard.add_subparsers(dest='action', required=True)
    lighting.add_parser('get', help='read the active lighting preset')
    lighting.add_parser('inspect', help='read active preset and supported zones as JSON')
    paint = lighting.add_parser('paint', help='apply per-zone edits to the active preset')
    paint.add_argument('data', help='JSON containing slot, original, and edits')
    lighting.add_parser('list', help='list saved preset slot numbers')
    select = lighting.add_parser('set', help='select a saved lighting preset')
    select.add_argument('slot', type=int, choices=range(1, 7))
    graphics = commands.add_parser('graphics', help='configure graphics for the next boot')
    graphics.add_argument('backend', choices=('pop', 'prime'))
    graphics.add_argument('mode', choices=('integrated', 'hybrid', 'compute', 'nvidia'))
    power = commands.add_parser('power', help='read CPU package energy counters')
    power.add_argument('action', choices=('sample',))
    daemon = commands.add_parser('thermald', help='read, start, or stop the Intel thermal daemon')
    daemon.add_argument('action', choices=('get', 'start', 'stop'))
    args = parser.parse_args(argv)
    try:
        if args.command == 'thermald':
            print(thermald_state() if args.action == 'get' else set_thermald(args.action))
            return 0
        if args.command == 'power':
            from power_settings import read_package_sample
            print(json.dumps(read_package_sample()))
            return 0
        if args.command == 'graphics':
            from graphics_switch import set_graphics_mode
            print(set_graphics_mode(args.backend, args.mode))
            return 0
        if args.command == 'keyboard':
            if args.action == 'list':
                print('Saved keyboard preset slots: 1 2 3 4 5 6 (effects depend on saved settings)')
                return 0
            from spectrum import Keyboard
            with Keyboard() as kb:
                if args.action == 'inspect':
                    print(json.dumps(kb.inspect()))
                    return 0
                if args.action == 'paint':
                    print(f'Keyboard preset: {kb.paint(json.loads(args.data))}')
                    return 0
                slot = kb.set_preset(args.slot) if args.action == 'set' else kb.preset()
                print(f'Keyboard preset: {slot}')
            return 0
        if args.action == 'list':
            active = current()
            for name in available():
                label = 'quiet (low-power)' if name == 'low-power' else name
                print(f"{'*' if name == active else ' '} {label}")
        elif args.action in ('set', 'apply'):
            from power_settings import apply_profile
            if args.action == 'set':
                mode = ALIASES.get(args.name, args.name)
                settings = {'name': 'Firmware preset', 'base_mode': mode}
            else:
                settings = json.loads(args.settings)
                if not isinstance(settings, dict):
                    raise ValueError('Profile settings must be a JSON object.')
            target = apply_profile(settings, available, current, set_profile, args.action == 'apply')
            message = f'Power profile: {target}' if args.action == 'set' else f'{settings["name"]} applied ({target})'
            try:
                message += restart_dynamic_boost()
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                # The profile is already active, so a failed restart is only reported.
                message += f' Dynamic Boost daemon not restarted: {error}'
            print(message)
        else:
            print('Power profile: ' + current())
    except PermissionError:
        if args.command == 'keyboard':
            print('Permission denied accessing the RGB controller. Retry this keyboard command with sudo.', file=sys.stderr)
            return 1
        print(f'Permission denied. Retry the {args.command} command with sudo.', file=sys.stderr)
        return 1
    except FileNotFoundError as error:
        messages = {'keyboard': f'RGB device or HID interface unavailable: {error.filename}',
                    'profile': 'Linux platform-profile interface is unavailable.',
                    'graphics': f'Graphics tool unavailable: {error.filename}',
                    'power': 'CPU package energy counters are unavailable.',
                    'thermald': 'Systemd service control is unavailable.'}
        message = messages[args.command]
        print(message, file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        print(f'Error: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
