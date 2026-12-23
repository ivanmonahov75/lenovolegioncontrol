"""ANSI keyboard painter. Physical layout adapted from VitaminDB/linux-legion (MIT).
See THIRD_PARTY_LICENSES.txt. Only controller-reported zone IDs are enabled.
"""
import json
from datetime import datetime
from pathlib import Path
import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gtk, Adw, Gdk


class Editor(Adw.Window):
    def __init__(self, parent, data, settings_dir):
        super().__init__(title=f"Edit keyboard preset {data['slot']}", transient_for=parent,
                         modal=True, default_width=1120, default_height=650)
        self.parent = parent
        self.data = data
        self.edits = {}
        self.keys = {}
        self.selected = set()
        self.settings_dir = settings_dir
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(outer)
        header = Adw.HeaderBar()
        self.save = Gtk.Button(label='Save changes', css_classes=['suggested-action'])
        self.save.set_sensitive(False)
        self.save.connect('clicked', self.apply)
        header.pack_end(self.save)
        outer.append(header)
        scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.AUTOMATIC)
        outer.append(scroll)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                          margin_top=20, margin_bottom=20, margin_start=20, margin_end=20)
        scroll.set_child(content)
        self.status = Gtk.Label(label='Select keys or strip zones, then choose a color. Changes apply when saved.', wrap=True, xalign=0)
        content.append(self.status)
        tools = Gtk.Box(spacing=12)
        self.color = Gtk.ColorButton(title='Choose key color', use_alpha=False)
        initial = Gdk.RGBA()
        initial.parse('#3584e4')
        self.color.set_rgba(initial)
        tools.append(self.color)
        paint = Gtk.Button(label='Paint selected')
        paint.connect('clicked', self.paint)
        tools.append(paint)
        all_keys = Gtk.Button(label='Select all')
        all_keys.connect('clicked', lambda *_: self.select_all(True))
        tools.append(all_keys)
        clear = Gtk.Button(label='Clear selection')
        clear.connect('clicked', lambda *_: self.select_all(False))
        tools.append(clear)
        content.append(tools)
        keyboard = Gtk.Fixed(width_request=1055, height_request=365)
        content.append(keyboard)
        known = set(data['zones'])
        layout = json.loads((Path(__file__).parent / 'keyboard_layout.json').read_text())
        shown = set()
        for code, label, x, y, width, height in layout:
            button = self.key(code, label or 'Space', known)
            button.set_size_request(int(width*53)-4, int(height*48)-4)
            keyboard.put(button, x*53, y*48)
            shown.add(code)
        content.append(Gtk.Label(label='Front RGB strip', xalign=0, css_classes=['heading']))
        strip = Gtk.Box(spacing=4, homogeneous=True)
        content.append(strip)
        # C9xx lightbar IDs. Query presence rather than inventing eight zones.
        front = [code for code in data['zones'] if 0x1f5 <= code <= 0x1fe]
        for index, code in enumerate(front, 1):
            strip.append(self.key(code, str(index), known))
            shown.add(code)
        if not front:
            strip.append(Gtk.Label(label='No recognized front-strip zones reported by this controller.'))
        other = [code for code in data['zones'] if code not in shown]
        if other:
            content.append(Gtk.Label(label='Other reported zones', xalign=0, css_classes=['heading']))
            extra = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE)
            for code in other:
                extra.append(self.key(code, f'0x{code:03X}', known))
            content.append(extra)
        content.append(Gtk.Label(label='Existing effects are retained on untouched zones. Animated colors are not shown as a static preview.',
                                 wrap=True, xalign=0, css_classes=['dim-label']))

    def key(self, code, label, known):
        button = Gtk.ToggleButton(label=label, tooltip_text=f'{label} · zone 0x{code:03X}')
        button.set_sensitive(code in known)
        if code in known:
            self.keys[code] = button
            button.connect('toggled', self.toggle, code)
            color = self.data['colors'].get(str(code))
            if color:
                self.style(button, color)
        return button

    def style(self, button, color):
        provider = Gtk.CssProvider()
        provider.load_from_data(f'button {{ border-bottom: 4px solid {color}; }}'.encode())
        button.get_style_context().add_provider(provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        # Keep only one local provider per button.
        old = getattr(button, '_color_provider', None)
        if old:
            button.get_style_context().remove_provider(old)
        button._color_provider = provider

    def toggle(self, button, code):
        if button.get_active():
            self.selected.add(code)
        else:
            self.selected.discard(code)

    def select_all(self, selected):
        for button in self.keys.values():
            button.set_active(selected)

    def paint(self, *_):
        if not self.selected:
            self.status.set_label('Select at least one key or strip zone.')
            return
        rgba = self.color.get_rgba()
        color = '#%02x%02x%02x' % tuple(round(v*255) for v in (rgba.red, rgba.green, rgba.blue))
        for code in self.selected:
            self.edits[str(code)] = color
            self.style(self.keys[code], color)
        self.save.set_sensitive(True)
        self.status.set_label(f'{len(self.edits)} zones edited. Save changes to apply to the keyboard.')

    def apply(self, *_):
        try:
            backup_dir = self.settings_dir / 'rgb-backups'
            backup_dir.mkdir(parents=True, exist_ok=True)
            path = backup_dir / f"preset-{self.data['slot']}-{datetime.now():%Y%m%d-%H%M%S-%f}.json"
            path.write_text(json.dumps(self.data, indent=2))
        except OSError as error:
            self.status.set_label(f'Could not back up original preset: {error}')
            return
        payload = json.dumps(dict(slot=self.data['slot'], original=self.data['original'], edits=self.edits))
        self.save.set_sensitive(False)
        self.parent.run_command('keyboard', 'paint', payload, callback=self.saved)

    def saved(self, success, message):
        if success:
            self.close()
        else:
            self.save.set_sensitive(True)
            self.status.set_label(message)
