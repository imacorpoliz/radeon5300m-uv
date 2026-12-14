"""Undervolt stability & clock-starvation advisor for Radeon Pro 5300M."""

from __future__ import annotations

import collections
import math
from dataclasses import dataclass, replace

from radeon5300m_uv import pptable, sensors


@dataclass
class UvAdvice:
    level: str = "ok"  # ok | info | warn | critical
    reason_code: str = "ok"  # ok | thermal | ppt_cap | voltage_starved | hardware_error | static_curve_low
    title: str = "GPU Voltage/Frequency Balanced"
    detail: str = ""
    recommend_raise_mv: int = 0
    suggested_cfg: pptable.TuningConfig | None = None


def suggest_voltage_increase(
    cfg: pptable.TuningConfig, step_mv: float = 25.0
) -> tuple[pptable.TuningConfig, str]:
    """Raise voltage safely (softening negative offset first, then MaxVoltageGfx) within bounds."""
    step = max(5.0, float(step_mv))
    new_cfg = replace(cfg)
    changes: list[str] = []
    remaining = step

    if new_cfg.static_voltage_offset_gfx_mv < -1e-5:
        delta = min(remaining, abs(float(new_cfg.static_voltage_offset_gfx_mv)))
        old_off = new_cfg.static_voltage_offset_gfx_mv
        new_off = min(0.0, round(old_off + delta, 1))
        if abs(new_off) < 1e-6:
            new_off = 0.0
        new_cfg.static_voltage_offset_gfx_mv = new_off
        remaining -= delta
        changes.append(f"Static Offset {old_off:+.0f} → {new_off:+.0f} mV")

    if remaining > 1e-5 and new_cfg.max_voltage_gfx_mv < 950.0:
        old_max = new_cfg.max_voltage_gfx_mv
        new_max = min(950.0, round(old_max + remaining, 1))
        if new_max > old_max + 1e-5:
            new_cfg.max_voltage_gfx_mv = new_max
            remaining -= new_max - old_max
            changes.append(f"MaxVoltageGfx {old_max:.0f} → {new_max:.0f} mV")

    if (
        not changes
        and new_cfg.voltage_mode != 0
        and new_cfg.ss_curve_c < pptable.STOCK_SS_C - 1e-4
    ):
        old_c = new_cfg.ss_curve_c
        new_c = min(pptable.STOCK_SS_C, round(old_c + step / 1000.0, 5))
        new_cfg.ss_curve_c = new_c
        changes.append(f"SsCurve.c {old_c:.4f} → {new_c:.4f} V")

    # A softer offset raises the curve, so the ceiling has to keep covering it at max clock.
    required_mv = pptable.required_voltage_mv(new_cfg, float(new_cfg.max_gfx_clock_mhz))
    if pptable.voltage_curve_is_enforced(new_cfg) and new_cfg.max_voltage_gfx_mv + 0.5 < required_mv:
        old_max = new_cfg.max_voltage_gfx_mv
        new_max = min(950.0, float(math.ceil(required_mv)))
        new_cfg.max_voltage_gfx_mv = new_max
        changes.append(f"MaxVoltageGfx {old_max:.0f} → {new_max:.0f} mV")

    if not changes:
        return new_cfg, "Already at stock 950 mV / 0 mV offset ceiling."

    errs = pptable.validate_config(new_cfg)
    if errs:
        return cfg, f"Could not adjust safely: {errs[0]}"
    return new_cfg, ", ".join(changes)


def check_static_config_warning(cfg: pptable.TuningConfig) -> UvAdvice | None:
    """Flag proactively if editor settings request aggressive undervolt for target clock."""
    stock_cfg = pptable.PRESETS["stock"].config
    stock_est_mv = pptable.estimate_voltage_mv(stock_cfg, float(cfg.max_gfx_clock_mhz))
    effective_ceiling_mv = min(
        cfg.max_voltage_gfx_mv,
        stock_est_mv + cfg.static_voltage_offset_gfx_mv,
    )
    deficit_mv = stock_est_mv - effective_ceiling_mv

    too_low_ceiling = cfg.max_gfx_clock_mhz >= 1200 and cfg.max_voltage_gfx_mv < 775.0
    extreme_offset = deficit_mv > 165.0
    if too_low_ceiling or extreme_offset:
        suggested, summary = suggest_voltage_increase(cfg, 25.0)
        return UvAdvice(
            level="warn",
            reason_code="static_curve_low",
            title="Aggressive Undervolt May Starve GPU Boost Clocks",
            detail=(
                f"Target {cfg.max_gfx_clock_mhz} MHz with effective ceiling ~{effective_ceiling_mv:.0f} mV "
                f"is {deficit_mv:.0f} mV below stock (~{stock_est_mv:.0f} mV). "
                f"Consider raising voltage ({summary}) if clocks droop or artifacts appear."
            ),
            recommend_raise_mv=25,
            suggested_cfg=suggested,
        )
    return None


