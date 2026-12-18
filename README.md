# MacBook Pro 16 Control Center (`radeon5300m-uv`)

> **⚠️ Supported Platform Only: KaiT2en (Fedora T2 Linux) + GNOME**  
> Built exclusively for **MacBook Pro 16" (2019, `MacBookPro16,1` / A2141)** running **KaiT2en (Fedora Linux with T2 kernel)** and the **GNOME** desktop environment.  
> It relies directly on KaiT2en's `t2smc` hwmon driver, `t2-fancontrol` (`/etc/t2-fancontrol/config.txt` and `/run/t2-fancontrol/daemon.sock`), `t2-zonepowerd`, Fedora `tuned` + `pkexec`, **GTK4 + Libadwaita**, and **GNOME Shell** (`AppIndicator` / `StatusNotifierWatcher` extension for the tray icon). Other Linux distributions and desktop environments are **not supported**.

> **⚠️ Personal Build & Preset Disclaimer (VRM Thermal Mod + Honeywell PTM7950)**  
> This software and all built-in GPU, CPU, and fan presets were created **exclusively for the author's personal MacBook Pro 16" (2019) unit equipped with a VRM thermal mod and Honeywell PTM7950 phase-change thermal pad on both the CPU and GPU**.  
> **There is no warranty and no guarantee** that the software or any built-in preset will run stably, safely, or with the same thermals on other units (stock paste, unmodded VRMs, or different silicon samples). Always start with **Apply (Session)** + **15 s Safe Test** and verify stability with the built-in stress test before enabling boot persistence.

A native **GTK4 + Libadwaita** control center for tuning and monitoring the **AMD Radeon Pro 5300M (Navi 14)** dGPU, **Intel Core i7-9750H** CPU, and **Apple T2 SMC** fan/power subsystem inside a MacBook Pro 16" (2019) on **KaiT2en + GNOME**.

For the GPU, this acts as a Linux counterpart to MorePowerTool **without Windows registry edits or VBIOS flashing**: the PowerPlay table (`pp_table`) is updated in `amdgpu` driver RAM via `/sys/bus/pci/devices/0000:03:00.0/pp_table` and automatically resets to factory stock on reboot unless boot persistence is explicitly enabled.

---

## Screenshots

| GPU Undervolt & V/F Controls | CPU Control (Intel RAPL / HWP) |
| :---: | :---: |
| ![GPU Undervolt](assets/screenshots/01-gpu-undervolt.png) | ![CPU Control](assets/screenshots/02-cpu-control.png) |
| **T2 Fans, Pre-Ramp & System** | **Native Stress Test & Benchmark** |
| ![Fans & System](assets/screenshots/03-fans-system.png) | ![Stress Test](assets/screenshots/04-stress-test.png) |

---

## Recommended Setup & Best Practices

1. **Set Hybrid (iGPU + dGPU) mode in KaiT2en (`t2-hybrid-gpu-control`):**  
   Recommended so the Intel UHD 630 handles the desktop and idle apps cleanly while the Radeon Pro 5300M sleeps in `D3cold` and wakes only on demand. Hybrid mode is also required for `Quiet`/`Battery` dGPU locking and normal battery/idle thermals.
2. **Always stress-test before trusting any preset:**  
   Before clicking **Apply Permanently** on any built-in preset, load it in **Session** mode (keeping **15 s Safe Test** enabled) and run the built-in **Stress Test** tab (`GPU 3D Artifact Scan`, `VRAM & ALU`, `CPU`, and `Combined`) to confirm zero pixel/memory errors, zero `dmesg` GPU resets, and safe temperatures on your specific laptop.
3. **Use an AI agent to unlock 100% of your unit's potential:**  
   Every MacBook Pro 16" has different silicon quality and cooling (stock thermal paste vs Honeywell PTM7950 + VRM mod). For maximum performance and efficiency on your exact machine, let an AI agent use the built-in CLI (`--inspect`, `--measure-vf`, `--stress`, `--benchmark`, `--compare`) together with `sensors` / `t2smc` telemetry to iteratively discover and validate the best GPU/CPU/fan presets for your hardware.

---

## Features

- **Live GPU Telemetry & V/F Curve Graph:**
  - 500 ms telemetry for `VDDGFX (mV)`, `GFXCLK / MCLK (MHz)`, `Power / Power Cap (W)`, `Edge / Hotspot (°C)`, VRAM usage, session peaks, and `Stock | On GPU | Editor` comparison across all 17 `pp_table` parameters.
  - Real-time Cairo V/F curve graph with reference `SsCurve`, active curve, editor curve, voltage ceiling, **Measured V/F** probe overlay, and live operating-point trail.
