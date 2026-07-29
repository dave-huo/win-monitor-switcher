# Monitor Switcher

A lightweight Windows system tray app to instantly switch monitor resolution, refresh rate, and DPI scale — no more digging through Settings → Display → Resolution / Scale.

## Features

- **Left-click** tray icon → quick switcher: last 3 used configurations + saved profiles
- **Right-click** tray icon → full menu
- **Resolution** — all preferred modes (≥ 1280px wide) per display
- **DPI Scale** — 100% to 200%+ per display
- **Display mode** — Single (internal/external), Duplicate, Extend, via `DisplaySwitch.exe`
- **3 saved profiles** — each captures display mode + resolution + refresh rate + DPI scale per monitor
- **Last 3 used** — automatically tracks the last 3 unique mode+resolution combinations for quick re-apply
- **15-second countdown revert** — every change gives you a chance to roll back; auto-reverts if you don't confirm
- **Detects external changes** — if you change settings via Windows Settings, the app picks it up when you next open the menu
- **Live tooltip** — hover the tray icon to see current resolution/scale
- **Optional debug logging** — off by default; enable under More... (takes effect on next launch)
- **No admin rights required**
- **No install required** — single `.exe`

## Menu Layout

### Left-click (quick switcher)
```
  Display 1: 2560×1440  59Hz  ·  125%
  Mode: Single monitor (external)
─────────────────────────────
  Last used
    Mode: Single monitor (external)  |  D1 2560×1440 @59Hz
    Mode: 2 displays (extend)  |  D1 2560×1440 @59Hz  |  D2 1920×1200 @60Hz
─────────────────────────────
✓ Profile 1:  Mode: 2 displays (extend)  |  DISPLAY1 | 2560×1440 @59Hz | 125%  |  …
  Profile 2:  (empty)
```

### Right-click (full menu)
```
  Display 1: 2560×1440  59Hz  ·  125%    ← current settings (read-only)
  Mode: Single monitor (external)
─────────────────────────────
✓ Profile 1:  Mode: extend  |  DISPLAY1 | 2560×1440 @59Hz | 125%  |  …
  Profile 2  (empty)
  Profile 3  (empty)
─────────────────────────────
  💾 Unsaved changes — save a profile below   (shown after any change)
Save to Profile 💾  ▶  Save as Profile 1 / 2 / 3
─────────────────────────────
Resolution        ▶  ✓ 2560×1440  59 Hz …
Scale             ▶  ✓ 125% …
─────────────────────────────
System - Display  (opens Windows Display settings)
System - Display Mode ▶  Identify / Show only on Internal [Built-in] / Duplicate / Extend / Show only on External [Dell]
─────────────────────────────
More...           ▶  Version 0.21
                     Debug Logging  (checkbox — restart required)
                     (restart required)
                     ─────────────
                     Clear Saved Profiles...
Quit
```
*(On multi-monitor setups, Resolution and Scale entries show "— Display 1", "— Display 2", etc.)*

## Revert Dialog

After every resolution, scale, profile, or display-mode change a dialog appears:

```
┌─────────────────────────────────────┐
│   Keep these display settings?      │
│   Reverting automatically in 15 s…  │
│                                     │
│  [ ✓ Keep Settings ]  [ ↩ Revert ]  │
└─────────────────────────────────────┘
```

Click **Keep Settings** (or press **Enter**) to confirm, **Revert** (or press **Escape**) to undo.  
The dialog actively steals focus so the first click lands immediately.

## Profiles

Profiles are stored in `%APPDATA%\MonitorSwitcher\profiles.json`. Each profile captures **display mode + monitor identity + resolution + refresh rate + DPI scale** for every active display at save time.

When applying a profile the app:
1. Switches display topology first (single/extend/duplicate) if it differs from the current mode.
2. Waits briefly for Windows to settle the new topology.
3. Applies per-monitor resolution and scale to matched monitors.
4. Shows the 15-second revert dialog; reverts topology + settings if not confirmed.

Profile matching uses monitor identity (DisplayConfig source adapter/id) with fallback to GDI device name. The active checkmark only appears when both mode and per-monitor settings match current state.

To save: right-click → **Save to Profile 💾** → pick a slot.  
To apply: left-click or right-click → pick a profile.

## Last Used

The app automatically records the last 3 unique display configurations (mode + resolutions) you confirmed. These appear at the top of the left-click menu for instant re-apply — no manual saving required. History is stored in `profiles.json` alongside saved profiles.

## Requirements

| Requirement | Details |
|---|---|
| OS | Windows 10 or Windows 11 |
| Python | 3.9+ (only needed to build from source) |
| Admin rights | Not required |
| Dependencies | `pystray`, `pillow` |

## Running from Source

```bash
# 1. Clone / download the project
cd "win-monitor-switcher"

# 2. Install dependencies
pip install pystray pillow

# 3. Run
python monitor_switcher.py
```

## Building a Standalone Executable

```bash
pip install pyinstaller

python -m PyInstaller --onefile --windowed --name MonitorSwitcher monitor_switcher.py
```

**Note:** close `MonitorSwitcher.exe` before building. If it is running, Windows may lock `dist\MonitorSwitcher.exe` and PyInstaller can fail with `PermissionError: [WinError 5] Access is denied`.

Output: `dist\MonitorSwitcher.exe` (~16 MB, no Python install needed on target machine).

## Auto-start with Windows

1. Press **Win + R**, type `shell:startup`, press Enter
2. Drop a shortcut to `MonitorSwitcher.exe` into that folder

Note:
- This starts the app automatically each time you sign in to Windows (boot/login).

## Project Structure

```
win-monitor-switcher\
├── monitor_switcher.py   # main application
├── MonitorSwitcher.spec  # PyInstaller spec (auto-generated)
├── build\                # PyInstaller build cache
├── dist\
│   └── MonitorSwitcher.exe   # distributable binary
└── README.md
```

## Contributor Notes

For implementation details, Windows API caveats, and release validation checklists, see [SKILLS.md](SKILLS.md).

## Debug Logging

Debug logging is **off by default**. When disabled, no log files are created.

To enable: right-click → **More...** → **Debug Logging** (checkbox). A restart is required for the change to take effect.

When enabled, two files are written to `%APPDATA%\MonitorSwitcher\`:

| File | Contents |
|---|---|
| `monitor_switcher.log` | Startup info, action traces, heartbeat, tray events, exceptions |
| `monitor_switcher_fault.log` | Low-level Windows fault dumps (access violations, hard crashes) |

Both files are reset on each launch. The main log rotates at 1 MB (3 backups kept).

## Uninstalling / Removing App Data

### From within the app
Right-click the tray icon → **More...** → **Clear Saved Profiles...** → confirm **Delete**. This deletes `%APPDATA%\MonitorSwitcher\profiles.json` and resets all 3 profile slots to empty.

### Full manual removal
1. Delete `MonitorSwitcher.exe` (wherever you placed it)
2. Remove the startup shortcut if you added one: open `shell:startup` and delete it
3. Delete the data folder:
   ```
   %APPDATA%\MonitorSwitcher\
   ```
   (Paste that path into Explorer's address bar, or run `rd /s /q "%APPDATA%\MonitorSwitcher"` in a command prompt)

That's everything — no registry entries, no services, nothing else is written to disk.


