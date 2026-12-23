#!/usr/bin/env python3
"""Native Legion control center. Run with python3 app.py."""
import platform
import json
import os
import subprocess
import threading
from collections import deque
from statistics import mean
from pathlib import Path

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gtk, GLib, Gdk, GObject
import legion_cli
import graphics_switch
from telemetry import cpu_usage, read_live_stats, read_nvidia_power_ceiling
from hardware_session import HardwareSession
from power_settings import (CPU_FIELDS, GPU_FIELDS, average_package_watts, firmware_controls,
                            package_limits, read_package_sample, validate_tuning)
from user_profiles import (CAP_MODES, MODE_LABELS, MODES, NEW_PROFILE,
                           ProfileStore, activation_mode, finishes_in_preset, write_json)

ROOT = Path(__file__).resolve().parent
APP_ID = 'io.github.local.LegionControl'
PAGES = {
    'Info': 'computer-symbolic',
    'Profile': 'power-profile-performance-symbolic',
    'Graphics': 'video-display-symbolic',
    'RGB': 'input-keyboard-symbolic',
    'Settings': 'preferences-system-symbolic',
}
SETTINGS = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'legion-control' / 'settings.json'


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return 'Unavailable'


def group(title, description=None):
    return Adw.PreferencesGroup(title=title, description=description)


def row(title, value):
    return Adw.ActionRow(title=title, subtitle=value, use_markup=False)


def mode_dot(mode=None):
    dot = Gtk.Box(valign=Gtk.Align.CENTER)
    set_dot_mode(dot, mode)
    return dot


def set_dot_mode(dot, mode):
    dot.set_css_classes(['mode-dot', f'mode-{mode}'])
    dot.set_visible(mode in MODE_LABELS)


def mode_factory(modes_by_label):
    factory = Gtk.SignalListItemFactory()

    def setup(_factory, item):
        box = Gtk.Box(spacing=8)
        box.append(mode_dot())
        box.append(Gtk.Label(xalign=0))
        item.set_child(box)

    def bind(_factory, item):
        box = item.get_child()
        label = item.get_item().get_string()
        set_dot_mode(box.get_first_child(), modes_by_label[label])
        box.get_last_child().set_label(label)

    factory.connect('setup', setup)
    factory.connect('bind', bind)
    return factory


