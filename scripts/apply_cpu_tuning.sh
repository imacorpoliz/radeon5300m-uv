#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

cat <<'CONF' > /etc/mbp16-cpu-power.conf.tmp
# Managed by mbp16-cpu-power / radeon5300m-uv CPU Control
PL1_W=35
PL2_W=42
NO_TURBO=0
HWP_DYNAMIC_BOOST=1
MAX_PERF_PCT=100
MIN_PERF_PCT=17
GOVERNOR=powersave
EPP=balance_performance
TUNED_PROFILE=balanced
CONF
chmod 0644 /etc/mbp16-cpu-power.conf.tmp
mv /etc/mbp16-cpu-power.conf.tmp /etc/mbp16-cpu-power.conf

install -m 0755 "${SCRIPT_DIR}/mbp16-cpu-power" /usr/local/sbin/mbp16-cpu-power
install -m 0644 "${SCRIPT_DIR}/mbp16-cpu-power.service" /etc/systemd/system/mbp16-cpu-power.service

tuned-adm profile balanced

systemctl daemon-reload
systemctl disable --now thermald.service || true
systemctl enable --now mbp16-cpu-power.service

sleep 0.5
modprobe msr 2>/dev/null || true

python3 - <<'PY'
import glob, struct

with open("/dev/cpu/0/msr", "rb") as f:
    f.seek(0x610)
    val = struct.unpack("<Q", f.read(8))[0]

pl1_w = ((val & 0x7FFF) * 0.125)
pl2_w = (((val >> 32) & 0x7FFF) * 0.125)
lock = (val >> 63) & 1
print(f"MSR 0x610 (PKG_POWER_LIMIT): 0x{val:016x} | PL1={pl1_w:.2f}W | PL2={pl2_w:.2f}W | LOCK={lock}")

for path in sorted(glob.glob("/sys/class/hwmon/hwmon*/smc_cpu_floor")):
    print(path, "=", open(path).read().strip())
for path in sorted(glob.glob("/sys/class/hwmon/hwmon*/smc_plimit_raw")):
    print(path, "=", open(path).read().strip())
PY

echo "tuned-adm active: $(tuned-adm active)"
echo "no_turbo: $(cat /sys/devices/system/cpu/intel_pstate/no_turbo)"
echo "hwp_dynamic_boost: $(cat /sys/devices/system/cpu/intel_pstate/hwp_dynamic_boost)"
echo "min_perf_pct: $(cat /sys/devices/system/cpu/intel_pstate/min_perf_pct)"
echo "max_perf_pct: $(cat /sys/devices/system/cpu/intel_pstate/max_perf_pct)"
echo "policy0 scaling_max_freq: $(cat /sys/devices/system/cpu/cpufreq/policy0/scaling_max_freq)"
echo "RAPL PL1: $(cat /sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw)"
echo "RAPL PL2: $(cat /sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw)"