- **Safe GPU Undervolting (`15 s` Auto-Revert & Guardrails):**
  - Bounds prevent overvolting (`> 950 mV` GFX / `> 1050 mV` SoC), positive offsets, offsets below `-100 mV`, `PPT > 50 W`, or `TDC > 60 A`.
  - Protected `pp_table` sections (`FeaturesToRun`, thermal limits, I2C/GPIO) are byte-verified against `stock_pp_table.bin`.
  - **Safe Test (`15 s` auto-revert)** automatically restores the previous table if you do not confirm after applying.
  - Automated **Auto-Tune Voltage** (`-5 mV` search down to `-85 mV` with `+15 mV` safety guard, 10-minute combined soak, and crash-safe `fsync` journal) + **Clock-Drop Advisor** (`uv_advisor.py`).
- **One-Click Master Presets (GPU + CPU + T2 Fans + dGPU Lock — Direct Apply from GUI & Tray):**
  > ⚠️ **Preset Warning:** The power, voltage, and fan presets below are tuned specifically for a **VRM-modded MacBook Pro 16" with Honeywell PTM7950 on CPU & GPU** and are **not guaranteed** on other machines.
  - Clicking `Quiet`, `Balanced`, `Gaming`, or `Battery` in the GUI sidebar (or tray menu) loads and **applies all subsystems together** in one `pkexec` run, with an explicit Stress Test reminder banner/toast whenever the GPU table is updated.
  - **`Quiet`**: Quiet GPU (`825 mV`, `-50 mV`, `1150/736 MHz`, `35 W`) + Quiet CPU (`15W/20W`, `~3.15 GHz`, HWP Dynamic Boost) + Silent Fans (`68 °C`) + dGPU kept asleep in `D3cold` via udev/ACL lock (`dgpu_lock.py`).
  - **`Balanced`**: Balanced GPU (`850 mV`, `-40 mV`, `1250/736 MHz`, `50 W`) + Balanced CPU (`45W/55W`, `88% ~3.96 GHz` V/F-clip, EPP `performance`) + Balanced Fans (`58 °C`).
  - **`Gaming`**: Gaming GPU (`840 mV`, `-50 mV`, `1350 MHz` core / `750 MHz` UCLK slot `[736 MHz active]`, `50 W`, no AVFS override, auto `3D_FULL_SCREEN` + PCIe ASPM `default`) + Gaming CPU (`35W/45W`, `86% ~3.87 GHz` V/F-clip, EPP `performance`) + Gaming Fans (`54 °C`).
  - **`Battery`**: Quiet GPU + Battery CPU (`18W/25W`, `~2.0 GHz`) + Silent Fans (`68 °C`) + dGPU kept asleep.
  - Automatic AC/battery switching (`power_auto.py`) and optional passwordless tray preset switching (`preset_install.py` via `polkit` + root-owned `/usr/local/lib/radeon5300m-uv`).
- **CPU Control (Intel Core i7-9750H):**
  - Intel RAPL `PL1`/`PL2`, Turbo Boost, HWP Dynamic Boost, Min/Max Perf %, EPP, Governor, `tuned` profile, live `VCAC` Vcore from `t2smc`, and automatic `t2-zonepowerd` 2.6 GHz floor fix.
- **T2 Fans, GPU Wake Pre-Ramp & Battery Health:**
  - Editable `/etc/t2-fancontrol/config.txt` curve (`system_temp_target_c`, `system_cooling_time_s`, 3-point curve, emergency temperature guard, automatic `.bak`).
  - Background **GPU Wake Fan Pre-Ramp** user service (`mbp16-gpu-fan-boost.service`) over `/run/t2-fancontrol/daemon.sock` + one-click **UPower 80% Battery Charge Limit** toggle.
- **Native Headless Stress Test & Benchmark Suite:**
  - Separate **GPU** (`gpu_all`, `shader`, `vram`, `transient`), **CPU** (`cpu_all`, `cpu_single`, `cpu_burst`, `cpu_ram` — keeps `D3cold` dGPU asleep), and **Combined** modes using the headless EGL + OpenGL ES 3.1 C worker (`radeon5300m_uv/native/gpu_stress.c`), plus `dmesg` fault watchdog and persistent run comparison (`benchmark.py`).

---

## `Balanced` vs `Gaming`: Why `Balanced` Has Higher CPU Power Limits

It looks counter-intuitive at first glance that `Balanced` allows **45 W / 55 W CPU** while `Gaming` caps CPU at **35 W / 45 W**, even though both allow **50 W** on the GPU — this is deliberate for MacBook Pro 16" (2019) hardware:

