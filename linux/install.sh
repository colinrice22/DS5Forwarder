#!/usr/bin/env bash
# Install DS5Forwarder on the Host PC (Linux).
# Usage: sudo DS5_USER=<user> DS5_CLIENT_IP=<streaming-pc-ip> bash linux/install.sh
set -euo pipefail

if [[ ${EUID} -ne 0 ]]; then
  echo "Run as root: sudo DS5_USER=\$USER DS5_CLIENT_IP=<streaming-pc-ip> bash linux/install.sh" >&2
  exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DS5_USER="${DS5_USER:-${SUDO_USER:-}}"
if [[ -z "${DS5_USER}" || "${DS5_USER}" == "root" ]]; then
  echo "Set DS5_USER to the non-root user that will run DS5Forwarder." >&2
  exit 1
fi

DS5_HOME="$(getent passwd "${DS5_USER}" | cut -d: -f6)"
if [[ -z "${DS5_HOME}" ]]; then
  echo "Unknown user: ${DS5_USER}" >&2
  exit 1
fi

DS5_PRIMARY_GROUP="$(id -gn "${DS5_USER}")"
DS5_GROUP="ds5forwarder"
TARGET="${DS5_HOME}/ds5forwarder"
AUDIO_PORT="${DS5_AUDIO_PORT:-5000}"
CLIENT_IP="${DS5_CLIENT_IP:-}"
DISABLE_WIFI_POWERSAVE="${DS5_DISABLE_WIFI_POWERSAVE:-1}"
VIIPER_URL="https://github.com/Alia5/VIIPER/releases/download/v0.10.1/viiper-linux-amd64"
VIIPER_SHA256="b06fdee4360de77243cc96e56c1b156e126ce1edcd41d52658c6ba1f8182d064"

if ! [[ "${AUDIO_PORT}" =~ ^[0-9]+$ ]] || (( AUDIO_PORT < 1 || AUDIO_PORT > 65535 )); then
  echo "DS5_AUDIO_PORT must be a TCP port (1-65535)." >&2
  exit 1
fi

PYTHON_BIN="$(command -v python3 || true)"
[[ -n "${PYTHON_BIN}" ]] || { echo "python3 is required" >&2; exit 1; }
command -v curl >/dev/null || { echo "curl is required" >&2; exit 1; }

render_template() {
  local src="$1"
  local dst="$2"
  sed \
    -e "s|@DS5_USER@|${DS5_USER}|g" \
    -e "s|@DS5_PRIMARY_GROUP@|${DS5_PRIMARY_GROUP}|g" \
    -e "s|@DS5_GROUP@|${DS5_GROUP}|g" \
    -e "s|@DS5_TARGET@|${TARGET}|g" \
    -e "s|@DS5_AUDIO_PORT@|${AUDIO_PORT}|g" \
    -e "s|@DS5_PYTHON@|${PYTHON_BIN}|g" \
    "${src}" > "${dst}"
}

if ! getent group "${DS5_GROUP}" >/dev/null; then
  groupadd "${DS5_GROUP}"
fi
usermod -aG "${DS5_GROUP}" "${DS5_USER}"

install -d -m 0755 -o "${DS5_USER}" -g "${DS5_PRIMARY_GROUP}" \
  "${TARGET}" "${TARGET}/bin" "${TARGET}/src" "${TARGET}/logs" "${TARGET}/run"

install -m 0755 -o "${DS5_USER}" -g "${DS5_PRIMARY_GROUP}" \
  "${REPO_DIR}/feeder/ds5_feeder.py" "${TARGET}/src/ds5_feeder.py"
install -m 0644 -o "${DS5_USER}" -g "${DS5_PRIMARY_GROUP}" \
  "${REPO_DIR}/feeder/ds5_haptics.py" "${TARGET}/src/ds5_haptics.py"
install -m 0755 -o "${DS5_USER}" -g "${DS5_PRIMARY_GROUP}" \
  "${REPO_DIR}/feeder/ds5_haptics_feeder.py" "${TARGET}/src/ds5_haptics_feeder.py"

if [[ ! -x "${TARGET}/bin/viiper-linux-amd64" ]]; then
  echo "Downloading VIIPER v0.10.1..."
  curl -fL --retry 3 -o "${TARGET}/bin/viiper-linux-amd64" "${VIIPER_URL}"
fi
echo "${VIIPER_SHA256}  ${TARGET}/bin/viiper-linux-amd64" | sha256sum -c -
chmod 0755 "${TARGET}/bin/viiper-linux-amd64"
chown "${DS5_USER}:${DS5_PRIMARY_GROUP}" "${TARGET}/bin/viiper-linux-amd64"

install -m 0644 "${REPO_DIR}/linux/udev/70-ds5forwarder.rules" /etc/udev/rules.d/70-ds5forwarder.rules
udevadm control --reload-rules
udevadm trigger --subsystem-match=hidraw || true
# Apply the Bluetooth-autosuspend rule to already-present USB radios too.
for cls in /sys/bus/usb/devices/*/bDeviceClass; do
  [[ -r "${cls}" ]] || continue
  if [[ "$(cat "${cls}")" == "e0" ]]; then
    ctrl="$(dirname "${cls}")/power/control"
    if [[ -w "${ctrl}" ]]; then echo on > "${ctrl}" || true; fi
  fi
done

if [[ -d /etc/logrotate.d ]]; then
  render_template "${REPO_DIR}/linux/logrotate/ds5forwarder" /etc/logrotate.d/ds5forwarder
  chmod 0644 /etc/logrotate.d/ds5forwarder
fi

if [[ "${DISABLE_WIFI_POWERSAVE}" == "1" && -d /etc/NetworkManager/conf.d ]]; then
  install -m 0644 \
    "${REPO_DIR}/linux/networkmanager/99-ds5forwarder-wifi-powersave.conf" \
    /etc/NetworkManager/conf.d/99-ds5forwarder-wifi-powersave.conf
  if command -v nmcli >/dev/null 2>&1; then
    nmcli connection reload >/dev/null 2>&1 || true
  fi
  if command -v iw >/dev/null 2>&1; then
    for dev in /sys/class/net/*/wireless; do
      [[ -e "${dev}" ]] || continue
      ifname="$(basename "$(dirname "${dev}")")"
      iw dev "${ifname}" set power_save off >/dev/null 2>&1 || true
    done
  fi
fi

for unit in ds5forwarder-viiper.service ds5forwarder-feeder.service; do
  render_template "${REPO_DIR}/linux/systemd/${unit}" "/etc/systemd/system/${unit}"
done

systemctl daemon-reload
systemctl enable ds5forwarder-viiper.service ds5forwarder-feeder.service
systemctl restart ds5forwarder-viiper.service ds5forwarder-feeder.service

if command -v ufw >/dev/null && ufw status | grep -q "Status: active" && [[ -n "${CLIENT_IP}" ]]; then
  ufw allow proto tcp from "${CLIENT_IP}" to any port 3241 >/dev/null || true
fi

echo "Installed. User: ${DS5_USER}  target: ${TARGET}  audio_port: ${AUDIO_PORT}"
echo "Check: systemctl status ds5forwarder-feeder.service"
