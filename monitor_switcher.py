"""
Monitor Resolution & Scale Switcher — system tray app for Windows.

Features:
  • Change resolution + refresh rate per monitor
  • Change DPI scale (100 % – 500 %) per monitor
  • 3 saved profiles (resolution + scale per monitor)
  • 15-second countdown revert after every change — auto-reverts if ignored
No admin rights required.
"""

import ctypes
import ctypes.wintypes as wintypes
from ctypes import windll
import atexit
import faulthandler
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sys
import threading
import tkinter as tk
import time

import pystray
from PIL import Image, ImageDraw

# ═══════════════════════════════════════════════════════════════════════════ #
# Constants                                                                   #
# ═══════════════════════════════════════════════════════════════════════════ #

ENUM_CURRENT_SETTINGS  = -1
CDS_UPDATEREGISTRY     = 0x01
DISP_CHANGE_SUCCESSFUL = 0
DISP_CHANGE_RESTART    = 1
QDC_ONLY_ACTIVE_PATHS  = 0x00000002
QDC_ALL_PATHS          = 0x00000001
ERROR_SUCCESS          = 0
DISPLAYCONFIG_OUTPUT_TECHNOLOGY_INTERNAL = 0x80000000
DISPLAYCONFIG_OUTPUT_TECHNOLOGY_LVDS = 6
DISPLAYCONFIG_OUTPUT_TECHNOLOGY_DISPLAYPORT_EMBEDDED = 11
DISPLAYCONFIG_OUTPUT_TECHNOLOGY_UDI_EMBEDDED = 13

# Undocumented DisplayConfig DPI device-info types.
# These use negative enum values in Windows headers.
DCIT_GET_SOURCE_NAME = 1
DCIT_GET_TARGET_NAME = 2
DCIT_GET_DPI_SCALE   = ctypes.c_uint32(-3).value
DCIT_SET_DPI_SCALE   = ctypes.c_uint32(-4).value

# Index 0 → 100 %, index 1 → 125 %, …
DPI_PERCENTS   = [100, 125, 150, 175, 200, 225, 250, 300, 350, 400, 450, 500]
PROFILE_COUNT  = 3
RECENT_PROFILE_COUNT = 3
REVERT_SECS    = 15
APP_VERSION    = "0.21"

# ═══════════════════════════════════════════════════════════════════════════ #
# Config / profiles                                                           #
# ═══════════════════════════════════════════════════════════════════════════ #

_APPDATA    = os.environ.get("APPDATA", os.path.expanduser("~"))
CONFIG_DIR  = os.path.join(_APPDATA, "MonitorSwitcher")
CONFIG_FILE = os.path.join(CONFIG_DIR, "profiles.json")
LOG_FILE    = os.path.join(CONFIG_DIR, "monitor_switcher.log")
FAULT_LOG_FILE = os.path.join(CONFIG_DIR, "monitor_switcher_fault.log")
os.makedirs(CONFIG_DIR, exist_ok=True)

# True after the user confirms a change and has not yet saved it to a profile
_unsaved_change = False

_logger = logging.getLogger("MonitorSwitcher")
_logging_ready = False
_fault_log_handle = None
_heartbeat_stop = threading.Event()
_heartbeat_started = False
_debug_logging_enabled = False


def _is_debug_logging_enabled(config=None):
    cfg = config if isinstance(config, dict) else _load_config()
    return bool(cfg.get("debug_logging", False))


def _set_debug_logging_enabled(enabled):
    global _debug_logging_enabled
    _debug_logging_enabled = bool(enabled)
    _logger.setLevel(logging.INFO if _debug_logging_enabled else logging.WARNING)


def _save_debug_logging_setting(enabled):
    config = _load_config()
    config["debug_logging"] = bool(enabled)
    _save_config(config)


def _setup_logging():
    """Configure rotating file logs under %APPDATA%\MonitorSwitcher."""
    global _logging_ready
    if _logging_ready:
        return

    _set_debug_logging_enabled(_is_debug_logging_enabled())
    if not _debug_logging_enabled:
        _logging_ready = True
        return

    # RotatingFileHandler may force append mode when rotation is enabled.
    # Explicitly truncate at startup so each launch starts with a fresh log.
    with open(LOG_FILE, "w", encoding="utf-8"):
        pass
    handler = RotatingFileHandler(
        LOG_FILE,
        mode="a",
        maxBytes=1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s | %(levelname)s | %(threadName)s | %(message)s",
        "%Y-%m-%d %H:%M:%S",
    ))
    _logger.addHandler(handler)
    _logger.propagate = False
    _logging_ready = True


def _setup_fault_logging():
    """Enable low-level fault dumps for hard crashes (e.g. access violations)."""
    global _fault_log_handle
    if _fault_log_handle is not None:
        return
    try:
        _fault_log_handle = open(FAULT_LOG_FILE, "w", encoding="utf-8")
        _fault_log_handle.write(
            f"\n==== Session start {time.strftime('%Y-%m-%d %H:%M:%S')} v{APP_VERSION} ====\n"
        )
        _fault_log_handle.flush()
        faulthandler.enable(file=_fault_log_handle, all_threads=True)
        _logger.info("Fault handler enabled | path=%s", FAULT_LOG_FILE)
    except Exception:
        _logger.exception("Failed to enable fault handler logging")


def _flush_log_handlers():
    for handler in list(_logger.handlers):
        try:
            handler.flush()
        except Exception:
            pass


def _on_process_exit():
    """Best-effort normal-exit marker; absent marker suggests abrupt termination."""
    try:
        _logger.info("Process exiting (atexit)")
        _flush_log_handlers()
    except Exception:
        pass


def _start_heartbeat():
    """Periodic breadcrumb so abrupt exits show a recent timestamp."""
    global _heartbeat_started
    if _heartbeat_started:
        return
    _heartbeat_started = True

    def _run():
        while not _heartbeat_stop.wait(20):
            if not _debug_logging_enabled:
                continue
            try:
                _logger.info("Heartbeat | active_threads=%d", threading.active_count())
                _flush_log_handlers()
            except Exception:
                pass

    threading.Thread(target=_run, name="ms-heartbeat", daemon=True).start()


def _trace_event(message, *args):
    """Lightweight event trace for action flow diagnostics."""
    if not _debug_logging_enabled:
        return
    try:
        _logger.info(message, *args)
    except Exception:
        pass


def _install_exception_hooks():
    """Log uncaught exceptions from the main thread and worker threads."""
    def _main_hook(exc_type, exc_value, exc_traceback):
        _logger.exception("Uncaught exception in main thread", exc_info=(exc_type, exc_value, exc_traceback))

    sys.excepthook = _main_hook

    if hasattr(threading, "excepthook"):
        def _thread_hook(args):
            thread_name = args.thread.name if args.thread else "unknown"
            _logger.exception(
                "Uncaught exception in thread %s",
                thread_name,
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
        threading.excepthook = _thread_hook


def open_windows_display_settings():
    """Open Windows System > Display settings."""
    try:
        os.startfile("ms-settings:display")
        return True
    except Exception:
        try:
            return windll.shell32.ShellExecuteW(None, "open", "ms-settings:display", None, None, 1) > 32
        except Exception:
            return False


def open_windows_display_switch(mode):
    """Open a Windows display switch mode via DisplaySwitch.exe."""
    display_switch = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "DisplaySwitch.exe")
    try:
        return windll.shell32.ShellExecuteW(None, "open", display_switch, mode, None, 1) > 32
    except Exception:
        return False


def _load_profiles():
    config = _load_config()
    profiles = config.get("profiles", [])
    while len(profiles) < PROFILE_COUNT:
        profiles.append(None)
    return profiles[:PROFILE_COUNT]


def _load_recent_profiles():
    config = _load_config()
    recents = config.get("recent_profiles", [])
    return recents if isinstance(recents, list) else []


def _load_config():
    try:
        with open(CONFIG_FILE, "r") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            if "debug_logging" not in data:
                data["debug_logging"] = False
            return data
    except Exception:
        pass
    return {"profiles": [], "recent_profiles": [], "debug_logging": False}


def _save_profiles(profiles):
    config = _load_config()
    config["profiles"] = profiles
    _save_config(config)


def _save_recent_profiles(recent_profiles):
    config = _load_config()
    config["recent_profiles"] = recent_profiles[:RECENT_PROFILE_COUNT]
    _save_config(config)


def _save_config(config):
    with open(CONFIG_FILE, "w") as fh:
        json.dump(config, fh, indent=2)


# ═══════════════════════════════════════════════════════════════════════════ #
# Win32 structures                                                            #
# ═══════════════════════════════════════════════════════════════════════════ #

class DEVMODE(ctypes.Structure):
    _fields_ = [
        ("dmDeviceName",         ctypes.c_wchar * 32),
        ("dmSpecVersion",        wintypes.WORD),
        ("dmDriverVersion",      wintypes.WORD),
        ("dmSize",               wintypes.WORD),
        ("dmDriverExtra",        wintypes.WORD),
        ("dmFields",             wintypes.DWORD),
        ("dmPositionX",          ctypes.c_long),
        ("dmPositionY",          ctypes.c_long),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
        ("dmColor",              ctypes.c_short),
        ("dmDuplex",             ctypes.c_short),
        ("dmYResolution",        ctypes.c_short),
        ("dmTTOption",           ctypes.c_short),
        ("dmCollate",            ctypes.c_short),
        ("dmFormName",           ctypes.c_wchar * 32),
        ("dmLogPixels",          wintypes.WORD),
        ("dmBitsPerPel",         wintypes.DWORD),
        ("dmPelsWidth",          wintypes.DWORD),
        ("dmPelsHeight",         wintypes.DWORD),
        ("dmDisplayFlags",       wintypes.DWORD),
        ("dmDisplayFrequency",   wintypes.DWORD),
        ("dmICMMethod",          wintypes.DWORD),
        ("dmICMIntent",          wintypes.DWORD),
        ("dmMediaType",          wintypes.DWORD),
        ("dmDitherType",         wintypes.DWORD),
        ("dmReserved1",          wintypes.DWORD),
        ("dmReserved2",          wintypes.DWORD),
        ("dmPanningWidth",       wintypes.DWORD),
        ("dmPanningHeight",      wintypes.DWORD),
    ]