- **`Balanced` (`50 W` GPU @ `850 mV`, `45 W / 55 W` CPU @ `88% ~3.96 GHz` V/F-clip, `58 °C` fans):**  
  Built for everyday desktop and **single-chip burst workloads** (compiling, browsing, short GPU compute or video exports) where CPU and GPU rarely stay at 100% **at the same time**. Granting Intel's full `45 W / 55 W` TDP while clipping the inefficient `4.0–4.5 GHz` V/F tail gives maximum sustained all-core throughput when one chip works alone.
- **`Gaming` (`50 W` GPU @ `840 mV / -50 mV / 1350 MHz` + `3D_FULL_SCREEN`, `35 W / 45 W` CPU @ `86% ~3.87 GHz` V/F-clip, `54 °C` fans):**  
  Built for **sustained simultaneous CPU + dGPU load**, where both chips dump heat into the MacBook Pro 16"'s **single shared heatpipe** and compete inside the Apple T2 SMC power-zone budget (`PZ0E` / `PSTR`, `~82 W`). Trimming CPU down to `35 W / 45 W` leaves headroom for the tuned `1350 MHz / -50 mV` GPU alongside it while ramping fans earlier at `54 °C`, preventing shared-heatsink saturation and T2 SMC `plimit` throttling (which otherwise slams the CPU down to `800 MHz`), producing steadier clocks and higher 1% low FPS in long sessions.

---

## What Is Included (GPU / CPU / iGPU) vs Optional Host Kernel Tweaks

- **dGPU (AMD Radeon Pro 5300M):** Apple Radeon Pro 5300M PCI ID/subsystem guard (`1002:7340 / 106b:0210`), automatic backup of your own card's stock `pp_table` + root `/etc/mbp16-gpu-stock.bin` provisioning, boot persistence (`mbp16-gpu-uv-apply` + systemd unit), dGPU `D3cold` lock (`72-mbp16-dgpu-lock.rules`), **GPU Wake Fan Pre-Ramp** user daemon, and GameMode helper ([`scripts/mbp16-gpu-3dfullscreen`](scripts/mbp16-gpu-3dfullscreen)).
- **CPU (Intel Core i7-9750H) & T2 Fans:** RAPL `PL1`/`PL2`, Turbo/HWP/EPP/Governor controls, `t2-zonepowerd` 2.6 GHz ceiling fix, automatic `mbp16-cpu-power` + `mbp16-cpu-power.service` installation on **Apply Permanently**, AC/battery auto-switcher, passwordless tray `polkit` switcher, and `t2-fancontrol` fan curves.
- **iGPU (Intel UHD 630 / `i915`):** Desktop sessions and idle apps are kept on the Intel iGPU in `Quiet`/`Battery` via `dgpu_lock.py`, and the System tab links directly to KaiT2en's `t2-hybrid-gpu-control`. Low-level kernel boot flags used on the author's host (`i915.enable_guc=2 amdgpu.aspm=1 pcie_aspm=force pcie_aspm.policy=powersave`) are **optional host GRUB arguments** and are **not** modified automatically by this utility.

---

## Experimental Extras (`extras/`)

> ⚠️ **Experimental / Optional:** The `extras/` directory bundles optional MacBook Pro 16" KaiT2en add-ons from the author's system. They are **not** installed automatically by `install.sh` — see [`extras/README.md`](extras/README.md) for why each one is needed and exact install/removal commands.

- [`extras/gamemode/`](extras/gamemode/) — udev permissions (`99-mbp16-amdgpu-pm.rules`), `gamemode.ini`, and `mbp16-gpu-3dfullscreen` to switch Radeon `3D_FULL_SCREEN` + PCIe ASPM only while games are running without changing CPU governor.
- [`extras/mangohud/`](extras/mangohud/) — `t2-hud-metric` + `MangoHud.conf` + `mangohud-tray` GNOME indicator to show Apple T2 SMC `CPU Vcore`, `CPU TDP`, `Fans`, and `Sys Power` in-game while keeping desktop apps blacklisted.
- [`extras/udev/`](extras/udev/) — `90-mbp16-tb3-xhci-pm.rules` (prevents Intel Titan Ridge Thunderbolt 3 xHCI sleep/resume dropouts) and `60-mbp16-nvme-iosched.rules` (`scheduler=none` for Apple NVMe).
- [`extras/lid-quiet/`](extras/lid-quiet/) — `mbp16-lid-quietd` + `mbp16-lid-mode` + systemd unit for a cool `~2.0 GHz` closed-lid background mode instead of sleep.

---

## Requirements (KaiT2en + GNOME)

