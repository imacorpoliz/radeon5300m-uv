"""Switch to the Quiet preset on battery and back to the last AC preset on AC.

A udev rule on the AC adapter starts the root wrapper through systemd-run (udev
must not run long jobs itself). The handler reads the adapter state from sysfs
at run time, so when several events race the last one still wins, and it acts
only when the power source actually changed since the last run.

State in STATE_DIR:
  last_source  "ac" or "battery", the source the handler last acted on
  ac_preset    the preset last chosen by hand while on AC (default: balanced)
"""

from __future__ import annotations

import fcntl
import os
import sys
from collections.abc import Callable
from pathlib import Path

STATE_DIR = Path("/var/lib/radeon5300m-uv")
ADAPTER_DIR = Path("/sys/class/power_supply/ADP1")
WRAPPER_PATH = Path("/usr/local/bin/mbp16-power-auto")
RULE_PATH = Path("/etc/udev/rules.d/85-mbp16-power-auto.rules")
BATTERY_PRESET = "quiet"
DEFAULT_AC_PRESET = "balanced"
AC_PRESETS = frozenset({"quiet", "balanced", "gaming", "battery"})


def rule_text() -> str:
    return (
        "# Installed by radeon5300m-uv (power_auto.py): Quiet on battery, last AC preset on AC.\n"
        'SUBSYSTEM=="power_supply", KERNEL=="ADP1", ACTION=="add|change", '
        f'RUN+="/usr/bin/systemd-run --no-block --collect --quiet {WRAPPER_PATH}"\n'
    )


WRAPPER_TEXT = f"""#!/usr/bin/python3 -I
# Installed by radeon5300m-uv (power_auto.py): run by udev on AC plug/unplug.
import sys
sys.path.insert(0, "/usr/local/lib/radeon5300m-uv")
from radeon5300m_uv import power_auto
raise SystemExit(power_auto.main())
"""


def on_ac(adapter_dir: Path = ADAPTER_DIR) -> bool | None:
    try:
        return (adapter_dir / "online").read_text(encoding="utf-8").strip() == "1"
    except OSError:
        return None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(value + "\n", encoding="utf-8")
    os.replace(tmp, path)


def remember_manual_choice(
    name: str, *, state_dir: Path = STATE_DIR, adapter_dir: Path = ADAPTER_DIR
) -> None:
    """Record a preset picked by hand; only choices made on AC are restored later."""
    if name in AC_PRESETS and on_ac(adapter_dir):
        _write(state_dir / "ac_preset", name)


def handle_power_change(
    *,
    state_dir: Path = STATE_DIR,
    adapter_dir: Path = ADAPTER_DIR,
    apply: Callable[[str], object],
) -> str | None:
    """Apply the preset for the current power source. Returns its name, or None if nothing to do."""
    ac = on_ac(adapter_dir)
    if ac is None:
        return None
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        source = "ac" if ac else "battery"
        if _read(state_dir / "last_source") == source:
            return None
        if ac:
            name = _read(state_dir / "ac_preset")
            if name not in AC_PRESETS:
                name = DEFAULT_AC_PRESET
        else:
            name = BATTERY_PRESET
        if ac and not _read(state_dir / "last_source"):
            name = None  # first run ever on AC: keep whatever preset is active now
        else:
            apply(name)
        _write(state_dir / "last_source", source)
        return name


def install(wrapper_path: Path = WRAPPER_PATH, rule_path: Path = RULE_PATH) -> None:
    for path, text, mode in ((wrapper_path, WRAPPER_TEXT, 0o755), (rule_path, rule_text(), 0o644)):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, mode)
        os.replace(tmp, path)


def main() -> int:
    if os.geteuid() != 0:
        print("Error: must run as root.", file=sys.stderr)
        return 1
    from radeon5300m_uv import preset_apply

    def apply(name: str) -> None:
        preset_apply.main_installed([name, "--auto"])

    name = handle_power_change(apply=apply)
    print(f"POWER_AUTO {name or 'unchanged'}", flush=True)
    return 0
