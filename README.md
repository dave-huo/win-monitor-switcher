# Monitor Switcher

A lightweight Windows system tray app to instantly switch monitor resolution, refresh rate, and DPI scale — no more digging through Settings → Display → Resolution / Scale.

## Features

- **Left-click** tray icon → quick profile switcher (saved profiles only)
- **Right-click** tray icon → full menu
- **Resolution** — all preferred modes (≥ 1280px wide) per display
- **DPI Scale** — 100% to 200%+ per display
- **3 saved profiles** — monitor-aware snapshots (`monitor | resolution | zoom`) so settings apply to matching connected monitors
- **15-second countdown revert** — every change gives you a chance to roll back; auto-reverts if you don't confirm (safe against incompatible resolutions)
- **Detects external changes** — if you change settings via Windows Settings, the app picks it up when you next open the menu and marks settings as unsaved
- **Live tooltip** — hover the tray icon to see current resolution/scale
- **No admin rights required**
- **No install required** — single `.exe`

## Menu Layout

### Left-click (quick profiles)
```
  1920×1080  60Hz  ·  125%
─────────────────────────────
✓ Profile 1:  1920×1080 @60Hz · 125%
  Profile 2:  2560×1440 @60Hz · 100%
  (Profile 3 hidden if empty)
```

### Right-click (full menu)
```
  1920×1080  60Hz  ·  125%          ← current settings (read-only)
─────────────────────────────
✓ Profile 1:  1920×1080 @60Hz · 125%
  Profile 2:  2560×1440 @60Hz · 100%
  Profile 3  (empty)
─────────────────────────────
  💾 Unsaved changes — save a profile below   (shown after any change)
Save to Profile 💾  ▶  Save as Profile 1 / 2 / 3
─────────────────────────────
Resolution        ▶  ✓ 1920×1080  60 Hz …
Scale             ▶  ✓ 125% …
─────────────────────────────
System - Display  (opens Windows Display settings)
System - Display Mode ▶  Show only on 1 [Lenovo] / Duplicate / Extend / Show only on 2 [Dell]
─────────────────────────────
More...           ▶  Version 0.16
                     Clear Saved Profiles...
Quit
```
*(On multi-monitor setups, Resolution and Scale entries show "— Display 1", "— Display 2", etc. The System - Display Mode submenu is shown whenever two display devices are available, even if Windows is currently set to PC screen only or Show only on 2. The Show only on 1/2 entries use Advanced Display metadata when available, with fallback detection.)*

## Revert Dialog

After every resolution or scale change a dialog appears:

```
┌─────────────────────────────────────┐
│   Keep these display settings?      │
│   Reverting automatically in 15 s…  │
│                                     │
│  [ ✓ Keep Settings ]  [ ↩ Revert ]  │
└─────────────────────────────────────┘
```

Click **Keep Settings** to confirm, **Revert** (or just wait) to undo.

## Profiles

Profiles are stored in `%APPDATA%\MonitorSwitcher\profiles.json`. Each profile captures **monitor identity + resolution + refresh rate + DPI scale** for every active display at save time.

When applying a profile, the app matches each saved row to the currently connected monitor and applies only matching monitors.

To save: right-click → **Save to Profile 💾** → pick a slot.  
To apply: left-click or right-click → pick a profile.

## Requirements

| Requirement | Details |
|---|---|
| OS | Windows 10 or Windows 11 |
| Python | 3.9+ (only needed to build from source) |
| Admin rights | Not required |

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

Note: close `MonitorSwitcher.exe` before building. If it is running, Windows may lock
`dist\MonitorSwitcher.exe` and PyInstaller can fail with `PermissionError: [WinError 5] Access is denied`.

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


