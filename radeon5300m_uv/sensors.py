"""Strictly read-only telemetry reader for Radeon Pro 5300M (sysfs / hwmon)."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

PREFERRED_PCI_ADDR = "0000:03:00.0"
PCI_DIR = Path("/sys/bus/pci/devices") / PREFERRED_PCI_ADDR
AMD_VENDOR_ID = "0x1002"
NAVI14_DEVICE_ID = "0x7340"
EXPECTED_PCI_VENDOR = AMD_VENDOR_ID
EXPECTED_PCI_DEVICE = NAVI14_DEVICE_ID
EXPECTED_SUBSYS_VENDOR = "0x106b"
EXPECTED_SUBSYS_DEVICE = "0x0210"
PPFEATUREMASK_PATH = Path("/sys/module/amdgpu/parameters/ppfeaturemask")
_MHZ_LINE_RE = re.compile(r"^\s*\d+:\s*(\d+)\s*Mhz\s*\*\s*$", re.IGNORECASE)
_PROFILE_MODE_RE = re.compile(r"^\s*\d+\s+([A-Za-z0-9_]+)\s*\*\s*:\s*$")


@dataclass
class GpuTelemetry:
    pci_addr: str | None = None
    drm_card: str | None = None
    runtime_status: str | None = None
    is_sleeping: bool = False
    vbios_version: str | None = None
    vddgfx_mv: float | None = None
    power_w: float | None = None
    power_cap_w: float | None = None
    gfx_mhz: int | None = None
    mem_mhz: int | None = None
    temp_edge_c: float | None = None
    temp_junction_c: float | None = None
    fan_rpm: int | None = None
    gpu_busy_percent: int | None = None
    vram_used_mb: float | None = None
    vram_total_mb: float | None = None
    power_profile_mode: str | None = None
    ppfeaturemask: str | None = None
    overdrive_unlocked: bool = False
    od_sysfs_exists: bool = False
    is_stock: bool | None = None
    live_pp_sha256: str | None = None
    live_pp_bytes: bytes | None = None
    error: str | None = None


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_int(path: Path) -> int | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return int(text, 0)
    except ValueError:
        return None


def _read_active_dpm_mhz(path: Path) -> int | None:
    text = _read_text(path)
    if not text:
        return None
    for line in text.splitlines():
        m = _MHZ_LINE_RE.match(line)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                return None
    return None


def _read_active_power_profile(path: Path) -> str | None:
    text = _read_text(path)
    if not text:
        return None
    for line in text.splitlines():
        m = _PROFILE_MODE_RE.match(line)
        if m:
            return m.group(1)
    return None


def _matches_navi14(pci_dir: Path) -> bool:
    vendor = _read_text(pci_dir / "vendor")
    device = _read_text(pci_dir / "device")
    return (
        vendor is not None
        and device is not None
        and vendor.lower() == AMD_VENDOR_ID
        and device.lower() == NAVI14_DEVICE_ID
    )


def check_gpu_hardware_identity(pci_dir: Path = PCI_DIR) -> tuple[bool, str]:
    """Verify that pci_dir is an Apple MacBook Pro 16 Radeon Pro 5300M (1002:7340 / 106b:0210)."""
    vendor = _read_text(pci_dir / "vendor")
    device = _read_text(pci_dir / "device")
    if vendor is None or device is None:
        return True, "pci id unavailable"
    if vendor.lower() != EXPECTED_PCI_VENDOR or device.lower() != EXPECTED_PCI_DEVICE:
        return (
            False,
            f"Unsupported GPU PCI ID {vendor}:{device}; expected AMD Navi 14 ({EXPECTED_PCI_VENDOR}:{EXPECTED_PCI_DEVICE}).",
        )
    sub_vendor = _read_text(pci_dir / "subsystem_vendor")
    sub_device = _read_text(pci_dir / "subsystem_device")
    if sub_vendor is not None and sub_device is not None:
        if (
            sub_vendor.lower() != EXPECTED_SUBSYS_VENDOR
            or sub_device.lower() != EXPECTED_SUBSYS_DEVICE
        ):
            return (
                False,
                f"Unsupported GPU subsystem {sub_vendor}:{sub_device}; expected Apple Radeon Pro 5300M ({EXPECTED_SUBSYS_VENDOR}:{EXPECTED_SUBSYS_DEVICE}).",
            )
    return True, "AMD Radeon Pro 5300M (1002:7340 / 106b:0210)"


def find_gpu_pci_dir(sys_pci_root: Path = Path("/sys/bus/pci/devices")) -> Path | None:
    preferred = sys_pci_root / PREFERRED_PCI_ADDR
    if preferred.is_dir() and _matches_navi14(preferred):
        return preferred
    if not sys_pci_root.is_dir():
        return None
    try:
        for candidate in sorted(sys_pci_root.iterdir()):
            if candidate.is_dir() and _matches_navi14(candidate):
                return candidate
    except OSError:
        return None
    return None


def find_hwmon_dir(pci_dir: Path) -> Path | None:
    hwmon_root = pci_dir / "hwmon"
    if not hwmon_root.is_dir():
        return None
    try:
        candidates = sorted(p for p in hwmon_root.iterdir() if p.is_dir() and p.name.startswith("hwmon"))
    except OSError:
        return None
    for cand in candidates:
        if _read_text(cand / "name") == "amdgpu":
            return cand
    return candidates[0] if candidates else None


def find_drm_card_name(pci_dir: Path) -> str | None:
    drm_root = pci_dir / "drm"
    if not drm_root.is_dir():
        return None
    try:
        for p in sorted(drm_root.iterdir()):
            if p.name.startswith("card") and "-" not in p.name:
                return p.name
    except OSError:
        return None
    return None


def find_drm_render_node(
    pci_dir: Path | None = None, dev_dir: Path = Path("/dev/dri")
) -> Path | None:
    target_pci = pci_dir or find_gpu_pci_dir()
    if target_pci is None:
        return None
    drm_root = target_pci / "drm"
    if not drm_root.is_dir():
        return None
    try:
        for p in sorted(drm_root.iterdir()):
            if p.name.startswith("renderD"):
                dev_node = dev_dir / p.name
                if dev_node.exists():
                    return dev_node
    except OSError:
        return None
    return None


def read_runtime_status(pci_dir: Path | None = None) -> str | None:
    target_pci = pci_dir or find_gpu_pci_dir()
    if target_pci is None:
        return None
    return _read_text(target_pci / "power" / "runtime_status")


def find_t2smc_hwmon_dir(hwmon_root: Path = Path("/sys/class/hwmon")) -> Path | None:
    """Find Apple T2 SMC hwmon directory without touching PCIe dGPU sysfs."""
    if not hwmon_root.is_dir():
        return None
    try:
        candidates = sorted(p for p in hwmon_root.iterdir() if p.is_dir() and p.name.startswith("hwmon"))
    except OSError:
        return None
    for cand in candidates:
        if _read_text(cand / "name") == "t2smc":
            return cand
    return None


def read_t2smc_gpu_power_w(hwmon_root: Path = Path("/sys/class/hwmon")) -> float | None:
    """Read dGPU rail power (PG0R) in watts from T2 SMC without waking amdgpu."""
    smc_dir = find_t2smc_hwmon_dir(hwmon_root)
    if smc_dir is None:
        return None
    try:
        label_paths = sorted(smc_dir.glob("power*_label"))
    except OSError:
        return None
    for label_path in label_paths:
        if _read_text(label_path) != "PG0R":
            continue
        input_name = label_path.name.removesuffix("_label") + "_input"
        uw = _read_int(smc_dir / input_name)
        if uw is None:
            return None
        return uw / 1_000_000.0
    return None


@contextlib.contextmanager
def open_gpu_wake_handle(
    pci_dir: Path | None = None, timeout_s: float = 3.0
) -> Iterator[Path | None]:
    """Briefly open the dGPU DRM render node to wake it from D3cold, then close it on exit."""
    target_pci = pci_dir or find_gpu_pci_dir()
    if target_pci is None:
        yield None
        return

    render_node = find_drm_render_node(target_pci)
    if render_node is None:
        yield None
        return

    try:
        fd = os.open(str(render_node), os.O_RDWR)
    except OSError:
        yield None
        return

    try:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            status = read_runtime_status(target_pci)
            if status in (None, "active"):
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        yield render_node
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def read_live_pp_table_bytes(pci_dir: Path | None = None) -> bytes | None:
    target_pci = pci_dir or find_gpu_pci_dir()
    if target_pci is None:
        return None
    if read_runtime_status(target_pci) == "suspended":
        return None
    try:
        return (target_pci / "pp_table").read_bytes()
    except OSError:
        return None


def read_telemetry(
    stock_sha256: str | None = None,
    pci_dir: Path | None = None,
) -> GpuTelemetry:
    """Read all available GPU sensors and PowerPlay state without waking a sleeping dGPU."""
    gpu_dir = pci_dir or find_gpu_pci_dir()
    if gpu_dir is None:
        return GpuTelemetry(error="AMD Radeon Pro 5300M (1002:7340) not found in sysfs.")

    runtime_status = read_runtime_status(gpu_dir)
    drm_card = find_drm_card_name(gpu_dir)

    mask_str = _read_text(PPFEATUREMASK_PATH)
    overdrive_unlocked = False
    if mask_str is not None:
        try:
            overdrive_unlocked = bool(int(mask_str, 16) & 0x4000)
        except ValueError:
            overdrive_unlocked = False

    od_sysfs_exists = (gpu_dir / "pp_od_clk_voltage").exists()

    if runtime_status == "suspended":
        return GpuTelemetry(
            pci_addr=gpu_dir.name,
            drm_card=drm_card,
            runtime_status=runtime_status,
            is_sleeping=True,
            ppfeaturemask=mask_str,
            overdrive_unlocked=overdrive_unlocked,
            od_sysfs_exists=od_sysfs_exists,
        )

    hwmon = find_hwmon_dir(gpu_dir)
    vbios = _read_text(gpu_dir / "vbios_version")

    vddgfx_mv: float | None = None
    power_w: float | None = None
    power_cap_w: float | None = None
    gfx_mhz: int | None = None
    mem_mhz: int | None = None
    temp_edge_c: float | None = None
    temp_junction_c: float | None = None
    fan_rpm: int | None = None

    if hwmon is not None:
        in0 = _read_int(hwmon / "in0_input")
        if in0 is not None:
            vddgfx_mv = float(in0)

        p_avg = _read_int(hwmon / "power1_average")
        if p_avg is not None:
            power_w = p_avg / 1_000_000.0

        p_cap = _read_int(hwmon / "power1_cap")
        if p_cap is not None:
            power_cap_w = p_cap / 1_000_000.0

        f1 = _read_int(hwmon / "freq1_input")
        if f1 is not None and f1 > 0:
            gfx_mhz = int(round(f1 / 1_000_000.0))

        f2 = _read_int(hwmon / "freq2_input")
        if f2 is not None and f2 > 0:
            mem_mhz = int(round(f2 / 1_000_000.0))

        t1 = _read_int(hwmon / "temp1_input")
        if t1 is not None:
            temp_edge_c = t1 / 1000.0

        t2 = _read_int(hwmon / "temp2_input")
        if t2 is not None:
            temp_junction_c = t2 / 1000.0

        fan_rpm = _read_int(hwmon / "fan1_input")

    if gfx_mhz is None:
        gfx_mhz = _read_active_dpm_mhz(gpu_dir / "pp_dpm_sclk")
    if mem_mhz is None:
        mem_mhz = _read_active_dpm_mhz(gpu_dir / "pp_dpm_mclk")

    gpu_busy = _read_int(gpu_dir / "gpu_busy_percent")
    vram_used_b = _read_int(gpu_dir / "mem_info_vram_used")
    vram_total_b = _read_int(gpu_dir / "mem_info_vram_total")
    vram_used_mb = (vram_used_b / (1024.0 * 1024.0)) if vram_used_b is not None else None
    vram_total_mb = (vram_total_b / (1024.0 * 1024.0)) if vram_total_b is not None else None
    profile_mode = _read_active_power_profile(gpu_dir / "pp_power_profile_mode")

    live_bytes = read_live_pp_table_bytes(gpu_dir)
    live_sha: str | None = None
    is_stock: bool | None = None
    if live_bytes is not None:
        live_sha = hashlib.sha256(live_bytes).hexdigest()
        if stock_sha256:
            is_stock = live_sha == stock_sha256

    return GpuTelemetry(
        pci_addr=gpu_dir.name,
        drm_card=drm_card,
        runtime_status=runtime_status,
        is_sleeping=False,
        vbios_version=vbios,
        vddgfx_mv=vddgfx_mv,
        power_w=power_w,
        power_cap_w=power_cap_w,
        gfx_mhz=gfx_mhz,
        mem_mhz=mem_mhz,
        temp_edge_c=temp_edge_c,
        temp_junction_c=temp_junction_c,
        fan_rpm=fan_rpm,
        gpu_busy_percent=gpu_busy,
        vram_used_mb=vram_used_mb,
        vram_total_mb=vram_total_mb,
        power_profile_mode=profile_mode,
        ppfeaturemask=mask_str,
        overdrive_unlocked=overdrive_unlocked,
        od_sysfs_exists=od_sysfs_exists,
        is_stock=is_stock,
        live_pp_sha256=live_sha,
        live_pp_bytes=live_bytes,
    )
