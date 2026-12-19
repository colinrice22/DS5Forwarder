# DS5Forwarder

Forward a Bluetooth PlayStation 5 DualSense from a Host PC (Linux) to a Streaming PC (Windows) over the network, where it appears as a wired USB DualSense (`054C:0CE6`). Input, adaptive triggers, rumble, LEDs, and Bluetooth HD haptics all work. A free alternative to DS5Dongle + VirtualHere style setups.

## How it works

```mermaid
flowchart LR
    DS["DualSense (Bluetooth)"] -->|"HID input"| F["ds5_feeder.py (Linux)"]
    F -->|"VIIPER API"| V["VIIPER (USB/IP server)"]
    V -->|"USB/IP TCP 3241"| U["usbip-win2 (Windows)"]
    U --> G["Virtual wired USB DualSense"]
    G -->|"output reports + audio"| U --> V --> F
    F -->|"BT output + HD haptics"| DS
```

- The Host PC feeder reads DualSense HID reports from `/dev/hidraw*` and forwards them to [VIIPER](https://github.com/Alia5/VIIPER), which exposes a virtual DualSense over USB/IP.
- On the Streaming PC, [usbip-win2](https://github.com/vadimgrn/usbip-win2) attaches to the USB/IP server and exposes the virtual wired controller. A scheduled task keeps the connection alive across disconnects.
- With VIIPER's `dualsense_full` device, the feeder receives the virtual controller's 4-channel 48 kHz audio and sends channels 2/3 to the physical DualSense as Bluetooth `0x32` HD haptics. Protocol details are in [docs/haptics.md](docs/haptics.md).

## Requirements

- **Host PC (Linux):** modern systemd/udev Linux distribution, DualSense paired and bonded over Bluetooth, `hid_playstation` driver, `python3` (stdlib only), and `curl`.
- **Streaming PC (Windows):** Windows 11 and usbip-win2 0.9.8.1. Python 3 is only needed for the haptics test script.
- **Network:** the Streaming PC must be able to reach the Host PC on TCP 3241. Wired LAN is recommended for stable HD haptics.
- Pair the DualSense with the Host PC only. Do not also pair it with the Streaming PC.
- If using Sunshine/Moonlight, set `controller = disabled` in Sunshine so it does not create a second virtual gamepad.

## Setup

### Host PC (Linux)

```bash
git clone https://github.com/colinrice22/DS5Forwarder.git
cd DS5Forwarder
sudo DS5_USER="$USER" DS5_CLIENT_IP=<streaming-pc-ip> bash linux/install.sh
```

`DS5_USER` defaults to `SUDO_USER` when run through `sudo`. `DS5_CLIENT_IP` is optional; when UFW is active and it is set, the installer allows TCP 3241 from that address.

The installer creates the `ds5forwarder` group, grants access to the controller's hidraw device via udev, installs systemd services for VIIPER and the feeder, downloads and SHA256-verifies VIIPER v0.10.1, installs logrotate and Wi-Fi power-save configuration, and starts the services. Files are installed under `~/ds5forwarder`.

Options:

- `DS5_CLIENT_IP` - Streaming PC address allowed through UFW to TCP 3241
- `DS5_AUDIO_PORT` - local VIIPER audio port for haptics (default `5000`)
- `DS5_DISABLE_WIFI_POWERSAVE=0` - leave the host Wi-Fi power-save policy unchanged

Check the services:

```bash
systemctl status ds5forwarder-viiper.service ds5forwarder-feeder.service
```

### Streaming PC (Windows)

Run these from an elevated PowerShell in the repository directory.

```powershell
# Optional: create a restore point and silently install usbip-win2 0.9.8.1
powershell -NoProfile -ExecutionPolicy Bypass -File .\windows\install-usbip.ps1 `
  -InstallerPath .\bin\USBip-0.9.8.1-x64.exe

# Optional: disable Sunshine controller forwarding
powershell -NoProfile -ExecutionPolicy Bypass -File .\windows\disable-sunshine-controller.ps1

# Register the SYSTEM startup task that attaches and maintains the USB/IP connection
powershell -NoProfile -ExecutionPolicy Bypass -File .\windows\setup-usbip-task.ps1 `
  -RemoteHosts <host-pc-ip>
```

`-RemoteHosts` accepts one Host PC address or a comma-separated fallback list. The setup script writes `C:\ProgramData\DS5Forwarder\config.json` and installs the attach task. If the VIIPER service runs with a non-default USB/IP port or bus ID, pass `-TcpPort` or `-BusId` to `setup-usbip-task.ps1`.

### Verify

From the Streaming PC:

```powershell
# Trigger, rumble, and LED output test
powershell -NoProfile -ExecutionPolicy Bypass -File .\windows\test-dualsense-output.ps1

# 5 second, 60 Hz HD haptics test (channels 2/3)
python .\windows\ds5_haptics_tone.py 5 60 30000
```

The controller should buzz in both grips. On Linux, `~/ds5forwarder/logs/feeder.log` should show `haptics_init=1`, increasing `haptics_out`, `haptics_err=0`, and `bad_crc=0`.

Use `windows/verify-after-reboot.ps1` and `windows/measure-hid-input.py` for extra diagnostics.

## Tuning

The installer disables Bluetooth USB autosuspend, disables Wi-Fi power-save, and gives the feeder and VIIPER real-time scheduler priority. Feeder options for haptics and latency:

- `--haptics-double` - send two frames per report, halving the Bluetooth packet rate
- `--haptics-queue N` - pending haptics reports before dropping oldest (default `4`)
- `--haptics-buffer N` - controller-side buffer length, 16-127 (default `100`)
- `--haptics-idle-timeout` - stop sending `0x32` after this many seconds of silence (default `0.5`)
- `--feedback-refresh` - resend unchanged `0x31` output state this often (default `0.5`)

If haptics stutter under load, try `--haptics-double --haptics-queue 6`. If latency matters more, try `--haptics-buffer 32`.

VIIPER's management API stays bound to `127.0.0.1:3242`. Only USB/IP TCP 3241 is exposed on the LAN, and it can be restricted to the Streaming PC's IP.

## Repository layout

```text
feeder/    Linux feeder, HID forwarding, and Bluetooth haptics encoder
linux/     Linux installer, systemd units, udev rule, logrotate and tuning configs
windows/   Windows install, USB/IP attach/reconnect, and test scripts
tests/     Unit tests (python3 -m unittest discover -s tests)
docs/      Technical notes on Bluetooth haptics
```

## Troubleshooting

- **Controller not detected:** confirm it is paired and awake, check `/dev/hidraw*` exists for `054C:0CE6`, and inspect `systemctl status ds5forwarder-feeder.service`.
- **No haptics:** confirm the feeder runs with `--device-type dualsense_full --audio-port 5000`.
- **Controller disconnects or `Page Timeout`:** charge it, keep it near the Host PC, and wake it with the PS button.
- **Duplicate or stale USB/IP attach:** restart the `DS5Forwarder-USBipAttach` scheduled task and confirm only one port is attached.
- **Occasional `DualSense input CRC's check failed`:** the feeder counts CRC errors and supports `--accept-bad-crc` if needed.

## Uninstall

Linux:

```bash
sudo systemctl disable --now ds5forwarder-feeder.service ds5forwarder-viiper.service
sudo rm -f /etc/systemd/system/ds5forwarder-feeder.service /etc/systemd/system/ds5forwarder-viiper.service
sudo systemctl daemon-reload
sudo rm -f /etc/udev/rules.d/70-ds5forwarder.rules /etc/logrotate.d/ds5forwarder \
  /etc/NetworkManager/conf.d/99-ds5forwarder-wifi-powersave.conf
sudo udevadm control --reload-rules
sudo gpasswd -d "$USER" ds5forwarder
sudo groupdel ds5forwarder
sudo ufw delete allow proto tcp from <streaming-pc-ip> to any port 3241
rm -rf ~/ds5forwarder
```

Windows (elevated):

```powershell
Stop-ScheduledTask -TaskName "DS5Forwarder-USBipAttach" -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName "DS5Forwarder-USBipAttach" -Confirm:$false
Remove-Item "C:\ProgramData\DS5Forwarder" -Recurse -Force
& "C:\Program Files\USBip\usbip.exe" detach -p 1
```

## License

MIT - see [LICENSE](LICENSE).
