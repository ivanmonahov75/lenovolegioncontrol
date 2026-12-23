# Legion Control

## Desktop app

```sh
cd /home/ivanm/own_projects/legion-control
python3 app.py
```

Native GTK4/libadwaita interface with Info, Profile, Graphics, and RGB pages.
Install the Applications launcher and the hardware helper from a desktop terminal:

```sh
./install-desktop.sh
```

The full installer for Pop!_OS and Ubuntu installs missing GTK and PolicyKit
packages and the root-owned hardware helper in a single sudo invocation. It
copies the desktop app into your user data directory and creates the Applications
entry and icon. Launch **Legion Control** from Applications as your normal user. PolicyKit asks for
authentication the first time a hardware action needs elevated access in each
app session. The app reuses that helper until the app exits. The helper accepts
only the app's hardware commands and exits when its input pipe closes. Re-run
the installer after changing the hardware backend.

The app requires Python GObject bindings, GTK4, libadwaita and PolicyKit.
Use `./install-desktop.sh --app-only` to update the app with the existing
hardware helper, or `./install-desktop.sh --launcher-only` to update just the menu
entry and icon.

Info shows device details and power profile; the keyboard status updates after
Read or Apply. Profile activates advertised kernel presets. RGB switches the
six existing saved slots and offers static per-key editing. Profile readback confirms kernel selection; verify physical behavior on
your machine. Failed commands appear as notifications in the app.

### Live stats

**Info → Live stats** shows CPU, GPU and SSD temperatures, CPU and GPU
watts, clocks and utilization, the GPU power ceiling, and VRAM use where
available. Stats refresh about every two seconds while Info is open. The
CPU clock is averaged across the readable logical CPUs. The GPU core clock
is averaged over the five most recent samples.

Select **Start Monitoring** beside CPU package power to sample Linux RAPL
energy counters. On systems with restricted counters, readings use the app’s
authenticated helper. **Stop Monitoring** ends CPU power sampling.

### Keyboard painter

The active keyboard preset is read automatically at startup (authentication may
be required). On RGB, use the gear beside Active preset to open its editor.
Select keys or front-strip zones, choose a color, click Paint selected, then Save
changes. The ANSI layout includes a horizontal main Enter and a full numpad.
Only zones reported by the controller are enabled; strip zone count comes from
the hardware, not an assumed count of eight. Other reported LEDs appear separately.

Untouched zoned effects are retained. Global animated effects that cannot be split
are refused with an explanation. Edits are static colors; this is not an animation
designer. Original preset snapshots are backed up under
`~/.config/legion-control/rgb-backups/` (or `$XDG_CONFIG_HOME`). Saving checks that
the active slot and its original content have not changed, then verifies readback.
New matrix discovery and per-key writes still need validation on the actual laptop;
GUI tests use simulated zone data. Preset switching was previously user-verified.

Keyboard layout/protocol reference: VitaminDB/linux-legion. Its MIT notice is
included in THIRD_PARTY_LICENSES.txt.

A convenient Legion control app, starting with a dependency-free Python CLI.
Scope: preset switching, custom-mode settings, and keyboard lighting.
Profiles can apply the thermal controls exposed by the running kernel.

## Graphics

The **Graphics** page uses System76 Power on Pop!_OS for Integrated, Hybrid,
Compute, and Discrete (NVIDIA) modes. **Regular Linux** uses NVIDIA PRIME where
`prime-select` is installed without System76 Power. PRIME offers Intel,
on-demand, and NVIDIA modes.

Select a mode, confirm, and wait for the completion message. Restart manually to
apply the change. External displays connected directly to NVIDIA may become
unavailable in Integrated or Compute mode. Re-run `./install-desktop.sh` if an
earlier hardware helper is already installed.

## Keyboard lighting presets

```sh
sudo python3 legion_cli.py keyboard get
python3 legion_cli.py keyboard list
sudo python3 legion_cli.py keyboard set 2
```

