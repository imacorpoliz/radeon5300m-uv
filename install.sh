#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -eq 0 ]]; then
    echo "Error: do not run install.sh as root. Run it as your regular GNOME user (the app uses pkexec for privileged actions)." >&2
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
INSTALL_DIR="${DATA_HOME}/radeon5300m-uv/app"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${DATA_HOME}/applications"

echo "=== Environment checks (KaiT2en + GNOME required) ==="
if ! grep -qx 't2smc' /sys/class/hwmon/hwmon*/name 2>/dev/null; then
    echo "Warning: t2smc hwmon device not detected. This tool is built strictly for MacBook Pro 16\" (2019) on KaiT2en (Fedora T2 Linux)." >&2
fi

if [[ "${XDG_CURRENT_DESKTOP:-}" != *GNOME* ]]; then
    echo "Warning: XDG_CURRENT_DESKTOP='${XDG_CURRENT_DESKTOP:-unset}' does not include GNOME. This tool is supported only on GNOME." >&2
fi

echo "Installing into ${INSTALL_DIR}..."
mkdir -p "${INSTALL_DIR}" "${BIN_DIR}" "${APP_DIR}"

STAGING_DIR="$(mktemp -d "${DATA_HOME}/radeon5300m-uv/.install-staging.XXXXXX")"
trap 'rm -rf "${STAGING_DIR}"' EXIT

cp -a "${SCRIPT_DIR}/radeon5300m-uv" "${STAGING_DIR}/radeon5300m-uv"
chmod 0755 "${STAGING_DIR}/radeon5300m-uv"

for extra in README.md LICENSE uninstall.sh; do
    if [[ -f "${SCRIPT_DIR}/${extra}" ]]; then
        cp -a "${SCRIPT_DIR}/${extra}" "${STAGING_DIR}/${extra}"
    fi
done
chmod 0755 "${STAGING_DIR}/uninstall.sh" 2>/dev/null || true

# Copy radeon5300m_uv without __pycache__ or *.before-*
mkdir -p "${STAGING_DIR}/radeon5300m_uv"
find "${SCRIPT_DIR}/radeon5300m_uv" -mindepth 1 -maxdepth 1 \
    ! -name '__pycache__' ! -name '*.before-*' ! -name 'native' \
    -exec cp -a {} "${STAGING_DIR}/radeon5300m_uv/" \;

if [[ -d "${SCRIPT_DIR}/radeon5300m_uv/native" ]]; then
    mkdir -p "${STAGING_DIR}/radeon5300m_uv/native"
    find "${SCRIPT_DIR}/radeon5300m_uv/native" -mindepth 1 -maxdepth 1 \
        ! -name '*.before-*' \
        -exec cp -a {} "${STAGING_DIR}/radeon5300m_uv/native/" \;
fi

# Copy data/ without *.before-*
mkdir -p "${STAGING_DIR}/data"
find "${SCRIPT_DIR}/data" -mindepth 1 -maxdepth 1 \
    ! -name '*.before-*' \
    -exec cp -a {} "${STAGING_DIR}/data/" \;

# Copy scripts/ without __pycache__ or *.before-*
if [[ -d "${SCRIPT_DIR}/scripts" ]]; then
    mkdir -p "${STAGING_DIR}/scripts"
    find "${SCRIPT_DIR}/scripts" -mindepth 1 -maxdepth 1 \
        ! -name '__pycache__' ! -name '*.before-*' \
        -exec cp -a {} "${STAGING_DIR}/scripts/" \;
fi

# Compile native gpu_stress if missing or older than gpu_stress.c
NATIVE_SRC="${STAGING_DIR}/radeon5300m_uv/native/gpu_stress.c"
NATIVE_BIN="${STAGING_DIR}/radeon5300m_uv/native/gpu_stress"
if [[ -f "${NATIVE_SRC}" ]]; then
    need_compile=0
    if [[ ! -x "${NATIVE_BIN}" ]] || [[ "${NATIVE_SRC}" -nt "${NATIVE_BIN}" ]]; then
        need_compile=1
    fi
    if [[ "${need_compile}" -eq 1 ]]; then
        if command -v gcc >/dev/null 2>&1; then
            echo "Compiling native stress worker (${NATIVE_BIN})..."
            gcc -O2 -Wall -Wextra "${NATIVE_SRC}" -o "${NATIVE_BIN}" -lEGL -lGLESv2 -lm
            chmod 0755 "${NATIVE_BIN}"
        else
            echo "Warning: gcc not found; skipping native gpu_stress compilation. Install 'gcc mesa-libEGL-devel mesa-libGLES-devel' for GPU stress tests." >&2
        fi
    fi
fi

BACKUP_OLD="${INSTALL_DIR}.old.$$"
rm -rf "${BACKUP_OLD}"
if [[ -e "${INSTALL_DIR}" ]]; then
    mv "${INSTALL_DIR}" "${BACKUP_OLD}"
fi
mv "${STAGING_DIR}" "${INSTALL_DIR}"
rm -rf "${BACKUP_OLD}"

ln -sfn "${INSTALL_DIR}/radeon5300m-uv" "${BIN_DIR}/radeon5300m-uv"

DESKTOP_TEMPLATE="${INSTALL_DIR}/data/local.radeon5300m.uv.desktop.in"
DESKTOP_OUT="${APP_DIR}/local.radeon5300m.uv.desktop"
if [[ -f "${DESKTOP_TEMPLATE}" ]]; then
    python3 - "${DESKTOP_TEMPLATE}" "${DESKTOP_OUT}" "${BIN_DIR}/radeon5300m-uv" <<'PY'
import sys
from pathlib import Path
tmpl, out, exec_path = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
out.write_text(tmpl.read_text(encoding="utf-8").replace("@EXEC@", exec_path), encoding="utf-8")
PY
    chmod 0644 "${DESKTOP_OUT}"
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "${APP_DIR}" >/dev/null 2>&1 || true
fi

cat <<EOF

Installation complete!
- Launcher: ${BIN_DIR}/radeon5300m-uv
- Desktop entry: ${DESKTOP_OUT}

Next steps (KaiT2en + GNOME):
1. Set Hybrid (iGPU + dGPU) mode in KaiT2en's t2-hybrid-gpu-control so desktop sessions run on the Intel iGPU and the Radeon can sleep in D3cold.
2. Before applying any preset permanently, load it for the session and run the Stress Test tab (GPU, CPU, Combined) to verify zero errors on your unit.
3. Ensure ~/.local/bin is in your PATH, or launch "MacBook Pro 16 Control Center" from GNOME Applications.
4. For the GNOME top-bar tray icon, ensure the AppIndicator / KStatusNotifierItem extension is enabled.
5. Optional: inside the GUI, install the passwordless preset switcher so tray clicks do not ask for a password.
6. To uninstall and revert everything to factory stock later:
   ${INSTALL_DIR}/uninstall.sh --restore-stock
EOF

if [[ -d /usr/local/lib/radeon5300m-uv ]]; then
    echo ""
    echo "Note: existing root passwordless tray preset switcher detected in /usr/local/lib/radeon5300m-uv."
    echo "Open 'Fans & System' in the app and click 'Update' so the root copy matches this version."
fi
