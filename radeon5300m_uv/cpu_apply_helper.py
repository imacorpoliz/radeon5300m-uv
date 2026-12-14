"""Privileged helper to apply Intel CPU power, Turbo Boost, and TuneD settings."""

from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Allow running directly via `pkexec python3 .../cpu_apply_helper.py`
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from radeon5300m_uv import cpu_control  # noqa: E402

CPU_BOOT_SCRIPT_PATH = Path("/usr/local/sbin/mbp16-cpu-power")
CPU_BOOT_UNIT_PATH = Path("/etc/systemd/system") / cpu_control.CPU_SERVICE_NAME

_CPU_BOOT_SCRIPT = """#!/usr/bin/env bash
set -euo pipefail

CONF_FILE="/etc/mbp16-cpu-power.conf"
PSTATE_DIR="/sys/devices/system/cpu/intel_pstate"
CPUFREQ_DIR="/sys/devices/system/cpu/cpufreq"
RAPL_DIR="/sys/class/powercap/intel-rapl:0"

PL1_W=35
PL2_W=42
NO_TURBO=0
HWP_DYNAMIC_BOOST=1
MAX_PERF_PCT=100
MIN_PERF_PCT=17
GOVERNOR="powersave"
EPP="balance_performance"
TUNED_PROFILE="balanced"

if [[ -r "${CONF_FILE}" ]]; then
    # shellcheck source=/dev/null
    source "${CONF_FILE}"
fi

if [[ -n "${TUNED_PROFILE:-}" ]] && command -v tuned-adm >/dev/null 2>&1; then
    active_profile="$(cat /etc/tuned/active_profile 2>/dev/null || true)"
    if [[ "${active_profile}" != "${TUNED_PROFILE}" ]]; then
        tuned-adm profile "${TUNED_PROFILE}" || true
    fi
fi

if [[ -w "${PSTATE_DIR}/no_turbo" ]]; then
    printf '%s\\n' "${NO_TURBO}" > "${PSTATE_DIR}/no_turbo"
fi

if [[ -w "${PSTATE_DIR}/hwp_dynamic_boost" ]]; then
    printf '%s\\n' "${HWP_DYNAMIC_BOOST}" > "${PSTATE_DIR}/hwp_dynamic_boost"
fi

if [[ -w "${PSTATE_DIR}/max_perf_pct" ]]; then
    printf '%s\\n' "${MAX_PERF_PCT}" > "${PSTATE_DIR}/max_perf_pct"
fi

if [[ -w "${PSTATE_DIR}/min_perf_pct" ]]; then
    printf '%s\\n' "${MIN_PERF_PCT}" > "${PSTATE_DIR}/min_perf_pct"
fi

for policy in "${CPUFREQ_DIR}"/policy*; do
    [[ -d "${policy}" ]] || continue
    if [[ -w "${policy}/scaling_governor" ]]; then
        printf '%s\\n' "${GOVERNOR}" > "${policy}/scaling_governor"
    fi
    if [[ -w "${policy}/energy_performance_preference" ]]; then
        if [[ "${GOVERNOR}" != "performance" || "${EPP}" == "performance" ]]; then
            printf '%s\\n' "${EPP}" > "${policy}/energy_performance_preference" || true
        fi
    fi
    if [[ -r "${policy}/cpuinfo_max_freq" && -w "${policy}/scaling_max_freq" ]]; then
        max_khz="$(< "${policy}/cpuinfo_max_freq")"
        printf '%s\\n' "${max_khz}" > "${policy}/scaling_max_freq"
    fi
done

if [[ -d "${RAPL_DIR}" ]]; then
    printf '%s\\n' "$(( PL1_W * 1000000 ))" > "${RAPL_DIR}/constraint_0_power_limit_uw"
    if [[ -w "${RAPL_DIR}/constraint_0_time_window_us" ]]; then
        printf '28000000\\n' > "${RAPL_DIR}/constraint_0_time_window_us"
    fi
    printf '%s\\n' "$(( PL2_W * 1000000 ))" > "${RAPL_DIR}/constraint_1_power_limit_uw"
    if [[ -w "${RAPL_DIR}/enabled" ]]; then
        printf '1\\n' > "${RAPL_DIR}/enabled"
    fi
fi

# t2-zonepowerd caches cpuinfo_max_freq once at startup; if it booted while capped
# at 2.6 GHz (smc_cpu_floor starts with "0 "), restart it now so it rediscovers 4.5 GHz.
if [[ "${NO_TURBO}" == "0" ]] && systemctl is-active --quiet t2-zonepowerd.service; then
    need_restart=0
    for f in /sys/class/hwmon/hwmon*/smc_cpu_floor; do
        [[ -r "${f}" ]] || continue
        floor="$(< "${f}")"
        if [[ "${floor}" == 0\\ * ]]; then
            need_restart=1
        fi
    done
    if [[ "${need_restart}" == "0" ]]; then
        sleep 0.35
        s_max="$(< "${CPUFREQ_DIR}/policy0/scaling_max_freq")"
        c_max="$(< "${CPUFREQ_DIR}/policy0/cpuinfo_max_freq")"
        plimit_raw="$(cat /sys/class/hwmon/hwmon*/smc_plimit_raw 2>/dev/null | head -n 1 || true)"
        if [[ "${plimit_raw}" == 00000000* ]] && (( s_max < c_max )); then
            need_restart=1
        fi
    fi
    if [[ "${need_restart}" == "1" ]]; then
        systemctl restart t2-zonepowerd.service || true
    fi
fi
"""

