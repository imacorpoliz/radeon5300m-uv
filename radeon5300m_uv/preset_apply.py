"""Apply one of the four master presets (GPU + CPU + fans) in a single privileged run.

Used by the tray menu. The installed copy (see preset_install.py) runs as
``pkexec /usr/local/bin/mbp16-preset-apply NAME`` without a password, so it
accepts only a preset name and always reads the root-owned stock table.

The GPU table is the risky part: writing pp_table resets the SMU. It is
skipped while any other process holds the dGPU render node (a running game),
while a tuning session holds the session lock, or when the live table already
matches the preset.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

# Allow running directly via `pkexec python3 .../preset_apply.py`
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from radeon5300m_uv import (  # noqa: E402
    apply_helper,
    cpu_apply_helper,
    cpu_control,
    dgpu_lock,
    pptable,
    sensors,
    system_apply_helper,
    system_control,
)

# key -> (title, description, gpu preset, cpu preset, fan preset)
MASTER_MODES: dict[str, tuple[str, str, str, str, str]] = {
    "quiet": (
        "Quiet",
        "Quiet GPU (825mV/35W) + Quiet CPU (15W/20W, ~3.15 GHz) + Silent Fans (68°C) + dGPU kept asleep",
        "quiet",
        "quiet",
        "silent",
    ),
    "balanced": (
        "Balanced",
        "Balanced GPU (850mV/50W) + Balanced CPU (45W/55W, ~3.96 GHz) + Balanced Fans (58°C)",
        "balanced",
        "balanced",
        "balanced",
    ),
    "gaming": (
        "Gaming",
        "Gaming GPU (1350MHz/840mV/-50mV/50W, 3D_FULL_SCREEN) + Gaming CPU (35W/45W, ~3.87 GHz) + Gaming Fans (54°C)",
        "gaming",
        "gaming",
        "gaming",
    ),
    "battery": (
        "Battery",
        "Quiet GPU + Battery CPU (18W/25W, 44% ~2.0 GHz) + Silent Fans (68°C) + dGPU kept asleep",
        "quiet",
        "battery",
        "silent",
    ),
}
MASTER_ORDER: tuple[str, ...] = ("quiet", "balanced", "gaming", "battery")

ROOT_STOCK_PATH = pptable.GPU_BOOT_STOCK_PATH  # /etc/mbp16-gpu-stock.bin, root-owned


def identify_master_mode(
    gpu_key: str | None, cpu_key: str | None, fan_key: str | None
) -> str | None:
    """Return the master mode whose three sub-presets all match, else None."""
    for key, (_t, _d, gp, cp, fp) in MASTER_MODES.items():
        if (gpu_key, cpu_key, fan_key) == (gp, cp, fp):
            return key
    return None


def _node_identity(st: os.stat_result) -> tuple[str, int, int]:
    """Identity of a device: st_rdev for a character device, (st_dev, st_ino) otherwise."""
    if stat.S_ISCHR(st.st_mode):
        return ("chr", st.st_rdev, 0)
    return ("file", st.st_dev, st.st_ino)


def gpu_render_users(
    render_node: Path | None,
    proc_root: Path = Path("/proc"),
    exclude_pids: Iterable[int] = (),
) -> list[tuple[int, str]]:
    """Return (pid, comm) of processes holding the dGPU render node open.

    Descriptors are matched by the device's ``st_rdev`` (stat follows the /proc/PID/fd
    link), not by path strings, so bind mounts, symlinks and renamed nodes still match.
    Raises OSError when the node itself cannot be stat'ed; callers must fail closed.
    """
    if render_node is None:
        return []
    target = _node_identity(os.stat(render_node))
    skip = {int(p) for p in exclude_pids}
    users: list[tuple[int, str]] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) in skip:
            continue
        try:
            fds = list((entry / "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                if _node_identity(os.stat(fd)) == target:
                    try:
                        comm = (entry / "comm").read_text(encoding="utf-8").strip()
                    except OSError:
                        comm = "?"
                    users.append((int(entry.name), comm))
                    break
            except OSError:
                continue
    return users


def _users_skip(node: Path, proc_root: Path) -> dict[str, object] | None:
    """A skip result when the render node is busy or cannot be checked, else None."""
    try:
        users = gpu_render_users(node, proc_root, exclude_pids=(os.getpid(),))
    except OSError as exc:
        return {"gpu": "skipped", "reason": f"cannot check GPU users: {exc}"}
    if users:
        names = ", ".join(sorted({comm for _pid, comm in users}))
        return {"gpu": "skipped", "reason": f"GPU in use by {names}"}
    return None


def apply_gpu_preset(
    gpu_key: str,
    stock_bytes: bytes,
    *,
    pci_dir: Path = apply_helper.SYSFS_GPU_DIR,
    lock_path: Path = apply_helper.SESSION_LOCK_PATH,
    render_node: Path | None = None,
    proc_root: Path = Path("/proc"),
    dev_dir: Path = Path("/dev/dri"),
) -> dict[str, object]:
    """Write the GPU preset table unless that is unsafe or unnecessary right now."""
    hw_ok, hw_msg = sensors.check_gpu_hardware_identity(pci_dir)
    if not hw_ok:
        return {"gpu": "skipped", "reason": hw_msg}

    cfg = pptable.PRESETS[gpu_key].config
    new_bytes = pptable.apply_config_to_bytes(stock_bytes, cfg)
    pptable.validate_binary_against_stock(stock_bytes, new_bytes)

    node = render_node if render_node is not None else sensors.find_drm_render_node(pci_dir, dev_dir)
    if node is None and (pci_dir / "pp_table").exists():
        # Without the node the busy check is blind: a game could be running. Fail closed.
        return {"gpu": "skipped", "reason": "GPU render node not found, cannot check for running games"}
    if node is not None:
        busy = _users_skip(node, proc_root)
        if busy is not None:
            return busy

    try:
        lock_fd = apply_helper._acquire_session_lock(lock_path)
    except apply_helper.SessionRefused as exc:
        return {"gpu": "skipped", "reason": str(exc)}
    try:
        pp_path = pci_dir / "pp_table"
        with apply_helper._hold_gpu_awake(pci_dir):
            if node is not None:
                # A game may have started while the dGPU was waking: check right before the write.
                busy = _users_skip(node, proc_root)
                if busy is not None:
                    return busy
            prev_bytes = apply_helper._read_pp_table_with_retry(pp_path)
            if pptable.sha256_hex(prev_bytes) == pptable.sha256_hex(new_bytes):
                return {"gpu": "unchanged"}
            try:
                prev_cap = pptable.parse_pp_table(prev_bytes).power_limit_w
            except ValueError:
                prev_cap = None
            hwmon = sensors.find_hwmon_dir(pci_dir)
            cap_path = hwmon / "power1_cap" if hwmon is not None else None
            if cap_path is not None and not cap_path.exists():
                cap_path = None
            apply_helper.apply_and_maybe_revert(
                target_pp_path=pp_path,
                stock_bytes=stock_bytes,
                new_bytes=new_bytes,
                prev_bytes=prev_bytes,
                power_cap_path=cap_path,
                power_cap_w=cfg.power_limit_w,
                prev_power_cap_w=prev_cap,
                confirm_timeout=0.0,
            )
        return {"gpu": "applied", "sha256": pptable.sha256_hex(new_bytes)}
    finally:
        os.close(lock_fd)


GPU_3DFULLSCREEN_BIN = Path("/usr/local/bin/mbp16-gpu-3dfullscreen")
PCIE_ASPM_POLICY_PATH = Path("/sys/module/pcie_aspm/parameters/policy")


def _apply_gpu_profile_mode(gaming: bool, locked: bool = False) -> str | None:
    """Switch 5300M power profile (3D_FULL_SCREEN vs auto) and PCIe ASPM policy when running as root."""
    if os.geteuid() != 0:
        return None
    if gaming:
        if GPU_3DFULLSCREEN_BIN.is_file():
            subprocess.run([str(GPU_3DFULLSCREEN_BIN), "on"], check=False, timeout=5.0)
        return "3d_full_screen"
    if not locked:
        if GPU_3DFULLSCREEN_BIN.is_file():
            subprocess.run([str(GPU_3DFULLSCREEN_BIN), "off"], check=False, timeout=5.0)
        return "auto"
    if PCIE_ASPM_POLICY_PATH.exists():
        PCIE_ASPM_POLICY_PATH.write_text("powersave\n", encoding="utf-8")
    return "powersave"


def apply_master_preset(
    name: str,
    stock_bytes: bytes | None,
    *,
    cpu_apply: Callable[[cpu_control.CpuConfig], object] | None = None,
    fan_apply: Callable[[system_control.FanConfig], object] | None = None,
    gpu_apply: Callable[[str, bytes], dict[str, object]] | None = None,
    dgpu_lock_apply: Callable[[bool], object] | None = None,
    gpu_profile_apply: Callable[[bool, bool], object] | None = None,
) -> tuple[dict[str, object], bool]:
    """Apply CPU, fans, GPU table, then the dGPU lock. Returns (summary, all_ok).

    The CPU limits are persisted so sleep, lid and reboot restore this preset.
    Quiet and Battery lock the dGPU nodes (see dgpu_lock), the others unlock them.
    """
    if name not in MASTER_MODES:
        raise ValueError(f"Unknown preset {name!r}")
    _title, _desc, gpu_key, cpu_key, fan_key = MASTER_MODES[name]
    do_cpu = cpu_apply or (lambda cfg: cpu_apply_helper.apply_cpu_config(cfg, persist=True))
    do_fan = fan_apply or system_apply_helper.apply_fan_config
    do_gpu = gpu_apply or apply_gpu_preset
    do_lock = dgpu_lock_apply or dgpu_lock.apply
    do_gpu_profile = gpu_profile_apply or _apply_gpu_profile_mode

    summary: dict[str, object] = {"preset": name}
    ok = True
    for part, func, arg in (
        ("cpu", do_cpu, cpu_control.CPU_PRESETS[cpu_key][2]),
        ("fans", do_fan, system_control.FAN_PRESETS[fan_key][2]),
    ):
        try:
            func(arg)
            summary[part] = "applied"
        except Exception as exc:  # report and continue with the other parts
            summary[part] = f"error: {exc}"
            ok = False

    if stock_bytes is None:
        summary["gpu"] = "skipped"
        summary["gpu_reason"] = "stock table not available"
    else:
        try:
            res = do_gpu(gpu_key, stock_bytes)
            summary["gpu"] = res.get("gpu")
            if "reason" in res:
                summary["gpu_reason"] = res["reason"]
        except Exception as exc:
            summary["gpu"] = f"error: {exc}"
            ok = False

    # After the table write: that write needs the dGPU awake and goes through root anyway.
    locked = name in dgpu_lock.LOCKED_PRESETS
    try:
        do_lock(locked)
        summary["dgpu"] = "locked" if locked else "unlocked"
    except Exception as exc:
        summary["dgpu"] = f"error: {exc}"
        ok = False

    try:
        prof_res = do_gpu_profile(name == "gaming", locked)
        if prof_res is not None:
            summary["gpu_profile"] = prof_res
    except Exception as exc:
        summary["gpu_profile"] = f"error: {exc}"
        ok = False
    return summary, ok


def main(argv: list[str] | None = None, *, allow_stock_override: bool = True) -> int:
    parser = argparse.ArgumentParser(description="Apply a master preset (GPU + CPU + fans).")
    parser.add_argument("preset", choices=MASTER_ORDER)
    parser.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)  # power_auto
    if allow_stock_override:
        parser.add_argument("--stock-bin", type=Path, default=None)
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        print("Error: must run as root (via pkexec).", file=sys.stderr)
        return 1

    stock_path = getattr(args, "stock_bin", None) or ROOT_STOCK_PATH
    try:
        stock_bytes: bytes | None = Path(stock_path).read_bytes()
        pptable.check_header(stock_bytes)
    except (OSError, ValueError) as exc:
        print(f"WARN: GPU skipped, stock table unusable: {exc}", file=sys.stderr, flush=True)
        stock_bytes = None

    summary, ok = apply_master_preset(args.preset, stock_bytes)
    if not args.auto:
        try:
            from radeon5300m_uv import power_auto

            power_auto.remember_manual_choice(args.preset)
        except OSError as exc:
            print(f"WARN: could not remember AC preset: {exc}", file=sys.stderr, flush=True)
    print(f"APPLIED_PRESET {json.dumps(summary)}", flush=True)
    return 0 if ok else 1


def main_installed(argv: list[str] | None = None) -> int:
    """Entry point of the passwordless root wrapper: preset name only, root stock only."""
    return main(argv, allow_stock_override=False)


if __name__ == "__main__":
    raise SystemExit(main())
