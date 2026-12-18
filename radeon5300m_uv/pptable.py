"""PowerPlay table (SMU11 / Navi 14) parsing, validation, and modification for Radeon Pro 5300M."""

from __future__ import annotations

import ctypes as ct
import hashlib
import json
import math
import os
import struct
from dataclasses import asdict, dataclass
from pathlib import Path

PP_TABLE_TOTAL_SIZE = 1674
HEADER_SIZE = 482
SMC_PPTABLE_SIZE = 1192
EXPECTED_SMC_VERSION = 8

HDR_STRUCT_SIZE_FMT_CONTENT_OFF = 0
HDR_TABLE_REV_AND_SIZE_OFF = 4
HDR_MAX_GFX_CLK_OFF = 0x0036
HDR_MAX_UCLK_OFF = 0x004A
HDR_OD_CAP_OFF = 0x00C2
HDR_OD_CAP_COUNT = 9  # cap[0..8]: GFXCLK_FMAX..UCLK_FMAX

# Factory SsCurve coefficients from VBIOS 113-D32207P1-020 (Radeon Pro 5300M)
STOCK_SS_A = 0.20105
STOCK_SS_B = -0.08148
STOCK_SS_C = 0.65467

# Safety bounds for MacBook Pro 16" (2019) Radeon Pro 5300M
BOUNDS = {
    "max_voltage_gfx_mv": (700.0, 950.0),
    "min_voltage_gfx_mv": (650.0, 900.0),
    "max_voltage_soc_mv": (750.0, 1050.0),
    "static_voltage_offset_gfx_mv": (-100.0, 0.0),
    "max_gfx_clock_mhz": (500, 1450),
    "mem_dpm3_clock_mhz": (496, 750),
    "power_limit_w": (20, 50),
    "tdc_limit_gfx_a": (30, 60),
    "voltage_mode": (0, 2),
    "ss_curve_a": (-1.0, 2.0),
    "ss_curve_b": (-2.0, 2.0),
    "ss_curve_c": (0.4, 1.2),
    "avfs_gb_a": (-1.0, 1.0),
    "avfs_gb_b": (-1.0, 1.0),
    "avfs_gb_c": (-0.3, 1.2),
}


class QuadraticInt_t(ct.LittleEndianStructure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("a", ct.c_float), ("b", ct.c_float), ("c", ct.c_float)]


class LinearInt_t(ct.LittleEndianStructure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("m", ct.c_float), ("b", ct.c_float)]


class DroopInt_t(ct.LittleEndianStructure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("a", ct.c_float), ("b", ct.c_float), ("c", ct.c_float)]