class DISPLAY_DEVICE(ctypes.Structure):
    _fields_ = [
        ("cb",           wintypes.DWORD),
        ("DeviceName",   ctypes.c_wchar * 32),
        ("DeviceString", ctypes.c_wchar * 128),
        ("StateFlags",   wintypes.DWORD),
        ("DeviceID",     ctypes.c_wchar * 128),
        ("DeviceKey",    ctypes.c_wchar * 128),
    ]


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class DCINFO_HEADER(ctypes.Structure):
    _fields_ = [
        ("type",      wintypes.DWORD),
        ("size",      wintypes.UINT),
        ("adapterId", LUID),
        ("id",        wintypes.UINT),
    ]


class DCINFO_SOURCE_NAME(ctypes.Structure):
    _fields_ = [
        ("header",            DCINFO_HEADER),
        ("viewGdiDeviceName", ctypes.c_wchar * 32),
    ]


class DCINFO_TARGET_NAME(ctypes.Structure):
    _fields_ = [
        ("header",                    DCINFO_HEADER),
        ("flags",                     wintypes.DWORD),
        ("outputTechnology",          wintypes.DWORD),
        ("edidManufactureId",         wintypes.WORD),
        ("edidProductCodeId",         wintypes.WORD),
        ("connectorInstance",         wintypes.DWORD),
        ("monitorFriendlyDeviceName", ctypes.c_wchar * 64),
        ("monitorDevicePath",         ctypes.c_wchar * 128),
    ]


class DCINFO_DPI_GET(ctypes.Structure):
    _fields_ = [
        ("header",      DCINFO_HEADER),
        ("minScaleRel", ctypes.c_int32),
        ("curScaleRel", ctypes.c_int32),
        ("maxScaleRel", ctypes.c_int32),
    ]


class DCINFO_DPI_SET(ctypes.Structure):
    _fields_ = [
        ("header",   DCINFO_HEADER),
        ("scaleRel", ctypes.c_int32),
    ]


class DC_PATH_SOURCE(ctypes.Structure):
    _fields_ = [
        ("adapterId",   LUID),
        ("id",          wintypes.UINT),
        ("modeInfoIdx", wintypes.UINT),
        ("statusFlags", wintypes.UINT),
    ]


class DC_PATH_TARGET(ctypes.Structure):
    _fields_ = [
        ("adapterId",        LUID),
        ("id",               wintypes.UINT),
        ("modeInfoIdx",      wintypes.UINT),
        ("outputTechnology", wintypes.DWORD),
        ("rotation",         wintypes.DWORD),
        ("scaling",          wintypes.DWORD),
        ("refreshRate_N",    wintypes.UINT),
        ("refreshRate_D",    wintypes.UINT),
        ("scanLineOrdering", wintypes.DWORD),
        ("targetAvailable",  wintypes.BOOL),
        ("statusFlags",      wintypes.UINT),
    ]


class DC_PATH_INFO(ctypes.Structure):
    _fields_ = [
        ("sourceInfo", DC_PATH_SOURCE),
        ("targetInfo", DC_PATH_TARGET),
        ("flags",      wintypes.UINT),
    ]


# Opaque 64-byte placeholder — we only need it for buffer sizing
class DC_MODE_INFO(ctypes.Structure):
    _fields_ = [("_data", ctypes.c_byte * 64)]


# ═══════════════════════════════════════════════════════════════════════════ #
# Monitor enumeration                                                         #
# ═══════════════════════════════════════════════════════════════════════════ #

DISPLAY_DEVICE_ACTIVE = 0x00000001
DISPLAY_DEVICE_MIRRORING_DRIVER = 0x00000008


def get_display_devices(active_only=True):
    """Return GDI display device names, optionally including inactive devices."""
    monitors, i = [], 0
    while True:
        dd = DISPLAY_DEVICE()
        dd.cb = ctypes.sizeof(dd)
        if not windll.user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
            break
        if dd.StateFlags & DISPLAY_DEVICE_MIRRORING_DRIVER:
            i += 1
            continue
        if not active_only or (dd.StateFlags & DISPLAY_DEVICE_ACTIVE):
            monitors.append(dd.DeviceName)
        i += 1
    return monitors


def get_monitor_display_name(device_name):
    """Return a friendly monitor name for a GDI display device."""
    index = 0
    while True:
        dd = DISPLAY_DEVICE()
        dd.cb = ctypes.sizeof(dd)
        if not windll.user32.EnumDisplayDevicesW(device_name, index, ctypes.byref(dd), 0):
            break
        label = dd.DeviceString.strip()
        if label:
            return label
        index += 1
    return _monitor_label(device_name)


_PNP_VENDOR_OVERRIDES = {
    "AAC": "AcerView",
    "ACI": "ASUS",
    "AOC": "AOC",
    "AUS": "ASUS",
    "BNQ": "BenQ",
    "BOE": "BOE",
    "DEL": "Dell",
    "GSM": "LG",
    "HEI": "Hyundai",
    "HPN": "HP",
    "HWP": "HP",
    "IVM": "Iiyama",
    "LEN": "Lenovo",
    "MEI": "Panasonic",
    "MSI": "MSI",
    "PHL": "Philips",
    "SAM": "Samsung",
    "SEC": "Samsung",
    "SNY": "Sony",
    "VSC": "ViewSonic",
}


def get_monitor_vendor(device_name):
    """Return concise monitor vendor, e.g. HP/ASUS/Samsung, if detectable."""
    index = 0
    while True:
        dd = DISPLAY_DEVICE()
        dd.cb = ctypes.sizeof(dd)
        if not windll.user32.EnumDisplayDevicesW(device_name, index, ctypes.byref(dd), 0):
            break

        device_id = dd.DeviceID or ""
        match = re.search(r"MONITOR\\([A-Z]{3})", device_id, flags=re.IGNORECASE)
        if match:
            code = match.group(1).upper()
            return _PNP_VENDOR_OVERRIDES.get(code, code)

        index += 1

    return None


def _decode_edid_manufacturer(code):
    """Decode EDID manufacturer ID into a 3-letter PnP code."""
    if not code:
        return None
    candidates = [code, ((code & 0xFF) << 8) | ((code >> 8) & 0xFF)]
    for value in candidates:
        chars = [
            chr(((value >> 10) & 0x1F) + 64),
            chr(((value >> 5) & 0x1F) + 64),
            chr((value & 0x1F) + 64),
        ]
        decoded = "".join(chars)
        if re.fullmatch(r"[A-Z]{3}", decoded):
            return decoded
    return None


def _display_number_from_gdi_name(device_name):
    match = re.search(r"DISPLAY(\d+)", device_name or "", flags=re.IGNORECASE)
    return int(match.group(1)) if match else None


def get_advanced_display_map(active_only=True):
    """Return {gdi_name: {display_num, vendor, friendly, output_tech}} from DisplayConfig."""
    try:
        query_flag = QDC_ONLY_ACTIVE_PATHS if active_only else QDC_ALL_PATHS
        num_paths = wintypes.UINT(0)
        num_modes = wintypes.UINT(0)
        if windll.user32.GetDisplayConfigBufferSizes(
            query_flag, ctypes.byref(num_paths), ctypes.byref(num_modes)
        ) != ERROR_SUCCESS or num_paths.value == 0:
            return {}

        paths = (DC_PATH_INFO * num_paths.value)()
        modes = (DC_MODE_INFO * num_modes.value)()
        if windll.user32.QueryDisplayConfig(
            query_flag,
            ctypes.byref(num_paths), paths,
            ctypes.byref(num_modes), modes,
            None,
        ) != ERROR_SUCCESS:
            return {}

        result = {}
        for path in paths:
            src = path.sourceInfo
            src_req = DCINFO_SOURCE_NAME()
            src_req.header.type      = DCIT_GET_SOURCE_NAME
            src_req.header.size      = ctypes.sizeof(src_req)
            src_req.header.adapterId = src.adapterId
            src_req.header.id        = src.id
            if windll.user32.DisplayConfigGetDeviceInfo(ctypes.byref(src_req.header)) != ERROR_SUCCESS:
                continue

            dev = src_req.viewGdiDeviceName
            if not dev:
                continue

            tgt = path.targetInfo
            tgt_req = DCINFO_TARGET_NAME()
            tgt_req.header.type      = DCIT_GET_TARGET_NAME
            tgt_req.header.size      = ctypes.sizeof(tgt_req)
            tgt_req.header.adapterId = tgt.adapterId
            tgt_req.header.id        = tgt.id
            if windll.user32.DisplayConfigGetDeviceInfo(ctypes.byref(tgt_req.header)) != ERROR_SUCCESS:
                continue

            pnp_code = _decode_edid_manufacturer(tgt_req.edidManufactureId)
            vendor = _PNP_VENDOR_OVERRIDES.get(pnp_code, pnp_code) if pnp_code else None
            friendly = (tgt_req.monitorFriendlyDeviceName or "").strip() or None

            entry = {
                "display_num": _display_number_from_gdi_name(dev),
                "vendor": vendor,
                "friendly": friendly,
                "output_tech": tgt_req.outputTechnology,
                "target_available": bool(tgt.targetAvailable),
            }

            current = result.get(dev)
            if current is None or (not current.get("target_available") and entry["target_available"]):
                result[dev] = entry
        return result
    except Exception:
        return {}


def _get_available_display_targets():
    """Return physically available DisplayConfig targets, independent of active mode."""
    try:
        num_paths = wintypes.UINT(0)
        num_modes = wintypes.UINT(0)
        if windll.user32.GetDisplayConfigBufferSizes(
            QDC_ALL_PATHS, ctypes.byref(num_paths), ctypes.byref(num_modes)
        ) != ERROR_SUCCESS or num_paths.value == 0:
            return []

        paths = (DC_PATH_INFO * num_paths.value)()
        modes = (DC_MODE_INFO * num_modes.value)()
        if windll.user32.QueryDisplayConfig(
            QDC_ALL_PATHS,
            ctypes.byref(num_paths), paths,
            ctypes.byref(num_modes), modes,
            None,
        ) != ERROR_SUCCESS:
            return []

        targets = []
        seen = set()
        for path in paths:
            tgt = path.targetInfo
            key = (tgt.adapterId.HighPart, tgt.adapterId.LowPart, tgt.id)
            if key in seen or not tgt.targetAvailable:
                continue
            seen.add(key)

            req = DCINFO_TARGET_NAME()
            req.header.type      = DCIT_GET_TARGET_NAME
            req.header.size      = ctypes.sizeof(req)
            req.header.adapterId = tgt.adapterId
            req.header.id        = tgt.id
            if windll.user32.DisplayConfigGetDeviceInfo(ctypes.byref(req.header)) != ERROR_SUCCESS:
                continue

            pnp_code = _decode_edid_manufacturer(req.edidManufactureId)
            targets.append({
                "vendor": _PNP_VENDOR_OVERRIDES.get(pnp_code, pnp_code) if pnp_code else None,
                "friendly": (req.monitorFriendlyDeviceName or "").strip() or None,
                "output_tech": req.outputTechnology,
            })
        return targets
    except Exception:
        return []


