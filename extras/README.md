# Experimental Extras (`extras/`) — Optional MacBook Pro 16" KaiT2en Add-ons

> **⚠️ Experimental / Optional:** None of the files in `extras/` are installed by `install.sh` automatically, and `uninstall.sh --restore-stock` does not touch them. Install only the pieces you actually want, and read each section below first. Built for **MacBook Pro 16" (2019, `MacBookPro16,1`) on KaiT2en + GNOME**.

---

## 1. `gamemode/` — GameMode + Radeon Pro 5300M `3D_FULL_SCREEN` & PCIe ASPM Switcher

### Why it is needed
- By default, `amdgpu` keeps the Radeon Pro 5300M in the `BOOTUP_DEFAULT` power profile (`auto`), which lets clocks bounce aggressively during spiky frame times, while aggressive PCIe ASPM (`powersave`) can add micro-stutters on some Proton/DXVK games.
- Feral GameMode cannot write `/sys/bus/pci/devices/0000:03:00.0/pp_power_profile_mode` as an unprivileged user because sysfs files are `root:root 0644`.
- `99-mbp16-amdgpu-pm.rules` grants the `gamemode` group write access to those two sysfs knobs, `mbp16-pcie-aspm-gamemode.conf` grants `gamemode` write access to `/sys/module/pcie_aspm/parameters/policy`, `mbp16-gpu-3dfullscreen` switches the GPU to `3D_FULL_SCREEN` (`mode 1`) + PCIe ASPM `default` when a game starts and restores `auto` + `powersave` when it exits, and `gamemode.ini` keeps GameMode from overriding your chosen GNOME CPU governor.

### Install / Enable
```bash
sudo install -m 0755 extras/gamemode/mbp16-gpu-3dfullscreen /usr/local/bin/mbp16-gpu-3dfullscreen
sudo install -m 0644 extras/gamemode/99-mbp16-amdgpu-pm.rules /etc/udev/rules.d/99-mbp16-amdgpu-pm.rules
sudo install -m 0644 extras/gamemode/mbp16-pcie-aspm-gamemode.conf /etc/tmpfiles.d/mbp16-pcie-aspm-gamemode.conf
sudo systemd-tmpfiles --create /etc/tmpfiles.d/mbp16-pcie-aspm-gamemode.conf
sudo udevadm control --reload
sudo udevadm trigger --action=change /sys/bus/pci/devices/0000:03:00.0
mkdir -p ~/.config
cp -i extras/gamemode/gamemode.ini ~/.config/gamemode.ini
# Ensure your user is in the gamemode group:
sudo usermod -aG gamemode "$USER"
```

### Remove
```bash
sudo rm -f /usr/local/bin/mbp16-gpu-3dfullscreen /etc/udev/rules.d/99-mbp16-amdgpu-pm.rules /etc/tmpfiles.d/mbp16-pcie-aspm-gamemode.conf
sudo udevadm control --reload
rm -f ~/.config/gamemode.ini
```

---

## 2. `mangohud/` — T2 SMC In-Game Overlay (`t2-hud-metric` + `MangoHud.conf` + Tray Toggle)

### Why it is needed
- Standard MangoHud on MacBook Pro 16" cannot read Apple T2 SMC telemetry directly, so you miss **CPU Vcore (`VCAC`)**, **CPU Package Power (`PCPT`)**, **L/R fan RPMs**, and **Total System Power (`PSTR`)** — the exact numbers that tell you whether the T2 SMC power budget is about to throttle your CPU.
- `t2-hud-metric` reads `t2smc` hwmon safely without waking a sleeping GPU, `MangoHud.conf` pins `pci_dev=0000:03:00.0` and blacklists GNOME/desktop apps so an overlay never attaches to Chrome/Shell/PTYs, and `mangohud-tray` puts a GNOME top-bar AppIndicator toggle for live HUD control (`mangohudctl`).

### Install / Enable
```bash
sudo dnf install -y mangohud
mkdir -p ~/.local/bin ~/.config/MangoHud ~/.config/systemd/user
install -m 0755 extras/mangohud/t2-hud-metric ~/.local/bin/t2-hud-metric
install -m 0755 extras/mangohud/mangohud-tray ~/.local/bin/mangohud-tray
cp -i extras/mangohud/MangoHud.conf ~/.config/MangoHud/MangoHud.conf
cp -i extras/mangohud/mangohud-tray.service ~/.config/systemd/user/mangohud-tray.service
systemctl --user daemon-reload
systemctl --user enable --now mangohud-tray.service
```

