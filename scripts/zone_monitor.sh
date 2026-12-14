#!/usr/bin/env bash
# Read-only live view of the MacBookPro16,1 SMC power zone. Stop with Ctrl+C.
# Columns are explained in POWER_BUDGET_AND_RYGT.md.
set -u

hwmon="$(grep -l '^t2smc$' /sys/class/hwmon/hwmon*/name 2>/dev/null | head -n 1 | xargs -r dirname)"
if [[ -z "${hwmon}" ]]; then
    echo "t2smc hwmon device not found" >&2
    exit 1
fi

declare -A sensor
for label in "${hwmon}"/power*_label; do
    sensor["$(<"${label}")"]="${label%_label}_input"
done

watts() {
    local file="${sensor[$1]:-}"
    [[ -n "${file}" && -r "${file}" ]] || { printf '%s' '-'; return; }
    awk -v value="$(<"${file}")" 'BEGIN { printf "%.1f", value / 1000000 }'
}

cpu_mhz() {
    awk -F: '/cpu MHz/ { sum += $2; count++ } END { printf "%.0f", sum / count }' /proc/cpuinfo
}

printf '%-8s %6s %6s | %6s %6s %6s %6s | %8s | %s\n' \
    time DC CPU G F E T "CPU MHz" plimit
while true; do
    printf '%-8s %6s %6s | %6s %6s %6s %6s | %8s | %s\n' \
        "$(date +%H:%M:%S)" "$(watts PDTR)" "$(watts PCPT)" \
        "$(watts PZ0G)" "$(watts PZ0F)" "$(watts PZ0E)" "$(watts PZ0T)" \
        "$(cpu_mhz)" "$(cat "${hwmon}/smc_plimit_raw" 2>/dev/null)"
    sleep 1
done