- Hardware: **MacBook Pro 16" (2019, `MacBookPro16,1` / A2141)** with AMD Radeon Pro 5300M
- OS: **KaiT2en** (Fedora Linux T2 kernel with `t2smc`, `t2-fancontrol`, `t2-zonepowerd`, `tuned`, `polkit`)
- Desktop: **GNOME Shell** (for the tray icon, install/enable the **AppIndicator and KStatusNotifierItem Support** GNOME extension)
- Runtime & build packages on Fedora / KaiT2en:

```bash
sudo dnf install -y \
  python3 python3-gobject python3-cairo \
  gtk4 libadwaita \
  gtk3 libappindicator-gtk3 \
  gcc mesa-libEGL-devel mesa-libGLES-devel \
  acl systemd-udev tuned polkit
```

---

## Installation

### Option 1: From GitHub Release (`radeon5300m-uv-v1.0.0-linux-x86_64.tar.gz`)

```bash
tar -xzf radeon5300m-uv-v1.0.0-linux-x86_64.tar.gz
cd radeon5300m-uv-v1.0.0
./install.sh
```

`install.sh` installs the app into `~/.local/share/radeon5300m-uv/app`, links `~/.local/bin/radeon5300m-uv`, and creates the GNOME desktop entry `~/.local/share/applications/local.radeon5300m.uv.desktop`.

### Option 2: Build from Source

```bash
git clone https://github.com/imacorpoliz/radeon5300m-uv.git
cd radeon5300m-uv
make build
./install.sh
```

(`install.sh` also compiles `radeon5300m_uv/native/gpu_stress.c` automatically if `gcc` is installed and the binary is missing.)

---

## Uninstall & Restore to Factory Stock

Run from either the extracted folder (`./uninstall.sh`) or the installed copy (`~/.local/share/radeon5300m-uv/app/uninstall.sh`):

```bash
# 1. Remove user app files only (keeps boot services/profiles unless confirmed)
./uninstall.sh

# 2. Full uninstall + revert GPU pp_table, dGPU lock, CPU RAPL/service,
#    T2 fan config (.bak), polkit rules, and udev rules back to KaiT2en stock:
./uninstall.sh --restore-stock

# 3. Complete wipe including ~/.local/share/radeon5300m-uv (profiles, history, local backup):
./uninstall.sh --restore-stock --purge

# 4. Preview every uninstall & stock-restore action without modifying anything:
./uninstall.sh --restore-stock --dry-run
```

You can also invoke the standalone root stock-reset script directly via `sudo ./scripts/restore_stock.sh` (or `--dry-run`). Rebooting after `--restore-stock` is recommended for a completely clean factory kernel, SMU, and Intel RAPL state.

---

## Usage

Launch **MacBook Pro 16 Control Center** from GNOME Applications, or run from a terminal:

```bash
# Launch the GUI
radeon5300m-uv

# Start hidden in the GNOME top-bar tray
radeon5300m-uv --background

# Read-only CLI GPU status (safe when dGPU is sleeping in D3cold)
radeon5300m-uv --inspect

# Briefly wake sleeping dGPU via DRM render node to decode live pp_table, then let it sleep
radeon5300m-uv --inspect --wake

# Read-only CLI CPU clocks, RAPL power limits & T2 zonepower inspection
radeon5300m-uv --inspect-cpu

# Read-only CLI fans, chassis temp, battery limit & gaming inspection
radeon5300m-uv --inspect-system

# Dedicated CPU stress tests (keeps D3cold dGPU asleep; modes: all_core, single_core, gaming_burst, ram)
radeon5300m-uv --stress-cpu single_core --duration 15
radeon5300m-uv --stress-cpu all_core --threads 12 --duration 30

# Headless GPU / Combined artifact & VRAM/ALU stability stress test
radeon5300m-uv --stress gpu_all --duration 60 --vram-mb 256 --intensity high

# Scored reproducible benchmark & comparison against previous run
radeon5300m-uv --benchmark combined --duration 120
radeon5300m-uv --compare

# Read-only real V/F curve measurement under stepped load (40 s)
radeon5300m-uv --measure-vf --duration 40

# Export a validated preset binary without writing to /sys (Dry-Run)
radeon5300m-uv --export-bin /tmp/balanced.bin --preset balanced
```

Live T2 SMC power-zone monitor:

```bash
./scripts/zone_monitor.sh
```

---

## Running Tests

```bash
make test
```

> Note: 3 live-GPU hardware smoke tests require direct read/write access to `/dev/dri/renderD129` and will fail if the `Quiet`/`Battery` dGPU lock is active or no Radeon 5300M is present; all mocked unit tests run anywhere.

---

## License

MIT License — see [LICENSE](LICENSE).