class DpmDescriptor_t(ct.LittleEndianStructure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [
        ("VoltageMode", ct.c_uint8),
        ("SnapToDiscrete", ct.c_uint8),
        ("NumDiscreteLevels", ct.c_uint8),
        ("Padding", ct.c_uint8),
        ("ConversionToAvfsClk", LinearInt_t),
        ("SsCurve", QuadraticInt_t),
    ]


class I2cControllerConfig_t(ct.LittleEndianStructure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [
        ("Enabled", ct.c_uint8),
        ("Speed", ct.c_uint8),
        ("Padding", ct.c_uint8 * 2),
        ("SlaveAddress", ct.c_uint32),
        ("ControllerPort", ct.c_uint8),
        ("ControllerName", ct.c_uint8),
        ("ThermalThrotter", ct.c_uint8),
        ("I2cProtocol", ct.c_uint8),
    ]


class PPTable_t(ct.LittleEndianStructure):
    """Exact layout of smu11_driver_if_navi10.h::PPTable_t (1192 bytes)."""

    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [
        ("Version", ct.c_uint32),
        ("FeaturesToRun", ct.c_uint32 * 2),
        ("SocketPowerLimitAc", ct.c_uint16 * 4),
        ("SocketPowerLimitAcTau", ct.c_uint16 * 4),
        ("SocketPowerLimitDc", ct.c_uint16 * 4),
        ("SocketPowerLimitDcTau", ct.c_uint16 * 4),
        ("TdcLimitSoc", ct.c_uint16),
        ("TdcLimitSocTau", ct.c_uint16),
        ("TdcLimitGfx", ct.c_uint16),
        ("TdcLimitGfxTau", ct.c_uint16),
        ("TedgeLimit", ct.c_uint16),
        ("ThotspotLimit", ct.c_uint16),
        ("TmemLimit", ct.c_uint16),
        ("Tvr_gfxLimit", ct.c_uint16),
        ("Tvr_mem0Limit", ct.c_uint16),
        ("Tvr_mem1Limit", ct.c_uint16),
        ("Tvr_socLimit", ct.c_uint16),
        ("Tliquid0Limit", ct.c_uint16),
        ("Tliquid1Limit", ct.c_uint16),
        ("TplxLimit", ct.c_uint16),
        ("FitLimit", ct.c_uint32),
        ("PpmPowerLimit", ct.c_uint16),
        ("PpmTemperatureThreshold", ct.c_uint16),
        ("ThrottlerControlMask", ct.c_uint32),
        ("FwDStateMask", ct.c_uint32),
        ("UlvVoltageOffsetSoc", ct.c_uint16),
        ("UlvVoltageOffsetGfx", ct.c_uint16),
        ("GceaLinkMgrIdleThreshold", ct.c_uint8),
        ("paddingRlcUlvParams", ct.c_uint8 * 3),
        ("UlvSmnclkDid", ct.c_uint8),
        ("UlvMp1clkDid", ct.c_uint8),
        ("UlvGfxclkBypass", ct.c_uint8),
        ("Padding234", ct.c_uint8),
        ("MinVoltageUlvGfx", ct.c_uint16),
        ("MinVoltageUlvSoc", ct.c_uint16),
        ("MinVoltageGfx", ct.c_uint16),
        ("MinVoltageSoc", ct.c_uint16),
        ("MaxVoltageGfx", ct.c_uint16),
        ("MaxVoltageSoc", ct.c_uint16),
        ("LoadLineResistanceGfx", ct.c_uint16),
        ("LoadLineResistanceSoc", ct.c_uint16),
        ("DpmDescriptor", DpmDescriptor_t * 9),
        ("FreqTableGfx", ct.c_uint16 * 16),
        ("FreqTableVclk", ct.c_uint16 * 8),
        ("FreqTableDclk", ct.c_uint16 * 8),
        ("FreqTableSocclk", ct.c_uint16 * 8),
        ("FreqTableUclk", ct.c_uint16 * 4),
        ("FreqTableDcefclk", ct.c_uint16 * 8),
        ("FreqTableDispclk", ct.c_uint16 * 8),
        ("FreqTablePixclk", ct.c_uint16 * 8),
        ("FreqTablePhyclk", ct.c_uint16 * 8),
        ("Paddingclks", ct.c_uint32 * 16),
        ("DcModeMaxFreq", ct.c_uint16 * 9),
        ("Padding8_Clks", ct.c_uint16),
        ("FreqTableUclkDiv", ct.c_uint8 * 4),
        ("Mp0clkFreq", ct.c_uint16 * 2),
        ("Mp0DpmVoltage", ct.c_uint16 * 2),
        ("MemVddciVoltage", ct.c_uint16 * 4),
        ("MemMvddVoltage", ct.c_uint16 * 4),
        ("GfxclkFgfxoffEntry", ct.c_uint16),
        ("GfxclkFinit", ct.c_uint16),
        ("GfxclkFidle", ct.c_uint16),
        ("GfxclkSlewRate", ct.c_uint16),
        ("GfxclkFopt", ct.c_uint16),
        ("Padding567", ct.c_uint8 * 2),
        ("GfxclkDsMaxFreq", ct.c_uint16),
        ("GfxclkSource", ct.c_uint8),
        ("Padding456", ct.c_uint8),
        ("LowestUclkReservedForUlv", ct.c_uint8),
        ("paddingUclk", ct.c_uint8 * 3),
        ("MemoryType", ct.c_uint8),
        ("MemoryChannels", ct.c_uint8),
        ("PaddingMem", ct.c_uint8 * 2),
        ("PcieGenSpeed", ct.c_uint8 * 2),
        ("PcieLaneCount", ct.c_uint8 * 2),
        ("LclkFreq", ct.c_uint16 * 2),
        ("EnableTdpm", ct.c_uint16),
        ("TdpmHighHystTemperature", ct.c_uint16),
        ("TdpmLowHystTemperature", ct.c_uint16),
        ("GfxclkFreqHighTempLimit", ct.c_uint16),
        ("FanStopTemp", ct.c_uint16),
        ("FanStartTemp", ct.c_uint16),
        ("FanGainEdge", ct.c_uint16),
        ("FanGainHotspot", ct.c_uint16),
        ("FanGainLiquid0", ct.c_uint16),
        ("FanGainLiquid1", ct.c_uint16),
        ("FanGainVrGfx", ct.c_uint16),
        ("FanGainVrSoc", ct.c_uint16),
        ("FanGainVrMem0", ct.c_uint16),
        ("FanGainVrMem1", ct.c_uint16),
        ("FanGainPlx", ct.c_uint16),
        ("FanGainMem", ct.c_uint16),
        ("FanPwmMin", ct.c_uint16),
        ("FanAcousticLimitRpm", ct.c_uint16),
        ("FanThrottlingRpm", ct.c_uint16),
        ("FanMaximumRpm", ct.c_uint16),
        ("FanTargetTemperature", ct.c_uint16),
        ("FanTargetGfxclk", ct.c_uint16),
        ("FanTempInputSelect", ct.c_uint8),
        ("FanPadding", ct.c_uint8),
        ("FanZeroRpmEnable", ct.c_uint8),
        ("FanTachEdgePerRev", ct.c_uint8),
        ("FuzzyFan_ErrorSetDelta", ct.c_int16),
        ("FuzzyFan_ErrorRateSetDelta", ct.c_int16),
        ("FuzzyFan_PwmSetDelta", ct.c_int16),
        ("FuzzyFan_Reserved", ct.c_uint16),
        ("OverrideAvfsGb", ct.c_uint8 * 2),
        ("Padding8_Avfs", ct.c_uint8 * 2),
        ("qAvfsGb", QuadraticInt_t * 2),
        ("dBtcGbGfxPll", DroopInt_t),
        ("dBtcGbGfxDfll", DroopInt_t),
        ("dBtcGbSoc", DroopInt_t),
        ("qAgingGb", LinearInt_t * 2),
        ("qStaticVoltageOffset", QuadraticInt_t * 2),
        ("DcTol", ct.c_uint16 * 2),
        ("DcBtcEnabled", ct.c_uint8 * 2),
        ("Padding8_GfxBtc", ct.c_uint8 * 2),
        ("DcBtcMin", ct.c_uint16 * 2),
        ("DcBtcMax", ct.c_uint16 * 2),
        ("DebugOverrides", ct.c_uint32),
        ("ReservedEquation0", QuadraticInt_t),
        ("ReservedEquation1", QuadraticInt_t),
        ("ReservedEquation2", QuadraticInt_t),
        ("ReservedEquation3", QuadraticInt_t),
        ("TotalPowerConfig", ct.c_uint8),
        ("TotalPowerSpare1", ct.c_uint8),
        ("TotalPowerSpare2", ct.c_uint16),
        ("PccThresholdLow", ct.c_uint16),
        ("PccThresholdHigh", ct.c_uint16),
        ("MGpuFanBoostLimitRpm", ct.c_uint32),
        ("PaddingAPCC", ct.c_uint32 * 5),
        ("VDDGFX_TVmin", ct.c_uint16),
        ("VDDSOC_TVmin", ct.c_uint16),
        ("VDDGFX_Vmin_HiTemp", ct.c_uint16),
        ("VDDGFX_Vmin_LoTemp", ct.c_uint16),
        ("VDDSOC_Vmin_HiTemp", ct.c_uint16),
        ("VDDSOC_Vmin_LoTemp", ct.c_uint16),
        ("VDDGFX_TVminHystersis", ct.c_uint16),
        ("VDDSOC_TVminHystersis", ct.c_uint16),
        ("BtcConfig", ct.c_uint32),
        ("SsFmin", ct.c_uint16 * 10),
        ("DcBtcGb", ct.c_uint16 * 2),
        ("Reserved", ct.c_uint32 * 8),
        ("I2cControllers", I2cControllerConfig_t * 8),
        ("MaxVoltageStepGfx", ct.c_uint16),
        ("MaxVoltageStepSoc", ct.c_uint16),
        ("VddGfxVrMapping", ct.c_uint8),
        ("VddSocVrMapping", ct.c_uint8),
        ("VddMem0VrMapping", ct.c_uint8),
        ("VddMem1VrMapping", ct.c_uint8),
        ("GfxUlvPhaseSheddingMask", ct.c_uint8),
        ("SocUlvPhaseSheddingMask", ct.c_uint8),
        ("ExternalSensorPresent", ct.c_uint8),
        ("Padding8_V", ct.c_uint8),
        ("GfxMaxCurrent", ct.c_uint16),
        ("GfxOffset", ct.c_int8),
        ("Padding_TelemetryGfx", ct.c_uint8),
        ("SocMaxCurrent", ct.c_uint16),
        ("SocOffset", ct.c_int8),
        ("Padding_TelemetrySoc", ct.c_uint8),
        ("Mem0MaxCurrent", ct.c_uint16),
        ("Mem0Offset", ct.c_int8),
        ("Padding_TelemetryMem0", ct.c_uint8),
        ("Mem1MaxCurrent", ct.c_uint16),
        ("Mem1Offset", ct.c_int8),
        ("Padding_TelemetryMem1", ct.c_uint8),
        ("AcDcGpio", ct.c_uint8),
        ("AcDcPolarity", ct.c_uint8),
        ("VR0HotGpio", ct.c_uint8),
        ("VR0HotPolarity", ct.c_uint8),
        ("VR1HotGpio", ct.c_uint8),
        ("VR1HotPolarity", ct.c_uint8),
        ("GthrGpio", ct.c_uint8),
        ("GthrPolarity", ct.c_uint8),
        ("LedPin0", ct.c_uint8),
        ("LedPin1", ct.c_uint8),
        ("LedPin2", ct.c_uint8),
        ("padding8_4", ct.c_uint8),
        ("PllGfxclkSpreadEnabled", ct.c_uint8),
        ("PllGfxclkSpreadPercent", ct.c_uint8),
        ("PllGfxclkSpreadFreq", ct.c_uint16),
        ("DfllGfxclkSpreadEnabled", ct.c_uint8),
        ("DfllGfxclkSpreadPercent", ct.c_uint8),
        ("DfllGfxclkSpreadFreq", ct.c_uint16),
        ("UclkSpreadEnabled", ct.c_uint8),
        ("UclkSpreadPercent", ct.c_uint8),
        ("UclkSpreadFreq", ct.c_uint16),
        ("SoclkSpreadEnabled", ct.c_uint8),
        ("SocclkSpreadPercent", ct.c_uint8),
        ("SocclkSpreadFreq", ct.c_uint16),
        ("TotalBoardPower", ct.c_uint16),
        ("BoardPadding", ct.c_uint16),
        ("MvddRatio", ct.c_uint32),
        ("RenesesLoadLineEnabled", ct.c_uint8),
        ("GfxLoadlineResistance", ct.c_uint8),
        ("SocLoadlineResistance", ct.c_uint8),
        ("Padding8_Loadline", ct.c_uint8),
        ("BoardReserved", ct.c_uint32 * 8),
        ("MmHubPadding", ct.c_uint32 * 8),
    ]


assert ct.sizeof(PPTable_t) == SMC_PPTABLE_SIZE, (
    f"Unexpected PPTable_t size: {ct.sizeof(PPTable_t)} != {SMC_PPTABLE_SIZE}"
)


def _compute_mutable_byte_indices() -> frozenset[int]:
    """Exact set of byte offsets in pp_table allowed to be modified."""
    indices: set[int] = set()
    # smu_11_0_powerplay_table header
    indices.update(range(HDR_MAX_GFX_CLK_OFF, HDR_MAX_GFX_CLK_OFF + 4))
    indices.update(range(HDR_MAX_UCLK_OFF, HDR_MAX_UCLK_OFF + 4))
    indices.update(range(HDR_OD_CAP_OFF, HDR_OD_CAP_OFF + HDR_OD_CAP_COUNT))

    # Fields inside smc_pptable (PPTable_t starting at HEADER_SIZE)
    def add_smc_range(offset: int, size: int) -> None:
        indices.update(range(HEADER_SIZE + offset, HEADER_SIZE + offset + size))

    add_smc_range(PPTable_t.SocketPowerLimitAc.offset, 2)
    add_smc_range(PPTable_t.SocketPowerLimitDc.offset, 2)
    add_smc_range(PPTable_t.TdcLimitGfx.offset, 2)
    add_smc_range(PPTable_t.MinVoltageGfx.offset, 2)
    add_smc_range(PPTable_t.MaxVoltageGfx.offset, 2)
    add_smc_range(PPTable_t.MaxVoltageSoc.offset, 2)

    # DpmDescriptor[0]: VoltageMode (offset 0, size 1) and SsCurve (offset 12, size 12)
    dpm0_off = PPTable_t.DpmDescriptor.offset
    add_smc_range(dpm0_off + DpmDescriptor_t.VoltageMode.offset, 1)
    add_smc_range(dpm0_off + DpmDescriptor_t.SsCurve.offset, ct.sizeof(QuadraticInt_t))

    # FreqTableGfx[1], FreqTableUclk[3], DcModeMaxFreq[0], DcModeMaxFreq[2]
    add_smc_range(PPTable_t.FreqTableGfx.offset + 2, 2)
    add_smc_range(PPTable_t.FreqTableUclk.offset + 6, 2)
    add_smc_range(PPTable_t.DcModeMaxFreq.offset + 0, 2)
    add_smc_range(PPTable_t.DcModeMaxFreq.offset + 4, 2)

    # OverrideAvfsGb[0], qAvfsGb[0], qStaticVoltageOffset[0].c
    add_smc_range(PPTable_t.OverrideAvfsGb.offset, 1)
    add_smc_range(PPTable_t.qAvfsGb.offset, ct.sizeof(QuadraticInt_t))
    add_smc_range(
        PPTable_t.qStaticVoltageOffset.offset + QuadraticInt_t.c.offset, 4
    )
    return frozenset(indices)


MUTABLE_BYTE_INDICES = _compute_mutable_byte_indices()


@dataclass
class TuningConfig:
    """Undervolt and power-tuning parameters for Radeon Pro 5300M."""

    max_voltage_gfx_mv: float = 950.0
    min_voltage_gfx_mv: float = 700.0
    max_voltage_soc_mv: float = 1050.0
    static_voltage_offset_gfx_mv: float = 0.0
    max_gfx_clock_mhz: int = 1250
    mem_dpm3_clock_mhz: int = 750
    power_limit_w: int = 50
    tdc_limit_gfx_a: int = 60
    voltage_mode: int = 0
    ss_curve_a: float = STOCK_SS_A
    ss_curve_b: float = STOCK_SS_B
    ss_curve_c: float = STOCK_SS_C
    override_avfs_gb: bool = False
    avfs_gb_a: float = 0.0
    avfs_gb_b: float = 0.0
    avfs_gb_c: float = 0.0
    unlock_overdrive_caps: bool = False


@dataclass(frozen=True)
class Preset:
    key: str
    title: str
    description: str
    config: TuningConfig


PRESETS: dict[str, Preset] = {
    "stock": Preset(
        key="stock",
        title="Apple Stock (5300M)",
        description="Factory VBIOS 113-D32207P1-020 defaults: up to 950 mV, 1250 MHz, 50 W.",
        config=TuningConfig(),
    ),
    "quiet": Preset(
        key="quiet",
        title="Quiet (35 W / 825 mV)",
        description="Strict 35 W power cap and 825 mV ceiling, 1150 MHz core, 736 MHz memory: minimal heat and fan noise.",
        config=TuningConfig(
            max_voltage_gfx_mv=825.0,
            static_voltage_offset_gfx_mv=-50.0,
            max_gfx_clock_mhz=1150,
            mem_dpm3_clock_mhz=736,
            power_limit_w=35,
        ),
    ),
    "balanced": Preset(
        key="balanced",
        title="Balanced (50 W / 850 mV)",
        description="Caps core voltage at 850 mV with a -40 mV offset and 736 MHz memory. Safe daily default.",
        config=TuningConfig(
            max_voltage_gfx_mv=850.0,
            static_voltage_offset_gfx_mv=-40.0,
            max_gfx_clock_mhz=1250,
            mem_dpm3_clock_mhz=736,
            power_limit_w=50,
        ),
    ),
    "gaming": Preset(
        key="gaming",
        title="Gaming (50 W / 840 mV / 1350 MHz)",
        description="Tuned gaming profile: 1350 MHz core, 750 MHz UCLK slot (736 MHz active), 840 mV cap, -50 mV offset, 50 W. No AVFS override.",
        config=TuningConfig(
            max_voltage_gfx_mv=840.0,
            static_voltage_offset_gfx_mv=-50.0,
            max_gfx_clock_mhz=1350,
            mem_dpm3_clock_mhz=750,
            power_limit_w=50,
        ),
    ),
}


def get_data_dir() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "radeon5300m-uv"


def get_bundled_stock_path() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "stock_pp_table.bin"


def get_stock_bin_path() -> Path:
    primary = get_data_dir() / "stock_pp_table.bin"
    if primary.exists():
        return primary
    bundled = get_bundled_stock_path()
    if bundled.exists():
        return bundled
    return primary


def get_stock_sha256_path() -> Path:
    return get_data_dir() / "stock_pp_table.sha256"


def get_profiles_dir() -> Path:
    return get_data_dir() / "profiles"


def load_stock_bytes() -> bytes:
    path = get_stock_bin_path()
    if not path.exists():
        raise FileNotFoundError(
            f"Stock pp_table backup not found: {path}"
        )
    return path.read_bytes()


def ensure_user_stock_backup(
    live_bytes: bytes | None,
    *,
    data_dir: Path | None = None,
    boot_bin_path: Path | None = None,
) -> Path | None:
    """Save the user's native stock pp_table once if no local backup or active boot override exists."""
    if not live_bytes:
        return None
    boot_path = GPU_BOOT_BIN_PATH if boot_bin_path is None else boot_bin_path
    if boot_path.exists():
        return None
    target_dir = data_dir or get_data_dir()
    stock_path = target_dir / "stock_pp_table.bin"
    if stock_path.exists():
        return None
    try:
        check_header(live_bytes)
    except ValueError:
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    tmp = stock_path.with_name(f".{stock_path.name}.tmp")
    tmp.write_bytes(live_bytes)
    os.chmod(tmp, 0o644)
    os.replace(tmp, stock_path)
    sha_path = target_dir / "stock_pp_table.sha256"
    sha_tmp = sha_path.with_name(f".{sha_path.name}.tmp")
    sha_tmp.write_text(sha256_hex(live_bytes) + "\n", encoding="utf-8")
    os.chmod(sha_tmp, 0o644)
    os.replace(sha_tmp, sha_path)
    return stock_path


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean_float(val: float) -> float:
    f = float(val)
    return 0.0 if abs(f) < 1e-7 else f


def _q2_to_mv(q2_val: int) -> float:
    return round(q2_val / 4.0, 2)


def _mv_to_q2(mv: float) -> int:
    return int(round(mv * 4.0))


def check_header(raw: bytes) -> None:
    if len(raw) != PP_TABLE_TOTAL_SIZE:
        raise ValueError(
            f"Invalid pp_table size: {len(raw)} bytes (expected {PP_TABLE_TOTAL_SIZE})."
        )
    struct_size, fmt_rev, content_rev = struct.unpack_from(
        "<HBB", raw, HDR_STRUCT_SIZE_FMT_CONTENT_OFF
    )
    if (struct_size, fmt_rev, content_rev) != (PP_TABLE_TOTAL_SIZE, 12, 0):
        raise ValueError(
            f"Invalid pp_table header: size={struct_size}, fmt={fmt_rev}, content={content_rev}."
        )
    table_rev, table_size = struct.unpack_from("<BH", raw, HDR_TABLE_REV_AND_SIZE_OFF)
    if table_rev != 1 or table_size != HEADER_SIZE:
        raise ValueError(
            f"Invalid PowerPlay header format: rev={table_rev}, table_size={table_size}."
        )

# Lowest total shift (mV) the AVFS override polynomial plus offset may reach.
# Curves below this crashed the GPU (fell off the bus) despite passing bounds.
AVFS_MIN_TOTAL_SHIFT_MV: float = -100.0


def avfs_override_errors(cfg: TuningConfig) -> list[str]:
    """Reject enabled AVFS overrides whose curve plus offset dips below the safe floor."""
    if not cfg.override_avfs_gb:
        return []
    coeffs = (cfg.avfs_gb_a, cfg.avfs_gb_b, cfg.avfs_gb_c)
    if not all(math.isfinite(float(c)) for c in coeffs):
        return []
    if not any(abs(c) > 1e-7 for c in coeffs):
        return []
    offset = float(cfg.static_voltage_offset_gfx_mv)
    if not math.isfinite(offset):
        return []
    max_mhz = max(700, int(cfg.max_gfx_clock_mhz))
    worst_mv = math.inf
    worst_ghz = 0.7
    f_mhz = 700
    while f_mhz <= max_mhz + 1e-9:
        f_ghz = f_mhz / 1000.0
        mv = (
            cfg.avfs_gb_a * f_ghz * f_ghz + cfg.avfs_gb_b * f_ghz + cfg.avfs_gb_c
        ) * 1000.0 + offset
        if mv < worst_mv:
            worst_mv, worst_ghz = mv, f_ghz
        f_mhz += 50
    if worst_mv < AVFS_MIN_TOTAL_SHIFT_MV:
        return [
            f"AVFS override curve drops to {worst_mv:.0f} mV at {worst_ghz:.2f} GHz "
            f"(limit {AVFS_MIN_TOTAL_SHIFT_MV:.0f} mV); this class of curve crashed the GPU."
        ]
    return []


def validate_config(cfg: TuningConfig) -> list[str]:
    """Validate parameters against Radeon Pro 5300M safety bounds."""
    errors: list[str] = []

    numeric_checks = [
        ("Max GFX Voltage (mV)", cfg.max_voltage_gfx_mv, "max_voltage_gfx_mv"),
        ("Min GFX Voltage (mV)", cfg.min_voltage_gfx_mv, "min_voltage_gfx_mv"),
        ("Max SoC Voltage (mV)", cfg.max_voltage_soc_mv, "max_voltage_soc_mv"),
        (
            "Static GFX Voltage Offset (mV)",
            cfg.static_voltage_offset_gfx_mv,
            "static_voltage_offset_gfx_mv",
        ),
        ("Max GFX Clock (MHz)", cfg.max_gfx_clock_mhz, "max_gfx_clock_mhz"),
        ("Memory DPM 3 Clock (MHz)", cfg.mem_dpm3_clock_mhz, "mem_dpm3_clock_mhz"),
        ("PPT Power Limit (W)", cfg.power_limit_w, "power_limit_w"),
        ("GFX TDC Current Limit (A)", cfg.tdc_limit_gfx_a, "tdc_limit_gfx_a"),
        ("VoltageMode", cfg.voltage_mode, "voltage_mode"),
        ("SsCurve.a", cfg.ss_curve_a, "ss_curve_a"),
        ("SsCurve.b", cfg.ss_curve_b, "ss_curve_b"),
        ("SsCurve.c", cfg.ss_curve_c, "ss_curve_c"),
        ("qAvfsGb.a", cfg.avfs_gb_a, "avfs_gb_a"),
        ("qAvfsGb.b", cfg.avfs_gb_b, "avfs_gb_b"),
        ("qAvfsGb.c", cfg.avfs_gb_c, "avfs_gb_c"),
    ]
    for label, val, key in numeric_checks:
        if isinstance(val, bool) or not math.isfinite(float(val)):
            errors.append(f"{label}: invalid numeric value ({val}).")
            continue
        lo, hi = BOUNDS[key]
        if val < lo or val > hi:
            errors.append(f"{label}: value {val} is outside safe range [{lo}; {hi}].")

    if (
        math.isfinite(cfg.min_voltage_gfx_mv)
        and math.isfinite(cfg.max_voltage_gfx_mv)
        and cfg.min_voltage_gfx_mv > cfg.max_voltage_gfx_mv
    ):
        errors.append(
            f"Min GFX Voltage ({cfg.min_voltage_gfx_mv} mV) cannot exceed Max ({cfg.max_voltage_gfx_mv} mV)."
        )

    if cfg.voltage_mode not in (0, 1, 2):
        errors.append(f"VoltageMode must be 0, 1, or 2 (got {cfg.voltage_mode}).")

    if not errors:
        errors.extend(avfs_override_errors(cfg))

    if not errors and voltage_curve_is_enforced(cfg):
        required_mv = required_voltage_mv(cfg, float(cfg.max_gfx_clock_mhz))
        if cfg.max_voltage_gfx_mv + 0.5 < required_mv:
            errors.append(
                f"Max GFX Voltage ({cfg.max_voltage_gfx_mv:.0f} mV) is below the "
                f"{required_mv:.0f} mV the V/F curve needs at {cfg.max_gfx_clock_mhz} MHz. "
                "Raise the voltage, reduce the negative offset, or lower Max GFX Clock."
            )

    return errors


def voltage_curve_is_enforced(cfg: TuningConfig) -> bool:
    """True when the table holds the curve the SMU follows, not the fused AVFS curve."""
    has_avfs_override = cfg.override_avfs_gb and (
        abs(cfg.avfs_gb_a) > 1e-7
        or abs(cfg.avfs_gb_b) > 1e-7
        or abs(cfg.avfs_gb_c) > 1e-7
    )
    return cfg.voltage_mode == 2 or bool(has_avfs_override)


def required_voltage_mv(cfg: TuningConfig, freq_mhz: float) -> float:
    """Voltage (mV) the configured curve asks for at freq_mhz, before the Max GFX clamp."""
    f_ghz = max(0.0, freq_mhz / 1000.0)
    ss_mv = (
        cfg.ss_curve_a * (f_ghz * f_ghz) + cfg.ss_curve_b * f_ghz + cfg.ss_curve_c
    ) * 1000.0 + cfg.static_voltage_offset_gfx_mv
    has_avfs_override = cfg.override_avfs_gb and (
        abs(cfg.avfs_gb_a) > 1e-7
        or abs(cfg.avfs_gb_b) > 1e-7
        or abs(cfg.avfs_gb_c) > 1e-7
    )
    if has_avfs_override and cfg.voltage_mode != 2:
        avfs_mv = (
            cfg.avfs_gb_a * (f_ghz * f_ghz) + cfg.avfs_gb_b * f_ghz + cfg.avfs_gb_c
        ) * 1000.0 + cfg.static_voltage_offset_gfx_mv
        return min(avfs_mv, ss_mv) if cfg.voltage_mode == 1 else avfs_mv
    return ss_mv


def parse_pp_table(raw: bytes) -> TuningConfig:
    """Parse binary pp_table (1674 bytes) into TuningConfig."""
    check_header(raw)
    smc = PPTable_t.from_buffer_copy(raw[HEADER_SIZE:])
    if smc.Version != EXPECTED_SMC_VERSION:
        raise ValueError(
            f"Unsupported smc_pptable version: {smc.Version} (expected {EXPECTED_SMC_VERSION})."
        )

    od_caps = raw[HDR_OD_CAP_OFF : HDR_OD_CAP_OFF + HDR_OD_CAP_COUNT]
    unlock_od = any(b != 0 for b in od_caps)

    ss = smc.DpmDescriptor[0].SsCurve
    avfs = smc.qAvfsGb[0]
    offset_mv = round(float(smc.qStaticVoltageOffset[0].c) * 1000.0, 2)
    if abs(offset_mv) < 1e-4:
        offset_mv = 0.0

    return TuningConfig(
        max_voltage_gfx_mv=_q2_to_mv(smc.MaxVoltageGfx),
        min_voltage_gfx_mv=_q2_to_mv(smc.MinVoltageGfx),
        max_voltage_soc_mv=_q2_to_mv(smc.MaxVoltageSoc),
        static_voltage_offset_gfx_mv=offset_mv,
        max_gfx_clock_mhz=int(smc.FreqTableGfx[1]),
        mem_dpm3_clock_mhz=int(smc.FreqTableUclk[3]),
        power_limit_w=int(smc.SocketPowerLimitAc[0]),
        tdc_limit_gfx_a=int(smc.TdcLimitGfx),
        voltage_mode=int(smc.DpmDescriptor[0].VoltageMode),
        ss_curve_a=_clean_float(round(float(ss.a), 6)),
        ss_curve_b=_clean_float(round(float(ss.b), 6)),
        ss_curve_c=_clean_float(round(float(ss.c), 6)),
        override_avfs_gb=bool(smc.OverrideAvfsGb[0]),
        avfs_gb_a=_clean_float(round(float(avfs.a), 6)),
        avfs_gb_b=_clean_float(round(float(avfs.b), 6)),
        avfs_gb_c=_clean_float(round(float(avfs.c), 6)),
        unlock_overdrive_caps=unlock_od,
    )


def apply_config_to_bytes(base_raw: bytes, cfg: TuningConfig) -> bytes:
    """Return a new valid 1674-byte pp_table based on base_raw."""
    check_header(base_raw)
    errors = validate_config(cfg)
    if errors:
        raise ValueError("Invalid tuning parameters:\n" + "\n".join(errors))

    buf = bytearray(base_raw)
    smc = PPTable_t.from_buffer(buf, HEADER_SIZE)
    if smc.Version != EXPECTED_SMC_VERSION:
        raise ValueError(
            f"Unsupported smc_pptable version: {smc.Version} (expected {EXPECTED_SMC_VERSION})."
        )

    # Voltages (in Q2 units: 0.25 mV)
    smc.MaxVoltageGfx = _mv_to_q2(cfg.max_voltage_gfx_mv)
    smc.MinVoltageGfx = _mv_to_q2(cfg.min_voltage_gfx_mv)
    smc.MaxVoltageSoc = _mv_to_q2(cfg.max_voltage_soc_mv)
    smc.qStaticVoltageOffset[0].c = _clean_float(
        float(cfg.static_voltage_offset_gfx_mv) / 1000.0
    )

    # Clocks (smc table + DcModeMaxFreq + powerplay header)
    smc.FreqTableGfx[1] = int(cfg.max_gfx_clock_mhz)
    smc.DcModeMaxFreq[0] = int(cfg.max_gfx_clock_mhz)
    struct.pack_into("<I", buf, HDR_MAX_GFX_CLK_OFF, int(cfg.max_gfx_clock_mhz))

    smc.FreqTableUclk[3] = int(cfg.mem_dpm3_clock_mhz)
    smc.DcModeMaxFreq[2] = int(cfg.mem_dpm3_clock_mhz)
    struct.pack_into("<I", buf, HDR_MAX_UCLK_OFF, int(cfg.mem_dpm3_clock_mhz))

    # Power and current limits
    smc.SocketPowerLimitAc[0] = int(cfg.power_limit_w)
    smc.SocketPowerLimitDc[0] = int(cfg.power_limit_w)
    smc.TdcLimitGfx = int(cfg.tdc_limit_gfx_a)

    # AVFS / SS curves
    smc.DpmDescriptor[0].VoltageMode = int(cfg.voltage_mode)
    smc.DpmDescriptor[0].SsCurve.a = _clean_float(cfg.ss_curve_a)
    smc.DpmDescriptor[0].SsCurve.b = _clean_float(cfg.ss_curve_b)
    smc.DpmDescriptor[0].SsCurve.c = _clean_float(cfg.ss_curve_c)

    smc.OverrideAvfsGb[0] = 1 if cfg.override_avfs_gb else 0
    smc.qAvfsGb[0].a = _clean_float(cfg.avfs_gb_a)
    smc.qAvfsGb[0].b = _clean_float(cfg.avfs_gb_b)
    smc.qAvfsGb[0].c = _clean_float(cfg.avfs_gb_c)

    # OverDrive capability flags in table header
    cap_val = 1 if cfg.unlock_overdrive_caps else 0
    for idx in range(HDR_OD_CAP_OFF, HDR_OD_CAP_OFF + HDR_OD_CAP_COUNT):
        buf[idx] = cap_val

    return bytes(buf)


def validate_binary_against_stock(stock_raw: bytes, candidate_raw: bytes) -> None:
    """Strictly verify candidate is valid, within bounds, and keeps protected bytes untouched."""
    check_header(stock_raw)
    check_header(candidate_raw)

    cfg = parse_pp_table(candidate_raw)
    errors = validate_config(cfg)
    if errors:
        raise ValueError("pp_table safety limits violated:\n" + "\n".join(errors))

    for i, (b_stock, b_cand) in enumerate(zip(stock_raw, candidate_raw)):
        if b_stock != b_cand and i not in MUTABLE_BYTE_INDICES:
            raise ValueError(
                f"Detected modification of protected pp_table byte at offset 0x{i:04x} ({i})."
            )


def estimate_ss_curve_mv(cfg: TuningConfig, freq_mhz: float) -> float:
    """Estimate voltage (mV) from SsCurve + static offset, clamped to voltage bounds."""
    f_ghz = max(0.0, freq_mhz / 1000.0)
    v_mv = (
        cfg.ss_curve_a * (f_ghz * f_ghz) + cfg.ss_curve_b * f_ghz + cfg.ss_curve_c
    ) * 1000.0 + cfg.static_voltage_offset_gfx_mv
    return max(cfg.min_voltage_gfx_mv, min(cfg.max_voltage_gfx_mv, v_mv))


def estimate_voltage_mv(cfg: TuningConfig, freq_mhz: float) -> float:
    """Estimate effective target voltage (mV) for the V/F curve plot."""
    ss_mv = estimate_ss_curve_mv(cfg, freq_mhz)
    has_avfs_override = cfg.override_avfs_gb and (
        abs(cfg.avfs_gb_a) > 1e-7
        or abs(cfg.avfs_gb_b) > 1e-7
        or abs(cfg.avfs_gb_c) > 1e-7
    )
    if has_avfs_override and cfg.voltage_mode != 2:
        f_ghz = max(0.0, freq_mhz / 1000.0)
        avfs_mv = (
            cfg.avfs_gb_a * (f_ghz * f_ghz) + cfg.avfs_gb_b * f_ghz + cfg.avfs_gb_c
        ) * 1000.0 + cfg.static_voltage_offset_gfx_mv
        avfs_mv = max(cfg.min_voltage_gfx_mv, min(cfg.max_voltage_gfx_mv, avfs_mv))
        if cfg.voltage_mode == 1:
            return min(avfs_mv, ss_mv)
        return avfs_mv
    return ss_mv


_DIFF_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("max_voltage_gfx_mv", "Max GFX Voltage (mV)", "float2"),
    ("static_voltage_offset_gfx_mv", "Static GFX Voltage Offset (mV)", "float2"),
    ("max_gfx_clock_mhz", "Max GFX Clock (MHz)", "int"),
    ("power_limit_w", "PPT Power Limit (W)", "int"),
    ("mem_dpm3_clock_mhz", "Memory DPM 3 Clock (MHz)", "int"),
    ("min_voltage_gfx_mv", "Min GFX Voltage (mV)", "float2"),
    ("max_voltage_soc_mv", "Max SoC Voltage (mV)", "float2"),
    ("tdc_limit_gfx_a", "GFX TDC Current Limit (A)", "int"),
    ("voltage_mode", "VoltageMode (0=AVFS, 1=min, 2=SS)", "int"),
    ("ss_curve_a", "SsCurve.a", "float5"),
    ("ss_curve_b", "SsCurve.b", "float5"),
    ("ss_curve_c", "SsCurve.c", "float5"),
    ("override_avfs_gb", "OverrideAvfsGb[GFX]", "bool"),
    ("avfs_gb_a", "qAvfsGb.a", "float5"),
    ("avfs_gb_b", "qAvfsGb.b", "float5"),
    ("avfs_gb_c", "qAvfsGb.c", "float5"),
    ("unlock_overdrive_caps", "OverDrive Caps (cap[0..8])", "bool"),
)


_DIFF_FIELD_MAP: dict[str, tuple[str, str]] = {
    attr: (label, kind) for attr, label, kind in _DIFF_FIELDS
}


def _format_field(val: object, kind: str) -> str:
    if kind == "bool":
        return "On" if val else "Off"
    if kind == "int":
        return str(int(val))  # type: ignore[arg-type]
    if kind == "float2":
        f = _clean_float(float(val))  # type: ignore[arg-type]
        return f"{f:.2f}".rstrip("0").rstrip(".")
    if kind == "float5":
        f = _clean_float(float(val))  # type: ignore[arg-type]
        return f"{f:.5f}"
    return str(val)


def format_config_value(cfg: TuningConfig, attr: str) -> str:
    """Format a single TuningConfig field for UI display."""
    _, kind = _DIFF_FIELD_MAP[attr]
    return _format_field(getattr(cfg, attr), kind)


def _values_differ(v_a: object, v_b: object, kind: str) -> bool:
    if kind.startswith("float"):
        return abs(float(v_a) - float(v_b)) > 1e-5  # type: ignore[arg-type]
    return v_a != v_b


def diff_configs(base: TuningConfig, target: TuningConfig) -> list[tuple[str, str, str]]:
    """Return list of differences (label, base_val, target_val)."""
    diffs: list[tuple[str, str, str]] = []
    for attr, label, kind in _DIFF_FIELDS:
        v_base = getattr(base, attr)
        v_target = getattr(target, attr)
        if _values_differ(v_base, v_target, kind):
            diffs.append((label, _format_field(v_base, kind), _format_field(v_target, kind)))
    return diffs


def full_config_rows(
    stock: TuningConfig, live: TuningConfig, edit: TuningConfig
) -> list[tuple[str, str, str, str, bool]]:
    """Return full 17-parameter comparison table (label, stock, live_gpu, editor, differs_from_live)."""
    rows: list[tuple[str, str, str, str, bool]] = []
    for attr, label, kind in _DIFF_FIELDS:
        v_stock = getattr(stock, attr)
        v_live = getattr(live, attr)
        v_edit = getattr(edit, attr)
        rows.append(
            (
                label,
                _format_field(v_stock, kind),
                _format_field(v_live, kind),
                _format_field(v_edit, kind),
                _values_differ(v_live, v_edit, kind),
            )
        )
    return rows


def sanitize_profile_name(name: str) -> str:
    cleaned = "".join(
        ch if (ch.isalnum() or ch in ("-", "_", " ")) else "_" for ch in name.strip()
    ).strip(" _")
    if not cleaned:
        raise ValueError("Profile name cannot be empty.")
    return cleaned[:64]


def save_profile_json(name: str, cfg: TuningConfig, directory: Path | None = None) -> Path:
    errors = validate_config(cfg)
    if errors:
        raise ValueError("Cannot save invalid profile:\n" + "\n".join(errors))
    safe_name = sanitize_profile_name(name)
    prof_dir = directory or get_profiles_dir()
    prof_dir.mkdir(parents=True, exist_ok=True)
    path = prof_dir / f"{safe_name}.json"
    payload = {"name": safe_name, "config": asdict(cfg)}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def load_profile_json(path: Path) -> tuple[str, TuningConfig]:
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_cfg = data["config"] if isinstance(data, dict) and "config" in data else data
    valid_keys = {f for f in TuningConfig.__dataclass_fields__}
    filtered = {k: v for k, v in raw_cfg.items() if k in valid_keys}
    cfg = TuningConfig(**filtered)
    errors = validate_config(cfg)
    if errors:
        raise ValueError(f"Profile {path.name} violates safety bounds:\n" + "\n".join(errors))
    name = str(data.get("name") or path.stem) if isinstance(data, dict) else path.stem
    return name, cfg


def list_profiles(directory: Path | None = None) -> list[tuple[str, Path]]:
    prof_dir = directory or get_profiles_dir()
    if not prof_dir.exists():
        return []
    result: list[tuple[str, Path]] = []
    for p in sorted(prof_dir.glob("*.json")):
        result.append((p.stem, p))
    return result


def delete_profile(path: Path) -> None:
    if path.exists():
        path.unlink()


GPU_BOOT_BIN_PATH = Path("/etc/mbp16-gpu-uv.bin")
GPU_BOOT_STOCK_PATH = Path("/etc/mbp16-gpu-stock.bin")
GPU_BOOT_META_PATH = Path("/etc/mbp16-gpu-uv.meta.json")
GPU_BOOT_APPLY_BIN = Path("/usr/local/sbin/mbp16-gpu-uv-apply")
GPU_BOOT_UNIT_PATH = Path("/etc/systemd/system/mbp16-gpu-uv.service")
GPU_BOOT_SERVICE_NAME = "mbp16-gpu-uv.service"


def configs_equal(a: TuningConfig, b: TuningConfig) -> bool:
    """Return True if two TuningConfig instances match across all 17 tuned fields."""
    return len(diff_configs(a, b)) == 0


def identify_gpu_preset(
    cfg: TuningConfig, profiles_dir: Path | None = None
) -> tuple[str | None, str]:
    """Identify matching built-in preset or saved user profile for cfg."""
    for key, preset in PRESETS.items():
        if configs_equal(cfg, preset.config):
            return key, preset.title
    for _stem, path in list_profiles(profiles_dir):
        try:
            name, pcfg = load_profile_json(path)
            if configs_equal(cfg, pcfg):
                return f"user:{path.name}", f"{name} (Profile)"
        except Exception:
            continue
    return None, "Custom UV"


def read_gpu_boot_persist_status(
    bin_path: Path = GPU_BOOT_BIN_PATH,
    meta_path: Path = GPU_BOOT_META_PATH,
    service_name: str = GPU_BOOT_SERVICE_NAME,
) -> dict[str, object]:
    """Read-only status check for boot-time GPU pp_table persistence."""
    import subprocess  # noqa: PLC0415

    bin_exists = bin_path.exists()
    service_enabled = False
    try:
        proc = subprocess.run(
            ["systemctl", "is-enabled", service_name],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        service_enabled = proc.stdout.strip() == "enabled"
    except Exception:
        service_enabled = False

    preset_name: str | None = None
    sha256: str | None = None
    sync_cap: bool | None = None
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                raw_preset = meta.get("preset")
                preset_name = str(raw_preset) if raw_preset else None
                raw_sha = meta.get("sha256")
                sha256 = str(raw_sha) if raw_sha else None
                if "sync_power_cap" in meta:
                    sync_cap = bool(meta["sync_power_cap"])
        except Exception:
            pass

    if bin_exists and (preset_name is None or sha256 is None):
        try:
            raw = bin_path.read_bytes()
            sha256 = sha256 or sha256_hex(raw)
            if preset_name is None:
                _k, preset_name = identify_gpu_preset(parse_pp_table(raw))
        except Exception:
            pass

    return {
        "enabled": bool(bin_exists and service_enabled),
        "bin_exists": bin_exists,
        "service_enabled": service_enabled,
        "preset": preset_name,
        "sha256": sha256,
        "sync_power_cap": sync_cap,
    }
