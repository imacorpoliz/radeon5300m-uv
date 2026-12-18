"""Read-only telemetry, validation, presets, and config helpers for Intel i7-9750H CPU control."""

from __future__ import annotations

import glob
import os
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

PL1_MIN_W = 10
PL1_MAX_W = 65
PL2_MIN_W = 15
PL2_MAX_W = 80
MIN_PERF_MIN = 17
MIN_PERF_MAX = 100
MAX_PERF_MIN = 18
MAX_PERF_MAX = 100

VALID_GOVERNORS = ("powersave", "performance")
VALID_EPPS = ("performance", "balance_performance", "balance_power", "power")
VALID_TUNED_PROFILES = ("balanced", "powersave", "throughput-performance")

CPU_CONF_PATH = Path("/etc/mbp16-cpu-power.conf")
CPU_SERVICE_NAME = "mbp16-cpu-power.service"
ZONEPOWERD_SERVICE_NAME = "t2-zonepowerd.service"

PSTATE_DIR = Path("/sys/devices/system/cpu/intel_pstate")
CPUFREQ_DIR = Path("/sys/devices/system/cpu/cpufreq")
RAPL_PKG_DIR = Path("/sys/class/powercap/intel-rapl:0")
TUNED_ACTIVE_PROFILE_PATH = Path("/etc/tuned/active_profile")


@dataclass
class CpuConfig:
    """Desired CPU frequency scaling, scheduler, and Intel RAPL power configuration."""

    pl1_watts: int = 35
    pl2_watts: int = 42
    turbo_enabled: bool = True
    hwp_dynamic_boost: bool = True
    max_perf_pct: int = 100
    min_perf_pct: int = 17
    governor: str = "powersave"
    epp: str = "balance_performance"
    tuned_profile: str = "balanced"


CPU_PRESETS: dict[str, tuple[str, str, CpuConfig]] = {
    "quiet": (
        "Quiet / Cool (15W / 20W, ~3.15 GHz)",
        "Caps single/burst clocks at ~3.15 GHz (70% P-state ceiling, HWP Dynamic Boost on, Turbo flag left on for t2-zonepowerd) at 15W/20W for snappy UI with low heat.",
        CpuConfig(
            pl1_watts=15,
            pl2_watts=20,
            turbo_enabled=True,
            hwp_dynamic_boost=True,
            max_perf_pct=70,
            min_perf_pct=17,
            governor="powersave",
            epp="balance_power",
            tuned_profile="balanced",
        ),
    ),
    "balanced": (
        "Balanced (45W / 55W, ~3.96 GHz V/F-clip)",
        "Intel 45W PL1 / 55W PL2 with 88% P-state V/F-clip (~3.96 GHz) and EPP performance for higher sustained all-core throughput at lower heat.",
        CpuConfig(
            pl1_watts=45,
            pl2_watts=55,
            turbo_enabled=True,
            hwp_dynamic_boost=True,
            max_perf_pct=88,
            min_perf_pct=17,
            governor="powersave",
            epp="performance",
            tuned_profile="balanced",
        ),
    ),
    "gaming": (
        "Gaming (35W / 45W, ~3.87 GHz V/F-clip)",
        "Gaming profile: 35W sustained, 45W burst, 86% P-state ceiling (~3.87 GHz V/F clipping), EPP performance on TuneD balanced.",
        CpuConfig(
            pl1_watts=35,
            pl2_watts=45,
            turbo_enabled=True,
            hwp_dynamic_boost=True,
            max_perf_pct=86,
            min_perf_pct=17,
            governor="powersave",
            epp="performance",
            tuned_profile="balanced",
        ),
    ),
    "battery": (
        "Battery Saver (18W / 25W, ~2.0 GHz)",
        "Caps CPU at ~2.0 GHz via 44% max P-state with Turbo ON (avoids t2-zonepowerd stale cap) on the TuneD powersave profile.",
        CpuConfig(
            pl1_watts=18,
            pl2_watts=25,
            turbo_enabled=True,
            hwp_dynamic_boost=False,
            max_perf_pct=44,
            min_perf_pct=17,
            governor="powersave",
            epp="power",
            tuned_profile="powersave",
        ),
    ),
}


