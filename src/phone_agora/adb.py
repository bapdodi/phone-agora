"""ADB device discovery and health probing helpers."""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import time
from typing import Any


PACKAGE_NAME = re.compile(r"[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DEFAULT_COMMAND_TIMEOUT = 30.0


def validate_hygiene(hygiene: dict[str, Any]) -> None:
    if not isinstance(hygiene, dict):
        raise ValueError("hygiene must be an object")
    for field, value in hygiene.items():
        if field in ("wake", "home", "on_claim", "on_release"):
            if not isinstance(value, bool):
                raise ValueError(f"hygiene.{field} must be a boolean")
        elif field in ("force_stop", "clear_data"):
            if not isinstance(value, list) or not all(
                isinstance(package, str) and PACKAGE_NAME.fullmatch(package) for package in value
            ):
                raise ValueError(f"hygiene.{field} must be a list of Android package names")
        else:
            raise ValueError(f"unknown hygiene field: {field}")


def find_adb_binary() -> str:
    env_bin = os.environ.get("ADB_BIN")
    if env_bin and os.path.exists(env_bin):
        return env_bin
    in_path = shutil.which("adb")
    if in_path:
        return in_path
    sdk_home = os.environ.get("ANDROID_HOME") or os.path.expanduser("~/Android/Sdk")
    candidate = os.path.join(sdk_home, "platform-tools", "adb")
    if os.path.exists(candidate):
        return candidate
    return "adb"


def execute_adb(
    serial: str, args: list[str], timeout: float = DEFAULT_COMMAND_TIMEOUT,
) -> subprocess.CompletedProcess[bytes]:
    """Run ADB with a fixed device selector and separate binary output streams."""
    if not isinstance(args, list) or not args or not all(
        isinstance(arg, str) and "\0" not in arg for arg in args
    ):
        raise ValueError("ADB args must be a nonempty list of strings without NUL bytes")
    if not args[0] or args[0].startswith("-") or args[0] in {
        "connect", "disconnect", "pair", "start-server", "kill-server", "server",
    } or args[:2] == ["reconnect", "offline"] or args == ["reconnect"]:
        raise ValueError("ADB expects a device command without global options")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("ADB timeout must be a positive finite number")
    command = [find_adb_binary(), "-s", serial, *args]
    try:
        return subprocess.run(command, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        stderr = (exc.stderr or b"") + f"\nADB timed out after {timeout:g}s\n".encode()
        return subprocess.CompletedProcess(command, 124, exc.stdout or b"", stderr)
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, b"", f"ADB could not start: {exc}\n".encode())


def run_device_hygiene(serial: str, hygiene: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    """Apply configured actions within a single timeout budget."""
    validate_hygiene(hygiene)
    commands = []
    if hygiene.get("wake"):
        commands.append(["input", "keyevent", "KEYCODE_WAKEUP"])
    if hygiene.get("home"):
        commands.append(["input", "keyevent", "KEYCODE_HOME"])
    commands.extend(["am", "force-stop", pkg] for pkg in hygiene.get("force_stop", []))
    commands.extend(["pm", "clear", pkg] for pkg in hygiene.get("clear_data", []))
    if not commands:
        return {"ok": True, "status": "not_configured", "steps": []}

    deadline = time.monotonic() + timeout
    steps = []
    for command in commands:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        proc = execute_adb(serial, ["shell", *command], timeout=remaining)
        output = (proc.stdout + proc.stderr).decode("utf-8", errors="replace").strip()
        # Some Android versions print Failure for pm clear while exiting zero.
        ok = proc.returncode == 0 and (command[:2] != ["pm", "clear"] or proc.stdout.strip() == b"Success")
        steps.append({"args": command, "ok": ok, "exit_code": proc.returncode, "output": output})
        if proc.returncode in (124, 127):
            break
    ok = len(steps) == len(commands) and all(step["ok"] for step in steps)
    return {"ok": ok, "status": "completed" if ok else "failed", "steps": steps}


def capture_screenshot(serial: str, timeout: float = 8.0) -> bytes | None:
    """Capture a PNG directly from the device."""
    proc = execute_adb(serial, ["exec-out", "screencap", "-p"], timeout)
    if proc.returncode == 0 and proc.stdout.startswith(PNG_SIGNATURE):
        return proc.stdout
    return None


def _run_adb(args: list[str], timeout: float = 4.0) -> tuple[int, str]:
    adb = find_adb_binary()
    try:
        proc = subprocess.run(
            [adb, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        return 1, str(exc)


def list_adb_devices(timeout: float = 4.0) -> list[dict[str, str]]:
    """Return connected ADB devices from `adb devices -l`."""
    code, out = _run_adb(["devices", "-l"], timeout=timeout)
    if code != 0:
        return []
    devices: list[dict[str, str]] = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        model = ""
        for token in parts[2:]:
            if token.startswith("model:"):
                model = token.split(":", 1)[1].replace("_", " ")
        devices.append({"serial": serial, "adb_state": state, "model": model})
    return devices


def _parse_str(raw: str | None) -> str | None:
    if raw is None:
        return None
    val = raw.strip()
    if not val or val.lower() == "null":
        return None
    return val


def _parse_int(raw: str | None) -> int | None:
    val = _parse_str(raw)
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _parse_bool(raw: str | None) -> bool | None:
    val = _parse_str(raw)
    if val is None:
        return None
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return None


_SETTINGS_PROBE_CMD = (
    "printf 'timeout=%s\\n' \"$(settings get system screen_off_timeout 2>/dev/null)\"; "
    "printf 'stay_on=%s\\n' \"$(settings get global stay_on_while_plugged_in 2>/dev/null)\"; "
    "printf 'bright_mode=%s\\n' \"$(settings get system screen_brightness_mode 2>/dev/null)\"; "
    "printf 'bright=%s\\n' \"$(settings get system screen_brightness 2>/dev/null)\"; "
    "printf 'aod=%s\\n' \"$(settings get system aod_mode 2>/dev/null)\"; "
    "printf 'protect_batt=%s\\n' \"$(settings get global protect_battery 2>/dev/null)\"; "
    "printf 'fast_chg=%s\\n' \"$(settings get system adaptive_fast_charging 2>/dev/null)\"; "
    "printf 'super_fast=%s\\n' \"$(settings get system super_fast_charging 2>/dev/null)\"; "
    "printf 'adap_batt=%s\\n' \"$(settings get global adaptive_battery_management_enabled 2>/dev/null)\"; "
    "printf 'wifi_sleep=%s\\n' \"$(settings get global wifi_sleep_policy 2>/dev/null)\"; "
    "printf 'adb_wifi=%s\\n' \"$(settings get global adb_wifi_enabled 2>/dev/null)\"; "
    "printf 'always_vpn=%s\\n' \"$(settings get secure always_on_vpn_app 2>/dev/null)\"; "
    "printf 'deep=%s\\n' \"$(dumpsys deviceidle get deep 2>/dev/null)\"; "
    "printf 'ts_wl=%s\\n' \"$(dumpsys deviceidle whitelist 2>/dev/null | grep -c com.tailscale.ipn)\"; "
    "printf 'lock_off=%s\\n' \"$(locksettings get-disabled 2>/dev/null)\"; "
    "printf 'android=%s\\n' \"$(getprop ro.build.version.release 2>/dev/null)\""
)


def parse_device_settings_output(output: str) -> dict[str, Any]:
    """Parse key=value settings output from ADB shell into normalized fields."""
    raw: dict[str, str] = {}
    for line in output.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        raw[k.strip()] = v.strip()

    ts_count = _parse_int(raw.get("ts_wl"))
    parsed: dict[str, Any] = {
        "android_version": _parse_str(raw.get("android")),
        "screen_off_timeout_ms": _parse_int(raw.get("timeout")),
        "stay_on_while_plugged_in": _parse_int(raw.get("stay_on")),
        "brightness_mode": _parse_int(raw.get("bright_mode")),
        "brightness": _parse_int(raw.get("bright")),
        "aod_mode": _parse_int(raw.get("aod")),
        "protect_battery": _parse_int(raw.get("protect_batt")),
        "adaptive_fast_charging": _parse_int(raw.get("fast_chg")),
        "super_fast_charging": _parse_int(raw.get("super_fast")),
        "adaptive_battery": _parse_int(raw.get("adap_batt")),
        "wifi_sleep_policy": _parse_int(raw.get("wifi_sleep")),
        "adb_wifi_enabled": _parse_int(raw.get("adb_wifi")),
        "always_on_vpn": _parse_str(raw.get("always_vpn")),
        "doze_deep": _parse_str(raw.get("deep")),
        "tailscale_whitelisted": (ts_count > 0) if ts_count is not None else None,
        "lockscreen_disabled": _parse_bool(raw.get("lock_off")),
    }
    return {k: v for k, v in parsed.items() if v is not None}


def probe_device_settings(serial: str, timeout: float = 5.0) -> dict[str, Any]:
    """Read key screen, battery, and keep-alive settings for a connected device."""
    code, out = _run_adb(["-s", serial, "shell", _SETTINGS_PROBE_CMD], timeout=timeout)
    if code != 0 and not out:
        return {}
    return parse_device_settings_output(out)


def probe_device_health(serial: str, timeout: float = 4.0) -> dict[str, Any]:
    """Read battery level, temperature (C), screen wake state, and key settings for a serial."""
    health: dict[str, Any] = {"adb_online": False}
    code, state_out = _run_adb(["-s", serial, "get-state"], timeout=timeout)
    if code != 0 or state_out.strip() != "device":
        return health
    health["adb_online"] = True

    b_code, b_out = _run_adb(["-s", serial, "shell", "dumpsys", "battery"], timeout=timeout)
    if b_code == 0:
        lvl = re.search(r"level:\s*(\d+)", b_out)
        tmp = re.search(r"temperature:\s*(\d+)", b_out)
        ac = re.search(r"AC powered:\s*(true|false)", b_out)
        usb = re.search(r"USB powered:\s*(true|false)", b_out)
        if lvl:
            health["battery_pct"] = int(lvl.group(1))
        if tmp:
            health["temp_c"] = round(int(tmp.group(1)) / 10.0, 1)
        if ac or usb:
            health["charging"] = any(match is not None and match.group(1) == "true" for match in (ac, usb))

    p_code, p_out = _run_adb(["-s", serial, "shell", "dumpsys", "power"], timeout=timeout)
    if p_code == 0:
        m = re.search(r"mWakefulness=(\w+)", p_out)
        if m:
            health["screen_state"] = m.group(1)

    settings = probe_device_settings(serial, timeout=max(timeout, 5.0))
    if settings:
        health["settings"] = settings
    return health
