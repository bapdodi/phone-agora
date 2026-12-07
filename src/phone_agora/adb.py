"""ADB device discovery and health probing helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Any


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


def probe_device_health(serial: str, timeout: float = 4.0) -> dict[str, Any]:
    """Read battery level, temperature (C), and screen wake state for a serial."""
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
    return health