def validate_cpu_config(cfg: CpuConfig) -> tuple[list[str], list[str]]:
    """Validate CpuConfig and return `(errors, warnings)`."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(cfg.pl1_watts, int) or isinstance(cfg.pl1_watts, bool):
        errors.append("PL1 sustained limit must be an integer.")
    elif cfg.pl1_watts < PL1_MIN_W or cfg.pl1_watts > PL1_MAX_W:
        errors.append(f"PL1 {cfg.pl1_watts} W is outside [{PL1_MIN_W}; {PL1_MAX_W}] W.")

    if not isinstance(cfg.pl2_watts, int) or isinstance(cfg.pl2_watts, bool):
        errors.append("PL2 burst limit must be an integer.")
    elif cfg.pl2_watts < PL2_MIN_W or cfg.pl2_watts > PL2_MAX_W:
        errors.append(f"PL2 {cfg.pl2_watts} W is outside [{PL2_MIN_W}; {PL2_MAX_W}] W.")

    if not errors and cfg.pl2_watts < cfg.pl1_watts:
        errors.append(f"PL2 burst ({cfg.pl2_watts} W) must be >= PL1 sustained ({cfg.pl1_watts} W).")

    if not isinstance(cfg.min_perf_pct, int) or isinstance(cfg.min_perf_pct, bool):
        errors.append("Min perf % must be an integer.")
    elif cfg.min_perf_pct < MIN_PERF_MIN or cfg.min_perf_pct > MIN_PERF_MAX:
        errors.append(
            f"Min perf {cfg.min_perf_pct}% is outside [{MIN_PERF_MIN}; {MIN_PERF_MAX}]%."
        )

    if not isinstance(cfg.max_perf_pct, int) or isinstance(cfg.max_perf_pct, bool):
        errors.append("Max perf % must be an integer.")
    elif cfg.max_perf_pct < MAX_PERF_MIN or cfg.max_perf_pct > MAX_PERF_MAX:
        errors.append(
            f"Max perf {cfg.max_perf_pct}% is outside [{MAX_PERF_MIN}; {MAX_PERF_MAX}]%."
        )

    if (
        isinstance(cfg.min_perf_pct, int)
        and isinstance(cfg.max_perf_pct, int)
        and cfg.min_perf_pct > cfg.max_perf_pct
    ):
        errors.append(
            f"Min perf ({cfg.min_perf_pct}%) cannot exceed Max perf ({cfg.max_perf_pct}%)."
        )

    if cfg.governor not in VALID_GOVERNORS:
        errors.append(f"Governor '{cfg.governor}' must be one of {VALID_GOVERNORS}.")
    if cfg.epp not in VALID_EPPS:
        errors.append(f"EPP '{cfg.epp}' must be one of {VALID_EPPS}.")
    if cfg.tuned_profile not in VALID_TUNED_PROFILES:
        errors.append(f"TuneD profile '{cfg.tuned_profile}' must be one of {VALID_TUNED_PROFILES}.")

    if not errors:
        if cfg.pl1_watts > 45:
            warnings.append(
                f"PL1 {cfg.pl1_watts} W exceeds Intel 45W spec; expect high temperatures and loud fans."
            )
        if cfg.pl2_watts > 65:
            warnings.append(f"PL2 {cfg.pl2_watts} W is aggressive for the thin MBP16,1 chassis.")
        if cfg.min_perf_pct >= 50:
            warnings.append(
                f"Min perf {cfg.min_perf_pct}% keeps idle CPU clocks unnecessarily high."
            )
        if cfg.governor == "performance" and cfg.epp != "performance":
            warnings.append(
                "With intel_pstate governor='performance', hardware P-state ignores non-performance EPP."
            )
        if cfg.tuned_profile == "throughput-performance":
            warnings.append(
                "TuneD 'throughput-performance' enforces performance bias on profile switches."
            )

    return errors, warnings


def cpu_config_to_dict(cfg: CpuConfig) -> dict[str, Any]:
    """Serialize CpuConfig to a JSON-compatible dictionary."""
    return asdict(cfg)


def cpu_config_from_dict(data: dict[str, Any]) -> CpuConfig:
    """Deserialize CpuConfig from a dictionary with type normalization."""
    defaults = CpuConfig()
    return CpuConfig(
        pl1_watts=int(data.get("pl1_watts", defaults.pl1_watts)),
        pl2_watts=int(data.get("pl2_watts", defaults.pl2_watts)),
        turbo_enabled=bool(data.get("turbo_enabled", defaults.turbo_enabled)),
        hwp_dynamic_boost=bool(data.get("hwp_dynamic_boost", defaults.hwp_dynamic_boost)),
        max_perf_pct=int(data.get("max_perf_pct", defaults.max_perf_pct)),
        min_perf_pct=int(data.get("min_perf_pct", defaults.min_perf_pct)),
        governor=str(data.get("governor", defaults.governor)),
        epp=str(data.get("epp", defaults.epp)),
        tuned_profile=str(data.get("tuned_profile", defaults.tuned_profile)),
    )


def cpu_config_to_env(cfg: CpuConfig) -> str:
    """Format CpuConfig as `/etc/mbp16-cpu-power.conf` shell env assignments."""
    no_turbo = 0 if cfg.turbo_enabled else 1
    hwp_dyn = 1 if cfg.hwp_dynamic_boost else 0
    lines = [
        "# Managed by mbp16-cpu-power / radeon5300m-uv CPU Control",
        f"PL1_W={int(cfg.pl1_watts)}",
        f"PL2_W={int(cfg.pl2_watts)}",
        f"NO_TURBO={no_turbo}",
        f"HWP_DYNAMIC_BOOST={hwp_dyn}",
        f"MAX_PERF_PCT={int(cfg.max_perf_pct)}",
        f"MIN_PERF_PCT={int(cfg.min_perf_pct)}",
        f"GOVERNOR={cfg.governor}",
        f"EPP={cfg.epp}",
        f"TUNED_PROFILE={cfg.tuned_profile}",
        "",
    ]
    return "\n".join(lines)


def cpu_config_from_env(text: str) -> CpuConfig:
    """Parse `/etc/mbp16-cpu-power.conf` env assignments into CpuConfig."""
    env: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        env[key] = val

    defaults = CpuConfig()
    no_turbo_raw = env.get("NO_TURBO")
    turbo_enabled = (
        int(no_turbo_raw) == 0
        if no_turbo_raw is not None and no_turbo_raw.lstrip("-").isdigit()
        else defaults.turbo_enabled
    )
    hwp_raw = env.get("HWP_DYNAMIC_BOOST")
    hwp_dyn = (
        int(hwp_raw) != 0
        if hwp_raw is not None and hwp_raw.lstrip("-").isdigit()
        else defaults.hwp_dynamic_boost
    )

    def _int_or(name: str, fallback: int) -> int:
        raw = env.get(name)
        if raw is None:
            return fallback
        try:
            return int(raw)
        except ValueError:
            return fallback

    return CpuConfig(
        pl1_watts=_int_or("PL1_W", defaults.pl1_watts),
        pl2_watts=_int_or("PL2_W", defaults.pl2_watts),
        turbo_enabled=turbo_enabled,
        hwp_dynamic_boost=hwp_dyn,
        max_perf_pct=_int_or("MAX_PERF_PCT", defaults.max_perf_pct),
        min_perf_pct=_int_or("MIN_PERF_PCT", defaults.min_perf_pct),
        governor=env.get("GOVERNOR", defaults.governor),
        epp=env.get("EPP", defaults.epp),
        tuned_profile=env.get("TUNED_PROFILE", defaults.tuned_profile),
    )


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def read_persisted_cpu_config(path: Path = CPU_CONF_PATH) -> CpuConfig | None:
    """Read `/etc/mbp16-cpu-power.conf` if present and parseable."""
    text = _read_text(path)
    if text is None:
        return None
    try:
        return cpu_config_from_env(text)
    except Exception:
        return None


def find_t2smc_hwmon(hwmon_root: Path = Path("/sys/class/hwmon")) -> Path | None:
    """Locate the hwmon directory exposing T2 SMC PLimit attributes."""
    if not hwmon_root.is_dir():
        return None
    try:
        for cand in sorted(hwmon_root.iterdir()):
            if (cand / "smc_cpu_floor").exists() or (cand / "smc_plimit_raw").exists():
                return cand
    except OSError:
        return None
    return None


def find_t2smc_cpu_power_input(hwmon: Path | None) -> Path | None:
    """Locate `t2smc` hwmon power*_input for CPU package telemetry (`PCPT` or `PC0R`)."""
    if hwmon is None or not hwmon.is_dir():
        return None
    for target in ("PCPT", "PC0R"):
        for lbl_path in sorted(hwmon.glob("power*_label")):
            if _read_text(lbl_path) == target:
                inp = lbl_path.with_name(lbl_path.name[:-6] + "_input")
                if inp.exists():
                    return inp
    return None


def find_t2smc_cpu_vcore_input(hwmon: Path | None) -> Path | None:
    """Locate `t2smc` hwmon in*_input for CPU core voltage (`VCAC`, mV)."""
    if hwmon is None or not hwmon.is_dir():
        return None
    for lbl_path in sorted(hwmon.glob("in*_label")):
        if _read_text(lbl_path) == "VCAC":
            inp = lbl_path.with_name(lbl_path.name[:-6] + "_input")
            if inp.exists():
                return inp
    return None


def identify_cpu_preset(cfg: CpuConfig) -> tuple[str | None, str]:
    """Match a CpuConfig against CPU_PRESETS, returning `(key, title)` or `(None, 'Custom')`."""
    for key, (title, _desc, preset_cfg) in CPU_PRESETS.items():
        if cfg == preset_cfg:
            return key, title
    return None, "Custom"


def find_pkg_temp_path(thermal_root: Path = Path("/sys/class/thermal")) -> Path | None:
    """Locate `/sys/class/thermal/thermal_zone*/temp` for `x86_pkg_temp`."""
    if not thermal_root.is_dir():
        return None
    try:
        for zone in sorted(thermal_root.glob("thermal_zone*")):
            if _read_text(zone / "type") == "x86_pkg_temp" and (zone / "temp").exists():
                return zone / "temp"
    except OSError:
        return None
    return None


@dataclass
class CpuTelemetry:
    """Live CPU frequency, power, thermal, and T2 zonepowerd telemetry snapshot."""

    core_cur_mhz: list[int]
    avg_cur_mhz: float | None = None
    max_cur_mhz: int | None = None
    min_cur_mhz: int | None = None
    scaling_max_mhz: int | None = None
    cpuinfo_max_mhz: int | None = None
    base_freq_mhz: int | None = None
    turbo_enabled: bool | None = None
    hwp_dynamic_boost: bool | None = None
    min_perf_pct: int | None = None
    max_perf_pct: int | None = None
    governor: str | None = None
    epp: str | None = None
    tuned_profile: str | None = None
    pl1_watts: float | None = None
    pl2_watts: float | None = None
    pl1_window_s: float | None = None
    pkg_power_w: float | None = None
    vcore_mv: float | None = None
    pkg_temp_c: float | None = None
    smc_cpu_floor: str | None = None
    smc_plimit_raw: str | None = None
    zonepowerd_active: bool | None = None
    zonepowerd_stale_cap: bool = False
    persisted_conf_present: bool = False
    error: str | None = None


class CpuTelemetryReader:
    """Stateful read-only CPU telemetry sampler computing live RAPL power watts."""

    def __init__(self) -> None:
        self._last_energy_uj: int | None = None
        self._last_energy_ts: float | None = None
        self._max_energy_range_uj: int | None = None
        self._last_zonepower_check_ts: float = 0.0
        self._cached_zonepowerd_active: bool | None = None
        self._pkg_temp_path: Path | None = None
        self._t2smc_hwmon: Path | None = None
        self._smc_cpu_pwr_path: Path | None = None
        self._smc_cpu_vcore_path: Path | None = None

    def _is_zonepowerd_active(self, now: float) -> bool | None:
        if now - self._last_zonepower_check_ts >= 5.0 or self._cached_zonepowerd_active is None:
            self._last_zonepower_check_ts = now
            try:
                proc = subprocess.run(
                    ["systemctl", "is-active", ZONEPOWERD_SERVICE_NAME],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    check=False,
                )
                out = proc.stdout.strip()
                if out:
                    self._cached_zonepowerd_active = out == "active"
            except Exception:
                self._cached_zonepowerd_active = None
        return self._cached_zonepowerd_active

    def read(self) -> CpuTelemetry:
        """Read current CPU clocks, limits, temperature, RAPL power, and T2 status."""
        now = time.monotonic()

        def _policy_num(key: str) -> int:
            name = os.path.basename(key)
            suffix = name[len("policy") :]
            return int(suffix) if suffix.isdigit() else 999

        policy_dirs = [Path(p) for p in sorted(glob.glob(str(CPUFREQ_DIR / "policy*")), key=_policy_num)]
        core_mhz: list[int] = []
        for pol in policy_dirs:
            khz = _read_int(pol / "scaling_cur_freq")
            if khz is not None:
                core_mhz.append(int(round(khz / 1000.0)))

        policy0 = policy_dirs[0] if policy_dirs else CPUFREQ_DIR / "policy0"
        scaling_max_khz = _read_int(policy0 / "scaling_max_freq")
        cpuinfo_max_khz = _read_int(policy0 / "cpuinfo_max_freq")
        base_freq_khz = _read_int(policy0 / "base_frequency")

        scaling_max_mhz = int(round(scaling_max_khz / 1000.0)) if scaling_max_khz else None
        cpuinfo_max_mhz = int(round(cpuinfo_max_khz / 1000.0)) if cpuinfo_max_khz else None
        base_freq_mhz = int(round(base_freq_khz / 1000.0)) if base_freq_khz else None

        no_turbo = _read_int(PSTATE_DIR / "no_turbo")
        turbo_enabled = (no_turbo == 0) if no_turbo is not None else None
        hwp_raw = _read_int(PSTATE_DIR / "hwp_dynamic_boost")
        hwp_dynamic_boost = (hwp_raw != 0) if hwp_raw is not None else None
        min_perf_pct = _read_int(PSTATE_DIR / "min_perf_pct")
        max_perf_pct = _read_int(PSTATE_DIR / "max_perf_pct")

        governor = _read_text(policy0 / "scaling_governor")
        epp = _read_text(policy0 / "energy_performance_preference")
        tuned_profile = _read_text(TUNED_ACTIVE_PROFILE_PATH)

        pl1_uw = _read_int(RAPL_PKG_DIR / "constraint_0_power_limit_uw")
        pl2_uw = _read_int(RAPL_PKG_DIR / "constraint_1_power_limit_uw")
        pl1_win_us = _read_int(RAPL_PKG_DIR / "constraint_0_time_window_us")
        pl1_watts = round(pl1_uw / 1_000_000.0, 1) if pl1_uw is not None else None
        pl2_watts = round(pl2_uw / 1_000_000.0, 1) if pl2_uw is not None else None
        pl1_window_s = round(pl1_win_us / 1_000_000.0, 2) if pl1_win_us is not None else None

        if self._pkg_temp_path is None or not self._pkg_temp_path.exists():
            self._pkg_temp_path = find_pkg_temp_path()
        pkg_temp_mc = _read_int(self._pkg_temp_path) if self._pkg_temp_path else None
        pkg_temp_c = round(pkg_temp_mc / 1000.0, 1) if pkg_temp_mc is not None else None

        if self._t2smc_hwmon is None or not self._t2smc_hwmon.exists():
            self._t2smc_hwmon = find_t2smc_hwmon()
            self._smc_cpu_pwr_path = find_t2smc_cpu_power_input(self._t2smc_hwmon)
            self._smc_cpu_vcore_path = find_t2smc_cpu_vcore_input(self._t2smc_hwmon)
        smc_cpu_floor = _read_text(self._t2smc_hwmon / "smc_cpu_floor") if self._t2smc_hwmon else None
        smc_plimit_raw = _read_text(self._t2smc_hwmon / "smc_plimit_raw") if self._t2smc_hwmon else None

        vcore_mv: float | None = None
        if self._smc_cpu_vcore_path is not None:
            raw_v = _read_int(self._smc_cpu_vcore_path)
            if raw_v is not None and 100 <= raw_v <= 2500:
                vcore_mv = float(raw_v)

        pkg_power_w: float | None = None
        cur_energy_uj = _read_int(RAPL_PKG_DIR / "energy_uj")
        if cur_energy_uj is not None:
            if self._max_energy_range_uj is None:
                self._max_energy_range_uj = _read_int(RAPL_PKG_DIR / "max_energy_range_uj")
            if self._last_energy_uj is not None and self._last_energy_ts is not None:
                dt = now - self._last_energy_ts
                if dt > 0.05:
                    delta_uj = cur_energy_uj - self._last_energy_uj
                    if delta_uj < 0 and self._max_energy_range_uj:
                        delta_uj += self._max_energy_range_uj
                    if delta_uj >= 0:
                        pkg_power_w = round((delta_uj / 1_000_000.0) / dt, 1)
            self._last_energy_uj = cur_energy_uj
            self._last_energy_ts = now
        elif self._smc_cpu_pwr_path is not None:
            smc_uw = _read_int(self._smc_cpu_pwr_path)
            if smc_uw is not None and smc_uw >= 0:
                pkg_power_w = round(smc_uw / 1_000_000.0, 1)

        zonepowerd_active = self._is_zonepowerd_active(now)
        stale_cap = bool(
            zonepowerd_active
            and turbo_enabled
            and scaling_max_mhz is not None
            and cpuinfo_max_mhz is not None
            and scaling_max_mhz < cpuinfo_max_mhz - 50
            and (smc_plimit_raw or "").startswith("00000000")
        )

        return CpuTelemetry(
            core_cur_mhz=core_mhz,
            avg_cur_mhz=round(sum(core_mhz) / len(core_mhz), 0) if core_mhz else None,
            max_cur_mhz=max(core_mhz) if core_mhz else None,
            min_cur_mhz=min(core_mhz) if core_mhz else None,
            scaling_max_mhz=scaling_max_mhz,
            cpuinfo_max_mhz=cpuinfo_max_mhz,
            base_freq_mhz=base_freq_mhz,
            turbo_enabled=turbo_enabled,
            hwp_dynamic_boost=hwp_dynamic_boost,
            min_perf_pct=min_perf_pct,
            max_perf_pct=max_perf_pct,
            governor=governor,
            epp=epp,
            tuned_profile=tuned_profile,
            pl1_watts=pl1_watts,
            pl2_watts=pl2_watts,
            pl1_window_s=pl1_window_s,
            pkg_power_w=pkg_power_w,
            vcore_mv=vcore_mv,
            pkg_temp_c=pkg_temp_c,
            smc_cpu_floor=smc_cpu_floor,
            smc_plimit_raw=smc_plimit_raw,
            zonepowerd_active=zonepowerd_active,
            zonepowerd_stale_cap=stale_cap,
            persisted_conf_present=CPU_CONF_PATH.exists(),
        )


def read_live_cpu_config(reader: CpuTelemetryReader | None = None) -> CpuConfig:
    """Build a valid CpuConfig reflecting current live sysfs and TuneD settings."""
    t = (reader if reader is not None else CpuTelemetryReader()).read()
    defaults = CpuConfig()

    pl1 = int(round(t.pl1_watts)) if t.pl1_watts is not None else defaults.pl1_watts
    pl1 = max(PL1_MIN_W, min(PL1_MAX_W, pl1))

    pl2 = int(round(t.pl2_watts)) if t.pl2_watts is not None else defaults.pl2_watts
    pl2 = max(PL2_MIN_W, min(PL2_MAX_W, pl2))
    pl2 = max(pl1, pl2)

    max_pct = t.max_perf_pct if t.max_perf_pct is not None else defaults.max_perf_pct
    max_pct = max(MAX_PERF_MIN, min(MAX_PERF_MAX, max_pct))

    min_pct = t.min_perf_pct if t.min_perf_pct is not None else defaults.min_perf_pct
    min_pct = max(MIN_PERF_MIN, min(MIN_PERF_MAX, min_pct))
    min_pct = min(min_pct, max_pct)

    gov = t.governor if t.governor in VALID_GOVERNORS else defaults.governor
    epp = t.epp if t.epp in VALID_EPPS else defaults.epp
    tuned = t.tuned_profile if t.tuned_profile in VALID_TUNED_PROFILES else defaults.tuned_profile

    return CpuConfig(
        pl1_watts=pl1,
        pl2_watts=pl2,
        turbo_enabled=t.turbo_enabled if t.turbo_enabled is not None else defaults.turbo_enabled,
        hwp_dynamic_boost=(
            t.hwp_dynamic_boost if t.hwp_dynamic_boost is not None else defaults.hwp_dynamic_boost
        ),
        max_perf_pct=max_pct,
        min_perf_pct=min_pct,
        governor=gov,
        epp=epp,
        tuned_profile=tuned,
    )