def get_monitors():
    """Return list of active GDI device names (e.g. '\\\\.\\DISPLAY1')."""
    return get_display_devices(active_only=True)


# ═══════════════════════════════════════════════════════════════════════════ #
# Resolution control                                                          #
# ═══════════════════════════════════════════════════════════════════════════ #

def get_current_resolution(device_name):
    """Return (width, height, freq)."""
    dm = DEVMODE()
    dm.dmSize = ctypes.sizeof(dm)
    windll.user32.EnumDisplaySettingsW(device_name, ENUM_CURRENT_SETTINGS, ctypes.byref(dm))
    return (dm.dmPelsWidth, dm.dmPelsHeight, dm.dmDisplayFrequency)


def enumerate_resolutions(device_name, preferred_only=True):
    """Sorted list of (width, height, freq) — 32-bit colour modes only.
    When preferred_only=True, drops legacy sizes (< 1280 wide) and keeps one
    preferred refresh rate per resolution (highest Hz) like Windows Settings."""
    modes, i = set(), 0
    dm = DEVMODE()
    dm.dmSize = ctypes.sizeof(dm)
    while windll.user32.EnumDisplaySettingsW(device_name, i, ctypes.byref(dm)):
        if dm.dmBitsPerPel >= 32:
            modes.add((dm.dmPelsWidth, dm.dmPelsHeight, dm.dmDisplayFrequency))
        i += 1
    result = sorted(modes, key=lambda m: (-m[0], -m[1], -m[2]))
    if preferred_only:
        preferred = {}
        for w, h, freq in result:
            if w < 1280:
                continue
            key = (w, h)
            best = preferred.get(key)
            if best is None or freq > best[2]:
                preferred[key] = (w, h, freq)
        result = sorted(preferred.values(), key=lambda m: (-m[0], -m[1], -m[2]))
    return result


def apply_resolution(device_name, width, height, freq):
    """Apply resolution + refresh rate. Returns True on success."""
    dm = DEVMODE()
    dm.dmSize = ctypes.sizeof(dm)
    windll.user32.EnumDisplaySettingsW(device_name, ENUM_CURRENT_SETTINGS, ctypes.byref(dm))
    dm.dmPelsWidth        = width
    dm.dmPelsHeight       = height
    dm.dmDisplayFrequency = freq
    dm.dmFields = 0x00080000 | 0x00100000 | 0x00400000  # WIDTH | HEIGHT | FREQ
    result = windll.user32.ChangeDisplaySettingsExW(
        device_name, ctypes.byref(dm), None, CDS_UPDATEREGISTRY, None
    )
    return result in (DISP_CHANGE_SUCCESSFUL, DISP_CHANGE_RESTART)


# ═══════════════════════════════════════════════════════════════════════════ #
# DPI scale control  (undocumented DisplayConfig types 15/16)                #
# ═══════════════════════════════════════════════════════════════════════════ #

_source_cache: dict = {}
_source_cache_lock = threading.Lock()


def _get_display_sources(refresh=False):
    """Return {gdi_device_name: (LUID, source_id)} for all active sources."""
    with _source_cache_lock:
        if _source_cache and not refresh:
            return dict(_source_cache)

    try:
        num_paths = wintypes.UINT(0)
        num_modes = wintypes.UINT(0)
        if windll.user32.GetDisplayConfigBufferSizes(
            QDC_ONLY_ACTIVE_PATHS, ctypes.byref(num_paths), ctypes.byref(num_modes)
        ) != ERROR_SUCCESS or num_paths.value == 0:
            return {}

        paths = (DC_PATH_INFO * num_paths.value)()
        modes = (DC_MODE_INFO * num_modes.value)()
        if windll.user32.QueryDisplayConfig(
            QDC_ONLY_ACTIVE_PATHS,
            ctypes.byref(num_paths), paths,
            ctypes.byref(num_modes), modes,
            None,
        ) != ERROR_SUCCESS:
            return {}

        sources, seen = {}, set()
        for path in paths:
            src = path.sourceInfo
            key = (src.adapterId.LowPart, src.adapterId.HighPart, src.id)
            if key in seen:
                continue
            seen.add(key)
            req = DCINFO_SOURCE_NAME()
            req.header.type      = DCIT_GET_SOURCE_NAME
            req.header.size      = ctypes.sizeof(req)
            req.header.adapterId = src.adapterId
            req.header.id        = src.id
            if windll.user32.DisplayConfigGetDeviceInfo(ctypes.byref(req.header)) == ERROR_SUCCESS:
                sources[req.viewGdiDeviceName] = (src.adapterId, src.id)

        with _source_cache_lock:
            _source_cache.clear()
            _source_cache.update(sources)
        return sources
    except Exception:
        # If anything fails, return empty dict to fall back to defaults
        return {}


def _get_display_output_tech_map(active_only=False):
    """Return {gdi_device_name: output_technology} for display paths."""
    try:
        query_flag = QDC_ONLY_ACTIVE_PATHS if active_only else QDC_ALL_PATHS
        num_paths = wintypes.UINT(0)
        num_modes = wintypes.UINT(0)
        if windll.user32.GetDisplayConfigBufferSizes(
            query_flag, ctypes.byref(num_paths), ctypes.byref(num_modes)
        ) != ERROR_SUCCESS or num_paths.value == 0:
            return {}

        paths = (DC_PATH_INFO * num_paths.value)()
        modes = (DC_MODE_INFO * num_modes.value)()
        if windll.user32.QueryDisplayConfig(
            query_flag,
            ctypes.byref(num_paths), paths,
            ctypes.byref(num_modes), modes,
            None,
        ) != ERROR_SUCCESS:
            return {}

        tech_map = {}
        for path in paths:
            src = path.sourceInfo
            req = DCINFO_SOURCE_NAME()
            req.header.type      = DCIT_GET_SOURCE_NAME
            req.header.size      = ctypes.sizeof(req)
            req.header.adapterId = src.adapterId
            req.header.id        = src.id
            if windll.user32.DisplayConfigGetDeviceInfo(ctypes.byref(req.header)) != ERROR_SUCCESS:
                continue
            dev = req.viewGdiDeviceName
            if not dev:
                continue
            # Keep first seen mapping to avoid churn if duplicate path variants exist.
            if dev not in tech_map:
                tech_map[dev] = path.targetInfo.outputTechnology
        return tech_map
    except Exception:
        return {}


def _pick_internal_external_displays(available_displays):
    """Return (internal_dev, external_dev) for display switch labeling."""
    if not available_displays:
        return None, None
    if len(available_displays) == 1:
        return available_displays[0], available_displays[0]

    tech_map = _get_display_output_tech_map()
    internal_techs = {
        DISPLAYCONFIG_OUTPUT_TECHNOLOGY_INTERNAL,
        DISPLAYCONFIG_OUTPUT_TECHNOLOGY_LVDS,
        DISPLAYCONFIG_OUTPUT_TECHNOLOGY_DISPLAYPORT_EMBEDDED,
        DISPLAYCONFIG_OUTPUT_TECHNOLOGY_UDI_EMBEDDED,
    }

    internal_candidates = [d for d in available_displays if tech_map.get(d) in internal_techs]
    external_candidates = [d for d in available_displays if tech_map.get(d) not in internal_techs and tech_map.get(d) is not None]

    internal = internal_candidates[0] if len(internal_candidates) == 1 else None
    external = external_candidates[0] if len(external_candidates) == 1 else None

    if internal is None or external is None:
        def internal_score(dev):
            score = 0
            tech = tech_map.get(dev)
            if tech in internal_techs:
                score += 3
            name = (get_monitor_display_name(dev) or "").lower()
            if any(k in name for k in ("internal", "built-in", "laptop", "flexview", "wide viewing angle", "high density")):
                score += 3
            if any(k in name for k in ("typec", "usb-c", "hdmi", "displayport", "dp")):
                score -= 1
            return score

        ordered = sorted(available_displays, key=lambda d: internal_score(d), reverse=True)
        internal = ordered[0]
        candidates = [d for d in available_displays if d != internal]
        external = min(candidates, key=lambda d: internal_score(d)) if candidates else internal

    if internal is None:
        internal = available_displays[0]
    if external is None or external == internal:
        external = next((d for d in available_displays if d != internal), internal)
    return internal, external


def _get_connected_displays_for_mode():
    """Return (devices, advanced_map) for displays that are physically available.

    Prefer DisplayConfig targetAvailable so disconnected docks/monitors are not
    shown, while still allowing mode switching when two displays are connected
    but only one is currently active.
    """
    advanced_map = get_advanced_display_map(active_only=False)
    connected = [
        dev for dev, info in advanced_map.items()
        if info.get("target_available")
    ]

    # Ensure currently active displays are included even if unavailable flags
    # are incomplete on some drivers.
    for dev in get_display_devices(active_only=True):
        if dev not in connected:
            connected.append(dev)

    # Keep deterministic ordering by display number when available.
    connected.sort(key=lambda d: (
        advanced_map.get(d, {}).get("display_num") or 999,
        d,
    ))
    return connected, advanced_map


def _get_display_layouts():
    """Return current display geometry for active monitors."""
    layouts = []
    for dev in get_monitors():
        dm = DEVMODE()
        dm.dmSize = ctypes.sizeof(dm)
        if not windll.user32.EnumDisplaySettingsW(dev, ENUM_CURRENT_SETTINGS, ctypes.byref(dm)):
            continue
        layouts.append({
            "device": dev,
            "number": _display_number_from_gdi_name(dev),
            "x": int(dm.dmPositionX),
            "y": int(dm.dmPositionY),
            "width": int(dm.dmPelsWidth),
            "height": int(dm.dmPelsHeight),
        })
    layouts.sort(key=lambda d: (
        d["number"] if d["number"] is not None else 999,
        d["x"],
        d["y"],
    ))
    return layouts