Selects one of six existing saved Spectrum lighting slots (1–6), without
rewriting their effects. Slots have no assumed effect names. The backend targets
USB 048d:c988, validates the HID report size and compatibility response, and
checks preset readback. Hardware testing is still required on this Gen 8.
Close other RGB tools before testing. Access to `/dev/hidraw*` is required;
restricted execution environments may hide these device nodes.

Protocol reference: https://github.com/VitaminDB/linux-legion/tree/main/src/spectrum

## Profiles

Use **Add Profile** in the Profile tab to create a named profile. Each row has a
gear to edit its thermal mode and a trash button to remove it. The four starter
profiles can also be edited or removed. Their defaults live in `profiles/`;
changes are saved in `$XDG_CONFIG_HOME/legion-control/profiles/` (usually
`~/.config/legion-control/profiles/`). **Save** and **Reset to Defaults** update
the saved profile. **Activate** applies it to the laptop.

The **Thermal daemon** row on the Profile page shows the current state of
Intel thermald and provides manual **Start** and **Stop** controls. These
affect the running service. The boot configuration is preserved.

In **Settings → Startup**, **Open on launch** chooses the initial page, which
defaults to Info. Turn on **Apply profile on launch** and choose a saved profile
to activate it whenever Legion Control opens. Authentication may be requested.
Turning off the switch keeps the selected profile for next time.

- **Quiet and Balanced** offer a CPU package power cap. Enter 0 to use the
  system limits. A cap lowers applicable sustained and short-term Linux
  power limits while respecting any tighter cap already in effect. Switching
  profiles through the app or CLI releases any cap this app set, provided
  another tool has not superseded it.
- In a **Max Power** user profile, choose **Lenovo Max Power preset** to
  keep Lenovo’s native GPU power behavior. When Max Power is active, the
  settings dialog shows the GPU ceiling if NVIDIA reports it. The value can
  vary with mode, workload, and available power. Select **Firmware Custom**
  to apply custom limits, and switch back to the Lenovo preset to keep that
  tuning saved for later. The **Firmware Custom** thermal mode also opens
  the editor directly.
- **Custom CPU limits, then Lenovo preset** applies the selected CPU
  settings in Firmware Custom and switches to Performance or Max Power.
  The GPU uses the selected Lenovo preset. For Firmware Custom and this
  sequence, explicit PL1/PL2 overrides are synchronized to Intel MMIO RAPL
  where available and read back. Switching away through the app releases
  the live overrides it wrote, provided another tool has not replaced them.
- When activating a tuned profile, editable fields without overrides use
  the Firmware Custom defaults. GPU TGP and Dynamic Boost may be visible
  without an editable range. NVIDIA's driver also controls whether Dynamic
  Boost operates at runtime.

```sh
cd /home/ivanm/own_projects/legion-control
python3 legion_cli.py profile
python3 legion_cli.py profile list
sudo python3 legion_cli.py profile set quiet
sudo python3 legion_cli.py profile set balanced
sudo python3 legion_cli.py profile set performance
sudo python3 legion_cli.py profile set custom
```

Reading needs no sudo. Switching uses the Lenovo Gamezone profile device where
available, falling back to the legacy kernel interface on other systems. The CLI
reads back the active mode. `quiet` aliases `low-power`; the CLI also accepts
the other modes advertised by the running kernel. The CLI's `profile set custom`
selects the existing firmware preset. The desktop app applies saved limits
through `profile apply`.

Every successful profile switch through the app or CLI also restarts
`nvidia-powerd` (NVIDIA Dynamic Boost) when that service is running, or starts it
again when it has failed, so it re-reads the power source and the new profile.
Without the daemon the GPU stays at its lowest power limit. A stopped, disabled,
masked or uninstalled daemon is left alone. systemd's start limit is cleared
first, because it otherwise blocks the daemon after a few switches. A failed
restart is reported without undoing the switch.

Python 3.9+; no additional packages for the CLI.
