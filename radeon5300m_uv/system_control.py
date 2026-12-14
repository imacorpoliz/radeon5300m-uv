"""Read-only telemetry, validation, presets, and UPower helpers for fans, battery, and gaming."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from radeon5300m_uv import cpu_control

FAN_CONF_PATH = Path("/etc/t2-fancontrol/config.txt")
FAN_CONF_BAK_PATH = Path("/etc/t2-fancontrol/config.txt.bak")
FAN_SERVICE_NAME = "t2-fancontrol.service"
BAT0_DIR = Path("/sys/class/power_supply/BAT0")

GAMEMODE_CONF_PATH = Path.home() / ".config/gamemode.ini"
MANGOHUD_CONF_PATH = Path.home() / ".config/MangoHud/MangoHud.conf"
T2_HUD_METRIC_PATH = Path.home() / ".local/bin/t2-hud-metric"

MIN_SOAK_TEMP_C = 30
MAX_SOAK_TEMP_C = 100
MIN_COOLING_TIME_S = 0
MAX_COOLING_TIME_S = 600


@dataclass
class FanConfig:
    """Configuration schema matching `/etc/t2-fancontrol/config.txt` (config_version=2)."""

    automatic_control_enabled: bool = True
    autostart_enabled: bool = True
    system_temp_target_c: int = 58
    system_cooling_time_s: int = 5
    any_sensor_enabled: bool = False
    any_sensor_temp_c: int = 100
    curve_sensor_key: str = ""
    curve_t1: int = 50
    curve_s1: int = 15
    curve_t2: int = 72
    curve_s2: int = 40
    curve_t3: int = 92
    curve_s3: int = 80


FAN_PRESETS: dict[str, tuple[str, str, FanConfig]] = {
    "silent": (
        "Silent (Wall 68°C)",
        "Minimum RPM up to 62°C (68°C chassis wall), then a gentle 62:0 -> 80:22 -> 95:70 ramp.",
        FanConfig(
            system_temp_target_c=68,
            curve_t1=62,
            curve_s1=0,
            curve_t2=80,
            curve_s2=22,
            curve_t3=95,
            curve_s3=70,
        ),
    ),
    "balanced": (
        "Balanced (Wall 58°C)",
        "Recommended daily & gaming balance: 58°C chassis wall with smooth 50:15 -> 72:40 -> 92:80 ramp.",
        FanConfig(
            system_temp_target_c=58,
            curve_t1=50,
            curve_s1=15,
            curve_t2=72,
            curve_s2=40,
            curve_t3=92,
            curve_s3=80,
        ),
    ),
    "gaming": (
        "Gaming (Wall 54°C)",
        "Proactive cooling (54°C wall, 45:25 -> 68:55 -> 88:95) to minimize sustained thermal soak.",
        FanConfig(
            system_temp_target_c=54,
            curve_t1=45,
            curve_s1=25,
            curve_t2=68,
            curve_s2=55,
            curve_t3=88,
            curve_s3=95,
        ),
    ),
    "factory": (
        "Factory (Wall 45°C)",
        "Upstream default (45°C wall, 0:10 -> 70:25 -> 95:65) — often keeps fans near max RPM.",
        FanConfig(
            system_temp_target_c=45,
            curve_t1=0,
            curve_s1=10,
            curve_t2=70,
            curve_s2=25,
            curve_t3=95,
            curve_s3=65,
        ),
    ),
}


def identify_fan_preset(cfg: FanConfig) -> tuple[str | None, str]:
    """Identify matching FAN_PRESETS entry, Native Apple SMC, or Custom Curve."""
    if not cfg.automatic_control_enabled:
        return None, "Native Apple SMC"
    for key, (title, _desc, pcfg) in FAN_PRESETS.items():
        if cfg == pcfg or (
            not cfg.any_sensor_enabled
            and not pcfg.any_sensor_enabled
            and cfg.automatic_control_enabled == pcfg.automatic_control_enabled
            and cfg.system_temp_target_c == pcfg.system_temp_target_c
            and cfg.system_cooling_time_s == pcfg.system_cooling_time_s
            and cfg.curve_sensor_key == pcfg.curve_sensor_key
            and cfg.curve_t1 == pcfg.curve_t1
            and cfg.curve_s1 == pcfg.curve_s1
            and cfg.curve_t2 == pcfg.curve_t2
            and cfg.curve_s2 == pcfg.curve_s2
            and cfg.curve_t3 == pcfg.curve_t3
            and cfg.curve_s3 == pcfg.curve_s3
        ):
            return key, title
    return None, "Custom Curve"


def validate_fan_config(cfg: FanConfig) -> tuple[list[str], list[str]]:
    """Validate FanConfig fields and return `(errors, warnings)`."""
    errors: list[str] = []
    warnings: list[str] = []

    int_fields = (
        "system_temp_target_c",
        "system_cooling_time_s",
        "any_sensor_temp_c",
        "curve_t1",
        "curve_s1",
        "curve_t2",
        "curve_s2",
        "curve_t3",
        "curve_s3",
    )
    for name in int_fields:
        val = getattr(cfg, name)
        if not isinstance(val, int) or isinstance(val, bool):
            errors.append(f"{name} must be an integer.")
    if errors:
        return errors, warnings

    if not (MIN_SOAK_TEMP_C <= cfg.system_temp_target_c <= MAX_SOAK_TEMP_C):
        errors.append(
            f"Chassis target temp {cfg.system_temp_target_c}°C is outside "
            f"[{MIN_SOAK_TEMP_C}; {MAX_SOAK_TEMP_C}]°C."
        )
    if not (MIN_COOLING_TIME_S <= cfg.system_cooling_time_s <= MAX_COOLING_TIME_S):
        errors.append(
            f"Overrun cooling time {cfg.system_cooling_time_s}s is outside "
            f"[{MIN_COOLING_TIME_S}; {MAX_COOLING_TIME_S}]s."
        )
    if not (0 <= cfg.any_sensor_temp_c <= MAX_SOAK_TEMP_C):
        errors.append(
            f"Any-sensor threshold {cfg.any_sensor_temp_c}°C is outside [0; {MAX_SOAK_TEMP_C}]°C."
        )

    for label, temp_val in (("t1", cfg.curve_t1), ("t2", cfg.curve_t2), ("t3", cfg.curve_t3)):
        if not (0 <= temp_val <= MAX_SOAK_TEMP_C):
            errors.append(f"Curve temp {label}={temp_val}°C is outside [0; {MAX_SOAK_TEMP_C}]°C.")

    if not (cfg.curve_t1 < cfg.curve_t2 < cfg.curve_t3) or cfg.curve_t3 < cfg.curve_t1 + 2:
        errors.append(
            f"Curve temps must strictly increase (t1={cfg.curve_t1} < t2={cfg.curve_t2} < t3={cfg.curve_t3}, t3 >= t1+2)."
        )

    for label, spd_val in (("s1", cfg.curve_s1), ("s2", cfg.curve_s2), ("s3", cfg.curve_s3)):
        if not (0 <= spd_val <= 100):
            errors.append(f"Curve speed {label}={spd_val}% is outside [0; 100]%.")

    if not (cfg.curve_s1 <= cfg.curve_s2 <= cfg.curve_s3):
        errors.append(
            f"Curve speeds must be non-decreasing (s1={cfg.curve_s1}% <= s2={cfg.curve_s2}% <= s3={cfg.curve_s3}%)."
        )

    if not errors:
        if cfg.system_temp_target_c <= 46 and cfg.automatic_control_enabled:
            warnings.append(
                f"Target <= 46°C commonly latches MBP16,1 fans near ~5000 RPM at idle (chassis mean ~43°C)."
            )
        if not cfg.automatic_control_enabled:
            warnings.append(
                "Custom fan curve is OFF — fans will be handed back to native Apple SMC control."
            )

    return errors, warnings


def fan_config_to_text(cfg: FanConfig) -> str:
    """Serialize FanConfig into `/etc/t2-fancontrol/config.txt` (config_version=2) format."""
    b = lambda v: "true" if v else "false"
    curve = f"{cfg.curve_t1}:{cfg.curve_s1},{cfg.curve_t2}:{cfg.curve_s2},{cfg.curve_t3}:{cfg.curve_s3}"
    lines = [
        "config_version=2",
        f"automatic_control_enabled={b(cfg.automatic_control_enabled)}",
        f"autostart_enabled={b(cfg.autostart_enabled)}",
        f"system_temp_target_c={int(cfg.system_temp_target_c)}",
        f"system_cooling_time_s={int(cfg.system_cooling_time_s)}",
        f"any_sensor_enabled={b(cfg.any_sensor_enabled)}",
        f"any_sensor_temp_c={int(cfg.any_sensor_temp_c)}",
        f"curve_sensor_key={cfg.curve_sensor_key}",
        f"custom_curve={curve}",
        "",
    ]
    return "\n".join(lines)


def _parse_bool(raw: str, default: bool) -> bool:
    low = raw.strip().lower()
    if low in ("true", "1", "yes", "on"):
        return True
    if low in ("false", "0", "no", "off"):
        return False
    return default


def _parse_int(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def fan_config_from_text(text: str) -> FanConfig:
    """Parse `/etc/t2-fancontrol/config.txt` into FanConfig."""
    kv: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        kv[k.strip()] = v.strip()

    defaults = FanConfig()
    pts: list[tuple[int, int]] = []
    if "custom_curve" in kv and kv["custom_curve"]:
        for item in kv["custom_curve"].split(","):
            item = item.strip()
            if ":" not in item:
                continue
            t_s, s_s = item.split(":", 1)
            try:
                pts.append((int(t_s.strip()), int(s_s.strip())))
            except ValueError:
                pass
    if len(pts) == 4:
        pts.sort(key=lambda pair: pair[0])
        pts.pop(1)
    if len(pts) != 3:
        pts = [
            (defaults.curve_t1, defaults.curve_s1),
            (defaults.curve_t2, defaults.curve_s2),
            (defaults.curve_t3, defaults.curve_s3),
        ]
    else:
        pts.sort(key=lambda pair: pair[0])

    return FanConfig(
        automatic_control_enabled=_parse_bool(
            kv.get("automatic_control_enabled", ""), defaults.automatic_control_enabled
        ),
        autostart_enabled=_parse_bool(kv.get("autostart_enabled", ""), defaults.autostart_enabled),
        system_temp_target_c=_parse_int(kv.get("system_temp_target_c"), defaults.system_temp_target_c),
        system_cooling_time_s=_parse_int(
            kv.get("system_cooling_time_s"), defaults.system_cooling_time_s
        ),
        any_sensor_enabled=_parse_bool(
            kv.get("any_sensor_enabled", ""), defaults.any_sensor_enabled
        ),
        any_sensor_temp_c=_parse_int(kv.get("any_sensor_temp_c"), defaults.any_sensor_temp_c),
        curve_sensor_key=kv.get("curve_sensor_key", defaults.curve_sensor_key),
        curve_t1=pts[0][0],
        curve_s1=pts[0][1],
        curve_t2=pts[1][0],
        curve_s2=pts[1][1],
        curve_t3=pts[2][0],
        curve_s3=pts[2][1],
    )


def fan_config_to_dict(cfg: FanConfig) -> dict[str, Any]:
    """Serialize FanConfig to JSON-compatible dict."""
    return asdict(cfg)


def fan_config_from_dict(data: dict[str, Any]) -> FanConfig:
    """Deserialize FanConfig from dict with type normalization."""
    defaults = FanConfig()
    return FanConfig(
        automatic_control_enabled=bool(
            data.get("automatic_control_enabled", defaults.automatic_control_enabled)
        ),
        autostart_enabled=bool(data.get("autostart_enabled", defaults.autostart_enabled)),
        system_temp_target_c=int(data.get("system_temp_target_c", defaults.system_temp_target_c)),
        system_cooling_time_s=int(data.get("system_cooling_time_s", defaults.system_cooling_time_s)),
        any_sensor_enabled=bool(data.get("any_sensor_enabled", defaults.any_sensor_enabled)),
        any_sensor_temp_c=int(data.get("any_sensor_temp_c", defaults.any_sensor_temp_c)),
        curve_sensor_key=str(data.get("curve_sensor_key", defaults.curve_sensor_key)),
        curve_t1=int(data.get("curve_t1", defaults.curve_t1)),
        curve_s1=int(data.get("curve_s1", defaults.curve_s1)),
        curve_t2=int(data.get("curve_t2", defaults.curve_t2)),
        curve_s2=int(data.get("curve_s2", defaults.curve_s2)),
        curve_t3=int(data.get("curve_t3", defaults.curve_t3)),
        curve_s3=int(data.get("curve_s3", defaults.curve_s3)),
    )


def read_live_fan_config(path: Path = FAN_CONF_PATH) -> FanConfig:
    """Read current `/etc/t2-fancontrol/config.txt` or return safe defaults."""
    text = cpu_control._read_text(path)
    if text is None:
        return FanConfig()
    try:
        return fan_config_from_text(text)
    except Exception:
        return FanConfig()


def set_upower_charge_threshold(enabled: bool) -> None:
    """Toggle GNOME/UPower native 80% battery charge threshold without root privileges."""
    arg = "true" if enabled else "false"
    subprocess.run(
        [
            "busctl",
            "call",
            "org.freedesktop.UPower",
            "/org/freedesktop/UPower/devices/battery_BAT0",
            "org.freedesktop.UPower.Device",
            "EnableChargeThreshold",
            "b",
            arg,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=5.0,
    )


def _find_t2smc_power_label(hwmon: Path | None, target_label: str) -> Path | None:
    if hwmon is None or not hwmon.is_dir():
        return None
    for lbl_path in sorted(hwmon.glob("power*_label")):
        if cpu_control._read_text(lbl_path) == target_label:
            inp = lbl_path.with_name(lbl_path.name[:-6] + "_input")
            if inp.exists():
                return inp
    return None


@dataclass
class SystemTelemetry:
    """Live telemetry snapshot for fans, chassis temps, battery limit, power, and gaming tools."""

    fan1_rpm: int | None = None
    fan2_rpm: int | None = None
    fan1_pct: int | None = None
    fan2_pct: int | None = None
    chassis_mean_temp_c: float | None = None
    hottest_smc_label: str | None = None
    hottest_smc_temp_c: float | None = None
    sys_power_w: float | None = None
    battery_capacity_pct: int | None = None
    battery_status: str | None = None
    battery_charge_end_threshold: int | None = None
    battery_limit_suspended: bool | None = None
    fancontrol_service_active: bool | None = None
    fan_backup_exists: bool = False
    gamemode_active: bool | None = None
    gamemode_conf_exists: bool = False
    mangohud_configured: bool = False


class SystemTelemetryReader:
    """Stateful read-only telemetry reader for T2 SMC fans/chassis, BAT0, GameMode, and MangoHud."""

    def __init__(self) -> None:
        self._t2smc_hwmon: Path | None = None
        self._pstr_path: Path | None = None
        self._last_service_check_ts: float = 0.0
        self._cached_fancontrol_active: bool | None = None
        self._cached_gamemode_active: bool | None = None

    @staticmethod
    def _fan_percent(rpm: int | None, min_rpm: int | None, max_rpm: int | None) -> int | None:
        if rpm is None or min_rpm is None or max_rpm is None or max_rpm <= min_rpm:
            return None
        pct = int(round((rpm - min_rpm) / (max_rpm - min_rpm) * 100.0))
        return max(0, min(100, pct))

    def _refresh_cached_services(self, now: float) -> None:
        if now - self._last_service_check_ts < 5.0 and self._cached_fancontrol_active is not None:
            return
        self._last_service_check_ts = now
        try:
            proc = subprocess.run(
                ["systemctl", "is-active", FAN_SERVICE_NAME],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if proc.stdout.strip():
                self._cached_fancontrol_active = proc.stdout.strip() == "active"
        except Exception:
            self._cached_fancontrol_active = None

        if shutil.which("gamemoded"):
            try:
                proc = subprocess.run(
                    ["gamemoded", "-s"],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    check=False,
                )
                out = (proc.stdout or "") + (proc.stderr or "")
                if out.strip():
                    self._cached_gamemode_active = "gamemode is active" in out.lower()
            except Exception:
                self._cached_gamemode_active = None
        else:
            self._cached_gamemode_active = None

    def read(self) -> SystemTelemetry:
        """Read current T2 fan speeds, chassis temps, battery threshold, and gaming status."""
        now = time.monotonic()
        self._refresh_cached_services(now)

        if self._t2smc_hwmon is None or not self._t2smc_hwmon.exists():
            self._t2smc_hwmon = cpu_control.find_t2smc_hwmon()
            self._pstr_path = _find_t2smc_power_label(self._t2smc_hwmon, "PSTR")

        fan1_rpm = fan2_rpm = fan1_pct = fan2_pct = None
        chassis_mean_temp_c: float | None = None
        hottest_lbl: str | None = None
        hottest_c: float | None = None
        sys_power_w: float | None = None
        bat_suspended: bool | None = None

        hw = self._t2smc_hwmon
        if hw is not None:
            fan1_rpm = cpu_control._read_int(hw / "fan1_input")
            fan2_rpm = cpu_control._read_int(hw / "fan2_input")
            fan1_pct = self._fan_percent(
                fan1_rpm,
                cpu_control._read_int(hw / "fan1_min"),
                cpu_control._read_int(hw / "fan1_max"),
            )
            fan2_pct = self._fan_percent(
                fan2_rpm,
                cpu_control._read_int(hw / "fan2_min"),
                cpu_control._read_int(hw / "fan2_max"),
            )

            non_cpu_temps: list[float] = []
            for inp in sorted(hw.glob("temp*_input")):
                raw_mc = cpu_control._read_int(inp)
                if raw_mc is None or raw_mc <= 0:
                    continue
                temp_c = raw_mc / 1000.0
                lbl_path = inp.with_name(inp.name[:-6] + "_label")
                lbl = cpu_control._read_text(lbl_path) or inp.stem
                if not lbl.startswith("TC"):
                    non_cpu_temps.append(temp_c)
                if hottest_c is None or temp_c > hottest_c:
                    hottest_c = round(temp_c, 1)
                    hottest_lbl = lbl
            if non_cpu_temps:
                chassis_mean_temp_c = round(sum(non_cpu_temps) / len(non_cpu_temps), 1)

            if self._pstr_path is not None:
                pstr_uw = cpu_control._read_int(self._pstr_path)
                if pstr_uw is not None and pstr_uw >= 0:
                    sys_power_w = round(pstr_uw / 1_000_000.0, 1)

            susp_raw = cpu_control._read_int(hw / "battery_charge_limit_suspended")
            if susp_raw is not None:
                bat_suspended = susp_raw != 0

        bat_cap = cpu_control._read_int(BAT0_DIR / "capacity")
        bat_status = cpu_control._read_text(BAT0_DIR / "status")
        bat_limit = cpu_control._read_int(BAT0_DIR / "charge_control_end_threshold")

        return SystemTelemetry(
            fan1_rpm=fan1_rpm,
            fan2_rpm=fan2_rpm,
            fan1_pct=fan1_pct,
            fan2_pct=fan2_pct,
            chassis_mean_temp_c=chassis_mean_temp_c,
            hottest_smc_label=hottest_lbl,
            hottest_smc_temp_c=hottest_c,
            sys_power_w=sys_power_w,
            battery_capacity_pct=bat_cap,
            battery_status=bat_status,
            battery_charge_end_threshold=bat_limit,
            battery_limit_suspended=bat_suspended,
            fancontrol_service_active=self._cached_fancontrol_active,
            fan_backup_exists=FAN_CONF_BAK_PATH.exists(),
            gamemode_active=self._cached_gamemode_active,
            gamemode_conf_exists=GAMEMODE_CONF_PATH.exists(),
            mangohud_configured=(
                MANGOHUD_CONF_PATH.exists() and os.access(T2_HUD_METRIC_PATH, os.X_OK)
            ),
        )
