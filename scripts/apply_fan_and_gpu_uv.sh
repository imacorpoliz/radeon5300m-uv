#!/usr/bin/env bash
set -euo pipefail

FAN_CONF="/etc/t2-fancontrol/config.txt"
FAN_BAK="/etc/t2-fancontrol/config.txt.bak"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJ="$(cd "${SCRIPT_DIR}/.." && pwd)"
USER_STOCK="${XDG_DATA_HOME:-${HOME}/.local/share}/radeon5300m-uv/stock_pp_table.bin"
STOCK_BIN="${STOCK_BIN:-$([[ -f "${USER_STOCK}" ]] && printf '%s' "${USER_STOCK}" || printf '%s' "${PROJ}/data/stock_pp_table.bin")}"

if [[ -f "${FAN_CONF}" && ! -f "${FAN_BAK}" ]]; then
    cp -a "${FAN_CONF}" "${FAN_BAK}"
fi

cat <<'CONF' > "${FAN_CONF}.tmp"
config_version=2
automatic_control_enabled=true
autostart_enabled=true
system_temp_target_c=58
system_cooling_time_s=5
any_sensor_enabled=false
any_sensor_temp_c=100
curve_sensor_key=
custom_curve=50:15,72:40,92:80
CONF
chmod 0644 "${FAN_CONF}.tmp"
mv "${FAN_CONF}.tmp" "${FAN_CONF}"

systemctl restart t2-fancontrol.service
systemctl is-active t2-fancontrol.service

python3 "${PROJ}/radeon5300m_uv/apply_helper.py" \
    --stock-bin "${STOCK_BIN}" \
    --new-bin "${PROJ}/data/gentle_uv.bin" \
    --sync-power-cap
