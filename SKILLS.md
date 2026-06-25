# Monitor Switcher Skills

## Project Goal
- Windows tray app for safe monitor switching: resolution, refresh rate, DPI scale, and display mode.
- Changes must remain recoverable via countdown revert.
- Profiles must remain monitor-aware and apply only to matching monitors.

## Core UX/Safety Rules
- No freeform entry for resolution, refresh, or scale from UI.
- Resolution/refresh options come from Windows-reported modes.
- Scale options come from DisplayConfig-supported range.
- Every settings change should be guarded by revert dialog.
- Any profile apply should skip unmatched monitors.

## Profile Contract
- Current profile format uses `entries` list, each row containing:
  - `monitor_id`
  - `monitor_name`
  - `width`
  - `height`
  - `freq`
  - `scale`
- Legacy format support is required for:
  - `monitors` object keyed by GDI device name.
- Matching strategy:
  - Prefer `monitor_id` match.
  - Fallback to `monitor_name`.

## Display Mode Menu Contract
- Menu section:
  - System - Display (open Windows settings)
  - System - Display Mode (mode shortcuts)
- Mode shortcuts:
  - Show only on 1
  - Duplicate these displays
  - Extend these displays
  - Show only on 2
- Mode submenu visibility:
  - Show when at least two display devices are available (not only when currently extended).

## Labeling Rules (Display 1 / Display 2)
- Preferred source: DisplayConfig target-name metadata (same pipeline as Advanced display), including EDID manufacturer decode.
- Fallback chain for vendor label:
  - Advanced-display vendor
  - Monitor PnP vendor
  - Friendly monitor name
- Internal/external mapping is heuristic when Windows topology metadata is ambiguous.

## Known Windows API Pitfalls
- `QDC_ALL_PATHS` can return noisy combinations and stale-looking paths.
- `QDC_ONLY_ACTIVE_PATHS` is reliable for active target metadata but only reports active target(s).
- In single-screen modes, inactive-side labels require fallback logic.
- Output technology may be ambiguous across paths on some systems.

## Build and Packaging
- Canonical spec file: `MonitorSwitcher.spec`.
- Keep one spec in repo root; remove versioned spec duplicates.
- Build command:
  - `python -m PyInstaller --onefile --windowed --name MonitorSwitcher monitor_switcher.py`
- If `dist/MonitorSwitcher.exe` is locked:
  - close running tray app, or
  - build with temporary versioned `--name`, then normalize later.

## Release Validation Checklist
- Run syntax check:
  - `python -m py_compile monitor_switcher.py`
- Verify menu behavior in:
  - Extend
  - Show only on 1
  - Show only on 2
- Verify display mode submenu availability with two-device setup.
- Verify Show only on 1/2 labels map to expected monitors.
- Verify README version/menu examples match code behavior.

## Documentation Sync Checklist
- Update version string shown in menu examples.
- Keep display mode submenu examples current.
- Keep profile behavior text aligned with monitor-aware implementation.
- Keep startup/boot note aligned with actual behavior.