class LiveClockAdvisor:
    """Sliding-window monitor distinguishing thermal/PPT limits from UV clock starvation."""

    def __init__(self, window_size: int = 8) -> None:
        self._samples: collections.deque[tuple[int, float, float, float, float | None]] = (
            collections.deque(maxlen=max(4, window_size))
        )

    def reset(self) -> None:
        self._samples.clear()

    def evaluate(
        self,
        live_cfg: pptable.TuningConfig,
        gpu_tel: sensors.GpuTelemetry,
        hardware_errors: int = 0,
    ) -> UvAdvice:
        stock_cfg = pptable.PRESETS["stock"].config
        is_undervolted = (
            live_cfg.max_voltage_gfx_mv < stock_cfg.max_voltage_gfx_mv - 1e-3
            or live_cfg.static_voltage_offset_gfx_mv < -1e-3
            or (live_cfg.voltage_mode != 0 and not pptable.configs_equal(live_cfg, stock_cfg))
        )

        if hardware_errors > 0:
            if is_undervolted:
                suggested, summary = suggest_voltage_increase(live_cfg, 25.0)
                return UvAdvice(
                    level="critical",
                    reason_code="hardware_error",
                    title="Unstable GPU Undervolt — Artifacts or Compute Errors Detected",
                    detail=(
                        f"Detected {hardware_errors} hardware error(s) while undervolted. "
                        f"Recommend raising voltage immediately ({summary})."
                    ),
                    recommend_raise_mv=25,
                    suggested_cfg=suggested,
                )
            return UvAdvice(
                level="critical",
                reason_code="hardware_error",
                title="GPU Hardware Errors Detected",
                detail=f"Detected {hardware_errors} error(s) on stock voltage — check thermals and kernel log.",
                recommend_raise_mv=0,
            )

        if (
            gpu_tel.is_sleeping
            or gpu_tel.gpu_busy_percent is None
            or gpu_tel.gpu_busy_percent < 85
            or gpu_tel.gfx_mhz is None
            or gpu_tel.gfx_mhz < 200
        ):
            return UvAdvice(level="ok", reason_code="ok")

        self._samples.append(
            (
                int(gpu_tel.gfx_mhz),
                float(gpu_tel.power_w) if gpu_tel.power_w is not None else 0.0,
                float(gpu_tel.temp_edge_c) if gpu_tel.temp_edge_c is not None else 0.0,
                float(gpu_tel.temp_junction_c) if gpu_tel.temp_junction_c is not None else 0.0,
                gpu_tel.vddgfx_mv,
            )
        )

        if len(self._samples) < 5:
            return UvAdvice(level="ok", reason_code="ok")

        n = len(self._samples)
        avg_clk = sum(s[0] for s in self._samples) / n
        avg_pwr = sum(s[1] for s in self._samples) / n
        avg_edge = sum(s[2] for s in self._samples) / n
        avg_hot = sum(s[3] for s in self._samples) / n
        target_clk = float(live_cfg.max_gfx_clock_mhz)

        if avg_clk > target_clk - 80.0:
            return UvAdvice(level="ok", reason_code="ok")

        if avg_edge >= 88.0 or avg_hot >= 98.0:
            return UvAdvice(
                level="info",
                reason_code="thermal",
                title="Clock Drop Caused by Thermal Limit",
                detail=(
                    f"GFXCLK averaged {avg_clk:.0f} MHz (target {target_clk:.0f} MHz) with "
                    f"Edge={avg_edge:.0f}°C / Hotspot={avg_hot:.0f}°C — increase fan curve rather than voltage."
                ),
                recommend_raise_mv=0,
            )

        pwr_cap = float(gpu_tel.power_cap_w) if gpu_tel.power_cap_w is not None else float(live_cfg.power_limit_w)
        if avg_pwr >= pwr_cap - 2.5:
            return UvAdvice(
                level="info",
                reason_code="ppt_cap",
                title="Clock Scaling Limited by PPT Power Cap",
                detail=(
                    f"GFXCLK averaged {avg_clk:.0f} MHz while drawing {avg_pwr:.1f} / {pwr_cap:.0f} W PPT. "
                    f"Normal power-limit behavior (no voltage raise needed)."
                ),
                recommend_raise_mv=0,
            )

        if is_undervolted:
            suggested, summary = suggest_voltage_increase(live_cfg, 25.0)
            drop_mhz = target_clk - avg_clk
            return UvAdvice(
                level="warn",
                reason_code="voltage_starved",
                title="Undervolt Too Aggressive — Raise GPU Voltage (+25 mV)",
                detail=(
                    f"GFXCLK dropped to {avg_clk:.0f} MHz (-{drop_mhz:.0f} MHz below target {target_clk:.0f} MHz) "
                    f"despite thermal ({avg_edge:.0f}°C) and power ({avg_pwr:.1f}/{pwr_cap:.0f} W) headroom. "
                    f"Suggested fix: {summary}."
                ),
                recommend_raise_mv=25,
                suggested_cfg=suggested,
            )

        return UvAdvice(level="ok", reason_code="ok")
