#!/usr/bin/env bash
set -euo pipefail

DRY_RUN=0
STOCK_BIN_ARG=""
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --stock-bin)
            if [[ $# -lt 2 ]]; then
                echo "Error: --stock-bin requires a path." >&2
                exit 1
            fi
            STOCK_BIN_ARG="$2"
            shift 2
            ;;
        -h|--help)
            cat <<'EOF'
Usage: restore_stock.sh [--dry-run] [--stock-bin PATH]

Restores a MacBook Pro 16" (2019) running KaiT2en back to factory stock settings
by undoing GPU undervolting, dGPU locks, CPU RAPL overrides, T2 fan curves,
and polkit/udev/systemd integrations installed by radeon5300m-uv.
EOF
            exit 0
            ;;
        *)
            echo "Error: unknown argument '$1'" >&2
            exit 1
            ;;
    esac
done

run_cmd() {
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        printf '[DRY-RUN] %s\n' "$*"
    else
        "$@"
    fi
}

if [[ "${DRY_RUN}" -eq 0 && "${EUID}" -ne 0 ]]; then
    echo "Error: restore_stock.sh must run as root (use sudo or pkexec)." >&2
    exit 1
fi

echo "=== 1. Unlock dGPU (dgpu_lock) ==="
run_cmd rm -f /etc/mbp16-dgpu-lock /etc/udev/rules.d/72-mbp16-dgpu-lock.rules
if command -v udevadm >/dev/null 2>&1; then
    run_cmd udevadm control --reload || true