_CPU_BOOT_UNIT = """[Unit]
Description=MacBookPro16,1 CPU Turbo Boost uncapping and Intel RAPL PL1=35W/PL2=42W
After=multi-user.target tuned.service suspend.target hibernate.target hybrid-sleep.target systemd-suspend.service systemd-hibernate.service systemd-hybrid-sleep.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/mbp16-cpu-power

[Install]
WantedBy=multi-user.target suspend.target hibernate.target hybrid-sleep.target
"""


def _write_text_sysfs(path: Path, value: str) -> None:
    if path.exists():
        path.write_text(f"{value}\n", encoding="utf-8")


def _write_atomic_conf(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _ensure_boot_file(path: Path, content: str, mode: int) -> bool:
    try:
        if path.read_text(encoding="utf-8") == content:
            os.chmod(path, mode)
            return False
    except OSError:
        pass
    _write_atomic_conf(path, content, mode=mode)
    return True


def apply_cpu_config(
    cfg: cpu_control.CpuConfig,
    persist: bool = False,
    restart_zonepowerd: bool = False,
) -> dict[str, object]:
    """Validate and apply CpuConfig to Linux sysfs, TuneD, and optional systemd persistence."""
    errors, warnings = cpu_control.validate_cpu_config(cfg)
    if errors:
        raise ValueError("; ".join(errors))
    for w in warnings:
        print(f"WARN: {w}", file=sys.stderr, flush=True)

    active_tuned = None
    if cpu_control.TUNED_ACTIVE_PROFILE_PATH.exists():
        active_tuned = cpu_control.TUNED_ACTIVE_PROFILE_PATH.read_text(encoding="utf-8").strip()
    if active_tuned != cfg.tuned_profile:
        subprocess.run(["tuned-adm", "profile", cfg.tuned_profile], check=True)

    _write_text_sysfs(cpu_control.PSTATE_DIR / "no_turbo", "0" if cfg.turbo_enabled else "1")
    _write_text_sysfs(
        cpu_control.PSTATE_DIR / "hwp_dynamic_boost",
        "1" if cfg.hwp_dynamic_boost else "0",
    )
    _write_text_sysfs(cpu_control.PSTATE_DIR / "max_perf_pct", str(cfg.max_perf_pct))
    _write_text_sysfs(cpu_control.PSTATE_DIR / "min_perf_pct", str(cfg.min_perf_pct))

    policies = [Path(p) for p in sorted(glob.glob(str(cpu_control.CPUFREQ_DIR / "policy*")))]
    for pol in policies:
        _write_text_sysfs(pol / "scaling_governor", cfg.governor)
        if cfg.governor != "performance" or cfg.epp == "performance":
            try:
                _write_text_sysfs(pol / "energy_performance_preference", cfg.epp)
            except OSError as exc:
                print(f"WARN: {pol.name} epp: {exc}", file=sys.stderr, flush=True)
        cpuinfo_max = (pol / "cpuinfo_max_freq").read_text(encoding="utf-8").strip()
        _write_text_sysfs(pol / "scaling_max_freq", cpuinfo_max)

    _write_text_sysfs(
        cpu_control.RAPL_PKG_DIR / "constraint_0_power_limit_uw",
        str(int(cfg.pl1_watts) * 1_000_000),
    )
    _write_text_sysfs(
        cpu_control.RAPL_PKG_DIR / "constraint_0_time_window_us",
        "28000000",
    )
    _write_text_sysfs(
        cpu_control.RAPL_PKG_DIR / "constraint_1_power_limit_uw",
        str(int(cfg.pl2_watts) * 1_000_000),
    )
    _write_text_sysfs(cpu_control.RAPL_PKG_DIR / "enabled", "1")

    restarted_zonepowerd = False
    if cfg.turbo_enabled:
        z_active = (
            subprocess.run(
                ["systemctl", "is-active", "--quiet", cpu_control.ZONEPOWERD_SERVICE_NAME],
                check=False,
            ).returncode
            == 0
        )
        if z_active:
            need_restart = restart_zonepowerd
            if not need_restart:
                hwmon = cpu_control.find_t2smc_hwmon()
                if hwmon is not None and (hwmon / "smc_cpu_floor").exists():
                    floor = (hwmon / "smc_cpu_floor").read_text(encoding="utf-8").strip()
                    if floor.startswith("0 "):
                        need_restart = True
                pol0 = cpu_control.CPUFREQ_DIR / "policy0"
                if (pol0 / "scaling_max_freq").exists() and (pol0 / "cpuinfo_max_freq").exists():
                    s_max = int((pol0 / "scaling_max_freq").read_text(encoding="utf-8").strip())
                    c_max = int((pol0 / "cpuinfo_max_freq").read_text(encoding="utf-8").strip())
                    plimit_raw = ""
                    if hwmon is not None and (hwmon / "smc_plimit_raw").exists():
                        plimit_raw = (hwmon / "smc_plimit_raw").read_text(encoding="utf-8").strip()
                    if s_max < c_max and plimit_raw.startswith("00000000"):
                        need_restart = True
            if need_restart:
                subprocess.run(
                    ["systemctl", "restart", cpu_control.ZONEPOWERD_SERVICE_NAME],
                    check=True,
                )
                restarted_zonepowerd = True

    persisted = False
    if persist:
        _write_atomic_conf(cpu_control.CPU_CONF_PATH, cpu_control.cpu_config_to_env(cfg))
        _ensure_boot_file(CPU_BOOT_SCRIPT_PATH, _CPU_BOOT_SCRIPT, 0o755)
        unit_changed = _ensure_boot_file(CPU_BOOT_UNIT_PATH, _CPU_BOOT_UNIT, 0o644)
        if unit_changed:
            subprocess.run(["systemctl", "daemon-reload"], check=False)
        subprocess.run(["systemctl", "enable", cpu_control.CPU_SERVICE_NAME], check=True)
        persisted = True

    return {
        "pl1_watts": cfg.pl1_watts,
        "pl2_watts": cfg.pl2_watts,
        "turbo_enabled": cfg.turbo_enabled,
        "hwp_dynamic_boost": cfg.hwp_dynamic_boost,
        "max_perf_pct": cfg.max_perf_pct,
        "min_perf_pct": cfg.min_perf_pct,
        "governor": cfg.governor,
        "epp": cfg.epp,
        "tuned_profile": cfg.tuned_profile,
        "restarted_zonepowerd": restarted_zonepowerd,
        "persisted": persisted,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Apply CPU power limits, Turbo Boost, P-states, and TuneD profile."
    )
    parser.add_argument("--config-json", required=True, type=Path, help="Path to CpuConfig JSON.")
    parser.add_argument(
        "--persist",
        action="store_true",
        help="Write /etc/mbp16-cpu-power.conf and enable mbp16-cpu-power.service.",
    )
    parser.add_argument(
        "--restart-zonepowerd",
        action="store_true",
        help="Force restart of t2-zonepowerd.service so it rediscovers 4.5 GHz ceiling.",
    )
    args = parser.parse_args(argv)

    data = json.loads(args.config_json.read_text(encoding="utf-8"))
    cfg = cpu_control.cpu_config_from_dict(data)
    summary = apply_cpu_config(
        cfg,
        persist=args.persist,
        restart_zonepowerd=args.restart_zonepowerd,
    )
    print(f"APPLIED_CPU {json.dumps(summary)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