def _get_display_mode_info(active_displays=None, advanced_map=None, output_tech_map=None):
    """Return current mode details for menu labels/checkmarks."""
    if active_displays is None:
        active_displays = get_display_devices(active_only=True)

    active_displays = list(active_displays)
    active_count = len(active_displays)

    internal_techs = {
        DISPLAYCONFIG_OUTPUT_TECHNOLOGY_INTERNAL,
        DISPLAYCONFIG_OUTPUT_TECHNOLOGY_LVDS,
        DISPLAYCONFIG_OUTPUT_TECHNOLOGY_DISPLAYPORT_EMBEDDED,
        DISPLAYCONFIG_OUTPUT_TECHNOLOGY_UDI_EMBEDDED,
    }

    if advanced_map is None:
        advanced_map = get_advanced_display_map(active_only=True)
    if output_tech_map is None:
        output_tech_map = _get_display_output_tech_map(active_only=True)

    if active_count <= 1:
        if not active_displays:
            return {
                "summary": "No active display",
                "mode_key": None,
                "active_count": 0,
            }

        dev = active_displays[0]
        # Prefer target device metadata from the active path. GDI source names
        # can be reused when switching between internal-only and external-only.
        tech = advanced_map.get(dev, {}).get("output_tech")
        if tech is None:
            tech = output_tech_map.get(dev)

        if tech is None:
            mode_key = "single"
            summary = "Mode: Single monitor"
        elif tech in internal_techs:
            mode_key = "internal"
            summary = "Mode: Single monitor (internal)"
        else:
            mode_key = "external"
            summary = "Mode: Single monitor (external)"
        return {
            "summary": summary,
            "mode_key": mode_key,
            "active_count": 1,
        }

    layouts = _get_display_layouts()
    if len(layouts) <= 1:
        return {
            "summary": f"Mode: Single monitor ({active_count} active)",
            "mode_key": "single",
            "active_count": active_count,
        }

    first = (layouts[0]["x"], layouts[0]["y"], layouts[0]["width"], layouts[0]["height"])
    is_duplicate = all(
        (row["x"], row["y"], row["width"], row["height"]) == first
        for row in layouts[1:]
    )
    if is_duplicate:
        return {
            "summary": f"Mode: {active_count} displays (duplicate)",
            "mode_key": "clone",
            "active_count": active_count,
        }

    return {
        "summary": f"Mode: {active_count} displays (extend)",
        "mode_key": "extend",
        "active_count": active_count,
    }