fi
PCI_DRM="/sys/bus/pci/devices/0000:03:00.0/drm"
if [[ -d "${PCI_DRM}" ]]; then
    for entry in "${PCI_DRM}"/*; do
        [[ -e "${entry}" ]] || continue
        name="$(basename "${entry}")"
        node="/dev/dri/${name}"
        if [[ "${name}" == renderD* && -e "${node}" ]]; then
            run_cmd chmod 0666 "${node}" || true
            if command -v udevadm >/dev/null 2>&1; then
                run_cmd udevadm trigger --settle --action=change "${node}" || true
            fi
        elif [[ "${name}" == card* && -e "${node}" ]]; then
            run_cmd chmod 0660 "${node}" || true
            if command -v udevadm >/dev/null 2>&1; then
                run_cmd udevadm trigger --settle --action=change "${node}" || true
            fi
        fi
    done
fi

echo "=== 2. Restore GPU pp_table to stock & remove GPU boot persistence ==="
STOCK_BIN=""
for cand in "/etc/mbp16-gpu-stock.bin" "${STOCK_BIN_ARG}" "${SCRIPT_DIR}/../data/stock_pp_table.bin"; do
    if [[ -n "${cand}" && -f "${cand}" ]]; then
        STOCK_BIN="${cand}"
        break
    fi
done

PP_TABLE="/sys/bus/pci/devices/0000:03:00.0/pp_table"
if [[ -n "${STOCK_BIN}" && -e "${PP_TABLE}" ]]; then
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        printf '[DRY-RUN] Wake 0000:03:00.0 via /dev/dri/renderD*, write stock pp_table (%s) to %s, reset power1_cap to 50000000\n' "${STOCK_BIN}" "${PP_TABLE}"
    else
        python3 - "${STOCK_BIN}" <<'PY' || echo "Warning: live GPU pp_table stock restore failed (reboot will still reset RAM to stock)." >&2
import glob
import os
import sys
import time
from pathlib import Path

stock_path = Path(sys.argv[1])
pci_dir = Path("/sys/bus/pci/devices/0000:03:00.0")
pp_path = pci_dir / "pp_table"
status_path = pci_dir / "power" / "runtime_status"

render_node = None
drm_dir = pci_dir / "drm"
if drm_dir.is_dir():
    for entry in sorted(drm_dir.iterdir()):
        if entry.name.startswith("renderD"):
            cand = Path("/dev/dri") / entry.name
            if cand.exists():
                render_node = cand
                break

fd = None
try:
    if render_node is not None:
        fd = os.open(str(render_node), os.O_RDWR)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            try:
                if status_path.read_text(encoding="utf-8").strip() in ("active", ""):
                    break
            except OSError:
                break
            time.sleep(0.05)

    payload = stock_path.read_bytes()
    with open(pp_path, "wb") as fh:
        fh.write(payload)

    for cap in sorted(glob.glob(str(pci_dir / "hwmon" / "hwmon*" / "power1_cap"))):
        try:
            Path(cap).write_text("50000000\n", encoding="utf-8")
        except OSError:
            pass
finally:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
PY
    fi
fi

if command -v systemctl >/dev/null 2>&1; then
    run_cmd systemctl disable --now mbp16-gpu-uv.service 2>/dev/null || true
fi
run_cmd rm -f \
    /etc/systemd/system/mbp16-gpu-uv.service \
    /usr/local/sbin/mbp16-gpu-uv-apply \
    /usr/local/bin/mbp16-gpu-uv-apply \
    /etc/mbp16-gpu-uv.bin \
    /etc/mbp16-gpu-stock.bin \
    /etc/mbp16-gpu-uv.meta.json

echo "=== 3. Restore CPU power limits & remove CPU boot persistence ==="
if command -v systemctl >/dev/null 2>&1; then
    run_cmd systemctl disable --now mbp16-cpu-power.service 2>/dev/null || true
fi
run_cmd rm -f \
    /etc/systemd/system/mbp16-cpu-power.service \
    /usr/local/sbin/mbp16-cpu-power \
    /usr/local/bin/mbp16-cpu-power \
    /etc/mbp16-cpu-power.conf

PSTATE_DIR="/sys/devices/system/cpu/intel_pstate"
if [[ "${DRY_RUN}" -eq 1 ]]; then
    printf '[DRY-RUN] Reset intel_pstate knobs (no_turbo=0, hwp_dynamic_boost=1, max_perf_pct=100, min_perf_pct=17) if writable\n'
else
    [[ -w "${PSTATE_DIR}/no_turbo" ]] && printf '0\n' > "${PSTATE_DIR}/no_turbo" || true
    [[ -w "${PSTATE_DIR}/hwp_dynamic_boost" ]] && printf '1\n' > "${PSTATE_DIR}/hwp_dynamic_boost" || true
    [[ -w "${PSTATE_DIR}/max_perf_pct" ]] && printf '100\n' > "${PSTATE_DIR}/max_perf_pct" || true
    [[ -w "${PSTATE_DIR}/min_perf_pct" ]] && printf '17\n' > "${PSTATE_DIR}/min_perf_pct" || true
fi

if command -v tuned-adm >/dev/null 2>&1; then
    run_cmd tuned-adm profile balanced || true
fi
if command -v systemctl >/dev/null 2>&1; then
    if systemctl is-active --quiet t2-zonepowerd.service 2>/dev/null || systemctl list-unit-files t2-zonepowerd.service 2>/dev/null | grep -q t2-zonepowerd.service; then
        run_cmd systemctl restart t2-zonepowerd.service || true
    fi
fi

echo "=== 4. Restore T2 Fan Control config from backup ==="
FAN_CONF="/etc/t2-fancontrol/config.txt"
FAN_BAK="/etc/t2-fancontrol/config.txt.bak"
if [[ -f "${FAN_BAK}" ]]; then
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        printf '[DRY-RUN] Restore %s -> %s, remove backup, and restart t2-fancontrol.service\n' "${FAN_BAK}" "${FAN_CONF}"
    else
        cp -a "${FAN_BAK}" "${FAN_CONF}.tmp"
        mv "${FAN_CONF}.tmp" "${FAN_CONF}"
        rm -f "${FAN_BAK}"
        if command -v systemctl >/dev/null 2>&1; then
            systemctl restart t2-fancontrol.service || true
        fi
    fi
else
    echo "No ${FAN_BAK} found; leaving ${FAN_CONF} untouched."
fi

echo "=== 5. Remove passwordless tray switcher & AC/battery auto-switcher ==="
run_cmd rm -rf \
    /usr/share/polkit-1/actions/local.radeon5300m.uv.preset.policy \
    /usr/local/bin/mbp16-preset-apply \
    /usr/local/lib/radeon5300m-uv \
    /usr/local/bin/mbp16-power-auto \
    /etc/udev/rules.d/85-mbp16-power-auto.rules \
    /var/lib/radeon5300m-uv

echo "=== 6. Reload systemd & udev ==="
if command -v systemctl >/dev/null 2>&1; then
    run_cmd systemctl daemon-reload || true
fi
if command -v udevadm >/dev/null 2>&1; then
    run_cmd udevadm control --reload || true
fi

echo ""
echo "Stock restore complete. Rebooting is recommended for a 100% clean factory kernel, SMU, and Intel RAPL state."