def clear_dialog_focus(dialog):
    dialog.set_focus(None)
    return False


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title='Legion Control', default_width=960, default_height=650)
        self.busy = False
        self.buttons = []
        self.stats_busy = False
        self.cpu_power_sample = None
        self.previous_cpu_times = None
        self.gpu_clocks = deque(maxlen=5)
        try:
            saved = json.loads(SETTINGS.read_text())
            self.settings = saved if isinstance(saved, dict) else {}
        except (OSError, ValueError):
            self.settings = {}
        if not isinstance(self.settings.get('startup_profile'), str):
            self.settings.pop('startup_profile', None)
        self.settings.setdefault('startup_profile_enabled', 'startup_profile' in self.settings)
        self.profile_store = ProfileStore(SETTINGS.parent / 'profiles')
        self.user_profiles = {}
        self.user_profile_rows = {}
        self.active_user_profile = None
        self.toast = Adw.ToastOverlay()
        self.set_content(self.toast)
        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.toast.set_child(body)
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, width_request=260)
        sidebar.add_css_class('legion-sidebar')
        body.append(sidebar)
        side_header = Adw.HeaderBar(show_end_title_buttons=False)
        side_header.add_css_class('flat')
        side_header.set_title_widget(Gtk.Label(label='Legion Control', css_classes=['heading']))
        sidebar.append(side_header)
        rail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                       margin_top=12, margin_start=6, margin_end=6)
        sidebar.append(rail)
        body.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        main.add_css_class('legion-main')
        body.append(main)
        header = Adw.HeaderBar(show_start_title_buttons=False)
        header.add_css_class('flat')
        self.page_title = Gtk.Label(label='Info', css_classes=['heading'])
        header.set_title_widget(self.page_title)
        refresh = Gtk.Button(icon_name='view-refresh-symbolic', tooltip_text='Refresh information')
        refresh.connect('clicked', self.refresh_visible_page)
        header.pack_end(refresh)
        main.append(header)
        self.stack = Gtk.Stack(hexpand=True, vexpand=True, transition_type=Gtk.StackTransitionType.CROSSFADE)
        main.append(self.stack)
        self.nav = []
        for name, icon in PAGES.items():
            button = Gtk.ToggleButton()
            button.add_css_class("legion-nav")
            content = Gtk.Box(spacing=12, margin_top=9, margin_bottom=9, margin_start=8)
            content.append(Gtk.Image(icon_name=icon))
            content.append(Gtk.Label(label=name))
            button.set_child(content)
            if self.nav:
                button.set_group(self.nav[0])
            button.connect('toggled', self.navigate, name)
            rail.append(button)
            self.nav.append(button)
        self.info_page()
        self.profile_page()
        self.graphics_page()
        self.rgb_page()
        self.settings_page()
        self.nav[tuple(PAGES).index(self.startup_page_name())].set_active(True)
        self.refresh()
        self.stats_timer = GLib.timeout_add_seconds(2, self.update_stats)
        self.connect('close-request', self.on_close)
        GLib.idle_add(self.apply_startup_profile)

    def startup_page_name(self):
        page = self.settings.get('startup_page')
        return page if isinstance(page, str) and page in PAGES else 'Info'

    def apply_startup_profile(self):
        if self.get_application() is None:
            return GLib.SOURCE_REMOVE
        enabled = self.settings.get('startup_profile_enabled') is True
        profile_id = self.settings.get('startup_profile') if enabled else None
        profile = self.user_profiles.get(profile_id)
        if profile and activation_mode(profile) in self.profile_choices:
            self.activate_user_profile(profile_id, callback=self.read_rgb_after_startup_profile)
        else:
            if profile_id is not None:
                self.toast.add_toast(Adw.Toast(title='The selected startup profile is unavailable.'))
            self.run_command('keyboard', 'get')
        return GLib.SOURCE_REMOVE

    def read_rgb_after_startup_profile(self, success):
        if success and self.get_application() is not None:
            self.run_command('keyboard', 'get')

    def on_close(self, *_):
        if self.stats_timer:
            GLib.source_remove(self.stats_timer)
            self.stats_timer = None
        return False

    def navigate(self, button, name):
        if button.get_active():
            self.stack.set_visible_child_name(name)
            self.page_title.set_label(name)
            if name == 'Graphics':
                self.refresh_graphics()
            elif name == 'Info':
                self.update_stats()
            elif name == 'Profile':
                self.refresh_thermald()
            if name != 'Info':
                self.previous_cpu_times = None
                self.gpu_clocks.clear()

    def refresh_visible_page(self, *_):
        self.refresh()
        page = self.stack.get_visible_child_name()
        if page == 'Graphics':
            self.refresh_graphics()
        elif page == 'Profile':
            self.refresh_thermald()

    def page(self, name, subtitle):
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=640, tightening_threshold=500)
        scroll.set_child(clamp)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=30, margin_top=24,
                      margin_bottom=28, margin_start=28, margin_end=28)
        clamp.set_child(box)
        description = Gtk.Label(label=subtitle, xalign=0, wrap=True)
        description.add_css_class('dim-label')
        box.append(description)
        self.stack.add_named(scroll, name)
        return box

    def info_page(self):
        box = self.page('Info', 'A quick look at your Legion.')
        hardware = group('Device')
        for label, path in [('Model', '/sys/class/dmi/id/product_version'),
                            ('BIOS', '/sys/class/dmi/id/bios_version')]:
            hardware.add(row(label, read(path)))
        hardware.add(row('Kernel', platform.release()))
        hardware.add(row('System', platform.freedesktop_os_release().get('PRETTY_NAME', 'Linux')))
        box.append(hardware)
        status = group('Current settings')
        self.info_profile = row('Power profile', 'Reading…')
        self.info_profile_dot = mode_dot()
        self.info_profile.add_prefix(self.info_profile_dot)
        self.info_rgb = row('Keyboard preset', 'Not read yet')
        status.add(self.info_profile)
        status.add(self.info_rgb)
        box.append(status)
        self.live_stats = group('Live stats', 'Updates about every 2 seconds')
        self.cpu_power_row = row('CPU package power', 'Not monitoring')
        self.cpu_power_button = self.action_button('Start Monitoring', self.toggle_cpu_power)
        self.cpu_power_row.add_suffix(self.cpu_power_button)
        self.live_stats.add(self.cpu_power_row)
        self.stats_rows = {}
        for label in ('CPU temperature', 'CPU average clock', 'CPU usage',
                      'GPU power draw', 'GPU power ceiling', 'GPU temperature', 'GPU average core clock',
                      'GPU memory clock', 'GPU usage', 'GPU memory use'):
            item = row(label, 'Reading…')
            self.live_stats.add(item)
            self.stats_rows[label] = item
        self.storage_rows = {}
        box.insert_child_after(self.live_stats, box.get_first_child())

    def toggle_cpu_power(self, _button):
        if self.cpu_power_sample is not None:
            self.stop_cpu_power()
            return
        self.run_command('power', 'sample', callback=self.start_cpu_power)

    def start_cpu_power(self, success, message):
        if self.get_application() is None:
            return
        if not success:
            if message == 'Unsupported hardware command.':
                message = 'Run install-desktop.sh to update the hardware helper.'
            self.cpu_power_row.set_subtitle(message)
            return
        self.cpu_power_sample = json.loads(message)
        self.cpu_power_row.set_subtitle('Measuring…')
        self.cpu_power_button.set_label('Stop Monitoring')

    def stop_cpu_power(self, status='Not monitoring'):
        self.cpu_power_sample = None
        self.cpu_power_button.set_label('Start Monitoring')
        self.cpu_power_row.set_subtitle(status)

    def update_stats(self):
        if self.stats_busy or self.stack.get_visible_child_name() != 'Info':
            return GLib.SOURCE_CONTINUE
        application = self.get_application()
        if application is None:
            return GLib.SOURCE_CONTINUE
        previous = self.cpu_power_sample if not self.busy else None
        hardware = application.hardware_session
        self.stats_busy = True

        def worker():
            sample, status = None, None
            if previous is not None:
                try:
                    try:
                        sample = read_package_sample()
                    except PermissionError:
                        reply = hardware.read_power_if_ready()
                        if reply is not None:
                            success, message = reply
                            if success:
                                sample = json.loads(message)
                            else:
                                status = message
                except (OSError, RuntimeError, ValueError) as error:
                    status = str(error)
            GLib.idle_add(self.show_stats, read_live_stats(), previous, sample, status)

        threading.Thread(target=worker, daemon=True).start()
        return GLib.SOURCE_CONTINUE

    def show_stats(self, readings, previous, sample, status):
        self.stats_busy = False
        if self.get_application() is None or self.stack.get_visible_child_name() != 'Info':
            return GLib.SOURCE_REMOVE
        if previous is not None and self.cpu_power_sample is previous:
            if status is not None:
                self.stop_cpu_power(status)
            elif sample is not None:
                watts = average_package_watts(previous, sample)
                self.cpu_power_sample = sample
                self.cpu_power_row.set_subtitle('Measuring…' if watts is None else f'{watts:.1f} W')

        times, clock, temperatures, gpu = readings
        usage = cpu_usage(self.previous_cpu_times, times)
        self.previous_cpu_times = times
        gpu_clock = gpu.get('core_clock')
        if gpu_clock is None:
            self.gpu_clocks.clear()
        else:
            self.gpu_clocks.append(gpu_clock)
        metrics = {
            'CPU temperature': (temperatures.get('CPU'), '.1f', ' °C'),
            'CPU average clock': (clock, '.0f', ' MHz'),
            'CPU usage': (usage, '.0f', '%'),
            'GPU power draw': (gpu.get('watts'), '.1f', ' W'),
            'GPU power ceiling': (gpu.get('power_limit'), '.1f', ' W'),
            'GPU temperature': (gpu.get('temperature', temperatures.get('GPU')), '.1f', ' °C'),
            'GPU average core clock': (mean(self.gpu_clocks) if self.gpu_clocks else None, '.0f', ' MHz'),
            'GPU memory clock': (gpu.get('memory_clock'), '.0f', ' MHz'),
            'GPU usage': (gpu.get('usage'), '.0f', '%'),
        }
        for label, (value, precision, unit) in metrics.items():
            text = 'Unavailable' if value is None else f'{value:{precision}}{unit}'
            if label == 'CPU usage' and times is not None and value is None:
                text = 'Measuring…'
            self.stats_rows[label].set_subtitle(text)

        used, total = gpu.get('memory_used'), gpu.get('memory_total')
        self.stats_rows['GPU memory use'].set_subtitle(
            'Unavailable' if used is None or total is None else f'{used:.0f} / {total:.0f} MiB')
        storage = {name: value for name, value in temperatures.items() if name.startswith('SSD')}
        for name in self.storage_rows.keys() - storage.keys():
            self.live_stats.remove(self.storage_rows.pop(name))
        for name, value in storage.items():
            if name not in self.storage_rows:
                item = row(f'{name} temperature', '')
                self.live_stats.add(item)
                self.storage_rows[name] = item
            self.storage_rows[name].set_subtitle('Unavailable' if value is None else f'{value:.1f} °C')
        return GLib.SOURCE_REMOVE

    def action_button(self, label, callback):
        button = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
        button.connect('clicked', callback)
        self.buttons.append(button)
        return button

    def profile_page(self):
        box = self.page('Profile', 'Choose how your laptop balances power and cooling.')
        self.profile_status = row('Active profile', 'Reading…')
        self.profile_status_dot = mode_dot()
        self.profile_status.add_prefix(self.profile_status_dot)
        active = group('Now')
        active.add(self.profile_status)
        box.append(active)
        service = group('Thermal daemon')
        self.thermald_state = None
        self.thermald_querying = False
        self.thermald_row = row('Intel thermald', 'Reading…')
        self.thermald_button = Gtk.Button(label='Start', valign=Gtk.Align.CENTER, sensitive=False)
        self.thermald_button.connect('clicked', self.toggle_thermald)
        self.thermald_row.add_suffix(self.thermald_button)
        service.add(self.thermald_row)
        box.append(service)
        presets = group('Lenovo Modes')
        try:
            self.profile_choices = set(legion_cli.available())
        except OSError:
            self.profile_choices = set()
        descriptions = {'low-power': 'Favor quiet operation', 'balanced': 'Everyday use',
                        'performance': 'Higher performance', 'max-power': 'Maximum power preset'}
        for name, label in MODES.items():
            available = name in self.profile_choices
            item = row(label, descriptions[name] if available else 'Unavailable on this system')
            item.add_prefix(mode_dot(name))
            button = Gtk.Button(label='Activate', valign=Gtk.Align.CENTER, sensitive=available)
            button.connect('clicked', lambda _, n=name: self.run_command(
                'profile', 'set', n, callback=self.on_preset_applied))
            if available:
                self.buttons.append(button)
            item.add_suffix(button)
            presets.add(item)
        box.append(presets)

        self.profiles_group = group('User Profiles')
        add = Gtk.Button(label='Add Profile', valign=Gtk.Align.CENTER)
        add.connect('clicked', lambda *_: self.edit_user_profile())
        self.profiles_group.set_header_suffix(add)
        for profile_id in self.profile_store.ids():
            try:
                profile = self.profile_store.load(profile_id)
            except (OSError, ValueError) as error:
                profile = self.profile_store.defaults.get(profile_id)
                self.toast.add_toast(Adw.Toast(title=f'Could not load profile: {error}'))
            if profile is not None:
                self.add_user_profile_row(profile_id, profile)
        box.append(self.profiles_group)

    def refresh_thermald(self):
        if self.thermald_querying or self.busy:
            return
        self.thermald_querying = True
        self.update_thermald_button()

        def worker():
            try:
                state = legion_cli.thermald_state()
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                state = 'unavailable'
            GLib.idle_add(self.show_thermald_state, state)

        threading.Thread(target=worker, daemon=True).start()

    def show_thermald_state(self, state):
        labels = {'active': 'Running', 'inactive': 'Stopped', 'failed': 'Failed',
                  'activating': 'Starting…', 'deactivating': 'Stopping…'}
        self.thermald_querying = False
        self.thermald_state = state
        self.thermald_row.set_subtitle(labels.get(state, 'Unavailable'))
        self.update_thermald_button()
        return GLib.SOURCE_REMOVE

    def update_thermald_button(self):
        self.thermald_button.set_label('Stop' if self.thermald_state == 'active' else 'Start')
        self.thermald_button.set_sensitive(
            not self.busy and not self.thermald_querying
            and self.thermald_state in ('active', 'inactive', 'failed')
        )

    def toggle_thermald(self, _button):
        if self.thermald_state in ('inactive', 'failed'):
            self.run_command('thermald', 'start')
            return
        if self.thermald_state != 'active':
            return
        dialog = Adw.MessageDialog(
            transient_for=self, modal=True, heading='Stop the thermal daemon?',
            body='Thermald will stop applying its temperature-based cooling and power controls until restarted.',
        )
        dialog.add_response('cancel', 'Cancel')
        dialog.add_response('stop', 'Stop Thermald')
        dialog.set_response_appearance('stop', Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')

        def respond(_dialog, response):
            if response == 'stop':
                self.run_command('thermald', 'stop')

        dialog.connect('response', respond)
        dialog.present()

    def add_user_profile_row(self, profile_id, profile):
        self.user_profiles[profile_id] = profile
        item = Adw.ActionRow(use_markup=False)
        dot = mode_dot(profile['base_mode'])
        item.add_prefix(dot)
        activate = Gtk.Button(label='Activate', valign=Gtk.Align.CENTER)
        activate.connect('clicked', lambda *_: self.activate_user_profile(profile_id))
        gear = Gtk.Button(icon_name='preferences-system-symbolic', valign=Gtk.Align.CENTER,
                          css_classes=['profile-settings'])
        gear.connect('clicked', lambda *_: self.edit_user_profile(profile_id))
        remove = Gtk.Button(icon_name='user-trash-symbolic', valign=Gtk.Align.CENTER,
                            css_classes=['flat', 'profile-settings'])
        remove.connect('clicked', lambda *_: self.remove_user_profile(profile_id))
        for button in (activate, gear, remove):
            item.add_suffix(button)
        self.profiles_group.add(item)
        self.user_profile_rows[profile_id] = item, activate, gear, remove, dot
        if profile_id == 'custom':
            item.set_visible(self.settings.get('exclude_custom') is not True)
        self.update_user_profile_row(profile_id)

    def update_user_profile_row(self, profile_id):
        profile = self.user_profiles[profile_id]
        item, activate, gear, remove, dot = self.user_profile_rows[profile_id]
        base = profile['base_mode']
        target = activation_mode(profile)
        available = target in self.profile_choices
        subtitle = MODE_LABELS[base]
        if finishes_in_preset(profile):
            subtitle += ' · Custom CPU limits'
        elif target != base:
            subtitle += ' · Uses Firmware Custom'
        elif base == 'max-power':
            subtitle += ' · Lenovo GPU power preset'
        if base in CAP_MODES and profile['cpu_cap_w']:
            subtitle += f' · {profile["cpu_cap_w"]} W CPU cap'
        if not available:
            subtitle += ' · Unavailable on this system'
        set_dot_mode(dot, base)
        item.set_title(profile['name'])
        item.set_subtitle(subtitle)
        activate.set_sensitive(available and not self.busy)
        for button, label in ((gear, f'{profile["name"]} settings'), (remove, f'Remove {profile["name"]}')):
            button.set_tooltip_text(label)
            button.update_property([Gtk.AccessibleProperty.LABEL], [label])

    def on_preset_applied(self, success, _message):
        if success:
            self.active_user_profile = None
            self.refresh()

    def activate_user_profile(self, profile_id, callback=None):
        profile = self.user_profiles[profile_id]

        def on_applied(success, _message):
            if success:
                self.active_user_profile = (profile['name'], activation_mode(profile))
                self.refresh()
            if callback:
                callback(success)

        self.run_command('profile', 'apply', json.dumps(profile), callback=on_applied)

    def remove_user_profile(self, profile_id):
        profile = self.user_profiles[profile_id]
        dialog = Adw.MessageDialog(transient_for=self, modal=True, heading='Remove profile?',
                                   body=f'Remove {profile["name"]} from your saved profiles?')
        dialog.add_response('cancel', 'Cancel')
        dialog.add_response('remove', 'Remove')
        dialog.set_response_appearance('remove', Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')

        def remove(_dialog, response):
            if response != 'remove':
                return
            try:
                self.profile_store.remove(profile_id)
            except OSError as error:
                self.toast.add_toast(Adw.Toast(title=f'Could not remove profile: {error}'))
                return
            item, *_ = self.user_profile_rows.pop(profile_id)
            self.profiles_group.remove(item)
            del self.user_profiles[profile_id]
            if self.settings.get('startup_profile') == profile_id:
                self.save_settings(startup_profile=None)
            self.update_startup_profiles()

        dialog.connect('response', remove)
        dialog.present()

    def edit_user_profile(self, profile_id=None):
        profile = self.user_profiles.get(profile_id, NEW_PROFILE)
        tuning = profile['tuning'].copy()
        controls = firmware_controls()
        has_cap = bool(package_limits())
        dialog = Adw.Window(title=f'{profile["name"]} Settings' if profile_id else 'Add Profile',
                            transient_for=self, modal=True, default_width=460,
                            resizable=False, destroy_with_parent=True)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        dialog.set_content(content)
        dialog.connect('close-request', clear_dialog_focus)
        content.append(Adw.HeaderBar())
        form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16,
                       margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        content.append(form)
        fields = Adw.PreferencesGroup()
        form.append(fields)
        name = Adw.EntryRow(title='Profile name', text=profile['name'] if profile_id else '')
        fields.add(name)

        modes = tuple(MODE_LABELS)
        selected = profile['base_mode']
        if profile_id is None and selected not in self.profile_choices:
            selected = next((mode for mode in modes if mode in self.profile_choices), selected)
        labels = [label if mode in self.profile_choices else f'{label} (unavailable)'
                  for mode, label in MODE_LABELS.items()]
        mode = Adw.ComboRow(title='Thermal mode', model=Gtk.StringList.new(labels),
                            selected=modes.index(selected))
        modes_by_label = dict(zip(labels, modes))
        mode.set_factory(mode_factory(modes_by_label))
        mode.set_list_factory(mode_factory(modes_by_label))
        fields.add(mode)

        cap_row = row('CPU cap (W)', '0 uses the system limit' if has_cap else 'Unavailable on this system')
        cap = Gtk.SpinButton.new_with_range(0, 250, 1)
        cap.set_value(profile['cpu_cap_w'])
        cap.set_numeric(True)
        cap.set_valign(Gtk.Align.CENTER)
        cap.set_sensitive(has_cap)
        cap_row.add_suffix(cap)
        cap_row.set_activatable_widget(cap)
        fields.add(cap_row)

        power_settings = Adw.ComboRow(
            title='Power settings',
            model=Gtk.StringList.new(['Lenovo preset', 'Firmware Custom', 'Custom CPU limits, then Lenovo preset']),
            selected=2 if finishes_in_preset(profile) else int(profile.get('use_custom_limits', False)),
        )
        fields.add(power_settings)
        ceiling_row = row('GPU power ceiling', 'Activate Max Power to check the current ceiling')
        fields.add(ceiling_row)
        ceiling_requested = False

        advanced = row('Advanced power and temperature', '')
        open_advanced = Gtk.Button(label='Open Settings', valign=Gtk.Align.CENTER)
        advanced.add_suffix(open_advanced)
        advanced.set_activatable_widget(open_advanced)
        fields.add(advanced)

        def show_gpu_ceiling(ceiling, active):
            if active:
                subtitle = 'Unavailable from the NVIDIA driver' if ceiling is None else f'{ceiling:g} W reported by NVIDIA'
                ceiling_row.set_subtitle(subtitle)
            return GLib.SOURCE_REMOVE

        def read_ceiling():
            try:
                active = legion_cli.current() == 'max-power'
                ceiling = read_nvidia_power_ceiling() if active else None
                active = active and legion_cli.current() == 'max-power'
            except OSError:
                active, ceiling = False, None
            GLib.idle_add(show_gpu_ceiling, ceiling, active)

        def update(*_):
            nonlocal ceiling_requested
            selected_mode = modes[mode.get_selected()]
            preset = selected_mode in ('performance', 'max-power')
            choice = power_settings.get_selected()
            native_power = selected_mode == 'max-power' and choice == 0
            cap_row.set_visible(selected_mode in CAP_MODES)
            power_settings.set_visible(preset)
            ceiling_row.set_visible(native_power)
            advanced.set_visible(selected_mode == 'custom' or (preset and choice != 0))
            if native_power and not ceiling_requested:
                ceiling_requested = True
                threading.Thread(target=read_ceiling, daemon=True).start()

            if 'custom' not in self.profile_choices:
                note = 'Firmware Custom mode is unavailable'
            else:
                if preset and choice == 2:
                    note = 'Applies CPU settings in Custom, then switches to the selected preset'
                else:
                    note = 'Applies saved limits' if tuning else 'Uses Firmware Custom defaults'
            advanced.set_subtitle(note)
            open_advanced.set_sensitive('custom' in self.profile_choices or bool(tuning))

        def set_tuning(values):
            tuning.clear()
            tuning.update(values)
            update()

        def show_advanced(button):
            dialog.set_focus(button)
            cpu_only = modes[mode.get_selected()] != 'custom' and power_settings.get_selected() == 2
            if cpu_only:
                cpu_tuning = {key: value for key, value in tuning.items() if key in CPU_FIELDS}
                cpu_controls = {key: control for key, control in controls.items() if key in CPU_FIELDS}
                self.edit_advanced(dialog, cpu_tuning, cpu_controls, lambda values: set_tuning(
                    {key: value for key, value in tuning.items() if key not in CPU_FIELDS} | values), cpu_only=True)
            else:
                self.edit_advanced(dialog, tuning, controls, set_tuning)

        open_advanced.connect('clicked', show_advanced)
        mode.connect('notify::selected', update)
        power_settings.connect('notify::selected', update)
        update()

        error_label = Gtk.Label(xalign=0, wrap=True, visible=False, css_classes=['error'])
        form.append(error_label)
        actions = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        form.append(actions)
        save = Gtk.Button(label='Save' if profile_id else 'Add Profile', css_classes=['suggested-action'])

        def commit(_button, reset=False):
            try:
                if reset:
                    self.user_profiles[profile_id] = self.profile_store.reset(profile_id)
                else:
                    cap.update()
                    values = {'name': name.get_text(), 'base_mode': modes[mode.get_selected()],
                              'cpu_cap_w': cap.get_value_as_int(), 'tuning': tuning,
                              'use_custom_limits': power_settings.get_selected() == 1,
                              'finish_in_preset': power_settings.get_selected() == 2}
                    if finishes_in_preset(values):
                        cpu_tuning = {key: value for key, value in tuning.items() if key in CPU_FIELDS}
                        if not cpu_tuning:
                            raise ValueError('Enable at least one CPU override in Open Settings.')
                        validate_tuning(cpu_tuning, controls)
                    elif tuning and activation_mode(values) == 'custom':
                        validate_tuning(tuning, controls)
                    if profile_id is None:
                        new_id, saved = self.profile_store.add(values)
                        self.add_user_profile_row(new_id, saved)
                    else:
                        self.user_profiles[profile_id] = self.profile_store.save(profile_id, values)
            except (OSError, ValueError) as error:
                error_label.set_text(str(error))
                error_label.set_visible(True)
                return
            if profile_id is not None:
                self.update_user_profile_row(profile_id)
            self.update_startup_profiles()
            dialog.close()

        if profile_id in self.profile_store.defaults:
            reset = Gtk.Button(label='Reset to Defaults')
            reset.connect('clicked', commit, True)
            actions.append(reset)
        save.connect('clicked', commit)
        actions.append(save)
        dialog.present()

    def edit_advanced(self, parent, tuning, controls, on_save, cpu_only=False):
        dialog = Adw.Window(title='Advanced Power and Temperature', transient_for=parent,
                            modal=True, default_width=570, default_height=620, destroy_with_parent=True)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        dialog.set_content(content)
        dialog.connect('close-request', clear_dialog_focus)
        content.append(Adw.HeaderBar())
        scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        content.append(scroll)
        fields = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=16,
                         margin_bottom=18, margin_start=18, margin_end=18)
        scroll.set_child(fields)
        fields.append(Gtk.Label(label='Turn on a limit to override its firmware default. '
                                      'The app writes these limits in Firmware Custom mode.',
                                wrap=True, xalign=0, css_classes=['dim-label']))
        inputs = {}
        main_fields = {'cpu_temp', 'ppt_pl1_spl', 'ppt_pl2_sppt', 'ppt_pl4_ipl', 'gpu_temp',
                       'gpu_nv_ctgp', 'gpu_nv_ppab'}
        sections = [('CPU', CPU_FIELDS)]
        if not cpu_only:
            sections.append(('GPU', GPU_FIELDS))
        for title, labels in sections:
            section = group(title)
            fields.append(section)
            for key, (label, unit) in labels.items():
                if key not in controls:
                    if key in main_fields or key in tuning:
                        section.add(row(label, 'No editable firmware range'))
                    continue
                _, minimum, maximum, step, default = controls[key]
                item = row(f'{label} ({unit})', f'Default {default} {unit} · Range {minimum}–{maximum}')
                spin = Gtk.SpinButton.new_with_range(minimum, maximum, step)
                spin.set_valign(Gtk.Align.CENTER)
                spin.set_numeric(True)
                spin.set_snap_to_ticks(True)
                spin.set_value(tuning.get(key, default))
                enabled = Gtk.Switch(active=key in tuning, valign=Gtk.Align.CENTER)
                enabled.update_property([Gtk.AccessibleProperty.LABEL], [f'Override {label}'])
                spin.update_property([Gtk.AccessibleProperty.LABEL], [f'{label} in {unit}'])
                enabled.bind_property('active', spin, 'sensitive', GObject.BindingFlags.SYNC_CREATE)
                item.add_suffix(spin)
                item.add_suffix(enabled)
                item.set_activatable_widget(enabled)
                section.add(item)
                inputs[key] = enabled, spin

        error_label = Gtk.Label(xalign=0, wrap=True, visible=False, css_classes=['error'],
                                margin_start=18, margin_end=18)
        content.append(error_label)
        actions = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_top=8,
                          margin_end=18, margin_bottom=18)
        content.append(actions)
        defaults = Gtk.Button(label='Use Firmware Defaults')
        save = Gtk.Button(label='Done', css_classes=['suggested-action'])
        actions.append(defaults)
        actions.append(save)

        def clear(*_):
            for key, (enabled, spin) in inputs.items():
                enabled.set_active(False)
                spin.set_value(controls[key][-1])

        def done(*_):
            values = {}
            for key, (enabled, spin) in inputs.items():
                if enabled.get_active():
                    spin.update()
                    values[key] = spin.get_value_as_int()
            try:
                validate_tuning(values, controls)
            except ValueError as error:
                error_label.set_text(str(error))
                error_label.set_visible(True)
                return
            on_save(values)
            dialog.close()

        defaults.connect('clicked', clear)
        save.connect('clicked', done)
        dialog.present()

    def graphics_page(self):
        box = self.page('Graphics', 'Select the graphics mode to use after restarting.')
        self.graphics_status = {}
        self.graphics_buttons = {}
        self.graphics_modes = {}
        self.graphics_pending = {}
        self.graphics_querying = False
        for backend, (title, _, _, modes) in graphics_switch.BACKENDS.items():
            section = group(title)
            unavailable = graphics_switch.unavailable(backend)
            status = row('Reported mode' if unavailable is None else 'Unavailable', unavailable or 'Reading…')
            self.graphics_status[backend] = status
            section.add(status)
            if unavailable is None:
                for mode in modes:
                    label, description = graphics_switch.MODES[mode]
                    item = row(label, description)
                    button = Gtk.Button(label='Select', valign=Gtk.Align.CENTER, sensitive=False)
                    button.connect('clicked', lambda _, b=backend, m=mode: self.confirm_graphics_mode(b, m))
                    item.add_suffix(button)
                    section.add(item)
                    self.graphics_buttons[backend, mode] = button
                if backend == 'prime':
                    section.add(row('Compute', 'Unavailable through NVIDIA PRIME'))
            box.append(section)

    def refresh_graphics(self):
        if self.graphics_querying or self.busy:
            return
        backends = [backend for backend in self.graphics_status if graphics_switch.unavailable(backend) is None]
        if not backends:
            return
        self.graphics_querying = True
        self.update_graphics_buttons()

        def worker():
            results = {}
            for backend in backends:
                try:
                    results[backend] = graphics_switch.graphics_mode(backend), None
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                    results[backend] = None, str(error)
            GLib.idle_add(self.finish_graphics_refresh, results)

        threading.Thread(target=worker, daemon=True).start()

    def finish_graphics_refresh(self, results):
        self.graphics_querying = False
        for backend, (mode, error) in results.items():
            status = self.graphics_status[backend]
            self.graphics_modes[backend] = mode
            if backend in self.graphics_pending:
                label = graphics_switch.MODES[self.graphics_pending[backend]][0]
                status.set_subtitle(f'{label} selected · Restart to apply')
            elif error:
                status.set_subtitle(error)
            else:
                status.set_subtitle(graphics_switch.MODES[mode][0])
        self.update_graphics_buttons()
        return GLib.SOURCE_REMOVE

    def update_graphics_buttons(self):
        for (backend, mode), button in self.graphics_buttons.items():
            current = self.graphics_modes.get(backend)
            selected = self.graphics_pending.get(backend, current)
            button.set_sensitive(not self.busy and not self.graphics_querying
                                 and current is not None and mode != selected)

    def confirm_graphics_mode(self, backend, mode):
        label = graphics_switch.MODES[mode][0]
        body = 'The graphics mode takes effect after you restart.'
        if mode in ('integrated', 'compute'):
            body += ' Displays connected to the NVIDIA GPU may become unavailable.'
        dialog = Adw.MessageDialog(transient_for=self, modal=True, heading=f'Select {label}?', body=body)
        dialog.add_response('cancel', 'Cancel')
        dialog.add_response('select', 'Select Mode')
        dialog.set_response_appearance('select', Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')

        def on_applied(success, message):
            status = self.graphics_status[backend]
            if success:
                self.graphics_pending[backend] = mode
                status.set_subtitle(f'{label} selected · Restart to apply')
            else:
                self.graphics_pending.pop(backend, None)
                if message == 'Unsupported hardware command.':
                    message = 'Run install-desktop.sh again to update the hardware helper.'
                status.set_subtitle(message)
            self.update_graphics_buttons()

        def on_response(_dialog, response):
            if response == 'select':
                self.run_command('graphics', backend, mode, callback=on_applied)

        dialog.connect('response', on_response)
        dialog.present()

    def settings_page(self):
        box = self.page('Settings', 'Choose what Legion Control does when it opens and which profiles it shows.')
        startup = group('Startup')
        page = Adw.ComboRow(title='Open on launch', model=Gtk.StringList.new(list(PAGES)),
                            selected=tuple(PAGES).index(self.startup_page_name()))
        page.connect('notify::selected', self.change_startup_page)
        startup.add(page)
        apply_profile = Adw.SwitchRow(title='Apply profile on launch',
                                     active=self.settings.get('startup_profile_enabled') is True)
        apply_profile.connect('notify::active', self.change_startup_profile_enabled)
        startup.add(apply_profile)
        self.startup_profile_row = Adw.ComboRow(title='Startup profile', use_markup=False)
        apply_profile.bind_property('active', self.startup_profile_row, 'sensitive', GObject.BindingFlags.SYNC_CREATE)
        self.startup_profile_handler = self.startup_profile_row.connect(
            'notify::selected', self.change_startup_profile)
        startup.add(self.startup_profile_row)
        self.update_startup_profiles()
        box.append(startup)

        profiles = group('Profiles')
        toggle = Adw.SwitchRow(title='Exclude Custom profile',
                              subtitle='Hide Custom from the profile list',
                              active=self.settings.get('exclude_custom') is True)
        toggle.connect('notify::active', self.change_exclude_custom)
        profiles.add(toggle)
        box.append(profiles)

    def change_startup_page(self, combo, *_):
        pages = tuple(PAGES)
        index = combo.get_selected()
        if index < len(pages) and pages[index] != self.startup_page_name():
            if not self.save_settings(startup_page=pages[index]):
                combo.set_selected(pages.index(self.startup_page_name()))

    def change_startup_profile_enabled(self, toggle, *_):
        enabled = toggle.get_active()
        previous = self.settings.get('startup_profile_enabled') is True
        if enabled != previous and not self.save_settings(startup_profile_enabled=enabled):
            toggle.set_active(previous)

    def update_startup_profiles(self):
        self.startup_profile_ids = (None, *self.user_profiles)
        selected = self.settings.get('startup_profile')
        index = self.startup_profile_ids.index(selected) if selected in self.startup_profile_ids else 0
        labels = ['Choose a profile']
        for profile in self.user_profiles.values():
            mode = profile['base_mode']
            label = f'{profile["name"]} · {MODE_LABELS[mode]}'
            target = activation_mode(profile)
            if target != mode:
                label += ' · Uses Firmware Custom'
            if target not in self.profile_choices:
                label += ' (unavailable)'
            labels.append(label)
        combo = self.startup_profile_row
        with combo.handler_block(self.startup_profile_handler):
            combo.set_model(Gtk.StringList.new(labels))
            combo.set_selected(index)

    def change_startup_profile(self, combo, *_):
        index = combo.get_selected()
        if index < len(self.startup_profile_ids):
            selected = self.startup_profile_ids[index]
            if not self.save_settings(startup_profile=selected):
                self.update_startup_profiles()

    def save_settings(self, **changes):
        updated = self.settings | changes
        try:
            SETTINGS.parent.mkdir(parents=True, exist_ok=True)
            write_json(SETTINGS, updated)
        except OSError as error:
            self.toast.add_toast(Adw.Toast(title=f'Could not save settings: {error}'))
            return False
        self.settings = updated
        return True

    def change_exclude_custom(self, toggle, *_):
        selected = toggle.get_active()
        previous = self.settings.get('exclude_custom') is True
        if selected == previous:
            return
        if not self.save_settings(exclude_custom=selected):
            toggle.set_active(previous)
            return
        if 'custom' in self.user_profile_rows:
            self.user_profile_rows['custom'][0].set_visible(not selected)

    def rgb_page(self):
        box = self.page('RGB', 'Switch between the lighting presets saved in your keyboard.')
        status = group('Keyboard')
        self.rgb_status = row('Active preset', 'Not read yet')
        self.rgb_status.add_suffix(self.action_button('Read', lambda *_: self.run_command('keyboard', 'get')))
        gear = Gtk.Button(icon_name='emblem-system-symbolic', tooltip_text='Edit active lighting preset',
                          valign=Gtk.Align.CENTER)
        gear.connect('clicked', lambda *_: self.run_command('keyboard', 'inspect', callback=self.open_rgb_editor))
        self.buttons.append(gear)
        self.rgb_status.add_suffix(gear)
        status.add(self.rgb_status)
        box.append(status)
        presets = group('Saved lighting', 'The same six slots cycled with Fn + Space. Your saved effects stay intact.')
        for number in range(1, 7):
            item = Adw.ActionRow(title=f'Preset {number}')
            item.add_suffix(self.action_button('Apply', lambda _, n=number: self.run_command('keyboard', 'set', str(n))))
            presets.add(item)
        box.append(presets)

    def refresh(self):
        self.update_stats()
        try:
            mode = legion_cli.current()
            value = MODE_LABELS.get(mode, mode)
            if self.active_user_profile and self.active_user_profile[1] != mode:
                self.active_user_profile = None
        except OSError as error:
            mode, value = None, str(error)
        set_dot_mode(self.info_profile_dot, mode)
        set_dot_mode(self.profile_status_dot, mode)
        self.info_profile.set_subtitle(value)
        active = self.active_user_profile
        self.profile_status.set_subtitle(f'{active[0]} · {value}' if active else value)

    def open_rgb_editor(self, success, message):
        if not success:
            return
        try:
            from rgb_editor import Editor
            data = json.loads(message)
            self.rgb_status.set_subtitle(f"Keyboard preset: {data['slot']}")
            self.info_rgb.set_subtitle(f"Keyboard preset: {data['slot']}")
            self.rgb_editor = Editor(self, data, SETTINGS.parent)
            self.rgb_editor.present()
        except (ValueError, KeyError, TypeError) as error:
            self.toast.add_toast(Adw.Toast(title=f'Could not open editor: {error}'))

    def run_command(self, *args, callback=None):
        if self.busy:
            if callback:
                callback(False, 'Another command is running. Try again when it finishes.')
            return
        self.busy = True
        self.update_graphics_buttons()
        self.update_thermald_button()
        for button in self.buttons:
            button.set_sensitive(False)
        for profile_id in self.user_profile_rows:
            self.update_user_profile_row(profile_id)
        self.toast.add_toast(Adw.Toast(title='Applying… Authentication may be requested.'))
        hardware_session = self.get_application().hardware_session

        def worker():
            try:
                command = ['/usr/bin/python3', str(ROOT / 'legion_cli.py'), *args]
                result = subprocess.run(command, capture_output=True, text=True, timeout=15)
                if result.returncode and 'Permission denied' in result.stderr:
                    success, message = hardware_session.run(args)
                else:
                    success = result.returncode == 0
                    message = (result.stdout if success else result.stderr).strip()
                GLib.idle_add(self.finished, args, success, message or 'Hardware command failed.', callback)
            except Exception as error:
                GLib.idle_add(self.finished, args, False, str(error), callback)
        threading.Thread(target=worker, daemon=True).start()

    def finished(self, args, success, message, callback=None):
        self.busy = False
        self.update_graphics_buttons()
        self.update_thermald_button()
        if args[0] == 'thermald' or self.stack.get_visible_child_name() == 'Profile':
            self.refresh_thermald()
        for button in self.buttons:
            button.set_sensitive(True)
        for profile_id in self.user_profile_rows:
            self.update_user_profile_row(profile_id)
        self.refresh()
        if success and args[0] == 'keyboard' and args[1] != 'inspect':
            self.rgb_status.set_subtitle(message)
            self.info_rgb.set_subtitle(message)
        if not (success and (args[1] == 'inspect' or args[0] == 'power')):
            self.toast.add_toast(Adw.Toast(title=message[:240], timeout=6))
        if callback:
            callback(success, message)
        if args[0] != 'graphics' and self.stack.get_visible_child_name() == 'Graphics' and not self.graphics_modes:
            self.refresh_graphics()
        return GLib.SOURCE_REMOVE


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.hardware_session = HardwareSession()

    def do_startup(self):
        Adw.Application.do_startup(self)
        display = Gdk.Display.get_default()
        Gtk.IconTheme.get_for_display(display).add_search_path(str(ROOT))
        Gtk.Window.set_default_icon_name(APP_ID)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        css = Gtk.CssProvider()
        css.load_from_data(b"""
            .legion-sidebar { background: #303030; }
            .legion-main { background: #292929; }
            .legion-nav { background: transparent; box-shadow: none;
                          border: none; border-radius: 6px; font-weight: normal; }
            .legion-nav:hover { background: #393939; }
            .legion-nav:checked { background: #454545; color: #ffffff; }
            .legion-main .boxed-list { background: #3b3b3b; border-radius: 12px; }
            .mode-dot { min-width: 9px; min-height: 9px; border-radius: 50%; }
            .mode-low-power { background-color: #60a5fa; }
            .mode-balanced { background-color: #f5f5f5; }
            .mode-performance { background-color: #f87171; }
            .mode-max-power, .mode-custom { background-color: #c084fc; }
            button.profile-settings { min-width: 34px; min-height: 34px; padding: 0; }
        """)
        Gtk.StyleContext.add_provider_for_display(
            display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


    def do_activate(self):
        window = self.get_active_window()
        if window is None:
            window = Window(self)
        window.present()


if __name__ == '__main__':
    if Gdk.Display.get_default() is None:
        raise SystemExit('Legion Control could not connect to a graphical display.')
    raise SystemExit(App().run())
