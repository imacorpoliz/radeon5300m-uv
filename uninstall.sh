#!/usr/bin/env bash
set -euo pipefail

RESTORE_STOCK=0
PURGE=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --restore-stock)
            RESTORE_STOCK=1
            shift
            ;;
        --purge)
            PURGE=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            cat <<'EOF'
Usage: uninstall.sh [--restore-stock] [--purge] [--dry-run]

Options:
  --restore-stock  Also revert GPU pp_table, dGPU lock, CPU RAPL/service, T2 fan config,
                   polkit rules, and udev rules back to factory KaiT2en stock (uses pkexec/sudo).
  --purge          Also remove user profiles, stress history, and local stock_pp_table.bin
                   under ~/.local/share/radeon5300m-uv.
  --dry-run        Print actions without modifying any files or system state.
EOF
            exit 0
            ;;
        *)
            echo "Error: unknown argument '$1'" >&2
            exit 1
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
APP_BASE="${DATA_HOME}/radeon5300m-uv"
INSTALL_DIR="${APP_BASE}/app"
BIN_LINK="${HOME}/.local/bin/radeon5300m-uv"
DESKTOP_FILE="${DATA_HOME}/applications/local.radeon5300m.uv.desktop"
AUTOSTART_FILE="${CONFIG_HOME}/autostart/radeon5300m-uv.desktop"
FAN_BOOST_UNIT="${CONFIG_HOME}/systemd/user/mbp16-gpu-fan-boost.service"

RESTORE_SCRIPT=""
for cand in "${SCRIPT_DIR}/scripts/restore_stock.sh" "${INSTALL_DIR}/scripts/restore_stock.sh"; do
    if [[ -f "${cand}" ]]; then
        RESTORE_SCRIPT="${cand}"
        break
    fi
done

ROOT_STATE_EXISTS=0
for p in \
    /etc/mbp16-dgpu-lock \
    /etc/udev/rules.d/72-mbp16-dgpu-lock.rules \
    /etc/mbp16-gpu-uv.bin \
    /etc/systemd/system/mbp16-gpu-uv.service \
    /etc/mbp16-cpu-power.conf \
    /etc/systemd/system/mbp16-cpu-power.service \
    /etc/t2-fancontrol/config.txt.bak \
    /usr/share/polkit-1/actions/local.radeon5300m.uv.preset.policy \
    /usr/local/bin/mbp16-preset-apply \
    /usr/local/lib/radeon5300m-uv \
    /etc/udev/rules.d/85-mbp16-power-auto.rules; do
    if [[ -e "${p}" ]]; then
        ROOT_STATE_EXISTS=1
        break
    fi
done

if [[ "${RESTORE_STOCK}" -eq 0 && "${ROOT_STATE_EXISTS}" -eq 1 && "${DRY_RUN}" -eq 0 && -t 0 && -n "${RESTORE_SCRIPT}" ]]; then
    read -r -p "System-level tuning/boot files detected. Restore GPU/CPU/Fans back to factory stock too? [y/N] " ans
    case "${ans}" in
        [yY]|[yY][eE][sS]) RESTORE_STOCK=1 ;;
    esac
fi

if [[ "${RESTORE_STOCK}" -eq 1 ]]; then
    if [[ -z "${RESTORE_SCRIPT}" ]]; then
        echo "Error: scripts/restore_stock.sh not found; cannot run stock restore." >&2
        exit 1
    fi
    LOCAL_STOCK_ARG=()
    if [[ -f "${APP_BASE}/stock_pp_table.bin" ]]; then
        LOCAL_STOCK_ARG=(--stock-bin "${APP_BASE}/stock_pp_table.bin")
    fi
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        bash "${RESTORE_SCRIPT}" --dry-run "${LOCAL_STOCK_ARG[@]}"
    elif [[ "${EUID}" -eq 0 ]]; then
        bash "${RESTORE_SCRIPT}" "${LOCAL_STOCK_ARG[@]}"
    elif [[ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]] && command -v pkexec >/dev/null 2>&1; then
        pkexec bash "${RESTORE_SCRIPT}" "${LOCAL_STOCK_ARG[@]}"
    elif command -v sudo >/dev/null 2>&1; then
        sudo bash "${RESTORE_SCRIPT}" "${LOCAL_STOCK_ARG[@]}"
    else
        echo "Error: need pkexec or sudo to run ${RESTORE_SCRIPT}" >&2
        exit 1
    fi
fi

if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[DRY-RUN] systemctl --user disable --now mbp16-gpu-fan-boost.service"
    echo "[DRY-RUN] rm -f ${BIN_LINK} ${DESKTOP_FILE} ${AUTOSTART_FILE} ${FAN_BOOST_UNIT}"
    echo "[DRY-RUN] rm -rf ${INSTALL_DIR}"
    if [[ "${PURGE}" -eq 1 ]]; then
        echo "[DRY-RUN] rm -rf ${APP_BASE}"
    fi
    exit 0
fi

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now mbp16-gpu-fan-boost.service >/dev/null 2>&1 || true
fi
rm -f "${BIN_LINK}" "${DESKTOP_FILE}" "${AUTOSTART_FILE}" "${FAN_BOOST_UNIT}"
rm -rf "${INSTALL_DIR}"

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${DATA_HOME}/applications" >/dev/null 2>&1 || true
fi

if [[ "${PURGE}" -eq 1 ]]; then
    rm -rf "${APP_BASE}"
    echo "Purged all user data in ${APP_BASE}."
else
    echo "Preserved user data (profiles, history, local stock backup): ${APP_BASE}"
    echo "Run with --purge to remove ${APP_BASE} as well."
fi

echo "Removed user application files (${BIN_LINK}, ${DESKTOP_FILE}, ${INSTALL_DIR})."
if [[ "${RESTORE_STOCK}" -eq 0 && "${ROOT_STATE_EXISTS}" -eq 1 ]]; then
    echo ""
    echo "Note: system-level boot services / udev rules / T2 configs still exist."
    echo "To restore GPU, CPU, and T2 fans back to factory stock, run:"
    if [[ -n "${RESTORE_SCRIPT}" && -f "${RESTORE_SCRIPT}" ]]; then
        echo "  sudo ${RESTORE_SCRIPT}"
    else
        echo "  sudo ./scripts/restore_stock.sh  # from the extracted release archive"
    fi
fi
