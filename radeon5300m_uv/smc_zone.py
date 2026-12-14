"""Read-only reader for the T2 SMC power-zone sensors (shared CPU+GPU power budget)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

HWMON_ROOT = Path("/sys/class/hwmon")

_KEYS = {
    "adapter_w": "PDTR",
    "cpu_w": "PCPT",
    "gpu_w": "PG0R",
    "zone_now_w": "PZ0G",
    "zone_avg_w": "PZ0F",
    "zone_limit_w": "PZ0E",
    "zone_accum": "PZ0T",
}
_PLIMIT_IDLE = "00000000 00"


@dataclass
class ZoneSample:
    """One snapshot of SMC power sensors in watts; None when a sensor is unavailable."""

    adapter_w: float | None
    cpu_w: float | None
    gpu_w: float | None
    zone_now_w: float | None
    zone_avg_w: float | None
    zone_limit_w: float | None
    zone_accum: float | None
    plimit_active: bool


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except (OSError, ValueError):
        return None


def find_t2smc_hwmon(root: Path | None = None) -> Path | None:
    """Return the hwmon directory whose name is t2smc, or None."""
    root = HWMON_ROOT if root is None else root
    try:
        candidates = sorted(root.glob("hwmon*"))
    except OSError:
        return None
    for hw in candidates:
        if _read_text(hw / "name") == "t2smc":
            return hw
    return None


def _read_power_labels(hwmon: Path) -> dict[str, float]:
    values: dict[str, float] = {}
    for lbl_path in sorted(hwmon.glob("power*_label")):
        label = _read_text(lbl_path)
        raw = _read_text(lbl_path.with_name(lbl_path.name.replace("_label", "_input")))
        if not label or raw is None:
            continue
        try:
            values[label] = int(raw) / 1_000_000
        except ValueError:
            continue
    return values


def read_zone(hwmon: Path | None = None) -> ZoneSample | None:
    """Read the SMC power zone; None when no t2smc device exists."""
    if hwmon is None:
        hwmon = find_t2smc_hwmon()
    if hwmon is None or not hwmon.is_dir():
        return None
    values = _read_power_labels(hwmon)
    plimit = _read_text(hwmon / "smc_plimit_raw")
    return ZoneSample(
        **{field: values.get(key) for field, key in _KEYS.items()},
        plimit_active=plimit is not None and plimit != _PLIMIT_IDLE,
    )
