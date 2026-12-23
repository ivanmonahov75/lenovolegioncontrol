#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
helper_dir=/usr/local/lib/legion-control
mode=${1:-}

case "$mode" in
    ''|--app-only|--launcher-only|--helper-only) ;;
    -h|--help)
        printf '%s\n' 'Usage: ./install-desktop.sh [--app-only | --launcher-only]'
        exit 0
        ;;
    *)
        printf '%s\n' "Unknown option: $mode" >&2
        exit 2
        ;;
esac

if [ "$mode" = "--helper-only" ]; then
    if [ "$(/usr/bin/id -u)" != 0 ]; then
        printf '%s\n' 'The hardware helper must be installed as root.' >&2
        exit 1
    fi
    missing=''
    for package in python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 pkexec; do
        if [ "$(/usr/bin/dpkg-query -W -f='${Status}' "$package" 2>/dev/null || true)" != 'install ok installed' ]; then
            missing="$missing $package"
        fi
    done
    if [ -n "$missing" ]; then
        /usr/bin/apt-get update
        # The list contains only the fixed package names above.
        # shellcheck disable=SC2086
        /usr/bin/apt-get install -y $missing
    fi
    /usr/bin/install -d -m 0755 "$helper_dir"
    /usr/bin/install -m 0644 "$project_dir/legion_cli.py" "$project_dir/power_settings.py" \
        "$project_dir/user_profiles.py" "$project_dir/spectrum.py" "$project_dir/graphics_switch.py" "$helper_dir/"
    /usr/bin/install -m 0755 "$project_dir/privileged_helper.py" "$helper_dir/"
    exit 0
fi

if [ "$(/usr/bin/id -u)" = 0 ]; then
    printf '%s\n' 'Run the installer as your desktop user.' >&2
    exit 1
fi

if [ -z "$mode" ]; then
    sudo -- "$project_dir/install-desktop.sh" --helper-only
fi

/usr/bin/python3 - "$project_dir" "$mode" <<'PY'
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

project = Path(sys.argv[1])
launcher_only = sys.argv[2] == '--launcher-only'
app_id = 'io.github.local.LegionControl'
data_dir = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share')
installed = data_dir / 'legion-control'
applications = data_dir / 'applications'
theme = data_dir / 'icons/hicolor'
icons = theme / 'scalable/apps'

if not launcher_only:
    installed.mkdir(parents=True, exist_ok=True)
    if project != installed.resolve():
        for filename in (
            'app.py', 'legion_cli.py', 'power_settings.py', 'user_profiles.py',
            'spectrum.py', 'graphics_switch.py', 'hardware_session.py', 'temperatures.py', 'telemetry.py',
            'rgb_editor.py', 'keyboard_layout.json', f'{app_id}.svg', 'THIRD_PARTY_LICENSES.txt',
        ):
            shutil.copy2(project / filename, installed / filename)
        shutil.copytree(project / 'profiles', installed / 'profiles', dirs_exist_ok=True)

source = installed / 'app.py'
if not source.is_file():
    source = project / 'app.py'
applications.mkdir(parents=True, exist_ok=True)
icons.mkdir(parents=True, exist_ok=True)
icon = icons / f'{app_id}.svg'
icon_source = project / f'{app_id}.svg'
shutil.copyfile(icon_source, icon)
if launcher_only and source.parent == installed and project != installed.resolve():
    shutil.copyfile(icon_source, installed / icon.name)
# A new filename keeps the desktop shell from reusing old artwork.
icon_data = icon_source.read_bytes()
revision = hashlib.sha256(icon_data).hexdigest()[:12]
launcher_icon = icons / f'{app_id}-{revision}.svg'
launcher_icon.write_bytes(icon_data)
icon_path = str(launcher_icon.resolve()).replace('\\', '\\\\')
cache_tool = shutil.which('gtk4-update-icon-cache') or shutil.which('gtk-update-icon-cache')
if cache_tool:
    subprocess.run([cache_tool, '-f', '-t', '-q', str(theme)], check=False)
exec_path = str(source).replace('%', '%%')
exec_path = ''.join('\\' + char if char in '\\"$`' else char for char in exec_path)
exec_path = exec_path.replace('\\', '\\\\')
launcher = applications / f'{app_id}.desktop'
desktop_entry = f'''[Desktop Entry]
Type=Application
Name=Legion Control
Comment=Manage Lenovo Legion thermal profiles, graphics, and keyboard lighting
Exec=/usr/bin/python3 "{exec_path}"
Icon={icon_path}
Terminal=false
Categories=Settings;HardwareSettings;
'''
with NamedTemporaryFile(mode='w', encoding='utf-8', dir=applications, delete=False) as file:
    temporary = Path(file.name)
    try:
        file.write(desktop_entry)
        file.close()
        temporary.replace(launcher)
    finally:
        temporary.unlink(missing_ok=True)
print(f'Installed Applications launcher at {launcher}')
PY