### Remove
```bash
systemctl --user disable --now mangohud-tray.service
rm -f ~/.local/bin/t2-hud-metric ~/.local/bin/mangohud-tray ~/.config/systemd/user/mangohud-tray.service ~/.config/MangoHud/MangoHud.conf
systemctl --user daemon-reload
```

---

## 3. `udev/` — MacBook Pro 16" Hardware Quirks (Thunderbolt 3 xHCI + Apple NVMe)

### Why it is needed
- **`90-mbp16-tb3-xhci-pm.rules`:** The Intel JHL7540 Titan Ridge Thunderbolt 3 xHCI controllers (`0x8086:0x15ec`) on MacBookPro16,1 often fail runtime D3 resume on Linux, causing USB-C hubs/adapters to drop out after idle or sleep. Keeping `power/control="on"` fixes those dropouts.
- **`60-mbp16-nvme-iosched.rules`:** Sets `queue/scheduler="none"` and `read_ahead_kb="256"` on NVMe namespaces to avoid unneeded BFQ/mq-deadline overhead on Apple's fast NVMe controller.

### Install / Enable
```bash
sudo install -m 0644 extras/udev/90-mbp16-tb3-xhci-pm.rules /etc/udev/rules.d/90-mbp16-tb3-xhci-pm.rules
sudo install -m 0644 extras/udev/60-mbp16-nvme-iosched.rules /etc/udev/rules.d/60-mbp16-nvme-iosched.rules
sudo udevadm control --reload && sudo udevadm trigger
```

### Remove
```bash
sudo rm -f /etc/udev/rules.d/90-mbp16-tb3-xhci-pm.rules /etc/udev/rules.d/60-mbp16-nvme-iosched.rules
sudo udevadm control --reload
```

---

## 4. `lid-quiet/` — Closed-Lid Quiet Background Mode (`mbp16-lid-quietd` + `mbp16-lid-mode`)

### Why it is needed
- MacBook Pro 16" (2019) S3 deep sleep on T2 Linux can occasionally misbehave on long downloads/SSH/background builds, OR you may want to close the lid while rendering/downloading without cooking the screen/battery.
- `mbp16-lid-quietd` uses a `systemd-logind` lid inhibitor in `quiet` mode (`MODE=quiet`): when the lid closes (unless an external monitor is keeping it awake), it locks the screen, turns displays off, throttles CPU to a cool `~2.0 GHz` (`15W/18W`, `44%`), keeps battery/T2 thermal safety guards (`BATTERY_MAX_TEMP_C=80`, `BATTERY_MIN_PCT=15`), and restores normal limits when you open the lid. Toggle anytime with `mbp16-lid-mode quiet` / `mbp16-lid-mode suspend`.
- **Prerequisite:** When reopening the lid, `mbp16-lid-quietd` runs `/usr/local/sbin/mbp16-cpu-power` to restore CPU limits — click **Apply Permanently** on the **CPU Control** tab in `radeon5300m-uv` (or install `scripts/mbp16-cpu-power`) first.

### Install / Enable
```bash
sudo install -m 0755 extras/lid-quiet/mbp16-lid-quietd /usr/local/sbin/mbp16-lid-quietd
sudo install -m 0755 extras/lid-quiet/mbp16-lid-mode /usr/local/bin/mbp16-lid-mode
sudo install -m 0644 extras/lid-quiet/mbp16-lid-mode.conf /etc/mbp16-lid-mode.conf
sudo install -m 0644 extras/lid-quiet/mbp16-lid-quiet.service /etc/systemd/system/mbp16-lid-quiet.service
sudo systemctl daemon-reload
sudo systemctl enable --now mbp16-lid-quiet.service
```

### Remove
```bash
sudo systemctl disable --now mbp16-lid-quiet.service
sudo rm -f /etc/systemd/system/mbp16-lid-quiet.service /usr/local/sbin/mbp16-lid-quietd /usr/local/bin/mbp16-lid-mode /etc/mbp16-lid-mode.conf
sudo systemctl daemon-reload
```