def show_identify_overlay(duration_ms=1800):
    """Show large temporary numbers on each active display, like Identify."""
    def _run():
        try:
            layouts = _get_display_layouts()
            if not layouts:
                return

            root = tk.Tk()
            root.withdraw()

            for idx, info in enumerate(layouts, start=1):
                number = idx
                win = tk.Toplevel(root)
                win.overrideredirect(True)
                win.attributes("-topmost", True)
                try:
                    win.attributes("-alpha", 0.92)
                except Exception:
                    pass
                win.configure(bg="#11111b")

                outer = tk.Frame(win, bg="#89b4fa", padx=4, pady=4)
                outer.pack(fill="both", expand=True)
                inner = tk.Frame(outer, bg="#1e1e2e", padx=24, pady=10)
                inner.pack(fill="both", expand=True)

                tk.Label(
                    inner,
                    text=str(number),
                    font=("Segoe UI", 64, "bold"),
                    fg="#cdd6f4",
                    bg="#1e1e2e",
                ).pack()

                win.update_idletasks()
                ww = win.winfo_reqwidth()
                wh = win.winfo_reqheight()
                cx = info["x"] + (info["width"] // 2)
                cy = info["y"] + (info["height"] // 2)
                win.geometry(f"{ww}x{wh}+{cx - ww // 2}+{cy - wh // 2}")

            root.after(duration_ms, root.destroy)
            root.mainloop()
        except Exception:
            _logger.exception("Identify overlay failed")
    _run()


def _switch_display_mode_with_identify(mode):
    """Switch display mode and show identify overlay shortly after."""
    _trace_event("Display mode switch requested | mode=%s", mode)
    if open_windows_display_switch(mode):
        _trace_event("Display mode switch launched | mode=%s", mode)
        threading.Timer(0.9, show_identify_overlay).start()
        # Display mode updates settle asynchronously after DisplaySwitch.exe exits.
        threading.Timer(1.6, _record_recent_profile_from_current).start()
    else:
        _trace_event("Display mode switch launch failed | mode=%s", mode)


def _mode_key_to_display_switch_arg(mode_key, mode_summary=None):
    """Map an internal mode key to DisplaySwitch.exe arguments."""
    if mode_key == "internal":
        return "/internal"
    if mode_key == "external":
        return "/external"
    if mode_key == "clone":
        return "/clone"
    if mode_key == "extend":
        return "/extend"
    if mode_key == "single":
        # Best effort: infer internal/external from summary text when available.
        summary = (mode_summary or "").lower()
        if "external" in summary:
            return "/external"
        return "/internal"
    return None


def _switch_to_mode_key(mode_key, mode_summary=None):
    """Best-effort topology switch for a recorded mode key."""
    arg = _mode_key_to_display_switch_arg(mode_key, mode_summary=mode_summary)
    if not arg:
        _trace_event("No display mode argument mapped | mode_key=%s mode_summary=%s", mode_key, mode_summary)
        return False
    ok = open_windows_display_switch(arg)
    _trace_event("Display mode switch by key | mode_key=%s arg=%s launched=%s", mode_key, arg, ok)
    return ok


def get_dpi_scale(device_name, retry_on_miss=True):
    """Return (current_pct, [available_pcts]).  Falls back to (100, [100])."""
    sources = _get_display_sources()
    if device_name not in sources:
        # If device not found and retry is enabled, refresh cache and try again
        if retry_on_miss:
            sources = _get_display_sources(refresh=True)
            if device_name not in sources:
                return 100, [100]
        else:
            return 100, [100]

    try:
        adapter_id, source_id = sources[device_name]
        req = DCINFO_DPI_GET()
        req.header.type      = DCIT_GET_DPI_SCALE
        req.header.size      = ctypes.sizeof(req)
        req.header.adapterId = adapter_id
        req.header.id        = source_id
        if windll.user32.DisplayConfigGetDeviceInfo(ctypes.byref(req.header)) != ERROR_SUCCESS:
            return 100, [100]

        # DisplayConfig DPI values are relative to the monitor's recommended scale.
        rec_idx = -req.minScaleRel
        lo_idx  = max(0, rec_idx + req.minScaleRel)
        hi_idx  = min(len(DPI_PERCENTS) - 1, rec_idx + req.maxScaleRel)
        cur_idx = max(lo_idx, min(hi_idx, rec_idx + req.curScaleRel))

        available = [DPI_PERCENTS[i] for i in range(lo_idx, hi_idx + 1)]
        return DPI_PERCENTS[cur_idx], (available if available else [100])
    except Exception:
        return 100, [100]


def set_dpi_scale(device_name, scale_pct):
    """Set DPI scale percentage.  Returns True on success."""
    sources = _get_display_sources(refresh=True)
    if device_name not in sources or scale_pct not in DPI_PERCENTS:
        return False

    adapter_id, source_id = sources[device_name]
    get_req = DCINFO_DPI_GET()
    get_req.header.type      = DCIT_GET_DPI_SCALE
    get_req.header.size      = ctypes.sizeof(get_req)
    get_req.header.adapterId = adapter_id
    get_req.header.id        = source_id
    if windll.user32.DisplayConfigGetDeviceInfo(ctypes.byref(get_req.header)) != ERROR_SUCCESS:
        return False

    rec_idx   = -get_req.minScaleRel
    target_idx = DPI_PERCENTS.index(scale_pct)
    scale_rel  = target_idx - rec_idx
    if scale_rel < get_req.minScaleRel or scale_rel > get_req.maxScaleRel:
        return False

    req = DCINFO_DPI_SET()
    req.header.type      = DCIT_SET_DPI_SCALE
    req.header.size      = ctypes.sizeof(req)
    req.header.adapterId = adapter_id
    req.header.id        = source_id
    req.scaleRel         = scale_rel
    return windll.user32.DisplayConfigSetDeviceInfo(ctypes.byref(req.header)) == ERROR_SUCCESS


def _is_dpi_scale_supported(device_name):
    """True if DisplayConfig DPI read API works for this display."""
    sources = _get_display_sources(refresh=True)
    if device_name not in sources:
        return False
    adapter_id, source_id = sources[device_name]
    req = DCINFO_DPI_GET()
    req.header.type      = DCIT_GET_DPI_SCALE
    req.header.size      = ctypes.sizeof(req)
    req.header.adapterId = adapter_id
    req.header.id        = source_id
    return windll.user32.DisplayConfigGetDeviceInfo(ctypes.byref(req.header)) == ERROR_SUCCESS


# ═══════════════════════════════════════════════════════════════════════════ #
# Snapshot helpers                                                            #
# ═══════════════════════════════════════════════════════════════════════════ #

def capture_snapshot():
    snap = {}
    for dev in get_monitors():
        w, h, freq   = get_current_resolution(dev)
        scale, _     = get_dpi_scale(dev)
        snap[dev]    = {"width": w, "height": h, "freq": freq, "scale": scale}
    return snap


def restore_snapshot(snap):
    for dev, s in snap.items():
        apply_resolution(dev, s["width"], s["height"], s["freq"])
        set_dpi_scale(dev, s["scale"])


# ═══════════════════════════════════════════════════════════════════════════ #
# Countdown revert dialog                                                     #
# ═══════════════════════════════════════════════════════════════════════════ #

_dialog_lock = threading.Lock()


def show_revert_dialog(on_keep, on_revert, secs=REVERT_SECS):
    """Show a non-blocking countdown dialog.  Calls on_keep() or on_revert()."""
    if not _dialog_lock.acquire(blocking=False):
        # A dialog is already open — treat the new change as confirmed
        _trace_event("Revert dialog skipped: another dialog already open")
        on_keep()
        return

    def _run():
        root = None
        try:
            _trace_event("Revert dialog opened | secs=%s", secs)
            root = tk.Tk()
            root.title("Keep Display Settings?")
            root.resizable(False, False)
            root.attributes("-topmost", True)
            root.configure(bg="#1e1e2e")

            remaining = [secs]
            kept      = [False]

            outer = tk.Frame(root, bg="#1e1e2e", padx=24, pady=18)
            outer.pack()

            lbl = tk.Label(
                outer,
                text="",
                font=("Segoe UI", 10),
                fg="#cdd6f4",
                bg="#1e1e2e",
                justify="center",
            )
            lbl.pack(pady=(0, 14))

            def refresh_label():
                lbl.config(
                    text=f"Keep these display settings?\n"
                         f"Reverting automatically in {remaining[0]} s…"
                )

            def recenter(force=False):
                """Center on the current primary desktop size; re-run after mode/resolution settles."""
                try:
                    root.update_idletasks()
                    ww = root.winfo_reqwidth()
                    wh = root.winfo_reqheight()
                    sw = root.winfo_screenwidth()
                    sh = root.winfo_screenheight()
                    x = max(0, (sw - ww) // 2)
                    y = max(0, (sh - wh) // 2)
                    root.geometry(f"{ww}x{wh}+{x}+{y}")
                    if force:
                        _trace_event("Revert dialog recentered | sw=%s sh=%s x=%s y=%s", sw, sh, x, y)
                except Exception:
                    _logger.exception("Failed to recenter revert dialog")

            def ensure_focus():
                try:
                    hwnd = root.winfo_id()
                    SW_SHOWNORMAL = 1
                    SWP_NOSIZE = 0x0001
                    SWP_NOMOVE = 0x0002
                    HWND_TOPMOST = -1
                    windll.user32.ShowWindow(hwnd, SW_SHOWNORMAL)
                    windll.user32.BringWindowToTop(hwnd)
                    windll.user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
                    windll.user32.SetForegroundWindow(hwnd)
                    windll.user32.SetActiveWindow(hwnd)
                    root.lift()
                    root.attributes("-topmost", True)
                    root.focus_force()
                    root.grab_set()
                    keep_btn.focus_set()
                except Exception:
                    _logger.exception("Failed to focus/grab revert dialog")

            def do_keep():
                kept[0] = True
                root.destroy()

            def do_revert():
                root.destroy()

            def tick():
                remaining[0] -= 1
                refresh_label()
                recenter()
                if remaining[0] <= 0:
                    do_revert()
                else:
                    root.after(1000, tick)

            refresh_label()
            recenter(force=True)
            root.after(1000, tick)

            bf = tk.Frame(outer, bg="#1e1e2e")
            bf.pack()
            keep_btn = tk.Button(
                bf, text="✓  Keep Settings", width=16,
                bg="#89b4fa", fg="#1e1e2e", relief="flat",
                activebackground="#74c7ec", cursor="hand2",
                command=do_keep,
            )
            keep_btn.pack(side="left", padx=6)
            revert_btn = tk.Button(
                bf, text="↩  Revert", width=12,
                bg="#45475a", fg="#cdd6f4", relief="flat",
                activebackground="#585b70", cursor="hand2",
                command=do_revert,
            )
            revert_btn.pack(side="left", padx=6)

            root.protocol("WM_DELETE_WINDOW", do_revert)
            root.bind("<Return>", lambda e: do_keep())
            root.bind("<Escape>", lambda e: do_revert())
            root.bind("<KP_Enter>", lambda e: do_keep())
            # Run a few delayed focus+center passes while Windows finalizes mode changes.
            root.after(10, ensure_focus)
            root.after(80, ensure_focus)
            root.after(180, ensure_focus)
            root.after(320, ensure_focus)
            root.after(550, ensure_focus)
            root.after(900, ensure_focus)
            root.after(200, lambda: recenter(force=True))
            root.after(700, lambda: recenter(force=True))
            root.after(1300, lambda: recenter(force=True))
            root.mainloop()

            if kept[0]:
                _trace_event("Revert dialog result: keep")
                on_keep()
            else:
                _trace_event("Revert dialog result: revert")
                on_revert()
        finally:
            if root is not None:
                try:
                    root.grab_release()
                except Exception:
                    pass
                try:
                    root.destroy()
                except Exception:
                    pass
            _dialog_lock.release()

    _run()


# ═══════════════════════════════════════════════════════════════════════════ #
# Profile helpers                                                             #
# ═══════════════════════════════════════════════════════════════════════════ #

def _profile_summary(profile):
    """One-line summary of a profile's settings."""
    entries = _iter_profile_entries(profile)
    if not entries:
        return None
    mode = profile.get("mode_summary")
    parts = []
    for s in entries:
        monitor = _monitor_label(s.get("monitor_name", "monitor"))
        parts.append(f"{monitor} | {s['width']}×{s['height']} @{s['freq']}Hz | {s['scale']}%")
    detail = "  |  ".join(parts)
    return f"{mode}  |  {detail}" if mode else detail


def _recent_profile_summary(profile):
    """One-line summary for recent history (mode + resolutions)."""
    entries = _iter_profile_entries(profile)
    if not entries:
        return None
    mode = profile.get("mode_summary") or "Mode: unknown"
    parts = []
    for idx, s in enumerate(entries, start=1):
        parts.append(f"D{idx} {s['width']}×{s['height']} @{s['freq']}Hz")
    return f"{mode}  |  {'  |  '.join(parts)}"


def _recent_profile_signature(profile):
    """Comparable signature used to de-duplicate recent history entries."""
    entries = _iter_profile_entries(profile)
    if not entries:
        return None
    rows = []
    for s in entries:
        rows.append((int(s["width"]), int(s["height"]), int(s["freq"])))
    return (profile.get("mode_key"), tuple(rows))


def _record_recent_profile_from_current():
    """Capture current mode + resolution shape and store as most-recent."""
    try:
        current = _capture_profile_payload()

        current_sig = _recent_profile_signature(current)
        if current_sig is None:
            return

        history = _load_recent_profiles()
        normalized_history = []
        for entry in history:
            if not isinstance(entry, dict):
                continue
            if _recent_profile_signature(entry) is None:
                continue
            normalized_history.append(entry)

        deduped = [entry for entry in normalized_history if _recent_profile_signature(entry) != current_sig]
        deduped.insert(0, current)
        _save_recent_profiles(deduped[:RECENT_PROFILE_COUNT])
    except Exception:
        _logger.exception("Failed to record recent profile")


def _monitor_label(device_name):
    if not device_name:
        return "monitor"
    return device_name.replace("\\\\.\\", "")


def _monitor_id_for_device(device_name):
    """Stable-ish ID for active display source; falls back to GDI name."""
    sources = _get_display_sources()
    source = sources.get(device_name)
    if not source:
        return f"gdi:{device_name}"
    adapter_id, source_id = source
    return f"src:{adapter_id.HighPart}:{adapter_id.LowPart}:{source_id}"


def _capture_profile_entries():
    entries = []
    for dev in get_monitors():
        w, h, freq = get_current_resolution(dev)
        scale, _   = get_dpi_scale(dev)
        entries.append({
            "monitor_id": _monitor_id_for_device(dev),
            "monitor_name": dev,
            "width": w,
            "height": h,
            "freq": freq,
            "scale": scale,
        })
    return entries


def _capture_profile_payload():
    """Capture profile payload including display mode and per-monitor settings."""
    mode_info = _get_display_mode_info()
    return {
        "mode_key": mode_info.get("mode_key"),
        "mode_summary": mode_info.get("summary") or "Mode: unknown",
        "entries": _capture_profile_entries(),
    }


def _iter_profile_entries(profile):
    """Return normalized profile entries for both new and legacy formats."""
    if not profile:
        return []

    entries = profile.get("entries")
    if isinstance(entries, list):
        normalized = []
        for s in entries:
            if not isinstance(s, dict):
                continue
            try:
                normalized.append({
                    "monitor_id": s.get("monitor_id"),
                    "monitor_name": s.get("monitor_name"),
                    "width": int(s["width"]),
                    "height": int(s["height"]),
                    "freq": int(s["freq"]),
                    "scale": int(s["scale"]),
                })
            except Exception:
                continue
        return normalized

    # Legacy format: {"monitors": {"\\\\.\\DISPLAY1": {...}}}
    legacy = profile.get("monitors", {})
    normalized = []
    for dev, s in legacy.items():
        if not isinstance(s, dict):
            continue
        try:
            normalized.append({
                "monitor_id": None,
                "monitor_name": dev,
                "width": int(s["width"]),
                "height": int(s["height"]),
                "freq": int(s["freq"]),
                "scale": int(s["scale"]),
            })
        except Exception:
            continue
    return normalized


def _current_monitor_rows():
    rows = []
    for dev in get_monitors():
        w, h, freq = get_current_resolution(dev)
        scale, _   = get_dpi_scale(dev)
        rows.append({
            "monitor_id": _monitor_id_for_device(dev),
            "monitor_name": dev,
            "width": w,
            "height": h,
            "freq": freq,
            "scale": scale,
        })
    return rows


def _find_target_monitor(entry, current_by_id, current_by_name):
    monitor_id = entry.get("monitor_id")
    if monitor_id and monitor_id in current_by_id:
        return current_by_id[monitor_id]
    monitor_name = entry.get("monitor_name")
    if monitor_name and monitor_name in current_by_name:
        return current_by_name[monitor_name]
    return None


def _profile_matches_current(profile):
    """True when every monitor in the profile matches current settings."""
    entries = _iter_profile_entries(profile)
    if not entries:
        return False

    expected_mode = profile.get("mode_key")
    if expected_mode:
        current_mode = _get_display_mode_info().get("mode_key")
        if current_mode != expected_mode:
            return False

    current_rows = _current_monitor_rows()
    current_by_id = {row["monitor_id"]: row for row in current_rows}
    current_by_name = {row["monitor_name"]: row for row in current_rows}

    for entry in entries:
        target = _find_target_monitor(entry, current_by_id, current_by_name)
        if target is None:
            return False
        if (target["width"], target["height"], target["freq"], target["scale"]) != (
            entry["width"], entry["height"], entry["freq"], entry["scale"],
        ):
            return False
    return True


def _apply_profile(profile, on_applied=None):
    entries = _iter_profile_entries(profile)
    if not entries:
        _trace_event("Apply profile skipped: no entries")
        return False

    if on_applied is None:
        on_applied = lambda switched_mode, original_mode: None

    original_mode = _get_display_mode_info().get("mode_key")
    target_mode = profile.get("mode_key")
    _trace_event("Apply profile start | original_mode=%s target_mode=%s entries=%d", original_mode, target_mode, len(entries))
    switched_mode = False
    if target_mode and target_mode != original_mode:
        switched_mode = _switch_to_mode_key(target_mode, mode_summary=profile.get("mode_summary"))

    def _apply_entries():
        current_rows = _current_monitor_rows()
        current_by_id = {row["monitor_id"]: row for row in current_rows}
        current_by_name = {row["monitor_name"]: row for row in current_rows}

        for entry in entries:
            target = _find_target_monitor(entry, current_by_id, current_by_name)
            if target is None:
                _trace_event("Apply profile entry skipped: target not found | monitor_name=%s", entry.get("monitor_name"))
                continue
            dev = target["monitor_name"]
            apply_resolution(dev, entry["width"], entry["height"], entry["freq"])
            set_dpi_scale(dev, entry["scale"])
        _trace_event("Apply profile entries finished | switched_mode=%s", switched_mode)
        on_applied(switched_mode, original_mode)

    if switched_mode:
        # Keep the full apply flow on the caller thread; creating UI from
        # transient worker threads has caused hard crashes on Windows.
        time.sleep(1.1)
    _apply_entries()
    return True


def _apply_profile_with_confirm(profile, icon=None, mark_unsaved=False):
    """Apply mode-aware profile and show keep/revert confirmation."""
    _trace_event("Apply profile with confirm | mark_unsaved=%s", mark_unsaved)
    snap = capture_snapshot()

    def _after_apply(switched_mode, original_mode):
        def on_revert(s=snap, switched=switched_mode, om=original_mode):
            if switched and om:
                _switch_to_mode_key(om)
                threading.Timer(1.1, lambda: restore_snapshot(s)).start()
            else:
                restore_snapshot(s)

        show_revert_dialog(
            on_keep=lambda i=icon: _on_settings_kept(icon=i, mark_unsaved=mark_unsaved),
            on_revert=on_revert,
        )

    return _apply_profile(profile, on_applied=_after_apply)


def _clear_profiles():
    global _unsaved_change
    try:
        import shutil
        shutil.rmtree(CONFIG_DIR, ignore_errors=True)
        os.makedirs(CONFIG_DIR, exist_ok=True)
    except Exception:
        pass
    _unsaved_change = False


def _confirm_clear_profiles():
    """Return True only when user confirms profile deletion."""
    result = {"keep": False}

    def _run():
        root = None
        try:
            root = tk.Tk()
            root.title("Monitor Switcher")
            root.resizable(False, False)
            root.attributes("-topmost", True)
            root.configure(bg="#1e1e2e")

            outer = tk.Frame(root, bg="#1e1e2e", padx=20, pady=16)
            outer.pack()

            tk.Label(
                outer,
                text="Delete all saved profiles?\nThis cannot be undone.",
                font=("Segoe UI", 10),
                fg="#cdd6f4",
                bg="#1e1e2e",
                justify="center",
            ).pack(pady=(0, 12))

            def close_with(value):
                result["keep"] = value
                root.destroy()

            btn_row = tk.Frame(outer, bg="#1e1e2e")
            btn_row.pack()
            tk.Button(
                btn_row,
                text="Delete",
                width=12,
                bg="#f38ba8",
                fg="#1e1e2e",
                relief="flat",
                activebackground="#eba0ac",
                cursor="hand2",
                command=lambda: close_with(True),
            ).pack(side="left", padx=6)
            tk.Button(
                btn_row,
                text="Cancel",
                width=12,
                bg="#45475a",
                fg="#cdd6f4",
                relief="flat",
                activebackground="#585b70",
                cursor="hand2",
                command=lambda: close_with(False),
            ).pack(side="left", padx=6)

            root.protocol("WM_DELETE_WINDOW", lambda: close_with(False))
            root.update_idletasks()
            w = root.winfo_reqwidth()
            h = root.winfo_reqheight()
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            root.geometry(f"+{(sw - w) // 2}+{(sh - h) // 2}")
            root.mainloop()
        finally:
            if root is not None:
                try:
                    root.destroy()
                except Exception:
                    pass

    _run()
    return result["keep"]


def _save_current_to_slot(slot):
    global _unsaved_change
    profs = _load_profiles()
    profs[slot] = _capture_profile_payload()
    _save_profiles(profs)
    _unsaved_change = False


# ═══════════════════════════════════════════════════════════════════════════ #
# State helpers                                                               #
# ═══════════════════════════════════════════════════════════════════════════ #

# Snapshot of last-known state; updated after our own changes and on menu open
_last_known_state: dict = {}
_last_known_lock = threading.Lock()


def _current_state_summary():
    """Short string describing current resolution+scale for all monitors."""
    parts = []
    for dev in get_monitors():
        w, h, freq = get_current_resolution(dev)
        scale, _   = get_dpi_scale(dev)
        parts.append(f"{w}×{h} @{freq}Hz · {scale}%")
    return "  |  ".join(parts)


def _capture_state():
    state = {}
    for dev in get_monitors():
        w, h, freq = get_current_resolution(dev)
        scale, _   = get_dpi_scale(dev)
        state[dev] = (w, h, freq, scale)
    return state


def _on_settings_kept(icon=None, mark_unsaved=True):
    """Common post-confirmation state sync for successful display changes."""
    global _unsaved_change
    if mark_unsaved:
        _unsaved_change = True
    _record_recent_profile_from_current()
    with _last_known_lock:
        _last_known_state.update(_capture_state())
    try:
        if icon is not None:
            icon.title = f"Monitor Switcher  ·  {_current_state_summary()}"
    except Exception:
        _logger.exception("Failed to update tray tooltip after settings keep")


def _check_external_change(icon):
    """Call on every menu open. If Windows Settings changed something, mark unsaved."""
    global _unsaved_change, _last_known_state
    current = _capture_state()
    with _last_known_lock:
        changed = _last_known_state and current != _last_known_state
        _last_known_state = current
    if changed:
        _unsaved_change = True
    try:
        icon.title = f"Monitor Switcher  ·  {_current_state_summary()}"
    except Exception:
        _logger.exception("Failed to refresh tray tooltip on external change check")


def _refresh_display_state_for_menu():
    """Force a fresh hardware/topology read before building a tray menu."""
    try:
        with _source_cache_lock:
            _source_cache.clear()
        _get_display_sources(refresh=True)
    except Exception:
        _logger.exception("Failed to refresh display state cache for menu")


# ═══════════════════════════════════════════════════════════════════════════ #
# Display-change listener                                                     #
# ═══════════════════════════════════════════════════════════════════════════ #

def _start_display_change_listener(get_icon):
    """Spawn a hidden message-only window that listens for WM_DISPLAYCHANGE.

    Windows broadcasts WM_DISPLAYCHANGE whenever a monitor is connected,
    disconnected, or the resolution changes externally (e.g. USB-C dock swap).
    On receipt we:
      • Flush the stale display-source cache so the next DPI query is fresh.
      • Reset _last_known_state to the new topology so _check_external_change
        does not misfire and set the unsaved-change flag for a hardware event.
      • Refresh the tray tooltip immediately.

    get_icon: zero-argument callable that returns the current pystray icon (or None).
    """
    WM_DISPLAYCHANGE      = 0x007E
    WM_DESTROY            = 0x0002
    WM_POWERBROADCAST     = 0x0218
    WM_DEVICECHANGE       = 0x0219
    WM_TIMER              = 0x0113
    PBT_APMRESUMESUSPEND  = 0x0007
    PBT_APMRESUMEAUTOMATIC = 0x0012
    DBT_DEVNODES_CHANGED  = 0x0007
    PBT_POWERSETTINGCHANGE = 0x8013
    DEVICE_NOTIFY_WINDOW_HANDLE = 0x00000000
    REFRESH_TIMER_ID      = 1
    REFRESH_DELAY_MS      = 1200
    CLASS_NAME            = "MonitorSwitcherMsgWnd"

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    _WNDPROC_T = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    )

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize",        wintypes.UINT),
            ("style",         wintypes.UINT),
            ("lpfnWndProc",   _WNDPROC_T),
            ("cbClsExtra",    ctypes.c_int),
            ("cbWndExtra",    ctypes.c_int),
            ("hInstance",     wintypes.HANDLE),
            ("hIcon",         wintypes.HANDLE),
            ("hCursor",       wintypes.HANDLE),
            ("hbrBackground", wintypes.HANDLE),
            ("lpszMenuName",  wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm",       wintypes.HANDLE),
        ]

    def _refresh_state():
        # Flush stale display-source cache
        with _source_cache_lock:
            _source_cache.clear()
        # Reset last-known state to current topology
        with _last_known_lock:
            _last_known_state.clear()
            try:
                _last_known_state.update(_capture_state())
            except Exception:
                _logger.exception("Failed to capture state during listener refresh")
        # Refresh tray tooltip
        try:
            icon = get_icon()
            if icon is not None:
                icon.title = f"Monitor Switcher  ·  {_current_state_summary()}"
        except Exception:
            _logger.exception("Listener failed to refresh tray tooltip")

    def _schedule_refresh(hwnd):
        try:
            windll.user32.SetTimer(hwnd, REFRESH_TIMER_ID, REFRESH_DELAY_MS, None)
        except Exception:
            _logger.exception("Listener failed to schedule refresh timer")

    def _wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_DISPLAYCHANGE:
            _refresh_state()
            _schedule_refresh(hwnd)
            return 0
        if msg == WM_DEVICECHANGE and wparam == DBT_DEVNODES_CHANGED:
            _refresh_state()
            _schedule_refresh(hwnd)
            return 0
        if msg == WM_POWERBROADCAST:
            if wparam in (PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC, PBT_POWERSETTINGCHANGE):
                _refresh_state()
                _schedule_refresh(hwnd)
            return 1
        if msg == WM_TIMER and wparam == REFRESH_TIMER_ID:
            try:
                windll.user32.KillTimer(hwnd, REFRESH_TIMER_ID)
            except Exception:
                _logger.exception("Listener failed to kill refresh timer")
            _refresh_state()
            return 0
        if msg == WM_DESTROY:
            windll.user32.PostQuitMessage(0)
            return 0
        return windll.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _register_power_setting(hwnd, guid_text):
        try:
            guid = GUID()
            if windll.ole32.CLSIDFromString(guid_text, ctypes.byref(guid)) != 0:
                return None
            return windll.user32.RegisterPowerSettingNotification(
                hwnd,
                ctypes.byref(guid),
                DEVICE_NOTIFY_WINDOW_HANDLE,
            )
        except Exception:
            _logger.exception("Failed to register power setting notification")
            return None

    def _run():
        try:
            proc      = _WNDPROC_T(_wndproc)
            hinstance = windll.kernel32.GetModuleHandleW(None)
            wc = _WNDCLASSEXW()
            wc.cbSize        = ctypes.sizeof(wc)
            wc.lpfnWndProc   = proc
            wc.hInstance     = hinstance
            wc.lpszClassName = CLASS_NAME
            if not windll.user32.RegisterClassExW(ctypes.byref(wc)):
                return
            # HWND_MESSAGE (-3): message-only window, never shown on screen
            hwnd = windll.user32.CreateWindowExW(
                0, CLASS_NAME, None, 0,
                0, 0, 0, 0,
                ctypes.c_void_p(-3), None, hinstance, None,
            )
            if not hwnd:
                return

            # Best-effort registration: lid/display power events are useful on laptops.
            # Handles are intentionally kept alive for the lifetime of this thread.
            power_regs = []
            power_regs.append(_register_power_setting(hwnd, "{BA3E0F4D-B817-4094-A2D1-D56379E6A0F3}"))  # GUID_LIDSWITCH_STATE_CHANGE
            power_regs.append(_register_power_setting(hwnd, "{6FE69556-704A-47A0-8F24-C28D936FDA47}"))  # GUID_CONSOLE_DISPLAY_STATE

            msg = wintypes.MSG()
            while windll.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                windll.user32.TranslateMessage(ctypes.byref(msg))
                windll.user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            _logger.exception("Display change listener thread crashed")

    threading.Thread(target=_run, daemon=True).start()


# ═══════════════════════════════════════════════════════════════════════════ #
# Tray icon image                                                             #
# ═══════════════════════════════════════════════════════════════════════════ #

def make_icon():
    size = 64
    img  = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([4, 6, 60, 46], radius=4, fill=(30, 120, 220), outline=(255, 255, 255), width=2)
    draw.rectangle([8, 10, 56, 42], fill=(10, 40, 100))
    draw.rectangle([27, 46, 37, 54], fill=(200, 200, 200))
    draw.rectangle([18, 54, 46, 58], fill=(200, 200, 200))
    return img


# ═══════════════════════════════════════════════════════════════════════════ #
# Profiles popup (left-click)                                                 #
# ═══════════════════════════════════════════════════════════════════════════ #

def show_profiles_popup():
    """Small floating window near the tray showing the 3 profiles."""
    def _run():
        profiles = _load_profiles()
        root = tk.Tk()
        root.title("Quick Profiles")
        root.resizable(False, False)
        root.attributes("-topmost", True)
        root.configure(bg="#1e1e2e")

        tk.Label(
            root, text="Quick Profiles",
            font=("Segoe UI", 10, "bold"), fg="#89b4fa", bg="#1e1e2e",
        ).pack(padx=20, pady=(14, 6))

        for i, prof in enumerate(profiles):
            summary = _profile_summary(prof)
            active  = _profile_matches_current(prof)
            if summary:
                label = f"{'✓  ' if active else '     '}Profile {i + 1}\n      {summary}"
                state = "normal"
                bg    = "#313244"
            else:
                label = f"      Profile {i + 1}  (empty)"
                state = "disabled"
                bg    = "#181825"

            def make_apply(p=prof):
                def apply():
                    root.destroy()
                    if p is None:
                        return
                    _apply_profile_with_confirm(p, icon=None, mark_unsaved=False)
                return apply

            tk.Button(
                root, text=label, command=make_apply(),
                bg=bg, fg="#cdd6f4", relief="flat", anchor="w",
                justify="left", padx=12, pady=5,
                activebackground="#45475a", cursor="hand2",
                state=state,
            ).pack(fill="x", padx=12, pady=2)

        tk.Button(
            root, text="Close", command=root.destroy,
            bg="#45475a", fg="#cdd6f4", relief="flat",
            activebackground="#585b70", cursor="hand2",
        ).pack(padx=12, pady=(8, 12), fill="x")

        root.bind("<Escape>", lambda e: root.destroy())
        root.protocol("WM_DELETE_WINDOW", root.destroy)

        root.update_idletasks()
        w  = root.winfo_reqwidth()
        h  = root.winfo_reqheight()
        sw = root.winfo_screenwidth()
        sh = root.winfo_screenheight()
        # Place just above the taskbar in the bottom-right corner
        root.geometry(f"+{sw - w - 20}+{sh - h - 60}")
        root.mainloop()

    threading.Thread(target=_run, daemon=True).start()


# ═══════════════════════════════════════════════════════════════════════════ #
# Dynamic menu builder                                                        #
# ═══════════════════════════════════════════════════════════════════════════ #


def _build_profiles_menu(icon):
    """Left-click menu: current state, last-used snapshots, and saved profiles."""
    try:
        _refresh_display_state_for_menu()
        _check_external_change(icon)
        profiles = _load_profiles()
        monitors = get_monitors()
        multi    = len(monitors) > 1
        items    = []

        # Current settings header
        for idx, dev in enumerate(monitors):
            try:
                w, h, freq = get_current_resolution(dev)
                scale, _   = get_dpi_scale(dev)
                label = f"Display {idx+1}: {w}×{h}  {freq}Hz  ·  {scale}%" if multi else f"{w}×{h}  {freq}Hz  ·  {scale}%"
            except Exception:
                label = f"Display {idx+1}: (error reading settings)" if multi else "(error reading settings)"
            items.append(pystray.MenuItem(f"  {label}", lambda icon, item: None, enabled=False))
        mode_info = _get_display_mode_info()
        items.append(pystray.MenuItem(f"  {mode_info['summary']}", lambda icon, item: None, enabled=False))
        items.append(pystray.Menu.SEPARATOR)

        recents = _load_recent_profiles()
        valid_recents = [p for p in recents if _recent_profile_signature(p) is not None][:RECENT_PROFILE_COUNT]
        if valid_recents:
            items.append(pystray.MenuItem("  Last used", lambda icon, item: None, enabled=False))
            for recent in valid_recents:
                summary = _recent_profile_summary(recent)
                if not summary:
                    continue

                def make_apply_recent(p=recent):
                    def action(icon, item):
                        _apply_profile_with_confirm(p, icon=icon, mark_unsaved=False)
                    return action

                items.append(pystray.MenuItem(f"    {summary}", make_apply_recent()))
        else:
            items.append(pystray.MenuItem("  Last used: (none)", lambda icon, item: None, enabled=False))

        items.append(pystray.Menu.SEPARATOR)

        filled = [(i, p) for i, p in enumerate(profiles) if p is not None]
        if filled:
            for i, prof in filled:
                active  = _profile_matches_current(prof)
                summary = _profile_summary(prof)
                caption = f"{'✓' if active else ' '} Profile {i + 1}:  {summary}"

                def make_apply(p=prof):
                    def action(icon, item):
                        _apply_profile_with_confirm(p, icon=icon, mark_unsaved=False)
                    return action
                items.append(pystray.MenuItem(caption, make_apply()))
        else:
            items.append(pystray.MenuItem("  (no profiles saved)", lambda icon, item: None, enabled=False))

        return pystray.Menu(*items)
    except Exception:
        _logger.exception("Failed to build left-click profiles menu")
        # Fallback menu if building fails
        return pystray.Menu(
            pystray.MenuItem("(menu error)", lambda icon, item: None, enabled=False),
            pystray.MenuItem("Quit", lambda icon, item: icon.stop()),
        )


def _build_full_menu(icon):
    global _unsaved_change
    try:
        _refresh_display_state_for_menu()
        _check_external_change(icon)
        profiles = _load_profiles()
        monitors = get_monitors()
        multi    = len(monitors) > 1
        items    = []

        # ── Current settings header ──────────────────────────────────────────── #
        cur_parts = []
        for idx, dev in enumerate(monitors):
            try:
                w, h, freq = get_current_resolution(dev)
                scale, _   = get_dpi_scale(dev)
                label = f"Display {idx+1}: {w}×{h}  {freq}Hz  ·  {scale}%" if multi else f"{w}×{h}  {freq}Hz  ·  {scale}%"
            except Exception:
                label = f"Display {idx+1}: (error reading settings)" if multi else "(error reading settings)"
            cur_parts.append(label)
        for part in cur_parts:
            items.append(pystray.MenuItem(f"  {part}", lambda icon, item: None, enabled=False))
        mode_info = _get_display_mode_info()
        items.append(pystray.MenuItem(f"  {mode_info['summary']}", lambda icon, item: None, enabled=False))
        items.append(pystray.Menu.SEPARATOR)

        # ── Saved profiles (at top) ─────────────────────────────────────────── #
        for i, prof in enumerate(profiles):
            summary = _profile_summary(prof)
            active  = _profile_matches_current(prof)
            caption = (
                f"{'✓' if active else ' '} Profile {i + 1}:  {summary}"
                if summary else
                f"  Profile {i + 1}  (empty)"
            )

            def make_apply_profile(p=prof):
                def action(icon, item):
                    if p is None:
                        return
                    _apply_profile_with_confirm(p, icon=icon, mark_unsaved=False)
                return action

            items.append(pystray.MenuItem(caption, make_apply_profile(), enabled=(prof is not None)))

        items.append(pystray.Menu.SEPARATOR)

        # ── Save to profile ─────────────────────────────────────────────────── #
        if _unsaved_change:
            items.append(pystray.MenuItem(
                "  💾 Unsaved changes — save a profile below",
                lambda icon, item: None,
                enabled=False,
            ))

        save_sub = []
        for i in range(PROFILE_COUNT):
            def make_save(slot=i):
                def action(icon, item):
                    _save_current_to_slot(slot)
                return action
            save_sub.append(pystray.MenuItem(f"Save as Profile {i + 1}", make_save()))

        items.append(pystray.MenuItem("Save to Profile  💾", pystray.Menu(*save_sub)))
        items.append(pystray.Menu.SEPARATOR)

        # ── Resolution + Scale — flat, one row per display ───────────────────── #
        for idx, dev in enumerate(monitors):
            try:
                cur_res             = get_current_resolution(dev)
                cur_scale, avail_sc = get_dpi_scale(dev)
                all_modes           = enumerate_resolutions(dev, preferred_only=True)
                suffix              = f" — Display {idx + 1}" if multi else ""

                # Resolution submenu
                res_items = []
                for w, h, freq in all_modes:
                    is_cur  = (w, h, freq) == cur_res
                    caption = f"{'✓' if is_cur else ' '} {w}×{h}  {freq} Hz"

                    def make_res(device=dev, rw=w, rh=h, rf=freq):
                        def action(icon, item):
                            try:
                                if (rw, rh, rf) == get_current_resolution(device):
                                    return
                                snap = capture_snapshot()
                                apply_resolution(device, rw, rh, rf)
                                def on_keep():
                                    _on_settings_kept(icon=icon, mark_unsaved=True)
                                show_revert_dialog(on_keep=on_keep, on_revert=lambda s=snap: restore_snapshot(s))
                            except Exception:
                                # Silently fail if resolution change fails
                                pass
                        return action
                    res_items.append(pystray.MenuItem(caption, make_res()))

                # Scale submenu
                scale_supported = _is_dpi_scale_supported(dev)
                scale_options = avail_sc if scale_supported else [cur_scale]
                scale_items   = []
                for pct in scale_options:
                    is_cur  = pct == cur_scale
                    caption = f"{'✓' if is_cur else ' '} {pct} %"

                    def make_scale(device=dev, scale=pct):
                        def action(icon, item):
                            try:
                                if scale == get_dpi_scale(device)[0]:
                                    return
                                snap = capture_snapshot()
                                if not set_dpi_scale(device, scale):
                                    return
                                def on_keep():
                                    _on_settings_kept(icon=icon, mark_unsaved=True)
                                show_revert_dialog(on_keep=on_keep, on_revert=lambda s=snap: restore_snapshot(s))
                            except Exception:
                                # Silently fail if scale change fails
                                pass
                        return action
                    scale_items.append(pystray.MenuItem(caption, make_scale()))

                if not scale_supported:
                    scale_items = [pystray.MenuItem("  (scale control unsupported on this display)", lambda icon, item: None, enabled=False)]

                items.append(pystray.MenuItem(f"Resolution{suffix}", pystray.Menu(*res_items)))
                items.append(pystray.MenuItem(f"Scale{suffix}",      pystray.Menu(*scale_items)))
            except Exception:
                # Skip this display if there's an error reading its settings
                pass

        items.append(pystray.Menu.SEPARATOR)

        def make_clear_action():
            def action(icon, item):
                if _confirm_clear_profiles():
                    _clear_profiles()
            return action

        def make_toggle_debug_logging_action():
            def action(icon, item):
                current = _is_debug_logging_enabled()
                new_value = not current
                _save_debug_logging_setting(new_value)
                _logger.warning(
                    "Debug logging setting updated | enabled=%s | restart required",
                    new_value,
                )
                _flush_log_handlers()
            return action

        more_sub = [
            pystray.MenuItem(f"Version {APP_VERSION}", lambda icon, item: None, enabled=False),
            pystray.MenuItem(
                "Debug Logging",
                make_toggle_debug_logging_action(),
                checked=lambda item: _is_debug_logging_enabled(),
            ),
            pystray.MenuItem("  (restart required)", lambda icon, item: None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Clear Saved Profiles...", make_clear_action()),
        ]
        items.append(pystray.MenuItem("System - Display", lambda icon, item: open_windows_display_settings()))
        available_displays, advanced_map = _get_connected_displays_for_mode()
        internal_dev, external_dev = _pick_internal_external_displays(available_displays)

        internal_techs = {
            DISPLAYCONFIG_OUTPUT_TECHNOLOGY_INTERNAL,
            DISPLAYCONFIG_OUTPUT_TECHNOLOGY_LVDS,
            DISPLAYCONFIG_OUTPUT_TECHNOLOGY_DISPLAYPORT_EMBEDDED,
            DISPLAYCONFIG_OUTPUT_TECHNOLOGY_UDI_EMBEDDED,
        }
        active_displays = get_display_devices(active_only=True)
        active_advanced_map = get_advanced_display_map(active_only=True)
        output_tech_map = _get_display_output_tech_map(active_only=True)
        mode_info = _get_display_mode_info(
            active_displays=active_displays,
            advanced_map=active_advanced_map,
            output_tech_map=output_tech_map,
        )
        current_mode_key = mode_info.get("mode_key")

        available_targets = _get_available_display_targets()
        external_targets = [
            target for target in available_targets
            if target.get("output_tech") not in internal_techs
        ]
        has_external = bool(external_targets)

        def label_for_device(dev, role):
            if not dev:
                return None
            info = advanced_map.get(dev, {})
            tech = info.get("output_tech")
            if role == "internal" and tech in internal_techs:
                return "Built-in display"

            if role == "internal":
                return "Built-in display"

            return info.get("vendor") or get_monitor_vendor(dev) or "External display"

        first_vendor = label_for_device(internal_dev, "internal") or "Display 1"
        second_vendor = None
        if external_targets:
            second_vendor = external_targets[0].get("vendor")
        if not second_vendor and has_external:
            second_vendor = label_for_device(external_dev, "external")
        second_vendor = second_vendor or "External display"

        def mode_caption(mode_key, text):
            mark = "✓" if current_mode_key == mode_key else " "
            return f"{mark} {text}"

        display_mode_sub = [
            pystray.MenuItem("Identify", lambda icon, item: show_identify_overlay(), enabled=bool(available_displays)),
            pystray.MenuItem("  (Windows may renumber displays after a mode switch)", lambda icon, item: None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(mode_caption("internal", f"Show only on Internal [{first_vendor}]"), lambda icon, item: _switch_display_mode_with_identify("/internal"), enabled=bool(internal_dev)),
            pystray.MenuItem(mode_caption("clone", "Duplicate these displays"), lambda icon, item: _switch_display_mode_with_identify("/clone"), enabled=has_external),
            pystray.MenuItem(mode_caption("extend", "Extend these displays"), lambda icon, item: _switch_display_mode_with_identify("/extend"), enabled=has_external),
            pystray.MenuItem(mode_caption("external", f"Show only on External [{second_vendor}]"), lambda icon, item: _switch_display_mode_with_identify("/external"), enabled=has_external),
        ]
        items.append(pystray.MenuItem("System - Display Mode", pystray.Menu(*display_mode_sub)))
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("More...", pystray.Menu(*more_sub)))
        items.append(pystray.MenuItem("Quit", lambda icon, item: icon.stop()))
        return pystray.Menu(*items)
    except Exception:
        _logger.exception("Failed to build full tray menu")
        # Fallback menu if building fails
        return pystray.Menu(
            pystray.MenuItem("(menu error)", lambda icon, item: None, enabled=False),
            pystray.MenuItem("Quit", lambda icon, item: icon.stop()),
        )


# ═══════════════════════════════════════════════════════════════════════════ #
# Entry point                                                                 #
# ═══════════════════════════════════════════════════════════════════════════ #

def main():
    _setup_logging()
    if _debug_logging_enabled:
        _setup_fault_logging()
    _install_exception_hooks()
    atexit.register(_on_process_exit)
    _start_heartbeat()

    # Single-instance guard: prevent duplicate tray icons/processes.
    mutex_name = "Local\\MonitorSwitcherSingleInstance"
    kernel32 = ctypes.windll.kernel32
    mutex = kernel32.CreateMutexW(None, False, mutex_name)
    if not mutex:
        _logger.error("CreateMutexW failed; aborting startup")
        return
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        _logger.info("Another MonitorSwitcher instance is already running; exiting")
        return

    # Declare per-monitor DPI awareness so Windows doesn't kill or virtualize
    # this process when the user changes the display scale.
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            _logger.exception("Failed to set process DPI awareness")

    # Subclass the Windows backend to intercept WM_LBUTTONUP (single left-click).
    # pystray's default=True only fires on double-click on Windows.
    try:
        import pystray._win32 as _win32_backend
        class _TrayIcon(_win32_backend.Icon):
            WM_LBUTTONUP = 0x0202
            WM_RBUTTONUP = 0x0205
            def _on_notify(self, wparam, lparam):
                try:
                    if lparam == self.WM_LBUTTONUP:
                        _trace_event("Tray left-click menu open start")
                        # Swap to profiles-only menu, show it (TrackPopupMenuEx is
                        # synchronous so it blocks until dismissed), then restore.
                        orig_menu = self.menu
                        self.menu = pystray.Menu(lambda: _build_profiles_menu(self))
                        self._update_menu()
                        super()._on_notify(wparam, self.WM_RBUTTONUP)
                        self.menu = orig_menu
                        self._update_menu()
                        _trace_event("Tray left-click menu open end")
                    else:
                        if lparam == self.WM_RBUTTONUP:
                            _trace_event("Tray right-click menu open")
                        super()._on_notify(wparam, lparam)
                except Exception:
                    _logger.exception("Tray notify handler failed (lparam=%s)", lparam)
    except Exception:
        _logger.exception("Failed to initialize pystray win32 backend; using default backend")
        _TrayIcon = pystray.Icon

    # Restart loop removed — let crashes surface naturally.
    icon = _TrayIcon(
        "MonitorSwitcher",
        make_icon(),
        f"Monitor Switcher  ·  {_current_state_summary()}",
    )
    icon.menu = pystray.Menu(lambda: _build_full_menu(icon))
    _start_display_change_listener(lambda: icon)
    _logger.info("Tray icon running")
    try:
        icon.run()
    finally:
        _heartbeat_stop.set()
        _logger.info("Tray icon stopped")
        _flush_log_handlers()


if __name__ == "__main__":
    main()
