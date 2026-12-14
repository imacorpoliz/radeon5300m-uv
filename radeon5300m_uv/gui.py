"""GTK4 + Libadwaita Control Center for MacBook Pro 16" (Radeon Pro 5300M & i7-9750H)."""

from __future__ import annotations

import collections
import dataclasses
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from radeon5300m_uv import (  # noqa: E402
    apply_helper,
    autostart,
    benchmark,
    cpu_apply_helper,
    cpu_control,
    gpu_fan_boost,
    gui_tuning,
    pptable,
    preset_apply,
    preset_install,
    sensors,
    smc_zone,
    stress_test,
    system_apply_helper,
    system_control,
    uv_advisor,
    vf_probe,
)

APP_ID = "local.radeon5300m.uv"

_MASTER_MODES = preset_apply.MASTER_MODES

APP_DISCLAIMER = (
    "Personal build (KaiT2en + GNOME only): made exclusively for the author's "
    "MacBook Pro 16\" (2019) with a VRM thermal mod and Honeywell PTM7950 on CPU and GPU — "
    "operation of this software and its presets is not guaranteed on other units."
)
PRESET_DISCLAIMER = (
    "Tuned exclusively for the author's unit (VRM thermal mod + Honeywell PTM7950 on CPU and GPU); "
    "stability and thermals on other machines are not guaranteed."
)

CSS_DATA = """
.telemetry-card {
    background-color: alpha(@card_bg_color, 0.9);
    border: 1px solid alpha(@borders, 0.7);
    border-radius: 10px;
    padding: 7px 10px;
}
.telemetry-title {
    font-size: 11px;
    opacity: 0.72;
}
.telemetry-value {
    font-size: 14px;
    font-weight: 700;
    font-variant-numeric: tabular-nums;
}
.telemetry-sub {
    font-size: 10.5px;
    opacity: 0.72;
    font-variant-numeric: tabular-nums;
}
.live-summary-bar {
    background-color: alpha(@card_bg_color, 0.75);
    border: 1px solid alpha(@borders, 0.6);
    border-radius: 8px;
    padding: 6px 12px;
    font-size: 12px;
    font-variant-numeric: tabular-nums;
}
.live-badge {
    border-radius: 6px;
    padding: 2px 7px;
    font-size: 11px;
    font-variant-numeric: tabular-nums;
}
.live-badge-same {
    background-color: alpha(@borders, 0.35);
    opacity: 0.85;
}
.live-badge-diff {
    background-color: alpha(@warning_color, 0.20);
    color: @warning_color;
    font-weight: 600;
}
.live-badge-active {
    background-color: alpha(@success_color, 0.20);
    color: @success_color;
    font-weight: 700;
}
.live-badge-loaded {
    background-color: alpha(@accent_color, 0.20);
    color: @accent_color;
    font-weight: 600;
}
.status-pill {
    border-radius: 999px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 600;
}
.pill-stock {
    background-color: alpha(@success_color, 0.20);
    color: @success_color;
}
.pill-modified {
    background-color: alpha(@warning_color, 0.20);
    color: @warning_color;
}
.pill-sleep {
    background-color: alpha(@accent_color, 0.20);
    color: @accent_color;
}
.pill-error {
    background-color: alpha(@error_color, 0.20);
    color: @error_color;
}
.stress-banner {
    background-color: alpha(@card_bg_color, 0.9);
    border: 1px solid alpha(@borders, 0.7);
    border-radius: 10px;
    padding: 10px 14px;
}
.stress-verdict {
    font-size: 15px;
    font-weight: 700;
}
.stress-log {
    font-family: monospace;
    font-size: 11.5px;
}
.diff-box {
    font-family: monospace;
    font-size: 12px;
}
.table-header {
    font-weight: 700;
    font-size: 12px;
    opacity: 0.85;
}
.table-cell {
    font-size: 12px;
    font-variant-numeric: tabular-nums;
}
.table-cell-changed {
    font-size: 12px;
    font-weight: 700;
    color: #c64600;
    font-variant-numeric: tabular-nums;
}
.nav-sub {
    font-size: 10.5px;
    opacity: 0.72;
}
.master-box {
    padding: 8px 10px 10px 10px;
    border-top: 1px solid alpha(@borders, 0.6);
}
"""


def _drain_fd(fd: int, buf: bytearray) -> None:
    """Read all currently available bytes from a non-blocking file descriptor."""
    while True:
        try:
            chunk = os.read(fd, 4096)
        except BlockingIOError:
            break
        if not chunk:
            break
        buf.extend(chunk)


GFX_MIN_ACTIVE_MV = 500.0
GFX_MIN_ACTIVE_MHZ = 150


def gfx_is_power_gated(vdd_mv: float | None, gfx_mhz: int | None) -> bool:
    """True for GFXOFF / deep-sleep samples such as 6 mV at 1 MHz."""
    return (vdd_mv is not None and vdd_mv < GFX_MIN_ACTIVE_MV) or (
        gfx_mhz is not None and gfx_mhz < GFX_MIN_ACTIVE_MHZ
    )


def show_full_text_in_tooltip(label: Gtk.Label) -> None:
    """Keep an ellipsized label readable by mirroring its text into the tooltip."""
    label.bind_property("label", label, "tooltip-text", GObject.BindingFlags.SYNC_CREATE)


class VfCurveWidget(Gtk.DrawingArea):
    """Voltage/Frequency (V/F) curve plot showing stock, active GPU curve, and operating trail."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_height(225)
        self.set_hexpand(True)
        self._stock_cfg = pptable.PRESETS["stock"].config
        self._live_cfg = pptable.TuningConfig()
        self._edit_cfg = pptable.TuningConfig()
        self._live_mhz: int | None = None
        self._live_mv: float | None = None
        self._trail: list[tuple[int, float]] = []
        self._measured_bins: list[vf_probe.VfBin] = []
        self.set_draw_func(self._on_draw)

    def set_measured_bins(self, bins: Sequence[vf_probe.VfBin]) -> None:
        self._measured_bins = list(bins)
        self.queue_draw()

    def update_state(
        self,
        live_cfg: pptable.TuningConfig,
        edit_cfg: pptable.TuningConfig,
        live_mhz: int | None,
        live_mv: float | None,
        trail: list[tuple[int, float]] | None = None,
    ) -> None:
        self._live_cfg = live_cfg
        self._edit_cfg = edit_cfg
        self._live_mhz = live_mhz
        self._live_mv = live_mv
        self._trail = list(trail) if trail is not None else []
        self.queue_draw()

    def _on_draw(
        self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int
    ) -> None:
        if width < 80 or height < 80:
            return

        dark = False
        if Gdk.Display.get_default() is not None:
            dark = Adw.StyleManager.get_default().get_dark()

        bg = (0.14, 0.14, 0.16, 1.0) if dark else (0.97, 0.97, 0.98, 1.0)
        grid_col = (1.0, 1.0, 1.0, 0.10) if dark else (0.0, 0.0, 0.0, 0.10)
        text_col = (0.88, 0.88, 0.90, 0.85) if dark else (0.18, 0.18, 0.22, 0.85)
        stock_col = (0.62, 0.64, 0.68, 0.85)
        live_curve_col = (0.18, 0.72, 0.48, 0.88)
        edit_col = (0.21, 0.52, 0.89, 1.0)
        cap_col = (0.90, 0.49, 0.13, 0.85)
        dot_col = (0.18, 0.76, 0.49, 1.0)

        pad_l, pad_r, pad_t, pad_b = 54.0, 18.0, 18.0, 30.0
        plot_w = max(10.0, width - pad_l - pad_r)
        plot_h = max(10.0, height - pad_t - pad_b)

        f_min, f_max = 300.0, 1450.0
        v_min, v_max = 650.0, 1000.0

        def fx(freq: float) -> float:
            ratio = (max(f_min, min(f_max, freq)) - f_min) / (f_max - f_min)
            return pad_l + ratio * plot_w

        def vy(mv: float) -> float:
            ratio = (max(v_min, min(v_max, mv)) - v_min) / (v_max - v_min)
            return pad_t + (1.0 - ratio) * plot_h

        cr.set_source_rgba(*bg)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(10.5)

        for mv in range(650, 1001, 50):
            y = vy(mv)
            cr.set_source_rgba(*grid_col)
            cr.set_line_width(1.0)
            cr.move_to(pad_l, y)
            cr.line_to(pad_l + plot_w, y)
            cr.stroke()

            cr.set_source_rgba(*text_col)
            cr.move_to(6.0, y + 3.5)
            cr.show_text(f"{mv} mV")

        for mhz in range(300, 1451, 200):
            x = fx(mhz)
            cr.set_source_rgba(*grid_col)
            cr.set_line_width(1.0)
            cr.move_to(x, pad_t)
            cr.line_to(x, pad_t + plot_h)
            cr.stroke()

            cr.set_source_rgba(*text_col)
            cr.move_to(x - 16.0, height - 10.0)
            cr.show_text(f"{mhz}")

        cr.set_source_rgba(*text_col)
        cr.move_to(width - 44.0, height - 10.0)
        cr.show_text("MHz")

        max_clk_x = fx(float(self._edit_cfg.max_gfx_clock_mhz))
        cr.save()
        cr.set_source_rgba(0.55, 0.55, 0.65, 0.45)
        cr.set_dash([4.0, 4.0])
        cr.set_line_width(1.2)
        cr.move_to(max_clk_x, pad_t)
        cr.line_to(max_clk_x, pad_t + plot_h)
        cr.stroke()
        cr.restore()

        cap_y = vy(self._edit_cfg.max_voltage_gfx_mv)
        cr.save()
        cr.set_source_rgba(*cap_col)
        cr.set_dash([6.0, 4.0])
        cr.set_line_width(1.4)
        cr.move_to(pad_l, cap_y)
        cr.line_to(pad_l + plot_w, cap_y)
        cr.stroke()
        cr.restore()

        steps = 46

        cr.save()
        cr.set_source_rgba(*stock_col)
        cr.set_dash([5.0, 4.0])
        cr.set_line_width(1.8)
        for i in range(steps + 1):
            freq = f_min + (1250.0 - f_min) * (i / steps)
            v = pptable.estimate_voltage_mv(self._stock_cfg, freq)
            x, y = fx(freq), vy(v)
            if i == 0:
                cr.move_to(x, y)
            else:
                cr.line_to(x, y)
        cr.stroke()
        cr.restore()

        live_differs = bool(pptable.diff_configs(self._live_cfg, self._edit_cfg))
        if live_differs:
            cr.save()
            cr.set_source_rgba(*live_curve_col)
            cr.set_dash([3.0, 3.0])
            cr.set_line_width(2.0)
            live_end = max(f_min + 25.0, float(self._live_cfg.max_gfx_clock_mhz))
            for i in range(steps + 1):
                freq = f_min + (live_end - f_min) * (i / steps)
                v = pptable.estimate_voltage_mv(self._live_cfg, freq)
                x, y = fx(freq), vy(v)
                if i == 0:
                    cr.move_to(x, y)
                else:
                    cr.line_to(x, y)
            cr.stroke()
            cr.restore()

        measured_col = (0.76, 0.30, 0.86, 0.96)
        measured_bins = list(getattr(self, "_measured_bins", ()))

        cr.save()
        cr.set_source_rgba(*edit_col)
        cr.set_line_width(2.5)
        end_freq = max(f_min + 25.0, float(self._edit_cfg.max_gfx_clock_mhz))
        for i in range(steps + 1):
            freq = f_min + (end_freq - f_min) * (i / steps)
            v = pptable.estimate_voltage_mv(self._edit_cfg, freq)
            x, y = fx(freq), vy(v)
            if i == 0:
                cr.move_to(x, y)
            else:
                cr.line_to(x, y)
        cr.stroke()
        cr.restore()

        if measured_bins:
            cr.save()
            cr.set_source_rgba(*measured_col)
            cr.set_line_width(2.4)
            for idx, b in enumerate(measured_bins):
                x, y = fx(float(b.mhz)), vy(float(b.median_mv))
                if idx == 0:
                    cr.move_to(x, y)
                else:
                    cr.line_to(x, y)
            cr.stroke()
            for b in measured_bins:
                x, y = fx(float(b.mhz)), vy(float(b.median_mv))
                cr.set_source_rgba(*measured_col)
                cr.arc(x, y, 4.0, 0, 2 * math.pi)
                cr.fill()
            cr.restore()

        if self._trail:
            n_trail = len(self._trail)
            for idx, (tmhz, tmv) in enumerate(self._trail):
                alpha = 0.12 + 0.45 * ((idx + 1) / max(1, n_trail))
                cr.set_source_rgba(dot_col[0], dot_col[1], dot_col[2], alpha)
                cr.arc(fx(float(tmhz)), vy(float(tmv)), 2.8, 0, 2 * math.pi)
                cr.fill()

        if (
            self._live_mhz is not None
            and self._live_mv is not None
            and self._live_mv > 100.0
            and self._live_mhz >= 150
        ):
            lx = fx(float(self._live_mhz))
            ly = vy(float(self._live_mv))
            cr.set_source_rgba(dot_col[0], dot_col[1], dot_col[2], 0.25)
            cr.arc(lx, ly, 9.5, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(*dot_col)
            cr.arc(lx, ly, 4.8, 0, 2 * math.pi)
            cr.fill()

        leg_x, leg_y = pad_l + 10.0, pad_t + 8.0
        cr.set_font_size(10.0)

        cr.set_source_rgba(*stock_col)
        cr.move_to(leg_x, leg_y + 4)
        cr.line_to(leg_x + 14, leg_y + 4)
        cr.stroke()
        cr.set_source_rgba(*text_col)
        cr.move_to(leg_x + 18, leg_y + 7)
        cr.show_text("SsCurve (ref)")

        cursor_x = leg_x + 96
        if live_differs:
            cr.set_source_rgba(*live_curve_col)
            cr.move_to(cursor_x, leg_y + 4)
            cr.line_to(cursor_x + 14, leg_y + 4)
            cr.stroke()
            cr.set_source_rgba(*text_col)
            cr.move_to(cursor_x + 18, leg_y + 7)
            cr.show_text("On GPU")
            cursor_x += 66

        cr.set_source_rgba(*edit_col)
        cr.move_to(cursor_x, leg_y + 4)
        cr.line_to(cursor_x + 14, leg_y + 4)
        cr.stroke()
        cr.set_source_rgba(*text_col)
        cr.move_to(cursor_x + 18, leg_y + 7)
        cr.show_text("Editor")
        cursor_x += 62

        cr.set_source_rgba(*cap_col)
        cr.move_to(cursor_x, leg_y + 4)
        cr.line_to(cursor_x + 14, leg_y + 4)
        cr.stroke()
        cr.set_source_rgba(*text_col)
        cr.move_to(cursor_x + 18, leg_y + 7)
        cr.show_text(f"Cap {self._edit_cfg.max_voltage_gfx_mv:.0f} mV")
        cursor_x += 92

        if measured_bins:
            cr.set_source_rgba(*measured_col)
            cr.arc(cursor_x + 4, leg_y + 4, 3.6, 0, 2 * math.pi)
            cr.fill()
            cr.set_source_rgba(*text_col)
            cr.move_to(cursor_x + 11, leg_y + 7)
            cr.show_text("Measured")
            cursor_x += 66

        cr.set_source_rgba(*dot_col)
        cr.arc(cursor_x + 4, leg_y + 4, 3.8, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(*text_col)
        cr.move_to(cursor_x + 11, leg_y + 7)
        cr.show_text("Live GPU")


class StressChartWidget(Gtk.DrawingArea):
    """Live 60s time-series chart of Clock (MHz), Temperature (°C), and Power (W)."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_height(165)
        self.set_hexpand(True)
        self._series: list[stress_test.TelemetrySample] = []
        self._mode: str = "gpu_all"
        self.set_draw_func(self._on_draw)

    def update_series(self, series: list[stress_test.TelemetrySample], mode: str) -> None:
        self._series = list(series)
        self._mode = mode
        self.queue_draw()

    def _on_draw(
        self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int
    ) -> None:
        if width < 80 or height < 70:
            return

        dark = False
        if Gdk.Display.get_default() is not None:
            dark = Adw.StyleManager.get_default().get_dark()

        bg = (0.14, 0.14, 0.16, 1.0) if dark else (0.97, 0.97, 0.98, 1.0)
        grid_col = (1.0, 1.0, 1.0, 0.09) if dark else (0.0, 0.0, 0.0, 0.09)
        text_col = (0.86, 0.86, 0.90, 0.85) if dark else (0.18, 0.18, 0.22, 0.85)
        clk_col = (0.21, 0.56, 0.94, 1.0)
        tmp_col = (0.92, 0.45, 0.14, 1.0)
        pwr_col = (0.18, 0.76, 0.49, 1.0)

        cr.set_source_rgba(*bg)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        pad_l, pad_r, pad_t, pad_b = 44.0, 14.0, 26.0, 22.0
        plot_w = max(10.0, width - pad_l - pad_r)
        plot_h = max(10.0, height - pad_t - pad_b)

        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
        cr.set_font_size(10.0)

        for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
            y = pad_t + (1.0 - frac) * plot_h
            cr.set_source_rgba(*grid_col)
            cr.set_line_width(1.0)
            cr.move_to(pad_l, y)
            cr.line_to(pad_l + plot_w, y)
            cr.stroke()

        is_cpu_only = stress_test.mode_category(self._mode) == "cpu"
        max_clk = 4600.0 if is_cpu_only else 1500.0
        max_temp = 105.0
        max_pwr = 65.0

        cr.set_source_rgba(*text_col)
        cr.move_to(6.0, pad_t + 9.0)
        cr.show_text(f"{int(max_clk)}")
        cr.move_to(6.0, pad_t + plot_h)
        cr.show_text("0 MHz")

        if len(self._series) < 2:
            cr.move_to(pad_l + 12.0, pad_t + plot_h * 0.52)
            cr.show_text("Live 60s Clock / Temperature / Wattage timeline appears once stress test starts.")
            return

        t_min = self._series[0].elapsed_s
        t_max = max(t_min + 5.0, self._series[-1].elapsed_s)

        def sx(t_val: float) -> float:
            ratio = (t_val - t_min) / max(1e-3, t_max - t_min)
            return pad_l + max(0.0, min(1.0, ratio)) * plot_w

        def draw_line(points: list[tuple[float, float]], col: tuple[float, float, float, float]) -> None:
            if len(points) < 2:
                return
            cr.save()
            cr.set_source_rgba(*col)
            cr.set_line_width(2.0)
            for idx, (px, norm_y) in enumerate(points):
                py = pad_t + (1.0 - max(0.0, min(1.0, norm_y))) * plot_h
                if idx == 0:
                    cr.move_to(px, py)
                else:
                    cr.line_to(px, py)
            cr.stroke()
            cr.restore()

        clk_pts: list[tuple[float, float]] = []
        tmp_pts: list[tuple[float, float]] = []
        pwr_pts: list[tuple[float, float]] = []
        last_clk = last_tmp = last_pwr = None

        for s in self._series:
            x = sx(s.elapsed_s)
            c = s.cpu_clk_mhz if is_cpu_only else (s.gpu_clk_mhz if s.gpu_clk_mhz is not None else s.cpu_clk_mhz)
            t = s.cpu_temp_c if is_cpu_only else (s.gpu_temp_c if s.gpu_temp_c is not None else s.cpu_temp_c)
            p = s.cpu_w if is_cpu_only else (s.gpu_w if s.gpu_w is not None else s.cpu_w)
            if c is not None:
                clk_pts.append((x, c / max_clk))
                last_clk = c
            if t is not None:
                tmp_pts.append((x, max(0.0, (t - 25.0) / (max_temp - 25.0))))
                last_tmp = t
            if p is not None:
                pwr_pts.append((x, p / max_pwr))
                last_pwr = p

        draw_line(pwr_pts, pwr_col)
        draw_line(tmp_pts, tmp_col)
        draw_line(clk_pts, clk_col)

        # Header legend with live latest numbers
        lx, ly = pad_l, 15.0
        target_lbl = "CPU Clock" if is_cpu_only else "GPU Clock"
        items = [
            (clk_col, f"{target_lbl}: {last_clk:.0f} MHz" if last_clk is not None else target_lbl),
            (tmp_col, f"Temp: {last_tmp:.0f}°C" if last_tmp is not None else "Temp"),
            (pwr_col, f"Power: {last_pwr:.1f}W" if last_pwr is not None else "Power"),
        ]
        for col, txt in items:
            cr.set_source_rgba(*col)
            cr.rectangle(lx, ly - 7.0, 10.0, 4.0)
            cr.fill()
            cr.set_source_rgba(*text_col)
            cr.move_to(lx + 14.0, ly)
            cr.show_text(txt)
            lx += max(125.0, len(txt) * 7.2 + 28.0)

        cr.set_source_rgba(*text_col)
        cr.move_to(pad_l, height - 6.0)
        cr.show_text(f"{t_min:.0f}s")
        cr.move_to(pad_l + plot_w - 30.0, height - 6.0)
        cr.show_text(f"{t_max:.0f}s")


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app)
        self.set_title('MacBook Pro 16" — Control Center')
        self.set_default_size(1140, 820)

        self._syncing_ui = False
        self._closing_dialog = False
        self._gpu_sleeping = False
        self._last_gfx_mhz: int | None = None
        self._last_vdd_mv: float | None = None
        self._last_live_sha: str | None = None
        self._latest_gpu_tel = sensors.GpuTelemetry()

        self._peak_vdd_min: float | None = None
        self._peak_vdd_max: float | None = None
        self._peak_gfx_max: int | None = None
        self._peak_pwr_max: float | None = None
        self._peak_edge_max: float | None = None
        self._peak_hot_max: float | None = None
        self._vf_trail: collections.deque[tuple[int, float]] = collections.deque(maxlen=45)

        self._stock_bytes: bytes | None = None
        self._stock_sha: str | None = None
        self._stock_cfg = pptable.PRESETS["stock"].config
        self._live_cfg = pptable.PRESETS["stock"].config
        self._edit_cfg = pptable.PRESETS["stock"].config
        self._boot_persist_status: dict[str, object] = {"enabled": False}

        self._live_badges: dict[str, tuple[Gtk.Label, str]] = {}
        self._adj_map: dict[str, Gtk.Adjustment] = {}
        self._quick_preset_btns: dict[str, Gtk.Button] = {}
        self._master_mode_btns: dict[str, Gtk.Button] = {}
        self._prof_preset_badges: dict[str, Gtk.Label] = {}
        self._cpu_preset_badges: dict[str, Gtk.Label] = {}
        self._fan_preset_badges: dict[str, Gtk.Label] = {}
        self._nav_subtitles: dict[str, Gtk.Label] = {}
        self._nav_rows: dict[str, Gtk.ListBoxRow] = {}
        self._user_profile_paths: list[Path] = []

        self._cpu_reader = cpu_control.CpuTelemetryReader()
        self._cpu_live_cfg = cpu_control.read_live_cpu_config(self._cpu_reader)
        self._cpu_edit_cfg = replace(self._cpu_live_cfg)
        self._cpu_live_badges: dict[str, tuple[Gtk.Label, str]] = {}
        self._cpu_adj_map: dict[str, Gtk.Adjustment] = {}

        self._sys_reader = system_control.SystemTelemetryReader()
        self._sys_live_fan = system_control.read_live_fan_config()
        self._sys_edit_fan = replace(self._sys_live_fan)
        self._sys_fan_badges: dict[str, tuple[Gtk.Label, str]] = {}
        self._sys_fan_adj_map: dict[str, Gtk.Adjustment] = {}
        self._boost_state = gpu_fan_boost.load_boost_state()
        self._boost_adj_map: dict[str, Gtk.Adjustment] = {}

        self._vkcube_proc: subprocess.Popen[bytes] | None = None
        self._helper_tasks: dict[str, dict[str, object]] = {}

        self._apply_proc: subprocess.Popen[bytes] | None = None
        self._apply_tmp_dir: Path | None = None
        self._apply_confirm_file: Path | None = None
        self._apply_abort_file: Path | None = None
        self._apply_dialog: Adw.AlertDialog | None = None
        self._apply_countdown_deadline: float | None = None
        self._apply_seen_applied = False
        self._apply_sync_editor_on_success = False
        self._apply_target_cfg: pptable.TuningConfig | None = None
        self._apply_target_sha: str | None = None
        self._apply_reported_sha: str | None = None
        self._apply_woke_d3cold = False
        self._apply_persist_boot = False
        self._apply_clear_boot = False
        self._apply_stdout_buf = bytearray()
        self._apply_stderr_buf = bytearray()

        self._stress_target_cat = "gpu"
        self._stress_mode_keys: list[str] = [k for k, _t, _d in stress_test.modes_for_category("gpu")]
        self._stress_runner: stress_test.StressRunner | None = None
        self._stress_cfg = stress_test.StressConfig()
        self._stress_bench_mode = False
        self._bench_samples: list[benchmark.BenchSample] = []
        self._bench_last_sample_s = -1.0
        self._refresh_compare_group = lambda: None
        self._abort_autotune_on_close = None
        self._stress_log_lines: collections.deque[str] = collections.deque(maxlen=400)
        self._live_advisor = uv_advisor.LiveClockAdvisor()
        self._advisor_suggested_cfg: pptable.TuningConfig | None = None

        self._telemetry_timer_id: int | None = None
        self._apply_timer_id: int | None = None

        self._load_initial_state()
        self._build_ui()
        self._sync_widgets_from_config(self._edit_cfg)
        self._sync_cpu_widgets_from_config(self._cpu_edit_cfg)
        self._sync_fan_widgets_from_config(self._sys_edit_fan)
        self._sync_boost_widgets()
        self._refresh_boot_persist_status()
        self._refresh_profiles_list()
        self._refresh_stress_history()
        self._refresh_live_indicators()
        self._refresh_diff_views()
        self._poll_telemetry()
        self._telemetry_timer_id = GLib.timeout_add(500, self._poll_telemetry)
        self._helper_stdout: dict[str, str] = {}
        self._hidden_notice_shown = False
        self._master_state_timer_id = GLib.timeout_add_seconds(15, self._refresh_master_state)
        self.connect("close-request", self._on_close_request)
        self.connect("notify::suspended", self._on_suspended_changed)
        GLib.idle_add(lambda: (self._refresh_master_state(), False)[1])

    def _busy_for_background(self) -> str | None:
        """Why the window must not just hide (work that needs it on screen), or None."""
        if self._stress_runner is not None and self._stress_runner.snap.state == "RUNNING":
            return "a stress test is running"
        at_state = getattr(self, "_autotune_state", None)
        if isinstance(at_state, dict) and (at_state.get("running") or at_state.get("vf_running")):
            return "Auto-Tune is running"
        if self._apply_proc is not None:
            return "a GPU apply is waiting for confirmation"
        return None

    def _autotune_gpu_refusal(self) -> str | None:
        """Why other GPU, CPU or fan work must wait (Auto-Tune or V/F measurement runs), or None."""
        at_state = getattr(self, "_autotune_state", None)
        if isinstance(at_state, dict) and (at_state.get("running") or at_state.get("vf_running")):
            return "Auto-Tune or the V/F measurement is running"
        return None

    def _refuse_during_autotune(self, what: str) -> bool:
        """Toast and return True when `what` must not start now."""
        reason = self._autotune_gpu_refusal()
        if reason is None:
            return False
        self._show_toast(f"{what} not started: {reason}. Stop it first.")
        return True

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        app = self.get_application()
        if isinstance(app, UndervoltApp) and app.tray_running() and self._busy_for_background() is None:
            self.hide_to_tray()
            return True
        self.shutdown_cleanup()
        return False

    def hide_to_tray(self) -> None:
        if self._telemetry_timer_id is not None:
            GLib.source_remove(self._telemetry_timer_id)
            self._telemetry_timer_id = None
        self.set_visible(False)
        if not self._hidden_notice_shown:
            self._hidden_notice_shown = True
            self._notify(
                "Still running in the tray",
                "Right-click the tray icon to switch presets, or choose Quit there.",
            )

    def start_hidden_in_tray(self) -> None:
        """Login autostart: build the window but keep only the tray visible."""
        if self._telemetry_timer_id is not None:
            GLib.source_remove(self._telemetry_timer_id)
            self._telemetry_timer_id = None
        self._hidden_notice_shown = True

    def show_from_tray(self) -> None:
        if self._telemetry_timer_id is None:
            self._poll_telemetry()
            self._telemetry_timer_id = GLib.timeout_add(500, self._poll_telemetry)
        self.set_visible(True)
        self.present()

    def _on_suspended_changed(self, *_args: object) -> None:
        if self.is_suspended() and self._busy_for_background() is None:
            if self._telemetry_timer_id is not None:
                GLib.source_remove(self._telemetry_timer_id)
                self._telemetry_timer_id = None
        elif self.get_visible() and not self.is_suspended():
            if self._telemetry_timer_id is None:
                self._poll_telemetry()
                self._telemetry_timer_id = GLib.timeout_add(500, self._poll_telemetry)

    def _notify(self, title: str, body: str) -> None:
        app = self.get_application()
        if app is None:
            return
        note = Gio.Notification.new(title)
        note.set_body(body)
        app.send_notification("radeon5300m-uv", note)

    def shutdown_cleanup(self) -> None:
        if self._master_state_timer_id is not None:
            GLib.source_remove(self._master_state_timer_id)
            self._master_state_timer_id = None
        abort_autotune = getattr(self, "_abort_autotune_on_close", None)
        if callable(abort_autotune):
            abort_autotune()
        if self._stress_runner is not None:
            self._stress_runner.stop("Application window closed")
            self._stress_runner = None
        if self._telemetry_timer_id is not None:
            GLib.source_remove(self._telemetry_timer_id)
            self._telemetry_timer_id = None
        if self._apply_timer_id is not None:
            GLib.source_remove(self._apply_timer_id)
            self._apply_timer_id = None
        for task in list(self._helper_tasks.values()):
            tid = task.get("timer_id")
            if isinstance(tid, int):
                GLib.source_remove(tid)
            tmp_dir = task.get("tmp_dir")
            if isinstance(tmp_dir, Path):
                shutil.rmtree(tmp_dir, ignore_errors=True)
        self._helper_tasks.clear()
        if self._vkcube_proc is not None and self._vkcube_proc.poll() is None:
            self._vkcube_proc.terminate()

    def _load_initial_state(self) -> None:
        try:
            self._stock_bytes = pptable.load_stock_bytes()
            self._stock_sha = pptable.sha256_hex(self._stock_bytes)
            self._stock_cfg = pptable.parse_pp_table(self._stock_bytes)
        except Exception:
            self._stock_bytes = None
            self._stock_sha = None
            self._stock_cfg = replace(pptable.PRESETS["stock"].config)

        live_raw = sensors.read_live_pp_table_bytes()
        if live_raw is not None:
            try:
                self._live_cfg = pptable.parse_pp_table(live_raw)
                self._edit_cfg = replace(self._live_cfg)
                self._last_live_sha = pptable.sha256_hex(live_raw)
                return
            except Exception:
                pass
        if pptable.GPU_BOOT_BIN_PATH.is_file():
            try:
                boot_raw = pptable.GPU_BOOT_BIN_PATH.read_bytes()
                parsed = pptable.parse_pp_table(boot_raw)
                self._live_cfg = parsed
                self._edit_cfg = replace(parsed)
                self._last_live_sha = pptable.sha256_hex(boot_raw)
                return
            except Exception:
                pass
        self._live_cfg = replace(self._stock_cfg)
        self._edit_cfg = replace(self._stock_cfg)

    def _build_ui(self) -> None:
        self._toast_overlay = Adw.ToastOverlay()
        self.set_content(self._toast_overlay)

        split = Adw.NavigationSplitView(
            min_sidebar_width=235,
            max_sidebar_width=280,
            sidebar_width_fraction=0.22,
        )
        self._toast_overlay.set_child(split)

        # ---- Left Sidebar ----
        sidebar_toolbar = Adw.ToolbarView()
        sidebar_hdr = Adw.HeaderBar()
        lbl_brand = Gtk.Label(label='MBP 16" Tuning')
        lbl_brand.add_css_class("table-header")
        sidebar_hdr.set_title_widget(lbl_brand)
        sidebar_toolbar.add_top_bar(sidebar_hdr)

        sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sidebar_toolbar.set_content(sidebar_box)

        self._nav_list = Gtk.ListBox()
        self._nav_list.add_css_class("navigation-sidebar")
        self._nav_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._nav_list.set_vexpand(True)

        nav_items = (
            ("uv", "GPU Undervolt", "power-profile-performance-symbolic"),
            ("avfs", "AVFS / Curve (MPT)", "view-list-symbolic"),
            ("profiles", "Profiles & Diff", "document-properties-symbolic"),
            ("cpu", "CPU Control", "computer-symbolic"),
            ("system", "Fans & System", "preferences-system-symbolic"),
            ("stress", "Stress Test", "media-playback-start-symbolic"),
        )
        self._nav_keys_order = [k for k, _t, _i in nav_items]
        self._nav_titles = {k: t for k, t, _i in nav_items}

        for key, title, icon_name in nav_items:
            row = Gtk.ListBoxRow()
            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            hbox.set_margin_top(7)
            hbox.set_margin_bottom(7)
            hbox.set_margin_start(8)
            hbox.set_margin_end(8)
            img = Gtk.Image.new_from_icon_name(icon_name)
            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            vbox.set_hexpand(True)
            lbl_t = Gtk.Label(label=title, xalign=0.0)
            lbl_s = Gtk.Label(label="—", xalign=0.0)
            lbl_s.add_css_class("nav-sub")
            lbl_s.set_ellipsize(Pango.EllipsizeMode.END)
            vbox.append(lbl_t)
            vbox.append(lbl_s)
            hbox.append(img)
            hbox.append(vbox)
            row.set_child(hbox)
            self._nav_subtitles[key] = lbl_s
            self._nav_rows[key] = row
            self._nav_list.append(row)

        self._nav_list.connect("row-selected", self._on_nav_row_selected)
        sidebar_box.append(self._nav_list)

        # Master Presets at sidebar footer (1-click apply GPU + CPU + Fans)
        master_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        master_box.add_css_class("master-box")
        lbl_m = Gtk.Label(label="Master Presets (Apply All)", xalign=0.0)
        lbl_m.add_css_class("telemetry-title")
        master_box.append(lbl_m)

        master_grid = Gtk.Grid(column_spacing=6, row_spacing=6)
        master_grid.set_column_homogeneous(True)
        for idx, mkey in enumerate(("quiet", "balanced", "gaming", "battery")):
            mtitle, mdesc, _gp, _cp, _fp = _MASTER_MODES[mkey]
            btn = Gtk.Button(label=mtitle)
            btn.set_tooltip_text(f"{mdesc}\n\nWarning: {PRESET_DISCLAIMER}")
            btn.connect("clicked", self._on_master_mode_clicked, mkey)
            self._master_mode_btns[mkey] = btn
            master_grid.attach(btn, idx % 2, idx // 2, 1, 1)
        master_box.append(master_grid)
        lbl_m_warn = Gtk.Label(
            label="⚠ Built for author's VRM-mod + Honeywell PTM7950 unit — no guarantees.",
            xalign=0.0,
            wrap=True,
        )
        lbl_m_warn.add_css_class("nav-sub")
        master_box.append(lbl_m_warn)
        sidebar_box.append(master_box)

        sidebar_page = Adw.NavigationPage(title="Control Center", tag="sidebar")
        sidebar_page.set_child(sidebar_toolbar)
        split.set_sidebar(sidebar_page)

        # ---- Right Content Pane ----
        content_toolbar = Adw.ToolbarView()
        self._content_page = Adw.NavigationPage(title="GPU Undervolt", tag="content")
        self._content_page.set_child(content_toolbar)
        split.set_content(self._content_page)

        header = Adw.HeaderBar(show_title=False)
        content_toolbar.add_top_bar(header)

        self._disclaimer_banner = Adw.Banner(title=APP_DISCLAIMER)
        self._disclaimer_banner.set_button_label("Dismiss")
        self._disclaimer_banner.connect(
            "button-clicked", lambda _b: self._disclaimer_banner.set_revealed(False)
        )
        self._disclaimer_banner.set_revealed(True)
        content_toolbar.add_top_bar(self._disclaimer_banner)

        self._stress_reminder_banner = Adw.Banner(
            title=(
                "GPU settings applied — run the built-in Stress Test (3D Artifact Scan + VRAM/ALU + Combined) "
                "to verify zero errors on your MacBook."
            )
        )
        self._stress_reminder_banner.set_button_label("Open Stress Test")
        self._stress_reminder_banner.connect("button-clicked", self._on_stress_reminder_clicked)
        self._stress_reminder_banner.set_revealed(False)
        content_toolbar.add_top_bar(self._stress_reminder_banner)

        pill_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._status_pill = Gtk.Label(label="GPU: Stock")
        self._status_pill.add_css_class("status-pill")
        self._status_pill.add_css_class("pill-stock")
        self._status_pill.set_ellipsize(Pango.EllipsizeMode.END)
        self._status_pill.set_max_width_chars(20)
        show_full_text_in_tooltip(self._status_pill)
        self._boot_persist_pill = Gtk.Label(label="Session RAM")
        self._boot_persist_pill.add_css_class("status-pill")
        self._boot_persist_pill.add_css_class("live-badge-same")
        self._boot_persist_pill.set_ellipsize(Pango.EllipsizeMode.END)
        self._boot_persist_pill.set_max_width_chars(18)
        show_full_text_in_tooltip(self._boot_persist_pill)
        pill_box.append(self._status_pill)
        pill_box.append(self._boot_persist_pill)
        header.pack_start(pill_box)

        self._btn_revert_editor = Gtk.Button(icon_name="edit-undo-symbolic")
        self._btn_revert_editor.set_tooltip_text(
            "Discard GPU editor edits (revert sliders to active GPU values)"
        )
        self._btn_revert_editor.connect("clicked", self._on_revert_editor_clicked)
        header.pack_end(self._btn_revert_editor)

        self._btn_reset_stock = Gtk.Button(label="Reset GPU")
        self._btn_reset_stock.set_tooltip_text(
            "Restore factory stock pp_table (and clear boot persistence if enabled)"
        )
        self._btn_reset_stock.connect("clicked", self._on_reset_to_stock_clicked)
        header.pack_end(self._btn_reset_stock)

        self._btn_apply_perm = Gtk.Button(label="Apply Permanently")
        self._btn_apply_perm.add_css_class("suggested-action")
        self._btn_apply_perm.set_tooltip_text(
            "Apply to GPU (with 15s Safe Test if enabled), then save /etc/mbp16-gpu-uv.bin + systemd service for future boots"
        )
        self._btn_apply_perm.connect("clicked", self._on_apply_perm_clicked)
        header.pack_end(self._btn_apply_perm)

        self._btn_apply = Gtk.Button(label="Apply (Session)")
        self._btn_apply.set_tooltip_text(
            "Apply to amdgpu driver RAM for this session only (resets to stock on reboot)"
        )
        self._btn_apply.connect("clicked", self._on_apply_clicked)
        header.pack_end(self._btn_apply)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        main_box.set_margin_top(8)
        main_box.set_margin_bottom(4)
        main_box.set_margin_start(12)
        main_box.set_margin_end(12)
        content_toolbar.set_content(main_box)

        main_box.append(self._build_telemetry_strip())
        main_box.append(self._build_live_summary_bar())

        self._stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_vexpand(True)
        main_box.append(self._stack)

        self._stack.add_named(self._build_uv_tab(), "uv")
        self._stack.add_named(self._build_avfs_tab(), "avfs")
        self._stack.add_named(self._build_profiles_tab(), "profiles")
        self._stack.add_named(self._build_cpu_tab(), "cpu")
        self._stack.add_named(self._build_system_tab(), "system")
        self._stack.add_named(self._build_stress_tab(), "stress")

        content_toolbar.add_bottom_bar(self._build_bottom_bar())

        self._nav_list.select_row(self._nav_rows["uv"])

    def _select_section(self, key: str) -> None:
        if key in self._nav_rows:
            self._nav_list.select_row(self._nav_rows[key])

    def _on_nav_row_selected(self, _box: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        idx = row.get_index()
        if 0 <= idx < len(self._nav_keys_order):
            key = self._nav_keys_order[idx]
            self._stack.set_visible_child_name(key)
            self._content_page.set_title(self._nav_titles[key])

    def _make_telemetry_tile(self, title: str) -> tuple[Gtk.Box, Gtk.Label, Gtk.Label]:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.add_css_class("telemetry-card")
        box.set_hexpand(True)
        lbl_t = Gtk.Label(label=title, xalign=0.0)
        lbl_t.add_css_class("telemetry-title")
        lbl_v = Gtk.Label(label="—", xalign=0.0)
        lbl_v.add_css_class("telemetry-value")
        lbl_v.set_ellipsize(Pango.EllipsizeMode.END)
        lbl_v.set_width_chars(9)
        lbl_sub = Gtk.Label(label="—", xalign=0.0)
        lbl_sub.add_css_class("telemetry-sub")
        lbl_sub.set_ellipsize(Pango.EllipsizeMode.END)
        show_full_text_in_tooltip(lbl_v)
        show_full_text_in_tooltip(lbl_sub)
        box.append(lbl_t)
        box.append(lbl_v)
        box.append(lbl_sub)
        return box, lbl_v, lbl_sub

    def _build_telemetry_strip(self) -> Gtk.Box:
        strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        t1, self._lbl_vdd, self._lbl_vdd_sub = self._make_telemetry_tile("VDDGFX Voltage")
        t2, self._lbl_clks, self._lbl_clks_sub = self._make_telemetry_tile("GFX / MEM Clocks")
        t3, self._lbl_pwr, self._lbl_pwr_sub = self._make_telemetry_tile("Power / Cap")
        t4, self._lbl_temp, self._lbl_temp_sub = self._make_telemetry_tile("Temp Edge / Hot")
        t5, self._lbl_od, self._lbl_od_sub = self._make_telemetry_tile("OverDrive / Mode")
        for tile in (t1, t2, t3, t4, t5):
            strip.append(tile)

        btn_reset_peaks = Gtk.Button(icon_name="view-refresh-symbolic")
        btn_reset_peaks.set_tooltip_text("Reset session peaks and V/F graph trail")
        btn_reset_peaks.set_valign(Gtk.Align.CENTER)
        btn_reset_peaks.connect("clicked", self._on_reset_peaks_clicked)
        strip.append(btn_reset_peaks)
        return strip

    def _build_live_summary_bar(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.add_css_class("live-summary-bar")
        self._lbl_live_summary = Gtk.Label(xalign=0.0)
        self._lbl_live_summary.set_hexpand(True)
        self._lbl_live_summary.set_ellipsize(Pango.EllipsizeMode.END)
        box.append(self._lbl_live_summary)

        self._btn_wake_read_gpu = Gtk.Button(label="Wake & Read")
        self._btn_wake_read_gpu.add_css_class("flat")
        self._btn_wake_read_gpu.set_valign(Gtk.Align.CENTER)
        self._btn_wake_read_gpu.set_tooltip_text(
            "Briefly wake sleeping dGPU via DRM render node to read its live pp_table, then let it return to D3cold."
        )
        self._btn_wake_read_gpu.connect("clicked", self._on_wake_read_gpu_clicked)
        box.append(self._btn_wake_read_gpu)
        return box

    def _make_live_badge(
        self, registry: dict[str, tuple[Gtk.Label, str]], attr: str, unit: str = ""
    ) -> Gtk.Label:
        lbl = Gtk.Label()
        lbl.add_css_class("live-badge")
        lbl.add_css_class("live-badge-same")
        lbl.set_valign(Gtk.Align.CENTER)
        registry[attr] = (lbl, unit)
        return lbl

    def _register_live_badge(self, attr: str, unit: str = "") -> Gtk.Label:
        return self._make_live_badge(self._live_badges, attr, unit)

    def _register_cpu_live_badge(self, attr: str, unit: str = "") -> Gtk.Label:
        return self._make_live_badge(self._cpu_live_badges, attr, unit)

    def _build_bound_slider_row(
        self,
        title: str,
        subtitle: str,
        lower: float,
        upper: float,
        step: float,
        page: float,
        digits: int,
        badge: Gtk.Label,
        on_changed_value,
    ) -> tuple[Adw.ActionRow, Gtk.Adjustment]:
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        adj = Gtk.Adjustment(
            value=lower,
            lower=lower,
            upper=upper,
            step_increment=step,
            page_increment=page,
        )
        scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
        scale.set_size_request(160, -1)
        scale.set_draw_value(False)
        scale.set_valign(Gtk.Align.CENTER)

        spin = Gtk.SpinButton(adjustment=adj, climb_rate=step, digits=digits)
        spin.set_valign(Gtk.Align.CENTER)
        spin.set_width_chars(7)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_valign(Gtk.Align.CENTER)
        box.append(badge)
        box.append(scale)
        box.append(spin)
        row.add_suffix(box)

        def on_changed(_adj: Gtk.Adjustment) -> None:
            if self._syncing_ui:
                return
            on_changed_value(adj.get_value())

        adj.connect("value-changed", on_changed)
        return row, adj

    def _make_slider_row(
        self,
        title: str,
        subtitle: str,
        lower: float,
        upper: float,
        step: float,
        page: float,
        digits: int,
        attr: str,
        unit: str,
        is_int: bool = False,
    ) -> tuple[Adw.ActionRow, Gtk.Adjustment]:
        badge = self._register_live_badge(attr, unit)

        def _apply_val(raw_val: float) -> None:
            val = int(round(raw_val)) if is_int else round(float(raw_val), 2)
            setattr(self._edit_cfg, attr, val)
            self._on_config_edited()

        return self._build_bound_slider_row(
            title, subtitle, lower, upper, step, page, digits, badge, _apply_val
        )

    def _build_uv_tab(self) -> Gtk.ScrolledWindow:
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = Adw.Clamp(maximum_size=940)
        scroll.set_child(clamp)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(10)
        root.set_margin_bottom(14)
        clamp.set_child(root)

        self._uv_advisor_banner = Adw.Banner(title="GPU Voltage/Frequency Advisor")
        self._uv_advisor_banner.set_button_label("Raise Voltage (+25 mV)")
        self._uv_advisor_banner.connect("button-clicked", self._on_advisor_raise_voltage_clicked)
        self._uv_advisor_banner.set_revealed(False)
        root.append(self._uv_advisor_banner)

        # Quick GPU preset bar right on Undervolt tab
        grp_quick = Adw.PreferencesGroup(
            title="Quick GPU Presets",
            description=(
                "Select a built-in preset or user profile into the editor, then click Apply (Session) or Apply Permanently. "
                + PRESET_DISCLAIMER
            ),
        )
        root.append(grp_quick)

        quick_row = Adw.ActionRow(
            title="Active Preset / Quick Load",
            subtitle="Checking active preset...",
        )
        self._uv_quick_preset_row = quick_row

        qbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        qbox.set_valign(Gtk.Align.CENTER)
        for key, label in (
            ("stock", "Stock"),
            ("quiet", "Quiet"),
            ("balanced", "Balanced"),
            ("gaming", "Gaming"),
        ):
            btn = Gtk.Button(label=label)
            btn.connect("clicked", self._on_load_preset_clicked, key)
            self._quick_preset_btns[key] = btn
            qbox.append(btn)

        self._uv_user_prof_model = Gtk.StringList.new(["User Profiles..."])
        self._uv_user_prof_drop = Gtk.DropDown(model=self._uv_user_prof_model)
        self._uv_user_prof_drop.set_valign(Gtk.Align.CENTER)
        self._uv_user_prof_drop.connect("notify::selected", self._on_uv_user_profile_selected)
        qbox.append(self._uv_user_prof_drop)

        quick_row.add_suffix(qbox)
        grp_quick.add(quick_row)

        grp = Adw.PreferencesGroup(
            title="Primary Limits &amp; Voltage Offset (Radeon Pro 5300M)",
            description="Apply (Session) updates driver RAM until reboot; Apply Permanently also saves /etc/mbp16-gpu-uv.bin.",
        )
        root.append(grp)

        sliders = [
            (
                "Max GFX Voltage (MaxVoltageGfx)",
                "Voltage ceiling only (stock 950 mV). Caps peak voltage without shifting points below it.",
                700.0, 950.0, 5.0, 25.0, 0, "max_voltage_gfx_mv", "mV", False,
            ),
            (
                "Static GFX Voltage Offset (qStaticVoltageOffset)",
                "Shifts the entire factory AVFS V/F curve across all clocks (0 to -100 mV). Primary undervolt.",
                pptable.BOUNDS["static_voltage_offset_gfx_mv"][0], pptable.BOUNDS["static_voltage_offset_gfx_mv"][1], 5.0, 10.0, 0, "static_voltage_offset_gfx_mv", "mV", False,
            ),
            (
                "Max GFX Clock",
                "Core clock ceiling (stock 1250 MHz; presets and Auto-Tune stay ≤ 1250 MHz).",
                500.0, 1450.0, 25.0, 50.0, 0, "max_gfx_clock_mhz", "MHz", True,
            ),
            (
                "PPT Power Limit",
                "GPU package power limit (stock 50 W; safely reducible to 20-45 W for cooler/quieter runs).",
                20.0, 50.0, 1.0, 5.0, 0, "power_limit_w", "W", True,
            ),
            (
                "Memory DPM 3 Clock",
                "Active DPM 3 on your 5300M is already 736 MHz (VBIOS upper slot is 750 MHz).",
                496.0, 750.0, 2.0, 14.0, 0, "mem_dpm3_clock_mhz", "MHz", True,
            ),
        ]
        for args in sliders:
            row, adj = self._make_slider_row(*args)
            self._adj_map[args[7]] = adj
            grp.add(row)

        graph_grp = Adw.PreferencesGroup(
            title="Voltage / Frequency (V/F) Curve",
            description="Dashed lines show reference SsCurve models; Measured V/F and Live GPU dots show real silicon voltage.",
        )
        self._vf_graph = VfCurveWidget()
        frame = Gtk.Frame()
        frame.set_child(self._vf_graph)
        graph_grp.add(frame)
        root.append(graph_grp)

        return scroll

    def _make_spin_row(
        self,
        title: str,
        subtitle: str,
        lower: float,
        upper: float,
        step: float,
        page: float,
        digits: int,
        attr: str,
        unit: str = "",
        is_int: bool = False,
    ) -> Adw.SpinRow:
        adj = Gtk.Adjustment(
            value=lower, lower=lower, upper=upper, step_increment=step, page_increment=page
        )
        row = Adw.SpinRow(title=title, subtitle=subtitle, adjustment=adj, digits=digits)
        row.add_suffix(self._register_live_badge(attr, unit))
        self._adj_map[attr] = adj

        def on_changed(_adj: Gtk.Adjustment) -> None:
            if self._syncing_ui:
                return
            val = int(round(adj.get_value())) if is_int else round(float(adj.get_value()), 6)
            setattr(self._edit_cfg, attr, val)
            self._on_config_edited()

        adj.connect("value-changed", on_changed)
        return row

    def _build_avfs_tab(self) -> Gtk.ScrolledWindow:
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = Adw.Clamp(maximum_size=940)
        scroll.set_child(clamp)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        root.set_margin_top(10)
        root.set_margin_bottom(14)
        clamp.set_child(root)

        root.append(gui_tuning.build_autotune_group(self))

        grp_curve = Adw.PreferencesGroup(
            title="Reference SsCurve &amp; Voltage Mode (MorePowerTool)",
            description="Reference formula V(f) = a·f² + b·f + c (Volts, f in GHz). Factory AVFS (Mode 0) ignores SsCurve unless switched to Mode 1 or 2.",
        )
        root.append(grp_curve)

        mode_list = Gtk.StringList.new(
            ["0 — AVFS (factory fused calibration)", "1 — min(AVFS, SS)", "2 — SS only (manual quadratic curve)"]
        )
        self._combo_vmode = Adw.ComboRow(
            title="Voltage Selection Mode (VoltageMode)",
            subtitle="Choose 2 or 1 to enforce your custom SsCurve instead of fused AVFS.",
            model=mode_list,
        )
        self._combo_vmode.add_suffix(self._register_live_badge("voltage_mode"))
        self._combo_vmode.connect("notify::selected", self._on_vmode_changed)
        grp_curve.add(self._combo_vmode)

        grp_curve.add(
            self._make_spin_row("SsCurve.a (quadratic term)", "Reference stock: 0.20105", -1.0, 2.0, 0.001, 0.01, 5, "ss_curve_a")
        )
        grp_curve.add(
            self._make_spin_row("SsCurve.b (linear term)", "Reference stock: -0.08148", -2.0, 2.0, 0.001, 0.01, 5, "ss_curve_b")
        )
        grp_curve.add(
            self._make_spin_row("SsCurve.c (base Volts)", "Reference stock: 0.65467", 0.4, 1.2, 0.001, 0.01, 5, "ss_curve_c")
        )

        reset_ss_row = Adw.ActionRow(
            title="Reset SsCurve coefficients to factory defaults",
            subtitle=f"Stock: a={pptable.STOCK_SS_A}, b={pptable.STOCK_SS_B}, c={pptable.STOCK_SS_C}",
        )
        btn_reset_ss = Gtk.Button(label="Reset SsCurve")
        btn_reset_ss.set_valign(Gtk.Align.CENTER)
        btn_reset_ss.connect("clicked", self._on_reset_ss_curve_clicked)
        reset_ss_row.add_suffix(btn_reset_ss)
        grp_curve.add(reset_ss_row)

        grp_gb = Adw.PreferencesGroup(
            title="Experimental &amp; OverDrive Options",
            description="Unsafe or diagnostic controls kept collapsed by default.",
        )
        root.append(grp_gb)

        self._exp_avfs = exp_avfs = Adw.ExpanderRow(
            title="Experimental: AVFS Guardband Override (qAvfsGb)",
            subtitle="Off by default and excluded from presets and Auto-Tune. Runtime override can pin voltage until a full reboot.",
            expanded=False,
        )
        grp_gb.add(exp_avfs)

        self._sw_override_avfs = Adw.SwitchRow(
            title="OverrideAvfsGb[GFX]",
            subtitle="Experimental: modifies factory AVFS behavior and stays sticky until a full reboot.",
        )
        self._sw_override_avfs.add_suffix(self._register_live_badge("override_avfs_gb"))
        self._sw_override_avfs.connect("notify::active", self._on_override_avfs_toggled)
        exp_avfs.add_row(self._sw_override_avfs)

        self._banner_empty_avfs = Adw.Banner(
            title="Warning: OverrideAvfsGb is enabled with all-zero coefficients — AVFS guardband margin will be zeroed"
        )
        self._banner_empty_avfs.set_revealed(False)
        exp_avfs.add_row(self._banner_empty_avfs)

        self._row_avfs_a = self._make_spin_row("qAvfsGb.a", "Stock: 0.00000", -1.0, 1.0, 0.001, 0.01, 5, "avfs_gb_a")
        self._row_avfs_b = self._make_spin_row("qAvfsGb.b", "Stock: 0.00000", -1.0, 1.0, 0.001, 0.01, 5, "avfs_gb_b")
        self._row_avfs_c = self._make_spin_row("qAvfsGb.c", "Stock: 0.00000", -0.3, 1.2, 0.001, 0.01, 5, "avfs_gb_c")
        exp_avfs.add_row(self._row_avfs_a)
        exp_avfs.add_row(self._row_avfs_b)
        exp_avfs.add_row(self._row_avfs_c)

        self._sw_od_caps = Adw.SwitchRow(
            title="Unlock OverDrive Flags (overdrive_table/cap)",
            subtitle="Sets cap[0..8]=1 in pp_table. Exposing sysfs pp_od_clk_voltage also requires kernel arg amdgpu.ppfeaturemask=0xfff7ffff.",
        )
        self._sw_od_caps.set_tooltip_text(
            'sudo grubby --update-kernel=ALL --args="amdgpu.ppfeaturemask=0xfff7ffff"'
        )
        self._sw_od_caps.add_suffix(self._register_live_badge("unlock_overdrive_caps"))
        self._sw_od_caps.connect("notify::active", self._on_od_caps_toggled)
        grp_gb.add(self._sw_od_caps)

        grp_danger = Adw.PreferencesGroup()
        root.append(grp_danger)
        expander = Adw.ExpanderRow(
            title="Caution: Idle &amp; SoC Parameters",
            subtitle="Lowering MinVoltageGfx or MaxVoltageSoc too far commonly causes idle freezes or sleep/wake crashes.",
        )
        grp_danger.add(expander)

        expander.add_row(
            self._make_spin_row(
                "MinVoltageGfx",
                "Stock: 700 mV. Avoid dropping below 675-680 mV.",
                650.0, 900.0, 5.0, 25.0, 0, "min_voltage_gfx_mv", "mV", False,
            )
        )
        expander.add_row(
            self._make_spin_row(
                "MaxVoltageSoc",
                "Stock: 1050 mV. Recommended to keep >= 900 mV.",
                750.0, 1050.0, 5.0, 25.0, 0, "max_voltage_soc_mv", "mV", False,
            )
        )
        expander.add_row(
            self._make_spin_row(
                "GFX TDC Current Limit",
                "Stock: 60 A (MacBook Pro 16 VRM maximum).",
                30.0, 60.0, 1.0, 5.0, 0, "tdc_limit_gfx_a", "A", True,
            )
        )

        return scroll

    def _build_profiles_tab(self) -> Gtk.ScrolledWindow:
        scroll = Gtk.ScrolledWindow()
        clamp = Adw.Clamp(maximum_size=940)
        scroll.set_child(clamp)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        root.set_margin_top(10)
        root.set_margin_bottom(14)
        clamp.set_child(root)

        grp_boot = Adw.PreferencesGroup(
            title="Boot Persistence (Permanent GPU Undervolt)",
            description="Only written by 'Apply Permanently' after Safe Test passes; wakes D3cold briefly at boot via mbp16-gpu-uv.service.",
        )
        root.append(grp_boot)

        self._row_boot_persist = Adw.ActionRow(
            title="Boot-Time GPU Profile",
            subtitle="Checking status...",
        )
        self._btn_clear_boot_persist = Gtk.Button(label="Disable Boot Persist")
        self._btn_clear_boot_persist.add_css_class("destructive-action")
        self._btn_clear_boot_persist.set_valign(Gtk.Align.CENTER)
        self._btn_clear_boot_persist.connect("clicked", self._on_clear_boot_persist_clicked)
        self._row_boot_persist.add_suffix(self._btn_clear_boot_persist)
        grp_boot.add(self._row_boot_persist)

        grp_presets = Adw.PreferencesGroup(
            title="Built-in GPU Presets",
            description=(
                "Clicking 'Load' updates editor sliders only — apply with 'Apply (Session)' or 'Apply Permanently'. "
                + PRESET_DISCLAIMER
                + " Note: Balanced allows higher single-chip caps (50 W GPU / 35–42 W CPU) for desktop bursts, "
                "whereas Gaming trims limits (45 W GPU @ 820 mV / 30–39 W CPU) + earlier fans (54 °C) so shared CPU+GPU loads stay inside the heatpipe and T2 SMC power budget without 800 MHz throttling."
            ),
        )
        root.append(grp_presets)

        for key in ("stock", "quiet", "balanced", "gaming"):
            preset = pptable.PRESETS[key]
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(preset.title, -1),
                subtitle=GLib.markup_escape_text(preset.description, -1),
            )
            badge = Gtk.Label()
            badge.add_css_class("live-badge")
            badge.set_valign(Gtk.Align.CENTER)
            badge.set_visible(False)
            self._prof_preset_badges[key] = badge

            btn = Gtk.Button(label="Load")
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", self._on_load_preset_clicked, key)
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            box.append(badge)
            box.append(btn)
            row.add_suffix(box)
            grp_presets.add(row)

        grp_user = Adw.PreferencesGroup(
            title="User Profiles",
            description=GLib.markup_escape_text(f"Stored in {pptable.get_profiles_dir()}", -1),
        )
        root.append(grp_user)

        save_row = Adw.ActionRow(title="Save current editor settings")
        self._entry_prof_name = Gtk.Entry(placeholder_text="Profile name, e.g. gaming_830mv")
        self._entry_prof_name.set_valign(Gtk.Align.CENTER)
        self._entry_prof_name.set_width_chars(24)
        btn_save_prof = Gtk.Button(label="Save")
        btn_save_prof.set_valign(Gtk.Align.CENTER)
        btn_save_prof.connect("clicked", self._on_save_profile_clicked)
        save_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        save_box.append(self._entry_prof_name)
        save_box.append(btn_save_prof)
        save_row.add_suffix(save_box)
        grp_user.add(save_row)

        self._profiles_list = Gtk.ListBox()
        self._profiles_list.add_css_class("boxed-list")
        self._profiles_list.set_selection_mode(Gtk.SelectionMode.NONE)
        grp_user.add(self._profiles_list)

        grp_diff = Adw.PreferencesGroup(
            title="Change Comparison (Diff) &amp; Dry-Run Export",
        )
        root.append(grp_diff)

        export_row = Adw.ActionRow(
            title="Export validated pp_table binary (.bin)",
            subtitle="Saves a validated 1674-byte binary file to disk without writing to /sys (Dry-Run).",
        )
        btn_export = Gtk.Button(label="Export .bin (Dry-Run)")
        btn_export.set_valign(Gtk.Align.CENTER)
        btn_export.connect("clicked", self._on_export_bin_clicked)
        export_row.add_suffix(btn_export)
        grp_diff.add(export_row)

        self._lbl_diff_stock = Gtk.Label(xalign=0.0, wrap=True)
        self._lbl_diff_stock.add_css_class("diff-box")
        self._lbl_diff_stock.set_margin_top(6)
        self._lbl_diff_stock.set_margin_bottom(6)
        self._lbl_diff_stock.set_margin_start(10)
        self._lbl_diff_stock.set_margin_end(10)

        diff_frame = Gtk.Frame()
        diff_frame.set_child(self._lbl_diff_stock)
        grp_diff.add(diff_frame)

        grp_table = Adw.PreferencesGroup(
            title="All Parameters: Stock | On GPU | Editor",
            description="Complete view of the currently active PowerPlay table on your graphics card.",
        )
        root.append(grp_table)

        self._full_table_grid = Gtk.Grid(column_spacing=16, row_spacing=5)
        self._full_table_grid.set_margin_top(8)
        self._full_table_grid.set_margin_bottom(8)
        self._full_table_grid.set_margin_start(12)
        self._full_table_grid.set_margin_end(12)

        table_frame = Gtk.Frame()
        table_frame.set_child(self._full_table_grid)
        grp_table.add(table_frame)

        grp_cmds = Adw.PreferencesGroup()
        root.append(grp_cmds)
        cmd_exp = Adw.ExpanderRow(
            title="Useful Testing Commands",
            subtitle="One-click copy for monitoring, CLI inspection, Stress Test, and OverDrive mask.",
        )
        grp_cmds.add(cmd_exp)

        launcher_path = str(Path(__file__).resolve().parent.parent / "radeon5300m-uv")
        helper_cmds = [
            ("In-game / benchmark overlay (MangoHud + GameMode)", "gamemoderun MANGOHUD=1 %command%"),
            ("CLI GPU telemetry (safe in D3cold sleep)", f"{launcher_path} --inspect"),
            ("CLI GPU wake + pp_table decode", f"{launcher_path} --inspect --wake"),
            ("CLI CPU clocks, Vcore &amp; RAPL inspection", f"{launcher_path} --inspect-cpu"),
            ("CLI Fans, Pre-Ramp &amp; Battery inspection", f"{launcher_path} --inspect-system"),
            ("CLI CPU Single-Core Turbo stress test", f"{launcher_path} --stress-cpu single_core --duration 15"),
            (
                "Optional: enable kernel OverDrive bit (0xfff7ffff)",
                'sudo grubby --update-kernel=ALL --args="amdgpu.ppfeaturemask=0xfff7ffff"',
            ),
        ]
        for title, cmd_text in helper_cmds:
            row = Adw.ActionRow(title=title, subtitle=GLib.markup_escape_text(cmd_text, -1))
            btn_copy = Gtk.Button(icon_name="edit-copy-symbolic")
            btn_copy.set_tooltip_text("Copy command")
            btn_copy.set_valign(Gtk.Align.CENTER)
            btn_copy.connect("clicked", self._on_copy_command_clicked, cmd_text)
            row.add_suffix(btn_copy)
            cmd_exp.add_row(row)

        return scroll

    def _make_cpu_slider_row(
        self,
        title: str,
        subtitle: str,
        lower: float,
        upper: float,
        step: float,
        page: float,
        attr: str,
        unit: str,
    ) -> tuple[Adw.ActionRow, Gtk.Adjustment]:
        badge = self._register_cpu_live_badge(attr, unit)

        def _apply_val(raw_val: float) -> None:
            setattr(self._cpu_edit_cfg, attr, int(round(raw_val)))
            self._on_cpu_config_edited()

        row, adj = self._build_bound_slider_row(
            title, subtitle, lower, upper, step, page, 0, badge, _apply_val
        )
        self._cpu_adj_map[attr] = adj
        return row, adj

    def _build_cpu_tab(self) -> Gtk.ScrolledWindow:
        scroll = Gtk.ScrolledWindow()
        clamp = Adw.Clamp(maximum_size=940)
        scroll.set_child(clamp)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(10)
        root.set_margin_bottom(14)
        clamp.set_child(root)

        cpu_strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        c1, self._cpu_lbl_clk, self._cpu_lbl_clk_sub = self._make_telemetry_tile("CPU Clocks")
        c2, self._cpu_lbl_pwr, self._cpu_lbl_pwr_sub = self._make_telemetry_tile("Pkg Power / Vcore")
        c3, self._cpu_lbl_temp, self._cpu_lbl_temp_sub = self._make_telemetry_tile("CPU Temp / SMC")
        c4, self._cpu_lbl_mode, self._cpu_lbl_mode_sub = self._make_telemetry_tile("Boost & Scheduler")
        for tile in (c1, c2, c3, c4):
            cpu_strip.append(tile)
        root.append(cpu_strip)

        oc_banner = Adw.Banner(
            title=(
                "MSR 0x194 OC_LOCK=1: CPU core/cache voltage offset is hardware-locked by Apple T2 firmware. "
                "Power & thermals are tuned via Intel RAPL PL1/PL2, Turbo Boost, HWP, and EPP."
            )
        )
        oc_banner.set_revealed(True)
        root.append(oc_banner)

        self._cpu_zonepower_banner = Adw.Banner(
            title=(
                "t2-zonepowerd is holding a stale 2.6 GHz boot ceiling (smc_cpu_floor 0 17) — "
                "click to apply Turbo Boost and restart t2-zonepowerd so it rediscovers 4.5 GHz"
            )
        )
        self._cpu_zonepower_banner.set_button_label("Fix t2-zonepowerd")
        self._cpu_zonepower_banner.connect("button-clicked", self._on_cpu_fix_zonepower_clicked)
        self._cpu_zonepower_banner.set_revealed(False)
        root.append(self._cpu_zonepower_banner)

        grp_presets = Adw.PreferencesGroup(
            title="CPU Presets (Intel Core i7-9750H)",
            description=(
                "Clicking 'Load' updates the CPU editor only — apply with 'Apply (Session)' or 'Apply Permanently'. "
                + PRESET_DISCLAIMER
            ),
        )
        root.append(grp_presets)
        for key in ("quiet", "balanced", "gaming", "battery"):
            title, desc, _cfg = cpu_control.CPU_PRESETS[key]
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(title, -1),
                subtitle=GLib.markup_escape_text(desc, -1),
            )
            badge = Gtk.Label()
            badge.add_css_class("live-badge")
            badge.set_valign(Gtk.Align.CENTER)
            badge.set_visible(False)
            self._cpu_preset_badges[key] = badge

            btn = Gtk.Button(label="Load")
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", self._on_load_cpu_preset_clicked, key)
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            box.append(badge)
            box.append(btn)
            row.add_suffix(box)
            grp_presets.add(row)

        grp_rapl = Adw.PreferencesGroup(
            title="Intel RAPL Package Power Limits",
            description="Controls sustained (PL1) and short-term burst (PL2) wattage in package-0.",
        )
        root.append(grp_rapl)
        row_pl1, _ = self._make_cpu_slider_row(
            "PL1 Sustained Power Limit",
            "Long-term average wattage limit (default recommendation: 35 W; Intel spec: 45 W).",
            float(cpu_control.PL1_MIN_W),
            float(cpu_control.PL1_MAX_W),
            1.0,
            5.0,
            "pl1_watts",
            "W",
        )
        row_pl2, _ = self._make_cpu_slider_row(
            "PL2 Short-Term Burst Limit",
            "Turbo burst wattage limit (default recommendation: 42 W; must >= PL1).",
            float(cpu_control.PL2_MIN_W),
            float(cpu_control.PL2_MAX_W),
            1.0,
            5.0,
            "pl2_watts",
            "W",
        )
        grp_rapl.add(row_pl1)
        grp_rapl.add(row_pl2)

        grp_sched = Adw.PreferencesGroup(
            title="Turbo Boost, P-States, and TuneD Scheduler",
            description="Dynamic frequency scaling works alongside t2-zonepowerd without capping at 2.6 GHz.",
        )
        root.append(grp_sched)

        self._cpu_sw_turbo = Adw.SwitchRow(
            title="Intel Turbo Boost",
            subtitle="Sets intel_pstate/no_turbo=0 (up to 4.5 GHz single-core / ~4.0 GHz all-core).",
        )
        self._cpu_sw_turbo.add_suffix(self._register_cpu_live_badge("turbo_enabled"))
        self._cpu_sw_turbo.connect("notify::active", self._on_cpu_turbo_toggled)
        grp_sched.add(self._cpu_sw_turbo)

        self._cpu_sw_hwp = Adw.SwitchRow(
            title="HWP Dynamic Boost",
            subtitle="Enables intel_pstate/hwp_dynamic_boost for snappy single-thread burst transitions.",
        )
        self._cpu_sw_hwp.add_suffix(self._register_cpu_live_badge("hwp_dynamic_boost"))
        self._cpu_sw_hwp.connect("notify::active", self._on_cpu_hwp_toggled)
        grp_sched.add(self._cpu_sw_hwp)

        row_max_pct, _ = self._make_cpu_slider_row(
            "Max Performance Ceiling (%)",
            "intel_pstate/max_perf_pct (100% = 4500 MHz, 85% ≈ 3825 MHz, 58% ≈ 2600 MHz).",
            float(cpu_control.MAX_PERF_MIN),
            float(cpu_control.MAX_PERF_MAX),
            1.0,
            10.0,
            "max_perf_pct",
            "%",
        )
        row_min_pct, _ = self._make_cpu_slider_row(
            "Min Performance Floor (%)",
            "intel_pstate/min_perf_pct (keep low e.g. 17% = 800 MHz so idle cores downclock).",
            float(cpu_control.MIN_PERF_MIN),
            float(cpu_control.MIN_PERF_MAX),
            1.0,
            10.0,
            "min_perf_pct",
            "%",
        )
        grp_sched.add(row_max_pct)
        grp_sched.add(row_min_pct)

        self._cpu_combo_epp = Adw.ComboRow(
            title="Energy Performance Preference (EPP)",
            subtitle="HWP hardware bias; 'balance_performance' is recommended for gaming/daily work.",
            model=Gtk.StringList.new(list(cpu_control.VALID_EPPS)),
        )
        self._cpu_combo_epp.add_suffix(self._register_cpu_live_badge("epp"))
        self._cpu_combo_epp.connect("notify::selected", self._on_cpu_combo_changed)
        grp_sched.add(self._cpu_combo_epp)

        self._cpu_combo_gov = Adw.ComboRow(
            title="Scaling Governor",
            subtitle="Keep 'powersave' in active HWP mode so EPP controls frequency scaling dynamically.",
            model=Gtk.StringList.new(list(cpu_control.VALID_GOVERNORS)),
        )
        self._cpu_combo_gov.add_suffix(self._register_cpu_live_badge("governor"))
        self._cpu_combo_gov.connect("notify::selected", self._on_cpu_combo_changed)
        grp_sched.add(self._cpu_combo_gov)

        self._cpu_combo_tuned = Adw.ComboRow(
            title="TuneD System Profile",
            subtitle="Avoid 'throughput-performance' because it pins min_perf_pct=100 at idle.",
            model=Gtk.StringList.new(list(cpu_control.VALID_TUNED_PROFILES)),
        )
        self._cpu_combo_tuned.add_suffix(self._register_cpu_live_badge("tuned_profile"))
        self._cpu_combo_tuned.connect("notify::selected", self._on_cpu_combo_changed)
        grp_sched.add(self._cpu_combo_tuned)

        grp_actions = Adw.PreferencesGroup(title="Apply CPU Settings")
        root.append(grp_actions)

        action_row = Adw.ActionRow(
            title="Apply or persist CPU configuration",
            subtitle="Apply Permanently writes /etc/mbp16-cpu-power.conf for boot and sleep/wake resume.",
        )
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_box.set_valign(Gtk.Align.CENTER)

        self._btn_cpu_revert = Gtk.Button(label="Revert Edits")
        self._btn_cpu_revert.connect("clicked", self._on_cpu_revert_clicked)
        self._btn_cpu_apply = Gtk.Button(label="Apply (Session)")
        self._btn_cpu_apply.connect("clicked", self._on_cpu_apply_now_clicked)
        self._btn_cpu_persist = Gtk.Button(label="Apply Permanently")
        self._btn_cpu_persist.add_css_class("suggested-action")
        self._btn_cpu_persist.connect("clicked", self._on_cpu_apply_persist_clicked)

        btn_box.append(self._btn_cpu_revert)
        btn_box.append(self._btn_cpu_apply)
        btn_box.append(self._btn_cpu_persist)
        action_row.add_suffix(btn_box)
        grp_actions.add(action_row)

        self._cpu_lbl_status = Gtk.Label(xalign=0.0, wrap=True)
        self._cpu_lbl_status.add_css_class("telemetry-sub")
        self._cpu_lbl_status.set_margin_top(2)
        root.append(self._cpu_lbl_status)

        return scroll

    def _register_fan_live_badge(self, key: str, unit: str = "") -> Gtk.Label:
        return self._make_live_badge(self._sys_fan_badges, key, unit)

    def _make_fan_slider_row(
        self,
        title: str,
        subtitle: str,
        lower: float,
        upper: float,
        step: float,
        page: float,
        attr: str,
        unit: str,
    ) -> tuple[Adw.ActionRow, Gtk.Adjustment]:
        badge = self._register_fan_live_badge(attr, unit)

        def _apply_val(raw_val: float) -> None:
            setattr(self._sys_edit_fan, attr, int(round(raw_val)))
            self._on_fan_config_edited()

        row, adj = self._build_bound_slider_row(
            title, subtitle, lower, upper, step, page, 0, badge, _apply_val
        )
        self._sys_fan_adj_map[attr] = adj
        return row, adj

    def _make_fan_curve_point_row(
        self, title: str, subtitle: str, t_attr: str, s_attr: str, badge_key: str
    ) -> Adw.ActionRow:
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        adj_t = Gtk.Adjustment(value=50, lower=0, upper=100, step_increment=1, page_increment=5)
        adj_s = Gtk.Adjustment(value=25, lower=0, upper=100, step_increment=1, page_increment=10)
        self._sys_fan_adj_map[t_attr] = adj_t
        self._sys_fan_adj_map[s_attr] = adj_s

        spin_t = Gtk.SpinButton(adjustment=adj_t, climb_rate=1, digits=0)
        spin_t.set_valign(Gtk.Align.CENTER)
        spin_t.set_width_chars(4)
        spin_s = Gtk.SpinButton(adjustment=adj_s, climb_rate=1, digits=0)
        spin_s.set_valign(Gtk.Align.CENTER)
        spin_s.set_width_chars(4)

        lbl_deg = Gtk.Label(label="°C  →")
        lbl_deg.add_css_class("telemetry-sub")
        lbl_pct = Gtk.Label(label="%")
        lbl_pct.add_css_class("telemetry-sub")
        badge = self._register_fan_live_badge(badge_key)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.set_valign(Gtk.Align.CENTER)
        box.append(badge)
        box.append(spin_t)
        box.append(lbl_deg)
        box.append(spin_s)
        box.append(lbl_pct)
        row.add_suffix(box)

        def _on_t(_a: Gtk.Adjustment) -> None:
            if not self._syncing_ui:
                setattr(self._sys_edit_fan, t_attr, int(round(adj_t.get_value())))
                self._on_fan_config_edited()

        def _on_s(_a: Gtk.Adjustment) -> None:
            if not self._syncing_ui:
                setattr(self._sys_edit_fan, s_attr, int(round(adj_s.get_value())))
                self._on_fan_config_edited()

        adj_t.connect("value-changed", _on_t)
        adj_s.connect("value-changed", _on_s)
        return row

    def _make_boost_slider_row(
        self,
        title: str,
        subtitle: str,
        lower: float,
        upper: float,
        step: float,
        page: float,
        attr: str,
        unit: str,
    ) -> Adw.ActionRow:
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        adj = Gtk.Adjustment(value=lower, lower=lower, upper=upper, step_increment=step, page_increment=page)
        scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=adj)
        scale.set_size_request(160, -1)
        scale.set_draw_value(False)
        scale.set_valign(Gtk.Align.CENTER)
        spin = Gtk.SpinButton(adjustment=adj, climb_rate=step, digits=0)
        spin.set_valign(Gtk.Align.CENTER)
        spin.set_width_chars(6)
        lbl_u = Gtk.Label(label=unit)
        lbl_u.add_css_class("telemetry-sub")

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_valign(Gtk.Align.CENTER)
        box.append(scale)
        box.append(spin)
        box.append(lbl_u)
        row.add_suffix(box)
        self._boost_adj_map[attr] = adj

        def _on_val(_a: Gtk.Adjustment) -> None:
            if not self._syncing_ui:
                setattr(self._boost_state.config, attr, int(round(adj.get_value())))
                self._on_boost_cfg_edited()

        adj.connect("value-changed", _on_val)
        return row

    def _build_system_tab(self) -> Gtk.ScrolledWindow:
        scroll = Gtk.ScrolledWindow()
        clamp = Adw.Clamp(maximum_size=940)
        scroll.set_child(clamp)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        root.set_margin_top(10)
        root.set_margin_bottom(14)
        clamp.set_child(root)

        sys_strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        s1, self._sys_lbl_fans, self._sys_lbl_fans_sub = self._make_telemetry_tile("Fans L / R")
        s2, self._sys_lbl_chassis, self._sys_lbl_chassis_sub = self._make_telemetry_tile("Chassis Mean Temp")
        s3, self._sys_lbl_bat, self._sys_lbl_bat_sub = self._make_telemetry_tile("Battery Health")
        s4, self._sys_lbl_gaming, self._sys_lbl_gaming_sub = self._make_telemetry_tile("System Power & Gaming")
        for tile in (s1, s2, s3, s4):
            sys_strip.append(tile)
        root.append(sys_strip)

        grp_tray = Adw.PreferencesGroup(
            title="Tray and Quick Preset Switching",
            description=(
                "Closing the window keeps the app in the tray. Right-click the tray icon to switch "
                "Quiet / Balanced / Gaming / Battery; Quit is there too (Ctrl+Q in this window). "
                "The GPU table is not switched while a game uses the GPU."
            ),
        )
        root.append(grp_tray)
        self._row_tray_switch = Adw.ActionRow(title="Passwordless switching")
        self._btn_tray_install = Gtk.Button(label="Install")
        self._btn_tray_install.set_valign(Gtk.Align.CENTER)
        self._btn_tray_install.connect("clicked", self._on_tray_switch_clicked, True)
        self._btn_tray_remove = Gtk.Button(label="Remove")
        self._btn_tray_remove.set_valign(Gtk.Align.CENTER)
        self._btn_tray_remove.connect("clicked", self._on_tray_switch_clicked, False)
        self._row_tray_switch.add_suffix(self._btn_tray_install)
        self._row_tray_switch.add_suffix(self._btn_tray_remove)
        grp_tray.add(self._row_tray_switch)
        self._row_autostart = Adw.SwitchRow(
            title="Start in tray at login",
            subtitle="Adds ~/.config/autostart/radeon5300m-uv.desktop; no window opens at login.",
        )
        self._row_autostart.set_active(autostart.is_enabled())
        self._row_autostart.connect("notify::active", self._on_autostart_toggled)
        grp_tray.add(self._row_autostart)
        self._refresh_tray_switch_row()

        # GPU Wake Fan Pre-Ramp group
        grp_boost = Adw.PreferencesGroup(
            title="GPU Wake Fan Pre-Ramp (Auto-Cooling on dGPU Start)",
            description="No password required. Spins fans gently over /run/t2-fancontrol/daemon.sock when dGPU wakes to hold boost clocks, then restores quiet curve.",
        )
        root.append(grp_boost)

        self._boost_sw_enabled = Adw.SwitchRow(
            title="Enable GPU Wake Fan Pre-Ramp Service",
            subtitle="Runs background user systemd unit (mbp16-gpu-fan-boost.service) even when GUI is closed.",
        )
        self._boost_badge_live = Gtk.Label(label="Checking...")
        self._boost_badge_live.add_css_class("live-badge")
        self._boost_badge_live.add_css_class("live-badge-same")
        self._boost_badge_live.set_valign(Gtk.Align.CENTER)
        self._boost_sw_enabled.add_suffix(self._boost_badge_live)
        self._boost_sw_enabled.connect("notify::active", self._on_boost_enabled_toggled)
        grp_boost.add(self._boost_sw_enabled)

        grp_boost.add(
            self._make_boost_slider_row(
                "Stage 1 — GPU Wake Floor (%)",
                "Minimum fan curve floor when Radeon Pro 5300M wakes and stays active beyond debounce.",
                15.0, 70.0, 1.0, 5.0, "wake_floor_pct", "%",
            )
        )
        grp_boost.add(
            self._make_boost_slider_row(
                "Stage 2 — GPU Load Floor (%)",
                "Minimum fan floor under sustained load (≥ 35% busy or ≥ 20 W).",
                20.0, 85.0, 1.0, 5.0, "load_floor_pct", "%",
            )
        )
        grp_boost.add(
            self._make_boost_slider_row(
                "Wake Debounce Delay (s)",
                "Ignores brief probes like --inspect --wake shorter than this delay.",
                1.0, 30.0, 1.0, 2.0, "wake_debounce_s", "s",
            )
        )
        grp_boost.add(
            self._make_boost_slider_row(
                "Cooldown Before Restore (s)",
                "Seconds after dGPU returns to D3cold/idle before restoring base fan curve.",
                3.0, 120.0, 1.0, 5.0, "cooldown_s", "s",
            )
        )

        boost_save_row = Adw.ActionRow(
            title="Pre-Ramp daemon state",
            subtitle="Updates ~/.config/radeon5300m-uv/gpu_fan_boost.json live (reloaded automatically by service).",
        )
        self._boost_lbl_status = Gtk.Label(label="—")
        self._boost_lbl_status.add_css_class("telemetry-sub")
        self._boost_btn_save = Gtk.Button(label="Save Pre-Ramp Settings")
        self._boost_btn_save.add_css_class("suggested-action")
        self._boost_btn_save.set_valign(Gtk.Align.CENTER)
        self._boost_btn_save.connect("clicked", self._on_boost_save_clicked)
        boost_sbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        boost_sbox.append(self._boost_lbl_status)
        boost_sbox.append(self._boost_btn_save)
        boost_save_row.add_suffix(boost_sbox)
        grp_boost.add(boost_save_row)

        grp_bat = Adw.PreferencesGroup(
            title="Battery Health (UPower / GNOME Native)",
            description="No password required. Preserves battery lifespan when plugged in while gaming.",
        )
        root.append(grp_bat)

        self._sys_sw_bat80 = Adw.SwitchRow(
            title="Preserve Battery Health (80% Charge Limit)",
            subtitle="Uses UPower EnableChargeThreshold on BAT0; T2 gauge calibration still suspends temporarily when needed.",
        )
        self._sys_badge_bat80 = Gtk.Label(label="On BAT0: —")
        self._sys_badge_bat80.add_css_class("live-badge")
        self._sys_badge_bat80.add_css_class("live-badge-same")
        self._sys_badge_bat80.set_valign(Gtk.Align.CENTER)
        self._sys_sw_bat80.add_suffix(self._sys_badge_bat80)
        self._sys_sw_bat80.connect("notify::active", self._on_bat80_toggled)
        grp_bat.add(self._sys_sw_bat80)

        grp_fan_presets = Adw.PreferencesGroup(
            title="T2 Fan Control Presets",
            description=(
                "Clicking 'Load' updates the fan editor only — apply at the bottom to update /etc/t2-fancontrol/config.txt. "
                + PRESET_DISCLAIMER
            ),
        )
        root.append(grp_fan_presets)
        for key in ("silent", "balanced", "gaming", "factory"):
            title, desc, _cfg = system_control.FAN_PRESETS[key]
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(title, -1),
                subtitle=GLib.markup_escape_text(desc, -1),
            )
            badge = Gtk.Label()
            badge.add_css_class("live-badge")
            badge.set_valign(Gtk.Align.CENTER)
            badge.set_visible(False)
            self._fan_preset_badges[key] = badge

            btn = Gtk.Button(label="Load")
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", self._on_load_fan_preset_clicked, key)
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            box.append(badge)
            box.append(btn)
            row.add_suffix(box)
            grp_fan_presets.add(row)

        grp_fan = Adw.PreferencesGroup(
            title="T2 Fan Curve &amp; Chassis Target (/etc/t2-fancontrol/config.txt)",
            description="Controls t2-fancontrol.service. Chassis target wall triggers 100% cooling when non-CPU SMC average exceeds target + 2°C.",
        )
        root.append(grp_fan)

        self._sys_sw_auto_fan = Adw.SwitchRow(
            title="Custom Fan Curve Enabled",
            subtitle="On: uses the 3-point curve and target wall below. Off: hands control back to native Apple SMC.",
        )
        self._sys_sw_auto_fan.add_suffix(self._register_fan_live_badge("automatic_control_enabled"))
        self._sys_sw_auto_fan.connect("notify::active", self._on_fan_switch_toggled)
        grp_fan.add(self._sys_sw_auto_fan)

        row_target, _ = self._make_fan_slider_row(
            "Chassis Target Temp Wall",
            "Forced 100% cooling triggers at target + 2°C (default recommended: 58°C; avoid ≤46°C).",
            float(system_control.MIN_SOAK_TEMP_C),
            float(system_control.MAX_SOAK_TEMP_C),
            1.0,
            5.0,
            "system_temp_target_c",
            "°C",
        )
        row_cool, _ = self._make_fan_slider_row(
            "Overrun Cooling Time",
            "Minimum seconds to hold forced cooling after chassis mean crosses the wall.",
            float(system_control.MIN_COOLING_TIME_S),
            float(system_control.MAX_COOLING_TIME_S),
            1.0,
            15.0,
            "system_cooling_time_s",
            "s",
        )
        grp_fan.add(row_target)
        grp_fan.add(row_cool)

        self._sys_fan_curve_rows = [
            self._make_fan_curve_point_row(
                "Curve Point 1 — Start",
                "Minimum fan speed % held up to this CPU/GPU temperature.",
                "curve_t1",
                "curve_s1",
                "curve_p1",
            ),
            self._make_fan_curve_point_row(
                "Curve Point 2 — Bend",
                "Midpoint shaping the smooth monotone ramp (t1 &lt; t2 &lt; t3, s1 ≤ s2 ≤ s3).",
                "curve_t2",
                "curve_s2",
                "curve_p2",
            ),
            self._make_fan_curve_point_row(
                "Curve Point 3 — Max",
                "Above this temperature both fans jump immediately to 100%.",
                "curve_t3",
                "curve_s3",
                "curve_p3",
            ),
        ]
        for pt_row in self._sys_fan_curve_rows:
            grp_fan.add(pt_row)

        self._sys_sw_any_sensor = Adw.SwitchRow(
            title="Any-Sensor Emergency Protection",
            subtitle="Forces 100% fans if any positive SMC sensor reaches the threshold below.",
        )
        self._sys_sw_any_sensor.add_suffix(self._register_fan_live_badge("any_sensor_enabled"))
        self._sys_sw_any_sensor.connect("notify::active", self._on_fan_switch_toggled)
        grp_fan.add(self._sys_sw_any_sensor)

        adj_any = Gtk.Adjustment(value=100, lower=0, upper=100, step_increment=1, page_increment=5)
        self._sys_fan_adj_map["any_sensor_temp_c"] = adj_any
        self._sys_row_any_temp = Adw.SpinRow(
            title="Any-Sensor Threshold",
            subtitle="Hysteresis releases 5°C below this threshold.",
            adjustment=adj_any,
            digits=0,
        )
        self._sys_row_any_temp.add_suffix(self._register_fan_live_badge("any_sensor_temp_c", "°C"))
        adj_any.connect(
            "value-changed",
            lambda a: (
                None
                if self._syncing_ui
                else (
                    setattr(self._sys_edit_fan, "any_sensor_temp_c", int(round(a.get_value()))),
                    self._on_fan_config_edited(),
                )
            ),
        )
        grp_fan.add(self._sys_row_any_temp)

        fan_action_row = Adw.ActionRow(
            title="Apply fan configuration",
            subtitle="Creates /etc/t2-fancontrol/config.txt.bak if absent and restarts t2-fancontrol.service.",
        )
        fan_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        fan_btn_box.set_valign(Gtk.Align.CENTER)
        self._btn_fan_revert = Gtk.Button(label="Revert Edits")
        self._btn_fan_revert.connect("clicked", self._on_fan_revert_clicked)
        self._btn_fan_restore = Gtk.Button(label="Restore .bak")
        self._btn_fan_restore.connect("clicked", self._on_fan_restore_clicked)
        self._btn_fan_apply = Gtk.Button(label="Apply Fan Settings")
        self._btn_fan_apply.add_css_class("suggested-action")
        self._btn_fan_apply.connect("clicked", self._on_fan_apply_clicked)
        fan_btn_box.append(self._btn_fan_revert)
        fan_btn_box.append(self._btn_fan_restore)
        fan_btn_box.append(self._btn_fan_apply)
        fan_action_row.add_suffix(fan_btn_box)
        grp_fan.add(fan_action_row)

        self._sys_lbl_fan_status = Gtk.Label(xalign=0.0, wrap=True)
        self._sys_lbl_fan_status.add_css_class("telemetry-sub")
        self._sys_lbl_fan_status.set_margin_top(2)
        root.append(self._sys_lbl_fan_status)

        grp_gaming = Adw.PreferencesGroup(
            title="Gaming &amp; Built-in KaiT2en Utilities",
            description="MangoHud + t2-hud-metric overlay and GameMode integration.",
        )
        root.append(grp_gaming)

        self._row_gaming_status = Adw.ActionRow(
            title="GameMode + MangoHud HUD",
            subtitle="Checking status...",
        )
        gaming_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        gaming_box.set_valign(Gtk.Align.CENTER)
        btn_copy_gm = Gtk.Button(label="Copy Launch Cmd")
        btn_copy_gm.connect(
            "clicked", self._on_copy_command_clicked, "gamemoderun MANGOHUD=1 %command%"
        )
        self._btn_vkcube = Gtk.Button(label="Run 5s Vulkan Test")
        self._btn_vkcube.connect("clicked", self._on_run_vkcube_clicked)
        self._btn_vkcube.set_sensitive(shutil.which("vkcube") is not None)
        gaming_box.append(btn_copy_gm)
        gaming_box.append(self._btn_vkcube)
        self._row_gaming_status.add_suffix(gaming_box)
        grp_gaming.add(self._row_gaming_status)

        optional_tools = [
            (
                "/usr/local/bin/t2-hybrid-gpu-control",
                "T2 Hybrid GPU Control",
                "Open KaiT2en's utility when you want to toggle iGPU / dGPU switching.",
            ),
            (
                "/usr/local/bin/t2-power-tune",
                "T2 Power Tune",
                "Inspect PCIe ASPM, runtime PM, and deep package C-states.",
            ),
        ]
        for bin_path, title, desc in optional_tools:
            if Path(bin_path).exists():
                tool_row = Adw.ActionRow(
                    title=GLib.markup_escape_text(title, -1),
                    subtitle=GLib.markup_escape_text(desc, -1),
                )
                btn_open = Gtk.Button(label="Open")
                btn_open.set_valign(Gtk.Align.CENTER)
                btn_open.connect("clicked", self._on_launch_external_tool_clicked, bin_path, title)
                tool_row.add_suffix(btn_open)
                grp_gaming.add(tool_row)

        return scroll

    def _build_stress_tab(self) -> Gtk.ScrolledWindow:
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = Adw.Clamp(maximum_size=940)
        scroll.set_child(clamp)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        root.set_margin_top(10)
        root.set_margin_bottom(14)
        root.set_margin_start(10)
        root.set_margin_end(10)
        clamp.set_child(root)

        # Verdict & progress banner
        banner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        banner.add_css_class("stress-banner")
        root.append(banner)

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        banner.append(top_row)

        verdict_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        verdict_col.set_hexpand(True)
        top_row.append(verdict_col)

        title_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        verdict_col.append(title_line)

        self._stress_lbl_verdict = Gtk.Label(label="Stress Test Ready", xalign=0.0)
        self._stress_lbl_verdict.add_css_class("stress-verdict")
        title_line.append(self._stress_lbl_verdict)

        self._stress_pill_state = Gtk.Label(label="READY")
        self._stress_pill_state.add_css_class("status-pill")
        self._stress_pill_state.add_css_class("pill-stock")
        title_line.append(self._stress_pill_state)

        self._stress_lbl_summary = Gtk.Label(
            label="Choose GPU, dedicated CPU, or Combined verification below. CPU tests never wake a sleeping D3cold dGPU.",
            xalign=0.0,
            wrap=True,
        )
        self._stress_lbl_summary.add_css_class("telemetry-sub")
        verdict_col.append(self._stress_lbl_summary)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_box.set_valign(Gtk.Align.CENTER)
        top_row.append(btn_box)

        self._btn_stress_clear = Gtk.Button(label="Clear Log")
        self._btn_stress_clear.connect("clicked", self._on_stress_clear_log_clicked)
        btn_box.append(self._btn_stress_clear)

        self._btn_stress_stop = Gtk.Button(label="Stop")
        self._btn_stress_stop.add_css_class("destructive-action")
        self._btn_stress_stop.set_sensitive(False)
        self._btn_stress_stop.connect("clicked", self._on_stress_stop_clicked)
        btn_box.append(self._btn_stress_stop)

        self._btn_stress_start = Gtk.Button(label="Start Stress Test")
        self._btn_stress_start.add_css_class("suggested-action")
        self._btn_stress_start.connect("clicked", self._on_stress_start_clicked)
        btn_box.append(self._btn_stress_start)

        self._stress_progress = Gtk.ProgressBar(show_text=True, text="Idle (0.0 s)")
        banner.append(self._stress_progress)

        # Undervolt advisor banner inside Stress Test
        self._stress_advisor_banner = Adw.Banner(title="GPU Undervolt Advisor")
        self._stress_advisor_banner.set_button_label("Raise Voltage (+25 mV)")
        self._stress_advisor_banner.connect("button-clicked", self._on_advisor_raise_voltage_clicked)
        self._stress_advisor_banner.set_revealed(False)
        root.append(self._stress_advisor_banner)

        # Full live hardware telemetry strips (Row 1 = GPU, Row 2 = CPU + Fans/System)
        gpu_live_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        root.append(gpu_live_row)
        g1, self._st_gpu_clk, self._st_gpu_clk_sub = self._make_telemetry_tile("Stress GPU Clocks")
        g2, self._st_gpu_vdd, self._st_gpu_vdd_sub = self._make_telemetry_tile("Stress GPU VDDGFX")
        g3, self._st_gpu_pwr, self._st_gpu_pwr_sub = self._make_telemetry_tile("Stress GPU Power")
        g4, self._st_gpu_tmp, self._st_gpu_tmp_sub = self._make_telemetry_tile("Stress GPU Temp / Load")
        for tile in (g1, g2, g3, g4):
            gpu_live_row.append(tile)

        cpu_live_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        root.append(cpu_live_row)
        c1, self._st_cpu_clk, self._st_cpu_clk_sub = self._make_telemetry_tile("Stress CPU Clocks")
        c2, self._st_cpu_vdd, self._st_cpu_vdd_sub = self._make_telemetry_tile("Stress CPU Vcore")
        c3, self._st_cpu_pwr, self._st_cpu_pwr_sub = self._make_telemetry_tile("Stress CPU Power & Temp")
        c4, self._st_fans, self._st_fans_sub = self._make_telemetry_tile("Fans & System Power")
        for tile in (c1, c2, c3, c4):
            cpu_live_row.append(tile)

        # Live 60s chart
        self._stress_chart = StressChartWidget()
        chart_frame = Gtk.Frame()
        chart_frame.set_child(self._stress_chart)
        root.append(chart_frame)

        # Error / verification counters row
        err_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        root.append(err_row)
        s1, self._stress_lbl_art, self._stress_lbl_art_sub = self._make_telemetry_tile("3D Artifact Pixels")
        s2, self._stress_lbl_vram, self._stress_lbl_vram_sub = self._make_telemetry_tile("VRAM / ALU Errors")
        s3, self._stress_lbl_cpu, self._stress_lbl_cpu_sub = self._make_telemetry_tile("CPU / Kernel Errors")
        s4, self._stress_lbl_perf, self._stress_lbl_perf_sub = self._make_telemetry_tile("Throughput & Peaks")
        for tile in (s1, s2, s3, s4):
            err_row.append(tile)
        self._stress_lbl_art.set_text("0 px")
        self._stress_lbl_art_sub.set_text("Max delta: 0 • 0 frames")
        self._stress_lbl_vram.set_text("0 / 0")
        self._stress_lbl_vram_sub.set_text("GDDR6 SSBO & ALU clean")
        self._stress_lbl_cpu.set_text("0 / 0")
        self._stress_lbl_cpu_sub.set_text("0 passes • dmesg clean")
        self._stress_lbl_perf.set_text("—")
        self._stress_lbl_perf_sub.set_text("Session peaks: —")

        # Configuration group with target selector (GPU / CPU / Combined)
        grp_cfg = Adw.PreferencesGroup(
            title="Workload Selection &amp; Safety",
            description="Dedicated GPU, standalone CPU (keeps D3cold GPU asleep), or Combined thermal/power torture.",
        )
        root.append(grp_cfg)

        target_row = Adw.ActionRow(
            title="Test Target",
            subtitle="Switch cleanly between GPU artifact/VRAM tests, dedicated CPU tests, or Combined torture.",
        )
        tbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        tbox.add_css_class("linked")
        tbox.set_valign(Gtk.Align.CENTER)
        self._stress_target_btns: dict[str, Gtk.ToggleButton] = {}
        first_btn: Gtk.ToggleButton | None = None
        for cat, label in (("gpu", "GPU"), ("cpu", "CPU"), ("combined", "Combined")):
            btn = Gtk.ToggleButton(label=label)
            if first_btn is None:
                first_btn = btn
                btn.set_active(True)
            else:
                btn.set_group(first_btn)
            btn.connect("toggled", self._on_stress_target_toggled, cat)
            self._stress_target_btns[cat] = btn
            tbox.append(btn)
        target_row.add_suffix(tbox)
        grp_cfg.add(target_row)

        self._stress_sw_bench = Adw.SwitchRow(
            active=False,
            title="Benchmark Mode (Fixed Workload &amp; Score)",
            subtitle="Runs a fixed reproducible high-intensity workload, records FPS, 1% low, and SMC zone budget for preset comparison.",
        )
        self._stress_sw_bench.connect("notify::active", self._on_stress_cfg_changed)
        grp_cfg.add(self._stress_sw_bench)

        gpu_modes = stress_test.modes_for_category("gpu")
        self._stress_combo_mode = Adw.ComboRow(
            title="Verification Mode",
            subtitle=GLib.markup_escape_text(gpu_modes[0][2], -1),
            model=Gtk.StringList.new([t for _k, t, _d in gpu_modes]),
        )
        self._stress_combo_mode.set_selected(0)
        self._stress_combo_mode.connect("notify::selected", self._on_stress_cfg_changed)
        grp_cfg.add(self._stress_combo_mode)

        self._stress_combo_threads = Adw.ComboRow(
            title="CPU Worker Threads",
            subtitle="Thread count for CPU or Combined workloads (Single-Core mode always uses 1T).",
            model=Gtk.StringList.new([lbl for _n, lbl in stress_test.THREAD_OPTIONS]),
        )
        self._stress_combo_threads.set_selected(0)
        self._stress_combo_threads.set_sensitive(False)
        self._stress_combo_threads.connect("notify::selected", self._on_stress_cfg_changed)
        grp_cfg.add(self._stress_combo_threads)

        dur_labels = [label for _sec, label in stress_test.DURATION_OPTIONS]
        self._stress_combo_duration = Adw.ComboRow(
            title="Duration",
            subtitle="Choose fixed verification window or Continuous until you click Stop.",
            model=Gtk.StringList.new(dur_labels),
        )
        self._stress_combo_duration.set_selected(1)
        self._stress_combo_duration.connect("notify::selected", self._on_stress_cfg_changed)
        grp_cfg.add(self._stress_combo_duration)

        self._stress_intensity_keys = list(stress_test.INTENSITY_LEVELS.keys())
        self._stress_combo_intensity = Adw.ComboRow(
            title="Workload Intensity",
            subtitle="Controls shader resolution/iterations, ALU rounds, RAM buffer size, and CPU matrix dim.",
            model=Gtk.StringList.new(["Medium", "High", "Extreme"]),
        )
        self._stress_combo_intensity.set_selected(1)
        self._stress_combo_intensity.connect("notify::selected", self._on_stress_cfg_changed)
        grp_cfg.add(self._stress_combo_intensity)

        vram_labels = [f"{mb} MB" for mb in stress_test.VRAM_SIZES_MB]
        self._stress_combo_vram = Adw.ComboRow(
            title="GDDR6 VRAM Test Buffer",
            subtitle="Amount of Radeon Pro 5300M VRAM filled &amp; verified per pass (VRAM / Full / Combined).",
            model=Gtk.StringList.new(vram_labels),
        )
        self._stress_combo_vram.set_selected(1)
        self._stress_combo_vram.connect("notify::selected", self._on_stress_cfg_changed)
        grp_cfg.add(self._stress_combo_vram)

        self._stress_sw_thermal = Adw.SwitchRow(
            active=True,
            title="Thermal Emergency Auto-Stop",
            subtitle="Automatically abort if GPU Edge ≥ 92 °C, Hotspot ≥ 102 °C, or CPU Pkg ≥ 99 °C.",
        )
        self._stress_sw_thermal.connect("notify::active", self._on_stress_cfg_changed)
        grp_cfg.add(self._stress_sw_thermal)

        # Recent run comparison table (last 10 runs)
        grp_hist = Adw.PreferencesGroup(
            title="Recent Run Comparison (Last 10 Runs)",
            description="Saved across runs so you can compare Stock vs Balanced vs Custom undervolt results.",
        )
        btn_clear_hist = Gtk.Button(label="Clear History")
        btn_clear_hist.connect("clicked", self._on_stress_clear_history_clicked)
        grp_hist.set_header_suffix(btn_clear_hist)
        root.append(grp_hist)

        self._stress_hist_grid = Gtk.Grid(column_spacing=12, row_spacing=4)
        self._stress_hist_grid.set_margin_top(6)
        self._stress_hist_grid.set_margin_bottom(6)
        self._stress_hist_grid.set_margin_start(10)
        self._stress_hist_grid.set_margin_end(10)
        hist_frame = Gtk.Frame()
        hist_frame.set_child(self._stress_hist_grid)
        grp_hist.add(hist_frame)

        root.append(gui_tuning.build_compare_group(self))

        # Live event log
        grp_log = Adw.PreferencesGroup(
            title="Verification &amp; Kernel Event Log",
            description="Monitors golden-frame diffs, VRAM/ALU bit errors, CPU verify mismatches, UV advisor, and dmesg faults.",
        )
        root.append(grp_log)

        log_scroll = Gtk.ScrolledWindow()
        log_scroll.set_min_content_height(155)
        log_scroll.set_vexpand(True)
        log_scroll.set_has_frame(True)
        grp_log.add(log_scroll)

        self._stress_log_view = Gtk.TextView(
            editable=False,
            cursor_visible=False,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
        )
        self._stress_log_view.add_css_class("stress-log")
        self._stress_log_view.set_margin_top(6)
        self._stress_log_view.set_margin_bottom(6)
        self._stress_log_view.set_margin_start(8)
        self._stress_log_view.set_margin_end(8)
        self._stress_log_buf = self._stress_log_view.get_buffer()
        log_scroll.set_child(self._stress_log_view)

        return scroll

    def _build_bottom_bar(self) -> Gtk.Box:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        bar.set_margin_top(6)
        bar.set_margin_bottom(6)
        bar.set_margin_start(12)
        bar.set_margin_end(12)

        self._sw_safe_test = Gtk.Switch(active=True)
        self._sw_safe_test.set_valign(Gtk.Align.CENTER)
        lbl_safe = Gtk.Label(label="Safe Test (15s auto-revert)")
        lbl_safe.set_tooltip_text(
            "If you do not click 'Confirm' within 15 seconds (e.g. if the screen freezes), the driver automatically reverts to the previous table."
        )

        self._sw_sync_cap = Gtk.Switch(active=True)
        self._sw_sync_cap.set_valign(Gtk.Align.CENTER)
        lbl_cap = Gtk.Label(label="Sync power1_cap")

        self._lbl_bottom_status = Gtk.Label(label="Ready (GPU untouched)", xalign=1.0)
        self._lbl_bottom_status.set_hexpand(True)
        self._lbl_bottom_status.set_ellipsize(Pango.EllipsizeMode.MIDDLE)

        bar.append(self._sw_safe_test)
        bar.append(lbl_safe)
        bar.append(self._sw_sync_cap)
        bar.append(lbl_cap)
        bar.append(self._lbl_bottom_status)
        return bar

    # ---- GPU Sync, Presets & Boot Persist Status ----

    def _sync_widgets_from_config(self, cfg: pptable.TuningConfig) -> None:
        self._syncing_ui = True
        try:
            for attr, adj in self._adj_map.items():
                adj.set_value(float(getattr(cfg, attr)))
            self._combo_vmode.set_selected(int(cfg.voltage_mode))
            self._sw_override_avfs.set_active(bool(cfg.override_avfs_gb))
            if cfg.override_avfs_gb:
                self._exp_avfs.set_expanded(True)  # never hide an active experimental override
            self._sw_od_caps.set_active(bool(cfg.unlock_overdrive_caps))
        finally:
            self._syncing_ui = False
        self._on_config_edited()

    def _on_vmode_changed(self, combo: Adw.ComboRow, _pspec: object) -> None:
        if self._syncing_ui:
            return
        self._edit_cfg.voltage_mode = int(combo.get_selected())
        self._on_config_edited()

    def _on_override_avfs_toggled(self, sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._syncing_ui:
            return
        self._edit_cfg.override_avfs_gb = bool(sw.get_active())
        self._on_config_edited()

    def _on_od_caps_toggled(self, sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._syncing_ui:
            return
        self._edit_cfg.unlock_overdrive_caps = bool(sw.get_active())
        self._on_config_edited()

    def _on_reset_ss_curve_clicked(self, _btn: Gtk.Button) -> None:
        self._edit_cfg.ss_curve_a = pptable.STOCK_SS_A
        self._edit_cfg.ss_curve_b = pptable.STOCK_SS_B
        self._edit_cfg.ss_curve_c = pptable.STOCK_SS_C
        self._sync_widgets_from_config(self._edit_cfg)

    def _on_revert_editor_clicked(self, _btn: Gtk.Button) -> None:
        self._edit_cfg = replace(self._live_cfg)
        self._sync_widgets_from_config(self._edit_cfg)
        self._show_toast("Editor reverted to active GPU settings.")

    def _on_reset_peaks_clicked(self, _btn: Gtk.Button) -> None:
        self._peak_vdd_min = None
        self._peak_vdd_max = None
        self._peak_gfx_max = None
        self._peak_pwr_max = None
        self._peak_edge_max = None
        self._peak_hot_max = None
        self._vf_trail.clear()
        self._live_advisor.reset()
        self._poll_telemetry()
        self._show_toast("Session peaks and V/F trail cleared.")

    def _on_copy_command_clicked(self, _btn: Gtk.Button, cmd_text: str) -> None:
        display = Gdk.Display.get_default()
        if display is not None:
            display.get_clipboard().set(cmd_text)
            self._show_toast("Command copied to clipboard.")
        else:
            self._show_toast("Clipboard is unavailable.")

    def _on_stress_reminder_clicked(self, _banner: Adw.Banner) -> None:
        self._stress_reminder_banner.set_revealed(False)
        self._select_section("stress")

    def _prompt_stress_test_after_gpu_apply(
        self,
        toast_text: str,
        notify_title: str = "Run GPU Stress Test",
        notify_body: str | None = None,
    ) -> None:
        self._stress_reminder_banner.set_revealed(True)
        toast = Adw.Toast(
            title=f"{toast_text} — run Stress Test to verify stability."
        )
        toast.set_button_label("Stress Test")
        toast.connect("button-clicked", lambda _t: self._on_stress_reminder_clicked(self._stress_reminder_banner))
        self._toast_overlay.add_toast(toast)
        msg_body = notify_body or toast_text
        self._notify(
            notify_title,
            f"{msg_body} Run the Stress Test tab (3D Artifact Scan, VRAM/ALU, Combined) to catch artifacts or errors.",
        )

    def _on_master_mode_clicked(self, _btn: Gtk.Button, mkey: str) -> None:
        self.apply_master_preset(mkey)

    # ---- Master presets applied from the GUI / tray ----

    def current_master_key(self) -> str | None:
        gpu_key, _ = pptable.identify_gpu_preset(self._live_cfg)
        cpu_key, _ = cpu_control.identify_cpu_preset(self._cpu_live_cfg)
        fan_key, _ = system_control.identify_fan_preset(self._sys_live_fan)
        return preset_apply.identify_master_mode(gpu_key, cpu_key, fan_key)

    def _publish_master_state(self, busy_target: str | None = None) -> None:
        active_key = self.current_master_key()
        for key, btn in self._master_mode_btns.items():
            if active_key == key and busy_target is None:
                btn.add_css_class("suggested-action")
            else:
                btn.remove_css_class("suggested-action")
            btn.set_sensitive(busy_target is None)

        app = self.get_application()
        if isinstance(app, UndervoltApp):
            if busy_target is not None:
                app.set_current_preset_state(f"busy:{busy_target}")
            else:
                app.set_current_preset_state(active_key or "custom")

    def _refresh_master_state(self) -> bool:
        if "preset" not in self._helper_tasks:
            try:
                self._cpu_live_cfg = cpu_control.read_live_cpu_config(self._cpu_reader)
                self._sys_live_fan = system_control.read_live_fan_config()
            except Exception:
                pass
            self._publish_master_state()
        return True

    def apply_master_preset(self, mkey: str) -> None:
        """Apply GPU + CPU + fans of a master preset in one privileged run."""
        if mkey not in _MASTER_MODES:
            return
        mtitle = _MASTER_MODES[mkey][0]
        if "preset" in self._helper_tasks:
            self._notify("Preset switch in progress", "Wait for the current switch to finish.")
            return
        reason = self._busy_for_background()
        if reason is None:
            for slot, what in (("cpu", "a CPU apply"), ("fan", "a fan apply")):
                if slot in self._helper_tasks:
                    reason = f"{what} is running"
                    break
        if reason is not None:
            self._show_toast(f"Preset not switched: {reason}.")
            self._notify(f"{mtitle} not applied", f"Finish first: {reason}.")
            self._publish_master_state()
            return

        pkg_dir = Path(preset_apply.__file__).resolve().parent
        status = preset_install.install_status(pkg_dir)
        if status == "missing":
            stock = (
                pptable.GPU_BOOT_STOCK_PATH
                if pptable.GPU_BOOT_STOCK_PATH.exists()
                else pptable.get_stock_bin_path()
            )
            cmd = ["pkexec", sys.executable, str(pkg_dir / "preset_apply.py"), mkey, "--stock-bin", str(stock)]
        else:
            cmd = ["pkexec", str(preset_install.WRAPPER_PATH), mkey]

        def _on_done(rc: int, stderr_txt: str) -> None:
            summary: dict[str, object] = {}
            for line in self._helper_stdout.pop("preset", "").splitlines():
                if line.startswith("APPLIED_PRESET "):
                    try:
                        summary = json.loads(line[len("APPLIED_PRESET "):])
                    except ValueError:
                        summary = {}
            try:
                self._cpu_live_cfg = cpu_control.read_live_cpu_config()
                self._sys_live_fan = system_control.read_live_fan_config()
            except Exception:
                pass  # keep the last known values; the 5 s refresh retries
            gpu = str(summary.get("gpu", "unknown"))
            if summary.get("gpu") == "applied":
                live_raw = sensors.read_live_pp_table_bytes()
                if live_raw is not None:
                    try:
                        self._live_cfg = pptable.parse_pp_table(live_raw)
                        self._last_live_sha = pptable.sha256_hex(live_raw)
                    except ValueError:
                        pass
                else:
                    gpu_key = _MASTER_MODES[mkey][2]
                    self._live_cfg = replace(pptable.PRESETS[gpu_key].config)
            if rc == 0:
                self._cpu_edit_cfg = replace(self._cpu_live_cfg)
                self._sync_cpu_widgets_from_config(self._cpu_edit_cfg)
                self._sys_edit_fan = replace(self._sys_live_fan)
                self._sync_fan_widgets_from_config(self._sys_edit_fan)
                if gpu in ("applied", "unchanged"):
                    self._edit_cfg = replace(self._live_cfg)
                    self._sync_widgets_from_config(self._edit_cfg)
            self._refresh_live_indicators()
            self._on_cpu_config_edited()
            self._on_fan_config_edited()
            self._publish_master_state()

            if rc in (126, 127):
                self._show_toast("pkexec authentication canceled.")
                return
            if rc == 0 and gpu in ("applied", "unchanged"):
                body = "GPU, CPU and fans switched."
            elif rc == 0:
                body = f"CPU and fans switched. GPU kept: {summary.get('gpu_reason', gpu)}."
            else:
                parts = [f"{k}: {v}" for k, v in summary.items() if isinstance(v, str) and v.startswith("error")]
                body = "; ".join(parts) or (stderr_txt.splitlines()[-1] if stderr_txt else f"Exit code {rc}")
            if status == "outdated":
                body += " (Installed switcher is outdated: update it in Fans & System.)"
            title = f"{mtitle} applied" if rc == 0 else f"{mtitle} failed"
            if rc == 0 and gpu == "applied":
                self._prompt_stress_test_after_gpu_apply(f"{title}: {body}", title, body)
            else:
                self._show_toast(f"{title}: {body}")
                self._notify(title, body)

        self._launch_pkexec_helper(
            slot="preset",
            helper_file=pkg_dir / "preset_apply.py",
            args=[],
            on_start=lambda: self._publish_master_state(busy_target=mkey),
            on_done=_on_done,
            cmd=cmd,
        )

    def _refresh_tray_switch_row(self) -> None:
        status = preset_install.install_status(Path(preset_apply.__file__).resolve().parent)
        texts = {
            "current": "Installed: the tray switches presets without a password.",
            "outdated": "Installed copy is older than this app: press Update.",
            "missing": "Not installed: the tray asks for your password on every switch.",
        }
        self._row_tray_switch.set_subtitle(texts[status])
        self._btn_tray_install.set_label("Install" if status == "missing" else "Update")
        self._btn_tray_install.set_sensitive("preset-install" not in self._helper_tasks)
        self._btn_tray_remove.set_sensitive(status != "missing" and "preset-install" not in self._helper_tasks)

    def _on_autostart_toggled(self, row: Adw.SwitchRow, _pspec: object) -> None:
        try:
            if row.get_active():
                autostart.enable()
                self._show_toast("The control center will start in the tray at login.")
            else:
                autostart.disable()
                self._show_toast("Login autostart removed.")
        except OSError as exc:
            self._show_toast(f"Autostart error: {exc}")

    def _on_tray_switch_clicked(self, _btn: Gtk.Button, install: bool) -> None:
        pkg_dir = Path(preset_install.__file__).resolve().parent
        args = ["--install", "--source", str(pkg_dir)] if install else ["--uninstall"]

        def _on_done(rc: int, stderr_txt: str) -> None:
            self._helper_stdout.pop("preset-install", None)
            if rc == 0:
                self._show_toast("Passwordless preset switching installed." if install else "Passwordless preset switching removed.")
            elif rc in (126, 127):
                self._show_toast("pkexec authentication canceled.")
            else:
                self._show_toast(f"Tray switcher error: {stderr_txt.splitlines()[-1] if stderr_txt else rc}")
            self._refresh_tray_switch_row()

        self._launch_pkexec_helper(
            slot="preset-install",
            helper_file=pkg_dir / "preset_install.py",
            args=args,
            on_start=self._refresh_tray_switch_row,
            on_done=_on_done,
        )

    def _on_wake_read_gpu_clicked(self, _btn: Gtk.Button) -> None:
        if self._stress_runner is not None and self._stress_runner.snap.state == "RUNNING":
            self._show_toast("dGPU is already awake for active stress test.")
            return
        with sensors.open_gpu_wake_handle() as rnode:
            if rnode is None:
                self._show_toast("Could not locate Radeon Pro 5300M DRM render node.")
                return
            tel = sensors.read_telemetry(stock_sha256=self._stock_sha)
            if tel.live_pp_bytes is not None:
                try:
                    pptable.ensure_user_stock_backup(tel.live_pp_bytes)
                    self._live_cfg = pptable.parse_pp_table(tel.live_pp_bytes)
                    self._last_live_sha = tel.live_pp_sha256
                    self._on_config_edited()
                    self._show_toast(
                        "Read live dGPU PowerPlay table (dGPU will auto-sleep in D3cold when idle)."
                    )
                except Exception as exc:
                    self._show_toast(f"Failed to parse live pp_table: {exc}")
            else:
                self._show_toast("dGPU did not expose pp_table during wake.")
        self._poll_telemetry()

    def _refresh_boot_persist_status(self) -> None:
        st = pptable.read_gpu_boot_persist_status()
        self._boot_persist_status = st
        enabled = bool(st.get("enabled"))
        preset_txt = str(st.get("preset") or "Custom UV")

        self._boot_persist_pill.remove_css_class("live-badge-same")
        self._boot_persist_pill.remove_css_class("live-badge-active")
        if enabled:
            self._boot_persist_pill.set_text(f"Boot Persist: {preset_txt}")
            self._boot_persist_pill.add_css_class("live-badge-active")
            self._row_boot_persist.set_subtitle(
                GLib.markup_escape_text(
                    f"Enabled via mbp16-gpu-uv.service (/etc/mbp16-gpu-uv.bin • {preset_txt})", -1
                )
            )
            self._btn_clear_boot_persist.set_sensitive(self._apply_proc is None)
        else:
            self._boot_persist_pill.set_text("Session RAM Only")
            self._boot_persist_pill.add_css_class("live-badge-same")
            self._row_boot_persist.set_subtitle(
                "Disabled — GPU pp_table changes apply for current session only and reset on reboot."
            )
            self._btn_clear_boot_persist.set_sensitive(bool(st.get("bin_exists")) and self._apply_proc is None)

        if "profiles" in self._nav_subtitles:
            self._nav_subtitles["profiles"].set_text(
                f"Boot: {preset_txt}" if enabled else "Session RAM only"
            )

    @staticmethod
    def _set_preset_badge(badge: Gtk.Label, is_live: bool, is_edit: bool) -> None:
        badge.remove_css_class("live-badge-active")
        badge.remove_css_class("live-badge-loaded")
        badge.remove_css_class("live-badge-same")
        if is_live and is_edit:
            badge.set_text("Active & Loaded")
            badge.add_css_class("live-badge-active")
            badge.set_visible(True)
        elif is_live:
            badge.set_text("Active on HW")
            badge.add_css_class("live-badge-active")
            badge.set_visible(True)
        elif is_edit:
            badge.set_text("In Editor")
            badge.add_css_class("live-badge-loaded")
            badge.set_visible(True)
        else:
            badge.set_visible(False)

    def _refresh_live_indicators(self) -> None:
        lc = self._live_cfg
        live_key, live_label = pptable.identify_gpu_preset(lc)
        edit_key, edit_label = pptable.identify_gpu_preset(self._edit_cfg)
        n_diff = len(pptable.diff_configs(lc, self._edit_cfg))

        mode_names = {0: "AVFS", 1: "min", 2: "SS"}
        m_name = mode_names.get(lc.voltage_mode, "?")

        if self._gpu_sleeping:
            if self._last_live_sha is None:
                live_disp = "Unverified (Defaults)"
            else:
                live_disp = live_label
            summary_txt = (
                f"dGPU Sleeping (D3cold) • GPU: {live_disp} • "
                f"Editor: {edit_label}" + (f" ({n_diff} edits)" if n_diff else " (synced)")
            )
            self._nav_subtitles["uv"].set_text(f"Sleep • {live_disp}")
        else:
            summary_txt = (
                f"On GPU: {live_label} (MaxGFX {lc.max_voltage_gfx_mv:.0f}mV, "
                f"{lc.static_voltage_offset_gfx_mv:+.0f}mV, {lc.power_limit_w}W) • "
                f"Editor: {edit_label}" + (f" ({n_diff} edits)" if n_diff else "")
            )
            self._nav_subtitles["uv"].set_text(live_label)

        self._lbl_live_summary.set_text(summary_txt)
        if "avfs" in self._nav_subtitles:
            self._nav_subtitles["avfs"].set_text(f"Mode {lc.voltage_mode} ({m_name})")

        # Quick row subtitle + highlight buttons
        self._uv_quick_preset_row.set_subtitle(
            GLib.markup_escape_text(
                f"On GPU: {live_label}  •  Editor: {edit_label}", -1
            )
        )
        for key, btn in self._quick_preset_btns.items():
            btn.remove_css_class("suggested-action")
            if edit_key == key:
                btn.add_css_class("suggested-action")
        for key, badge in self._prof_preset_badges.items():
            self._set_preset_badge(badge, live_key == key, edit_key == key)

        for attr, (badge, unit) in self._live_badges.items():
            live_str = pptable.format_config_value(lc, attr)
            suffix = f" {unit}" if unit else ""
            badge.set_text(f"On GPU: {live_str}{suffix}")

            v_live = getattr(lc, attr)
            v_edit = getattr(self._edit_cfg, attr)
            if isinstance(v_live, float) or isinstance(v_edit, float):
                changed = abs(float(v_live) - float(v_edit)) > 1e-5
            else:
                changed = v_live != v_edit

            badge.remove_css_class("live-badge-same")
            badge.remove_css_class("live-badge-diff")
            badge.add_css_class("live-badge-diff" if changed else "live-badge-same")

    def _refresh_uv_advisor_banners(self) -> None:
        # Check live stress/load advice first; fall back to static V/F curve warning
        live_adv = self._live_advisor.evaluate(
            self._live_cfg,
            self._latest_gpu_tel,
            hardware_errors=0,
        )
        stress_adv = (
            self._stress_runner.snap.uv_advice
            if self._stress_runner is not None
            else None
        )
        static_adv = uv_advisor.check_static_config_warning(self._edit_cfg)

        chosen = (
            stress_adv
            if stress_adv is not None and stress_adv.recommend_raise_mv > 0
            else (
                live_adv
                if live_adv.reason_code != "ok"
                else static_adv
            )
        )

        if chosen is not None and chosen.reason_code != "ok":
            self._advisor_suggested_cfg = chosen.suggested_cfg
            self._uv_advisor_banner.set_title(f"{chosen.title}: {chosen.detail}")
            self._uv_advisor_banner.set_button_label(
                "Raise Voltage (+25 mV)" if chosen.recommend_raise_mv > 0 else ""
            )
            self._uv_advisor_banner.set_revealed(True)

            if stress_adv is not None and stress_adv.reason_code != "ok":
                self._stress_advisor_banner.set_title(f"{stress_adv.title}: {stress_adv.detail}")
                self._stress_advisor_banner.set_button_label(
                    "Raise Voltage (+25 mV)" if stress_adv.recommend_raise_mv > 0 else ""
                )
                self._stress_advisor_banner.set_revealed(True)
            else:
                self._stress_advisor_banner.set_revealed(False)
        else:
            self._advisor_suggested_cfg = None
            self._uv_advisor_banner.set_revealed(False)
            if stress_adv is None or stress_adv.reason_code == "ok":
                self._stress_advisor_banner.set_revealed(False)

    def _on_advisor_raise_voltage_clicked(self, _banner: Adw.Banner) -> None:
        base_cfg = self._edit_cfg
        new_cfg, summary = uv_advisor.suggest_voltage_increase(base_cfg, step_mv=25.0)
        self._edit_cfg = new_cfg
        self._sync_widgets_from_config(self._edit_cfg)
        self._select_section("uv")
        self._show_toast(
            f"Raised GPU voltage ({summary}) in editor — click Apply (Session) to test."
        )

    def _on_config_edited(self) -> None:
        avfs_on = bool(self._edit_cfg.override_avfs_gb)
        self._row_avfs_a.set_sensitive(avfs_on)
        self._row_avfs_b.set_sensitive(avfs_on)
        self._row_avfs_c.set_sensitive(avfs_on)

        empty_avfs = (
            avfs_on
            and abs(self._edit_cfg.avfs_gb_a) < 1e-7
            and abs(self._edit_cfg.avfs_gb_b) < 1e-7
            and abs(self._edit_cfg.avfs_gb_c) < 1e-7
        )
        self._banner_empty_avfs.set_revealed(empty_avfs)

        errors = pptable.validate_config(self._edit_cfg)
        pending_live = pptable.diff_configs(self._live_cfg, self._edit_cfg)

        can_apply = len(errors) == 0 and self._apply_proc is None
        self._btn_apply.set_sensitive(can_apply)
        self._btn_apply_perm.set_sensitive(can_apply)
        self._btn_revert_editor.set_sensitive(bool(pending_live) and self._apply_proc is None)

        if errors:
            self._lbl_bottom_status.set_text(f"Validation error: {errors[0]}")
        elif empty_avfs:
            self._lbl_bottom_status.set_text(
                "Warning: OverrideAvfsGb enabled with zero coefficients"
            )
        elif pending_live:
            self._lbl_bottom_status.set_text(
                f"Editor has unapplied changes ({len(pending_live)})"
            )
        else:
            self._lbl_bottom_status.set_text("Editor matches active GPU table")

        self._refresh_live_indicators()
        self._refresh_uv_advisor_banners()
        self._refresh_diff_views()
        self._vf_graph.update_state(
            self._live_cfg,
            self._edit_cfg,
            self._last_gfx_mhz,
            self._last_vdd_mv,
            list(self._vf_trail),
        )

    def _refresh_diff_views(self) -> None:
        diffs_stock = pptable.diff_configs(self._stock_cfg, self._edit_cfg)
        diffs_live = pptable.diff_configs(self._live_cfg, self._edit_cfg)
        lines: list[str] = ["[Editor vs Apple STOCK]"]
        if not diffs_stock:
            lines.append("  • No differences (factory stock)")
        else:
            for label, v_base, v_new in diffs_stock:
                lines.append(f"  • {label}: {v_base}  →  {v_new}")

        lines.append("")
        lines.append("[Editor vs ACTIVE GPU Table]")
        if not diffs_live:
            lines.append("  • Matches active GPU configuration")
        else:
            for label, v_base, v_new in diffs_live:
                lines.append(f"  • {label}: {v_base}  →  {v_new}")

        self._lbl_diff_stock.set_text("\n".join(lines))

        while True:
            child = self._full_table_grid.get_first_child()
            if child is None:
                break
            self._full_table_grid.remove(child)

        headers = ("Parameter", "Stock", "On GPU", "Editor")
        for col_idx, h_text in enumerate(headers):
            lbl = Gtk.Label(label=h_text, xalign=0.0 if col_idx == 0 else 1.0)
            lbl.add_css_class("table-header")
            if col_idx == 0:
                lbl.set_hexpand(True)
            self._full_table_grid.attach(lbl, col_idx, 0, 1, 1)

        rows = pptable.full_config_rows(self._stock_cfg, self._live_cfg, self._edit_cfg)
        for row_idx, (label, s_stock, s_live, s_edit, differs) in enumerate(rows, start=1):
            l_name = Gtk.Label(label=label, xalign=0.0)
            l_name.set_hexpand(True)
            l_name.add_css_class("table-cell")

            l_stock = Gtk.Label(label=s_stock, xalign=1.0)
            l_stock.add_css_class("table-cell")

            l_live = Gtk.Label(label=s_live, xalign=1.0)
            l_live.add_css_class("table-cell")

            l_edit = Gtk.Label(label=s_edit, xalign=1.0)
            l_edit.add_css_class("table-cell-changed" if differs else "table-cell")

            self._full_table_grid.attach(l_name, 0, row_idx, 1, 1)
            self._full_table_grid.attach(l_stock, 1, row_idx, 1, 1)
            self._full_table_grid.attach(l_live, 2, row_idx, 1, 1)
            self._full_table_grid.attach(l_edit, 3, row_idx, 1, 1)

    def _refresh_profiles_list(self) -> None:
        while True:
            child = self._profiles_list.get_first_child()
            if child is None:
                break
            self._profiles_list.remove(child)

        profiles = pptable.list_profiles()
        self._user_profile_paths = [p for _n, p in profiles]

        self._syncing_ui = True
        try:
            drop_items = ["User Profiles..."] + [n for n, _p in profiles]
            self._uv_user_prof_drop.set_model(Gtk.StringList.new(drop_items))
            self._uv_user_prof_drop.set_selected(0)
            self._uv_user_prof_drop.set_sensitive(len(profiles) > 0)
        finally:
            self._syncing_ui = False

        if not profiles:
            row = Adw.ActionRow(
                title="No saved profiles yet",
                subtitle="Enter a name above and click 'Save'.",
            )
            self._profiles_list.append(row)
            return

        for name, path in profiles:
            row = Adw.ActionRow(
                title=GLib.markup_escape_text(name, -1),
                subtitle=GLib.markup_escape_text(str(path), -1),
            )
            btn_load = Gtk.Button(label="Load")
            btn_load.set_valign(Gtk.Align.CENTER)
            btn_load.connect("clicked", self._on_load_user_profile_clicked, path)

            btn_del = Gtk.Button(icon_name="user-trash-symbolic")
            btn_del.set_valign(Gtk.Align.CENTER)
            btn_del.add_css_class("destructive-action")
            btn_del.connect("clicked", self._on_delete_profile_clicked, path)

            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            box.append(btn_load)
            box.append(btn_del)
            row.add_suffix(box)
            self._profiles_list.append(row)

    def _on_uv_user_profile_selected(self, drop: Gtk.DropDown, _pspec: object) -> None:
        if self._syncing_ui:
            return
        idx = int(drop.get_selected())
        if idx <= 0 or idx > len(self._user_profile_paths):
            return
        path = self._user_profile_paths[idx - 1]
        self._on_load_user_profile_clicked(None, path)

    def _show_toast(self, text: str) -> None:
        self._toast_overlay.add_toast(Adw.Toast(title=text))

    def _on_load_preset_clicked(self, _btn: Gtk.Button, key: str) -> None:
        preset = pptable.PRESETS[key]
        self._edit_cfg = replace(preset.config)
        self._sync_widgets_from_config(self._edit_cfg)
        self._show_toast(f"Preset '{preset.title}' loaded into editor (not applied yet)")

    def _on_save_profile_clicked(self, _btn: Gtk.Button) -> None:
        name = self._entry_prof_name.get_text().strip()
        try:
            saved_path = pptable.save_profile_json(name, self._edit_cfg)
            self._entry_prof_name.set_text("")
            self._refresh_profiles_list()
            self._refresh_live_indicators()
            self._show_toast(f"Profile saved: {saved_path.name}")
        except Exception as exc:
            self._show_toast(f"Save error: {exc}")

    def _on_load_user_profile_clicked(self, _btn: Gtk.Button | None, path: Path) -> None:
        try:
            name, cfg = pptable.load_profile_json(path)
            self._edit_cfg = cfg
            self._sync_widgets_from_config(self._edit_cfg)
            self._show_toast(f"Profile '{name}' loaded into editor")
        except Exception as exc:
            self._show_toast(f"Load error: {exc}")

    def _on_delete_profile_clicked(self, _btn: Gtk.Button, path: Path) -> None:
        pptable.delete_profile(path)
        self._refresh_profiles_list()
        self._refresh_live_indicators()
        self._show_toast(f"Deleted profile {path.name}")

    def _on_export_bin_clicked(self, _btn: Gtk.Button) -> None:
        if self._stock_bytes is None:
            self._show_toast("Stock pp_table backup missing; cannot build binary.")
            return
        errors = pptable.validate_config(self._edit_cfg)
        if errors:
            self._show_toast(errors[0])
            return

        dialog = Gtk.FileDialog(title="Save pp_table (.bin) — Dry-Run")
        dialog.set_initial_name("pp_table_custom.bin")
        dialog.save(self, None, self._on_export_dialog_finish)

    def _on_export_dialog_finish(self, dialog: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
        try:
            gfile = dialog.save_finish(res)
        except Exception:
            return
        if gfile is None or self._stock_bytes is None:
            return
        raw_path = gfile.get_path()
        if not raw_path:
            return
        out_path = Path(raw_path)
        try:
            out_bytes = pptable.apply_config_to_bytes(self._stock_bytes, self._edit_cfg)
            pptable.validate_binary_against_stock(self._stock_bytes, out_bytes)
            out_path.write_bytes(out_bytes)
            self._show_toast(f"Saved ({len(out_bytes)} bytes): {out_path.name}")
        except Exception as exc:
            self._show_toast(f"Export error: {exc}")

    # ---- 500 ms Telemetry Polling ----

    def _poll_telemetry(self) -> bool:
        cpu_tel = self._cpu_reader.read()
        sys_tel = self._sys_reader.read()
        self._update_cpu_telemetry(cpu_tel)
        self._update_system_telemetry(sys_tel)

        tel = sensors.read_telemetry(stock_sha256=self._stock_sha)
        self._latest_gpu_tel = tel
        if tel.error:
            self._gpu_sleeping = False
            self._lbl_vdd.set_text("No GPU")
            self._lbl_vdd_sub.set_text("—")
            self._status_pill.set_text("GPU Not Found")
            self._status_pill.remove_css_class("pill-stock")
            self._status_pill.remove_css_class("pill-modified")
            self._status_pill.remove_css_class("pill-sleep")
            self._status_pill.add_css_class("pill-error")
            self._btn_wake_read_gpu.set_sensitive(False)
            self._refresh_uv_advisor_banners()
            self._poll_stress_runner(tel, cpu_tel, sys_tel)
            return True

        if tel.is_sleeping:
            self._gpu_sleeping = True
            self._last_vdd_mv = None
            self._last_gfx_mhz = None

            self._lbl_vdd.set_text("Sleeping")
            v_min_s = f"{self._peak_vdd_min:.0f}" if self._peak_vdd_min is not None else "—"
            v_max_s = f"{self._peak_vdd_max:.0f}" if self._peak_vdd_max is not None else "—"
            self._lbl_vdd_sub.set_text(f"Min/Max: {v_min_s} / {v_max_s} mV")

            self._lbl_clks.set_text("D3cold")
            gfx_p = f"{self._peak_gfx_max}" if self._peak_gfx_max is not None else "—"
            self._lbl_clks_sub.set_text(f"Peak: {gfx_p} MHz • Idle Sleep")

            self._lbl_pwr.set_text("D3cold (0 W)")
            pwr_p = f"{self._peak_pwr_max:.1f}" if self._peak_pwr_max is not None else "—"
            self._lbl_pwr_sub.set_text(f"Peak: {pwr_p} W • VRAM: —")

            self._lbl_temp.set_text("Sleeping")
            pe_s = f"{self._peak_edge_max:.0f}" if self._peak_edge_max is not None else "—"
            ph_s = f"{self._peak_hot_max:.0f}" if self._peak_hot_max is not None else "—"
            self._lbl_temp_sub.set_text(f"Peak: {pe_s} / {ph_s} °C")

            od_txt = "OD On" if tel.overdrive_unlocked else "OD Locked"
            _gk, g_label = pptable.identify_gpu_preset(self._live_cfg)
            if self._last_live_sha is None:
                pp_txt = "Unverified"
                pill_lbl = "dGPU: Sleeping (D3cold)"
            else:
                pp_txt = g_label
                pill_lbl = f"dGPU: Sleeping ({g_label})"

            self._lbl_od.set_text(f"{od_txt} • {pp_txt}")
            self._lbl_od_sub.set_text("Runtime PM: suspended (D3cold)")

            self._status_pill.remove_css_class("pill-stock")
            self._status_pill.remove_css_class("pill-modified")
            self._status_pill.remove_css_class("pill-error")
            self._status_pill.add_css_class("pill-sleep")
            self._status_pill.set_text(pill_lbl)

            self._btn_wake_read_gpu.set_sensitive(self._apply_proc is None)
            self._refresh_live_indicators()
            self._refresh_uv_advisor_banners()
            self._vf_graph.update_state(
                self._live_cfg,
                self._edit_cfg,
                None,
                None,
                list(self._vf_trail),
            )
            self._poll_stress_runner(tel, cpu_tel, sys_tel)
            return True

        was_sleeping = self._gpu_sleeping
        self._gpu_sleeping = False

        if (
            tel.live_pp_sha256 is not None
            and tel.live_pp_sha256 != self._last_live_sha
            and tel.live_pp_bytes is not None
        ):
            try:
                if not apply_helper.OVERRIDE_MARKER_PATH.exists():
                    pptable.ensure_user_stock_backup(tel.live_pp_bytes)
                self._live_cfg = pptable.parse_pp_table(tel.live_pp_bytes)
                self._last_live_sha = tel.live_pp_sha256
                self._on_config_edited()
            except Exception:
                pass
        elif was_sleeping:
            self._refresh_live_indicators()

        self._btn_wake_read_gpu.set_sensitive(self._apply_proc is None)

        self._last_vdd_mv = tel.vddgfx_mv
        self._last_gfx_mhz = tel.gfx_mhz

        gfx_gated = gfx_is_power_gated(tel.vddgfx_mv, tel.gfx_mhz)
        if not gfx_gated and tel.vddgfx_mv is not None:
            if self._peak_vdd_min is None or tel.vddgfx_mv < self._peak_vdd_min:
                self._peak_vdd_min = tel.vddgfx_mv
            if self._peak_vdd_max is None or tel.vddgfx_mv > self._peak_vdd_max:
                self._peak_vdd_max = tel.vddgfx_mv
        if not gfx_gated and tel.gfx_mhz is not None:
            if self._peak_gfx_max is None or tel.gfx_mhz > self._peak_gfx_max:
                self._peak_gfx_max = tel.gfx_mhz
            if tel.vddgfx_mv is not None:
                self._vf_trail.append((tel.gfx_mhz, tel.vddgfx_mv))
        if tel.power_w is not None:
            if self._peak_pwr_max is None or tel.power_w > self._peak_pwr_max:
                self._peak_pwr_max = tel.power_w
        if tel.temp_edge_c is not None:
            if self._peak_edge_max is None or tel.temp_edge_c > self._peak_edge_max:
                self._peak_edge_max = tel.temp_edge_c
        if tel.temp_junction_c is not None:
            if self._peak_hot_max is None or tel.temp_junction_c > self._peak_hot_max:
                self._peak_hot_max = tel.temp_junction_c

        if gfx_gated:
            self._lbl_vdd.set_text("Idle")
        else:
            self._lbl_vdd.set_text(
                f"{tel.vddgfx_mv:.0f} mV" if tel.vddgfx_mv is not None else "—"
            )
        v_min_s = f"{self._peak_vdd_min:.0f}" if self._peak_vdd_min is not None else "—"
        v_max_s = f"{self._peak_vdd_max:.0f}" if self._peak_vdd_max is not None else "—"
        self._lbl_vdd_sub.set_text(f"Min/Max: {v_min_s} / {v_max_s} mV")

        gfx_s = "Idle" if gfx_gated else (f"{tel.gfx_mhz}" if tel.gfx_mhz is not None else "—")
        mem_s = f"{tel.mem_mhz}" if tel.mem_mhz is not None else "—"
        self._lbl_clks.set_text(f"{gfx_s} / {mem_s} MHz")
        gfx_p = f"{self._peak_gfx_max}" if self._peak_gfx_max is not None else "—"
        busy_s = f"{tel.gpu_busy_percent}%" if tel.gpu_busy_percent is not None else "—"
        self._lbl_clks_sub.set_text(f"Peak: {gfx_p} MHz • Load: {busy_s}")

        pwr_s = f"{tel.power_w:.1f}" if tel.power_w is not None else "—"
        cap_s = f"{tel.power_cap_w:.0f}" if tel.power_cap_w is not None else "—"
        self._lbl_pwr.set_text(f"{pwr_s} / {cap_s} W")
        pwr_p = f"{self._peak_pwr_max:.1f}" if self._peak_pwr_max is not None else "—"
        if tel.vram_used_mb is not None and tel.vram_total_mb is not None:
            vram_s = f"VRAM: {tel.vram_used_mb:.0f}/{tel.vram_total_mb:.0f}"
        else:
            vram_s = "VRAM: —"
        self._lbl_pwr_sub.set_text(f"Peak: {pwr_p} W • {vram_s}")

        te_s = f"{tel.temp_edge_c:.0f}" if tel.temp_edge_c is not None else "—"
        tj_s = f"{tel.temp_junction_c:.0f}" if tel.temp_junction_c is not None else "—"
        self._lbl_temp.set_text(f"{te_s} / {tj_s} °C")
        pe_s = f"{self._peak_edge_max:.0f}" if self._peak_edge_max is not None else "—"
        ph_s = f"{self._peak_hot_max:.0f}" if self._peak_hot_max is not None else "—"
        self._lbl_temp_sub.set_text(f"Peak: {pe_s} / {ph_s} °C")

        od_txt = "OD On" if tel.overdrive_unlocked else "OD Locked"
        _gk, g_label = pptable.identify_gpu_preset(self._live_cfg)
        self._lbl_od.set_text(f"{od_txt} • {g_label}")
        self._lbl_od_sub.set_text(f"Profile: {tel.power_profile_mode or '—'}")

        self._status_pill.remove_css_class("pill-stock")
        self._status_pill.remove_css_class("pill-modified")
        self._status_pill.remove_css_class("pill-sleep")
        self._status_pill.remove_css_class("pill-error")
        if tel.is_stock is True:
            self._status_pill.set_text(f"GPU: {g_label}")
            self._status_pill.add_css_class("pill-stock")
        elif tel.is_stock is False:
            self._status_pill.set_text(f"GPU: {g_label}")
            self._status_pill.add_css_class("pill-modified")
        else:
            self._status_pill.set_text("GPU: Unknown")
            self._status_pill.add_css_class("pill-modified")

        self._vf_graph.update_state(
            self._live_cfg,
            self._edit_cfg,
            None if gfx_gated else tel.gfx_mhz,
            None if gfx_gated else tel.vddgfx_mv,
            list(self._vf_trail),
        )
        self._refresh_uv_advisor_banners()
        self._poll_stress_runner(tel, cpu_tel, sys_tel)
        return True

    # ---- GPU Apply (Session & Permanent) & Clear Boot Persist ----

    def _on_apply_clicked(self, _btn: Gtk.Button) -> None:
        self._start_apply(
            self._edit_cfg,
            use_safe_test=self._sw_safe_test.get_active(),
            sync_editor_on_success=False,
            persist_boot=False,
        )

    def _on_apply_perm_clicked(self, _btn: Gtk.Button) -> None:
        self._start_apply(
            self._edit_cfg,
            use_safe_test=self._sw_safe_test.get_active(),
            sync_editor_on_success=False,
            persist_boot=True,
        )

    def _on_reset_to_stock_clicked(self, _btn: Gtk.Button) -> None:
        has_boot = bool(
            self._boot_persist_status.get("enabled") or self._boot_persist_status.get("bin_exists")
        )
        self._start_apply(
            self._stock_cfg,
            use_safe_test=False,
            sync_editor_on_success=True,
            persist_boot=False,
            clear_boot_persist=has_boot,
        )

    def _on_clear_boot_persist_clicked(self, _btn: Gtk.Button) -> None:
        if self._apply_proc is not None or "boot_clear" in self._helper_tasks:
            return
        if self._refuse_during_autotune("Boot persistence change"):
            return
        self._launch_pkexec_helper(
            slot="boot_clear",
            helper_file=Path(apply_helper.__file__).resolve(),
            args=["--clear-boot-persist"],
            on_start=lambda: self._btn_clear_boot_persist.set_sensitive(False),
            on_done=lambda rc, err: (
                self._refresh_boot_persist_status(),
                self._show_toast(
                    "Disabled boot-time GPU persistence."
                    if rc == 0
                    else (
                        "pkexec canceled."
                        if rc in (126, 127)
                        else f"Clear boot persist error: {err or rc}"
                    )
                ),
            ),
        )

    def _start_apply(
        self,
        cfg: pptable.TuningConfig,
        use_safe_test: bool,
        sync_editor_on_success: bool = False,
        persist_boot: bool = False,
        clear_boot_persist: bool = False,
    ) -> None:
        if self._apply_proc is not None:
            return
        if self._refuse_during_autotune("GPU apply"):
            return
        if persist_boot and cfg.override_avfs_gb:
            self._show_toast(apply_helper.BOOT_OVERRIDE_REFUSAL)
            return
        if self._stock_bytes is None:
            self._show_toast("Stock backup missing — applying changes is blocked.")
            return

        errors = pptable.validate_config(cfg)
        if errors:
            self._show_toast(errors[0])
            return

        try:
            new_bytes = pptable.apply_config_to_bytes(self._stock_bytes, cfg)
            pptable.validate_binary_against_stock(self._stock_bytes, new_bytes)
        except Exception as exc:
            self._show_toast(f"Validation error: {exc}")
            return

        tmp_dir = Path(tempfile.mkdtemp(prefix="r5300m_apply_"))
        os.chmod(tmp_dir, 0o700)
        stock_file = tmp_dir / "stock.bin"
        new_file = tmp_dir / "new.bin"
        stock_file.write_bytes(self._stock_bytes)
        new_file.write_bytes(new_bytes)
        os.chmod(stock_file, 0o600)
        os.chmod(new_file, 0o600)

        confirm_file = tmp_dir / "confirm"
        abort_file = tmp_dir / "abort"
        _k, preset_label = pptable.identify_gpu_preset(cfg)

        helper_path = Path(apply_helper.__file__).resolve()
        cmd = [
            "pkexec",
            sys.executable,
            str(helper_path),
            "--stock-bin",
            str(stock_file),
            "--new-bin",
            str(new_file),
        ]
        if use_safe_test:
            cmd.extend(
                [
                    "--confirm-timeout",
                    "15",
                    "--confirm-file",
                    str(confirm_file),
                    "--abort-file",
                    str(abort_file),
                ]
            )
        if self._sw_sync_cap.get_active():
            cmd.append("--sync-power-cap")
        if persist_boot:
            cmd.extend(["--persist-boot", "--preset-name", preset_label])
        if clear_boot_persist:
            cmd.append("--clear-boot-persist")

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self._show_toast(f"Failed to launch pkexec: {exc}")
            return

        if proc.stdout is not None:
            os.set_blocking(proc.stdout.fileno(), False)
        if proc.stderr is not None:
            os.set_blocking(proc.stderr.fileno(), False)

        self._apply_proc = proc
        self._apply_tmp_dir = tmp_dir
        self._apply_confirm_file = confirm_file
        self._apply_abort_file = abort_file
        self._apply_countdown_deadline = None
        self._apply_seen_applied = False
        self._apply_sync_editor_on_success = sync_editor_on_success
        self._apply_target_cfg = replace(cfg)
        self._apply_target_sha = pptable.sha256_hex(new_bytes)
        self._apply_reported_sha = None
        self._apply_woke_d3cold = False
        self._apply_persist_boot = persist_boot
        self._apply_clear_boot = clear_boot_persist
        self._apply_stdout_buf = bytearray()
        self._apply_stderr_buf = bytearray()
        self._btn_apply.set_sensitive(False)
        self._btn_apply_perm.set_sensitive(False)
        self._btn_revert_editor.set_sensitive(False)
        self._btn_reset_stock.set_sensitive(False)

        if use_safe_test:
            dlg = Adw.AlertDialog(
                heading="Safe Test Active" + (" (Will Persist on Confirm)" if persist_boot else ""),
                body="Waiting for pkexec authentication...",
            )
            dlg.add_response("abort", "Revert Now")
            dlg.add_response("confirm", "Confirm (Keep)")
            dlg.set_response_appearance("confirm", Adw.ResponseAppearance.SUGGESTED)
            dlg.set_response_appearance("abort", Adw.ResponseAppearance.DESTRUCTIVE)
            dlg.set_response_enabled("confirm", False)
            dlg.set_close_response("abort")
            dlg.connect("response", self._on_safe_dialog_response)
            self._apply_dialog = dlg
            dlg.present(self)

        self._apply_timer_id = GLib.timeout_add(150, self._poll_apply_process)

    def _on_safe_dialog_response(self, _dlg: Adw.AlertDialog, response: str) -> None:
        if self._closing_dialog:
            return
        if response == "confirm" and self._apply_confirm_file is not None:
            try:
                self._apply_confirm_file.write_text("1", encoding="utf-8")
            except OSError:
                pass
        elif self._apply_abort_file is not None:
            try:
                self._apply_abort_file.write_text("1", encoding="utf-8")
            except OSError:
                pass
        self._apply_dialog = None

    def _consume_stdout_lines(self) -> None:
        while b"\n" in self._apply_stdout_buf:
            line, _, rest = self._apply_stdout_buf.partition(b"\n")
            self._apply_stdout_buf = bytearray(rest)
            text = line.decode("utf-8", errors="replace").strip()
            if text == "WOKE_FROM_D3COLD":
                self._apply_woke_d3cold = True
            elif text.startswith("LIVE_PP_SHA256 "):
                self._apply_reported_sha = text.split(None, 1)[1].strip()
            elif text == "APPLIED" and not self._apply_seen_applied:
                self._apply_seen_applied = True
                self._apply_countdown_deadline = time.monotonic() + 15.0
                if self._apply_dialog is not None:
                    self._apply_dialog.set_response_enabled("confirm", True)

    def _poll_apply_process(self) -> bool:
        proc = self._apply_proc
        if proc is None:
            self._apply_timer_id = None
            return False

        if proc.stdout is not None:
            _drain_fd(proc.stdout.fileno(), self._apply_stdout_buf)
            self._consume_stdout_lines()

        if proc.stderr is not None:
            _drain_fd(proc.stderr.fileno(), self._apply_stderr_buf)

        if self._apply_dialog is not None and self._apply_countdown_deadline is not None:
            rem = max(0, int(math.ceil(self._apply_countdown_deadline - time.monotonic())))
            self._apply_dialog.set_body(
                f"New settings applied to Radeon Pro 5300M.\n"
                f"If display output is stable, click 'Confirm (Keep)'.\n"
                f"After confirming, run the Stress Test tab to check for artifacts or errors.\n"
                f"Automatic revert in: {rem} s."
            )

        rc = proc.poll()
        if rc is None:
            return True

        if proc.stdout is not None:
            _drain_fd(proc.stdout.fileno(), self._apply_stdout_buf)
            self._consume_stdout_lines()
            try:
                proc.stdout.close()
            except OSError:
                pass
        if proc.stderr is not None:
            _drain_fd(proc.stderr.fileno(), self._apply_stderr_buf)
            try:
                proc.stderr.close()
            except OSError:
                pass

        if self._apply_dialog is not None:
            dlg = self._apply_dialog
            self._apply_dialog = None
            self._closing_dialog = True
            try:
                dlg.force_close()
            except Exception:
                pass
            finally:
                self._closing_dialog = False

        if self._apply_tmp_dir is not None:
            shutil.rmtree(self._apply_tmp_dir, ignore_errors=True)
            self._apply_tmp_dir = None

        stderr_txt = self._apply_stderr_buf.decode("utf-8", errors="replace").strip()
        sync_editor = self._apply_sync_editor_on_success
        self._apply_proc = None
        self._apply_timer_id = None
        self._btn_reset_stock.set_sensitive(True)

        live_raw = sensors.read_live_pp_table_bytes()
        if live_raw is not None:
            try:
                self._live_cfg = pptable.parse_pp_table(live_raw)
                self._last_live_sha = pptable.sha256_hex(live_raw)
            except Exception:
                pass
        elif rc == 0 and self._apply_target_cfg is not None:
            self._live_cfg = replace(self._apply_target_cfg)
            self._last_live_sha = self._apply_reported_sha or self._apply_target_sha
        elif rc == 2 and self._apply_reported_sha is not None:
            self._last_live_sha = self._apply_reported_sha

        if rc == 0:
            if sync_editor:
                self._edit_cfg = replace(self._live_cfg)
                self._sync_widgets_from_config(self._edit_cfg)
            self._refresh_boot_persist_status()
            if self._apply_persist_boot:
                msg = "Applied to GPU and saved permanently across reboots."
            elif self._apply_clear_boot:
                msg = "Reset GPU to Stock and disabled boot persistence."
            elif self._apply_woke_d3cold:
                msg = "Applied for this session (woken from D3cold; will auto-sleep)."
            else:
                msg = "Settings applied to GPU for this session."
            if not self._apply_clear_boot and self._live_cfg != self._stock_cfg:
                self._prompt_stress_test_after_gpu_apply(msg, "GPU Settings Applied", msg)
            else:
                self._show_toast(msg)
        elif rc == 2:
            self._show_toast("Safely reverted to previous GPU table (not persisted).")
        elif rc in (126, 127):
            self._show_toast("pkexec authentication canceled.")
        else:
            msg = stderr_txt.splitlines()[-1] if stderr_txt else f"Exit code {rc}"
            self._show_toast(f"Apply error: {msg}")

        self._apply_target_cfg = None
        self._apply_target_sha = None
        self._on_config_edited()
        self._poll_telemetry()
        return False

    # ---- CPU Control Handlers ----

    @staticmethod
    def _format_cpu_badge_value(cfg: cpu_control.CpuConfig, attr: str) -> str:
        val = getattr(cfg, attr)
        if isinstance(val, bool):
            return "ON" if val else "OFF"
        return str(val)

    def _sync_cpu_widgets_from_config(self, cfg: cpu_control.CpuConfig) -> None:
        self._syncing_ui = True
        try:
            for attr, adj in self._cpu_adj_map.items():
                adj.set_value(float(getattr(cfg, attr)))
            self._cpu_sw_turbo.set_active(bool(cfg.turbo_enabled))
            self._cpu_sw_hwp.set_active(bool(cfg.hwp_dynamic_boost))
            if cfg.epp in cpu_control.VALID_EPPS:
                self._cpu_combo_epp.set_selected(cpu_control.VALID_EPPS.index(cfg.epp))
            if cfg.governor in cpu_control.VALID_GOVERNORS:
                self._cpu_combo_gov.set_selected(cpu_control.VALID_GOVERNORS.index(cfg.governor))
            if cfg.tuned_profile in cpu_control.VALID_TUNED_PROFILES:
                self._cpu_combo_tuned.set_selected(
                    cpu_control.VALID_TUNED_PROFILES.index(cfg.tuned_profile)
                )
        finally:
            self._syncing_ui = False
        self._on_cpu_config_edited()

    def _refresh_cpu_live_indicators(self) -> None:
        lc = self._cpu_live_cfg
        live_key, live_label = cpu_control.identify_cpu_preset(lc)
        edit_key, _edit_label = cpu_control.identify_cpu_preset(self._cpu_edit_cfg)
        if "cpu" in self._nav_subtitles:
            self._nav_subtitles["cpu"].set_text(live_label)

        for key, badge in self._cpu_preset_badges.items():
            self._set_preset_badge(badge, live_key == key, edit_key == key)

        for attr, (badge, unit) in self._cpu_live_badges.items():
            live_str = self._format_cpu_badge_value(lc, attr)
            suffix = f" {unit}" if unit else ""
            badge.set_text(f"On CPU: {live_str}{suffix}")
            changed = getattr(lc, attr) != getattr(self._cpu_edit_cfg, attr)
            badge.remove_css_class("live-badge-same")
            badge.remove_css_class("live-badge-diff")
            badge.add_css_class("live-badge-diff" if changed else "live-badge-same")

    def _on_cpu_config_edited(self) -> None:
        errors, warnings = cpu_control.validate_cpu_config(self._cpu_edit_cfg)
        pending = self._cpu_edit_cfg != self._cpu_live_cfg
        busy = "cpu" in self._helper_tasks

        self._btn_cpu_apply.set_sensitive(len(errors) == 0 and not busy)
        self._btn_cpu_persist.set_sensitive(len(errors) == 0 and not busy)
        self._btn_cpu_revert.set_sensitive(pending and not busy)

        _ck, live_label = cpu_control.identify_cpu_preset(self._cpu_live_cfg)
        persisted = (
            f"Saved in {cpu_control.CPU_CONF_PATH}"
            if cpu_control.CPU_CONF_PATH.exists()
            else f"{cpu_control.CPU_CONF_PATH} not saved yet"
        )
        if errors:
            self._cpu_lbl_status.set_text(f"Validation error: {errors[0]}")
        elif warnings:
            self._cpu_lbl_status.set_text(f"Active preset: {live_label} • Warning: {warnings[0]} • {persisted}")
        elif pending:
            self._cpu_lbl_status.set_text(f"Active preset: {live_label} • CPU editor has unapplied changes • {persisted}")
        else:
            self._cpu_lbl_status.set_text(f"Active preset: {live_label} • {persisted}")

        self._refresh_cpu_live_indicators()

    def _on_load_cpu_preset_clicked(self, _btn: Gtk.Button, key: str) -> None:
        title, _desc, cfg = cpu_control.CPU_PRESETS[key]
        self._cpu_edit_cfg = replace(cfg)
        self._sync_cpu_widgets_from_config(self._cpu_edit_cfg)
        self._show_toast(f"Loaded CPU preset: {title}")

    def _on_cpu_turbo_toggled(self, sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._syncing_ui:
            return
        self._cpu_edit_cfg.turbo_enabled = bool(sw.get_active())
        self._on_cpu_config_edited()

    def _on_cpu_hwp_toggled(self, sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._syncing_ui:
            return
        self._cpu_edit_cfg.hwp_dynamic_boost = bool(sw.get_active())
        self._on_cpu_config_edited()

    def _on_cpu_combo_changed(self, _combo: Adw.ComboRow, _pspec: object) -> None:
        if self._syncing_ui:
            return
        epp_idx = int(self._cpu_combo_epp.get_selected())
        gov_idx = int(self._cpu_combo_gov.get_selected())
        tuned_idx = int(self._cpu_combo_tuned.get_selected())
        if 0 <= epp_idx < len(cpu_control.VALID_EPPS):
            self._cpu_edit_cfg.epp = cpu_control.VALID_EPPS[epp_idx]
        if 0 <= gov_idx < len(cpu_control.VALID_GOVERNORS):
            self._cpu_edit_cfg.governor = cpu_control.VALID_GOVERNORS[gov_idx]
        if 0 <= tuned_idx < len(cpu_control.VALID_TUNED_PROFILES):
            self._cpu_edit_cfg.tuned_profile = cpu_control.VALID_TUNED_PROFILES[tuned_idx]
        self._on_cpu_config_edited()

    def _on_cpu_revert_clicked(self, _btn: Gtk.Button) -> None:
        self._cpu_edit_cfg = replace(self._cpu_live_cfg)
        self._sync_cpu_widgets_from_config(self._cpu_edit_cfg)
        self._show_toast("CPU editor reverted to active system settings.")

    def _on_cpu_apply_now_clicked(self, _btn: Gtk.Button) -> None:
        self._start_cpu_apply(persist=False, restart_zonepowerd=False)

    def _on_cpu_apply_persist_clicked(self, _btn: Gtk.Button) -> None:
        self._start_cpu_apply(persist=True, restart_zonepowerd=False)

    def _on_cpu_fix_zonepower_clicked(self, _banner: Adw.Banner) -> None:
        self._cpu_edit_cfg.turbo_enabled = True
        self._sync_cpu_widgets_from_config(self._cpu_edit_cfg)
        self._start_cpu_apply(persist=False, restart_zonepowerd=True)

    def _update_cpu_telemetry(self, tel: cpu_control.CpuTelemetry) -> None:
        avg_s = f"{tel.avg_cur_mhz:.0f}" if tel.avg_cur_mhz is not None else "—"
        max_s = f"{tel.max_cur_mhz}" if tel.max_cur_mhz is not None else "—"
        min_s = f"{tel.min_cur_mhz}" if tel.min_cur_mhz is not None else "—"
        smax_s = f"{tel.scaling_max_mhz}" if tel.scaling_max_mhz is not None else "—"
        self._cpu_lbl_clk.set_text(f"{avg_s} / peak {max_s} MHz")
        self._cpu_lbl_clk_sub.set_text(f"Min/Max: {min_s}–{max_s} • Cap: {smax_s} MHz")

        pwr_s = f"{tel.pkg_power_w:.1f} W" if tel.pkg_power_w is not None else "— W"
        vcore_s = f"{tel.vcore_mv:.0f} mV" if tel.vcore_mv is not None else "— mV"
        pl1_s = f"{tel.pl1_watts:.0f}" if tel.pl1_watts is not None else "—"
        pl2_s = f"{tel.pl2_watts:.0f}" if tel.pl2_watts is not None else "—"
        self._cpu_lbl_pwr.set_text(f"{pwr_s} • {vcore_s}")
        self._cpu_lbl_pwr_sub.set_text(f"PL1: {pl1_s} W • PL2: {pl2_s} W")

        temp_s = f"{tel.pkg_temp_c:.0f} °C" if tel.pkg_temp_c is not None else "—"
        self._cpu_lbl_temp.set_text(temp_s)
        self._cpu_lbl_temp_sub.set_text(
            f"SMC floor: {tel.smc_cpu_floor or '—'} • {tel.smc_plimit_raw or '—'}"
        )

        turbo_s = "Turbo ON" if tel.turbo_enabled else ("Turbo OFF" if tel.turbo_enabled is False else "Turbo ?")
        hwp_s = "HWP ON" if tel.hwp_dynamic_boost else ("HWP OFF" if tel.hwp_dynamic_boost is False else "HWP ?")
        zp_s = "zp:on" if tel.zonepowerd_active else ("zp:off" if tel.zonepowerd_active is False else "zp:?")
        self._cpu_lbl_mode.set_text(f"{turbo_s} • {hwp_s}")
        self._cpu_lbl_mode_sub.set_text(f"{tel.tuned_profile or '—'} • {tel.epp or '—'} • {zp_s}")

        self._cpu_zonepower_banner.set_revealed(tel.zonepowerd_stale_cap)

        new_live = cpu_control.read_live_cpu_config()
        if new_live != self._cpu_live_cfg:
            self._cpu_live_cfg = new_live
        self._on_cpu_config_edited()

    def _launch_pkexec_helper(
        self,
        slot: str,
        helper_file: Path,
        args: list[str],
        on_start,
        on_done,
        tmp_dir: Path | None = None,
        cmd: list[str] | None = None,
    ) -> None:
        if slot in self._helper_tasks:
            return
        if cmd is None:
            cmd = ["pkexec", sys.executable, str(helper_file), *args]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except Exception as exc:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            self._show_toast(f"Failed to launch pkexec: {exc}")
            return

        if proc.stdout is not None:
            os.set_blocking(proc.stdout.fileno(), False)
        if proc.stderr is not None:
            os.set_blocking(proc.stderr.fileno(), False)

        task: dict[str, object] = {
            "proc": proc,
            "tmp_dir": tmp_dir,
            "stderr_buf": bytearray(),
            "stdout_buf": bytearray(),
            "on_done": on_done,
            "timer_id": None,
        }
        self._helper_tasks[slot] = task
        on_start()
        task["timer_id"] = GLib.timeout_add(150, self._poll_helper_task, slot)

    def _poll_helper_task(self, slot: str) -> bool:
        task = self._helper_tasks.get(slot)
        if task is None:
            return False

        proc = task["proc"]
        stderr_buf = task["stderr_buf"]
        assert isinstance(proc, subprocess.Popen)
        assert isinstance(stderr_buf, bytearray)

        stdout_buf = task["stdout_buf"]
        assert isinstance(stdout_buf, bytearray)
        if proc.stderr is not None:
            _drain_fd(proc.stderr.fileno(), stderr_buf)
        if proc.stdout is not None:
            _drain_fd(proc.stdout.fileno(), stdout_buf)

        rc = proc.poll()
        if rc is None:
            return True

        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                _drain_fd(stream.fileno(), stderr_buf if stream is proc.stderr else stdout_buf)
                try:
                    stream.close()
                except OSError:
                    pass

        tmp_dir = task.get("tmp_dir")
        if isinstance(tmp_dir, Path):
            shutil.rmtree(tmp_dir, ignore_errors=True)

        stderr_txt = stderr_buf.decode("utf-8", errors="replace").strip()
        on_done = task["on_done"]
        del self._helper_tasks[slot]
        self._helper_stdout[slot] = stdout_buf.decode("utf-8", errors="replace")
        on_done(rc, stderr_txt)
        return False

    def _start_cpu_apply(self, persist: bool, restart_zonepowerd: bool = False) -> None:
        if "cpu" in self._helper_tasks:
            return
        if self._refuse_during_autotune("CPU apply"):
            return
        errors, _warnings = cpu_control.validate_cpu_config(self._cpu_edit_cfg)
        if errors:
            self._show_toast(errors[0])
            return

        tmp_dir = Path(tempfile.mkdtemp(prefix="mbp16_cpu_"))
        os.chmod(tmp_dir, 0o700)
        cfg_file = tmp_dir / "cpu_config.json"
        cfg_file.write_text(
            json.dumps(cpu_control.cpu_config_to_dict(self._cpu_edit_cfg)),
            encoding="utf-8",
        )
        os.chmod(cfg_file, 0o600)

        args = ["--config-json", str(cfg_file)]
        if persist:
            args.append("--persist")
        if restart_zonepowerd:
            args.append("--restart-zonepowerd")

        def _on_done(rc: int, stderr_txt: str) -> None:
            self._cpu_live_cfg = cpu_control.read_live_cpu_config()
            if rc == 0:
                self._cpu_edit_cfg = replace(self._cpu_live_cfg)
                self._sync_cpu_widgets_from_config(self._cpu_edit_cfg)
                self._show_toast(
                    "CPU settings applied & saved persistently."
                    if persist
                    else "CPU settings applied for this session."
                )
            elif rc in (126, 127):
                self._show_toast("pkexec authentication canceled.")
            else:
                msg = stderr_txt.splitlines()[-1] if stderr_txt else f"Exit code {rc}"
                self._show_toast(f"CPU apply error: {msg}")
            self._on_cpu_config_edited()
            self._poll_telemetry()

        self._launch_pkexec_helper(
            slot="cpu",
            helper_file=Path(cpu_apply_helper.__file__).resolve(),
            args=args,
            on_start=lambda: (
                self._on_cpu_config_edited(),
                self._cpu_lbl_status.set_text("Applying CPU settings via pkexec..."),
            ),
            on_done=_on_done,
            tmp_dir=tmp_dir,
        )

    # ---- Fans, Battery & GPU Pre-Ramp Handlers ----

    def _sync_boost_widgets(self) -> None:
        self._syncing_ui = True
        try:
            self._boost_sw_enabled.set_active(gpu_fan_boost.is_user_service_active())
            cfg = self._boost_state.config
            for attr, adj in self._boost_adj_map.items():
                adj.set_value(float(getattr(cfg, attr)))
        finally:
            self._syncing_ui = False
        self._on_boost_cfg_edited()

    def _on_boost_cfg_edited(self) -> None:
        errs = gpu_fan_boost.validate_boost_config(self._boost_state.config)
        self._boost_btn_save.set_sensitive(len(errs) == 0)
        if errs:
            self._boost_lbl_status.set_text(errs[0])
        else:
            c = self._boost_state.config
            self._boost_lbl_status.set_text(
                f"Wake={c.wake_floor_pct}% • Load={c.load_floor_pct}% • Debounce={c.wake_debounce_s}s"
            )

    def _on_boost_enabled_toggled(self, sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._syncing_ui:
            return
        want = bool(sw.get_active())
        try:
            self._boost_state.config.enabled = want
            gpu_fan_boost.save_boost_config_only(self._boost_state.config)
            if want:
                gpu_fan_boost.install_and_enable_user_service()
                self._show_toast("Enabled GPU Wake Fan Pre-Ramp user service.")
            else:
                gpu_fan_boost.disable_user_service()
                self._show_toast("Disabled GPU Wake Fan Pre-Ramp service.")
        except Exception as exc:
            self._show_toast(f"Fan Pre-Ramp service error: {exc}")
        self._poll_telemetry()

    def _on_boost_save_clicked(self, _btn: Gtk.Button) -> None:
        try:
            gpu_fan_boost.save_boost_config_only(self._boost_state.config)
            if self._boost_sw_enabled.get_active() and not gpu_fan_boost.is_user_service_active():
                gpu_fan_boost.install_and_enable_user_service()
            self._show_toast("Saved GPU Wake Fan Pre-Ramp configuration.")
        except Exception as exc:
            self._show_toast(f"Pre-Ramp save error: {exc}")

    @staticmethod
    def _format_fan_badge_value(cfg: system_control.FanConfig, key: str) -> str:
        if key == "curve_p1":
            return f"{cfg.curve_t1}°C→{cfg.curve_s1}%"
        if key == "curve_p2":
            return f"{cfg.curve_t2}°C→{cfg.curve_s2}%"
        if key == "curve_p3":
            return f"{cfg.curve_t3}°C→{cfg.curve_s3}%"
        val = getattr(cfg, key)
        if isinstance(val, bool):
            return "ON" if val else "OFF"
        return str(val)

    def _sync_fan_widgets_from_config(self, cfg: system_control.FanConfig) -> None:
        self._syncing_ui = True
        try:
            for attr, adj in self._sys_fan_adj_map.items():
                adj.set_value(float(getattr(cfg, attr)))
            self._sys_sw_auto_fan.set_active(bool(cfg.automatic_control_enabled))
            self._sys_sw_any_sensor.set_active(bool(cfg.any_sensor_enabled))
        finally:
            self._syncing_ui = False
        self._on_fan_config_edited()

    def _refresh_fan_live_indicators(self) -> None:
        lc = self._sys_live_fan
        ec = self._sys_edit_fan
        live_key, live_label = system_control.identify_fan_preset(lc)
        edit_key, _edit_label = system_control.identify_fan_preset(ec)
        for key, badge in self._fan_preset_badges.items():
            self._set_preset_badge(badge, live_key == key, edit_key == key)

        for key, (badge, unit) in self._sys_fan_badges.items():
            live_str = self._format_fan_badge_value(lc, key)
            suffix = f" {unit}" if unit else ""
            badge.set_text(f"On Fan: {live_str}{suffix}")
            changed = live_str != self._format_fan_badge_value(ec, key)
            badge.remove_css_class("live-badge-same")
            badge.remove_css_class("live-badge-diff")
            badge.add_css_class("live-badge-diff" if changed else "live-badge-same")

        if "system" in self._nav_subtitles:
            svc_on = gpu_fan_boost.is_user_service_active()
            self._nav_subtitles["system"].set_text(
                f"{live_label.split(' (', 1)[0]} • {'Pre-Ramp ON' if svc_on else 'Pre-Ramp OFF'}"
            )

    def _on_fan_config_edited(self) -> None:
        auto_on = bool(self._sys_edit_fan.automatic_control_enabled)
        for row in self._sys_fan_curve_rows:
            row.set_sensitive(auto_on)
        self._sys_row_any_temp.set_sensitive(bool(self._sys_edit_fan.any_sensor_enabled))

        errors, warnings = system_control.validate_fan_config(self._sys_edit_fan)
        pending = self._sys_edit_fan != self._sys_live_fan
        busy = "fan" in self._helper_tasks

        self._btn_fan_apply.set_sensitive(len(errors) == 0 and not busy)
        self._btn_fan_revert.set_sensitive(pending and not busy)
        self._btn_fan_restore.set_sensitive(
            system_control.FAN_CONF_BAK_PATH.exists() and not busy
        )

        _fk, live_label = system_control.identify_fan_preset(self._sys_live_fan)
        bak_s = (
            "Backup .bak present"
            if system_control.FAN_CONF_BAK_PATH.exists()
            else "Backup .bak will be created on apply"
        )
        if errors:
            self._sys_lbl_fan_status.set_text(f"Validation error: {errors[0]}")
        elif warnings:
            self._sys_lbl_fan_status.set_text(f"Active: {live_label} • Warning: {warnings[0]} • {bak_s}")
        elif pending:
            self._sys_lbl_fan_status.set_text(f"Active: {live_label} • Fan editor has unapplied changes • {bak_s}")
        else:
            self._sys_lbl_fan_status.set_text(f"Active: {live_label} • {bak_s}")

        self._refresh_fan_live_indicators()

    def _on_load_fan_preset_clicked(self, _btn: Gtk.Button, key: str) -> None:
        title, _desc, cfg = system_control.FAN_PRESETS[key]
        self._sys_edit_fan = replace(cfg)
        self._sync_fan_widgets_from_config(self._sys_edit_fan)
        self._show_toast(f"Loaded fan preset: {title}")

    def _on_fan_switch_toggled(self, _sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._syncing_ui:
            return
        self._sys_edit_fan.automatic_control_enabled = bool(self._sys_sw_auto_fan.get_active())
        self._sys_edit_fan.any_sensor_enabled = bool(self._sys_sw_any_sensor.get_active())
        self._on_fan_config_edited()

    def _on_fan_revert_clicked(self, _btn: Gtk.Button) -> None:
        self._sys_edit_fan = replace(self._sys_live_fan)
        self._sync_fan_widgets_from_config(self._sys_edit_fan)
        self._show_toast("Fan editor reverted to active config.")

    def _on_fan_apply_clicked(self, _btn: Gtk.Button) -> None:
        if "fan" in self._helper_tasks:
            return
        if self._refuse_during_autotune("Fan apply"):
            return
        errors, _warnings = system_control.validate_fan_config(self._sys_edit_fan)
        if errors:
            self._show_toast(errors[0])
            return

        tmp_dir = Path(tempfile.mkdtemp(prefix="mbp16_fan_"))
        os.chmod(tmp_dir, 0o700)
        cfg_file = tmp_dir / "fan_config.json"
        cfg_file.write_text(
            json.dumps(system_control.fan_config_to_dict(self._sys_edit_fan)),
            encoding="utf-8",
        )
        os.chmod(cfg_file, 0o600)
        self._run_fan_helper(["--fan-json", str(cfg_file)], tmp_dir, "Fan curve applied and service restarted.")

    def _on_fan_restore_clicked(self, _btn: Gtk.Button) -> None:
        if self._refuse_during_autotune("Fan restore"):
            return
        self._run_fan_helper(["--restore-fan-backup"], None, "Restored t2-fancontrol backup.")

    def _run_fan_helper(self, args: list[str], tmp_dir: Path | None, success_msg: str) -> None:
        def _on_done(rc: int, stderr_txt: str) -> None:
            self._sys_live_fan = system_control.read_live_fan_config()
            if rc == 0:
                self._sys_edit_fan = replace(self._sys_live_fan)
                self._sync_fan_widgets_from_config(self._sys_edit_fan)
                lc = self._sys_live_fan
                gpu_fan_boost.sync_manual_base_curve(
                    lc.system_temp_target_c,
                    [(lc.curve_t1, lc.curve_s1), (lc.curve_t2, lc.curve_s2), (lc.curve_t3, lc.curve_s3)],
                )
                self._show_toast(success_msg)
            elif rc in (126, 127):
                self._show_toast("pkexec authentication canceled.")
            else:
                msg = stderr_txt.splitlines()[-1] if stderr_txt else f"Exit code {rc}"
                self._show_toast(f"Fan apply error: {msg}")
            self._on_fan_config_edited()
            self._poll_telemetry()

        self._launch_pkexec_helper(
            slot="fan",
            helper_file=Path(system_apply_helper.__file__).resolve(),
            args=args,
            on_start=lambda: (
                self._on_fan_config_edited(),
                self._sys_lbl_fan_status.set_text("Applying fan settings via pkexec..."),
            ),
            on_done=_on_done,
            tmp_dir=tmp_dir,
        )

    def _on_bat80_toggled(self, sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._syncing_ui:
            return
        want_80 = bool(sw.get_active())
        try:
            system_control.set_upower_charge_threshold(want_80)
            self._show_toast(
                "Battery charge limit set to 80% (UPower)."
                if want_80
                else "Battery charge limit raised to 100% (UPower)."
            )
        except Exception as exc:
            self._syncing_ui = True
            try:
                sw.set_active(not want_80)
            finally:
                self._syncing_ui = False
            self._show_toast(f"Battery limit error: {exc}")
        self._update_system_telemetry(self._sys_reader.read())

    def _on_run_vkcube_clicked(self, _btn: Gtk.Button) -> None:
        if self._vkcube_proc is not None and self._vkcube_proc.poll() is None:
            return
        env = os.environ.copy()
        env["MANGOHUD"] = "1"
        try:
            self._vkcube_proc = subprocess.Popen(
                ["timeout", "5", "vkcube"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
            )
            self._show_toast("Started 5s vkcube Vulkan test with MangoHud overlay.")
        except Exception as exc:
            self._show_toast(f"Failed to run vkcube: {exc}")

    def _on_launch_external_tool_clicked(self, _btn: Gtk.Button, bin_path: str, title: str) -> None:
        try:
            subprocess.Popen(
                [bin_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as exc:
            self._show_toast(f"Failed to launch {title}: {exc}")

    def _update_system_telemetry(self, tel: system_control.SystemTelemetry) -> None:
        f1_s = f"{tel.fan1_rpm}" if tel.fan1_rpm is not None else "—"
        f2_s = f"{tel.fan2_rpm}" if tel.fan2_rpm is not None else "—"
        self._sys_lbl_fans.set_text(f"{f1_s} / {f2_s} RPM")
        p1_s = f"{tel.fan1_pct}%" if tel.fan1_pct is not None else "—"
        p2_s = f"{tel.fan2_pct}%" if tel.fan2_pct is not None else "—"
        svc_s = "svc:on" if tel.fancontrol_service_active else ("svc:off" if tel.fancontrol_service_active is False else "svc:?")
        self._sys_lbl_fans_sub.set_text(f"{p1_s} / {p2_s} • {svc_s}")

        ch_s = f"{tel.chassis_mean_temp_c:.1f} °C" if tel.chassis_mean_temp_c is not None else "—"
        hot_s = (
            f"{tel.hottest_smc_label}:{tel.hottest_smc_temp_c:.0f}°C"
            if tel.hottest_smc_temp_c is not None
            else "—"
        )
        self._sys_lbl_chassis.set_text(ch_s)
        self._sys_lbl_chassis_sub.set_text(
            f"Wall: {self._sys_live_fan.system_temp_target_c}°C • Hot: {hot_s}"
        )

        cap_s = f"{tel.battery_capacity_pct}%" if tel.battery_capacity_pct is not None else "—"
        lim_s = f"{tel.battery_charge_end_threshold}%" if tel.battery_charge_end_threshold is not None else "—"
        cal_s = " • calibrating" if tel.battery_limit_suspended else ""
        self._sys_lbl_bat.set_text(f"{cap_s} ({tel.battery_status or '—'})")
        self._sys_lbl_bat_sub.set_text(f"Limit: {lim_s}{cal_s}")

        pwr_s = f"{tel.sys_power_w:.1f} W" if tel.sys_power_w is not None else "— W"
        gm_s = "GM:on" if tel.gamemode_active else ("GM:ready" if tel.gamemode_active is False else "GM:?")
        mh_s = "HUD:ok" if tel.mangohud_configured else "HUD:missing"
        self._sys_lbl_gaming.set_text(pwr_s)
        self._sys_lbl_gaming_sub.set_text(f"{gm_s} • {mh_s}")

        # Update GPU Pre-Ramp live badge from status file
        bst = gpu_fan_boost.read_runtime_status_file()
        self._boost_badge_live.remove_css_class("live-badge-same")
        self._boost_badge_live.remove_css_class("live-badge-active")
        self._boost_badge_live.remove_css_class("live-badge-loaded")
        if not gpu_fan_boost.is_user_service_active():
            self._boost_badge_live.set_text("Service: OFF")
            self._boost_badge_live.add_css_class("live-badge-same")
        elif bst is not None and bst.boost_active:
            self._boost_badge_live.set_text(f"{bst.phase} ({bst.applied_floor_pct}%)")
            self._boost_badge_live.add_css_class("live-badge-active")
        elif bst is not None:
            self._boost_badge_live.set_text(bst.phase)
            self._boost_badge_live.add_css_class("live-badge-loaded")
        else:
            self._boost_badge_live.set_text("Service: ON")
            self._boost_badge_live.add_css_class("live-badge-loaded")

        if tel.battery_charge_end_threshold is not None:
            self._sys_badge_bat80.set_text(f"On BAT0: {tel.battery_charge_end_threshold}%")
            is_80 = tel.battery_charge_end_threshold <= 85
            if self._sys_sw_bat80.get_active() != is_80:
                self._syncing_ui = True
                try:
                    self._sys_sw_bat80.set_active(is_80)
                finally:
                    self._syncing_ui = False

        gm_full = "Active" if tel.gamemode_active else ("Ready (idle)" if tel.gamemode_active is False else "Unavailable")
        mh_full = "Configured (~/.config/MangoHud/MangoHud.conf)" if tel.mangohud_configured else "Not configured"
        self._row_gaming_status.set_subtitle(
            GLib.markup_escape_text(f"GameMode: {gm_full} | MangoHud: {mh_full}", -1)
        )

        if self._vkcube_proc is not None and self._vkcube_proc.poll() is not None:
            self._vkcube_proc = None

        new_fan = system_control.read_live_fan_config()
        if new_fan != self._sys_live_fan:
            self._sys_live_fan = new_fan
        self._on_fan_config_edited()

    # ---- Stress Test Handlers & Live Rendering ----

    def _on_stress_target_toggled(self, btn: Gtk.ToggleButton, category: str) -> None:
        if self._syncing_ui or not btn.get_active():
            return
        self._stress_target_cat = category
        modes = stress_test.modes_for_category(category)
        self._stress_mode_keys = [k for k, _t, _d in modes]
        self._syncing_ui = True
        try:
            self._stress_combo_mode.set_model(Gtk.StringList.new([t for _k, t, _d in modes]))
            self._stress_combo_mode.set_selected(0)
            if modes:
                self._stress_combo_mode.set_subtitle(GLib.markup_escape_text(modes[0][2], -1))
        finally:
            self._syncing_ui = False
        self._on_stress_cfg_changed(self._stress_combo_mode, None)

    def _selected_stress_mode(self) -> str:
        idx = int(self._stress_combo_mode.get_selected())
        if 0 <= idx < len(self._stress_mode_keys):
            return self._stress_mode_keys[idx]
        return self._stress_mode_keys[0] if self._stress_mode_keys else "gpu_all"

    def _build_current_stress_cfg(self) -> stress_test.StressConfig:
        dur_idx = max(0, min(len(stress_test.DURATION_OPTIONS) - 1, int(self._stress_combo_duration.get_selected())))
        duration_s = stress_test.DURATION_OPTIONS[dur_idx][0]
        vram_idx = max(0, min(len(stress_test.VRAM_SIZES_MB) - 1, int(self._stress_combo_vram.get_selected())))
        thr_idx = max(0, min(len(stress_test.THREAD_OPTIONS) - 1, int(self._stress_combo_threads.get_selected())))
        if self._stress_sw_bench.get_active():
            cat = self._stress_target_cat if self._stress_target_cat in benchmark.BENCH_MODES else "gpu"
            return stress_test.StressConfig(
                mode=benchmark.BENCH_MODES[cat],
                duration_s=duration_s if duration_s > 0 else 120,
                intensity="high",
                vram_mb=stress_test.VRAM_SIZES_MB[vram_idx],
                threads=stress_test.THREAD_OPTIONS[thr_idx][0],
                thermal_auto_stop=bool(self._stress_sw_thermal.get_active()),
                bench=cat in ("gpu", "combined"),
            )
        mode_key = self._selected_stress_mode()
        int_idx = max(0, min(len(self._stress_intensity_keys) - 1, int(self._stress_combo_intensity.get_selected())))
        return stress_test.StressConfig(
            mode=mode_key,
            duration_s=duration_s,
            intensity=self._stress_intensity_keys[int_idx],
            vram_mb=stress_test.VRAM_SIZES_MB[vram_idx],
            threads=stress_test.THREAD_OPTIONS[thr_idx][0],
            thermal_auto_stop=bool(self._stress_sw_thermal.get_active()),
        )

    def _set_stress_controls_running(self, running: bool) -> None:
        self._btn_stress_start.set_sensitive(not running)
        self._btn_stress_stop.set_sensitive(running)
        for btn in self._stress_target_btns.values():
            btn.set_sensitive(not running)
        bench_on = bool(self._stress_sw_bench.get_active())
        self._stress_sw_bench.set_sensitive(not running)
        self._stress_combo_mode.set_sensitive(not running and not bench_on)
        self._stress_combo_duration.set_sensitive(not running)
        self._stress_combo_intensity.set_sensitive(not running and not bench_on)
        self._stress_sw_thermal.set_sensitive(not running)
        mode_key = (
            benchmark.BENCH_MODES[self._stress_target_cat]
            if bench_on and self._stress_target_cat in benchmark.BENCH_MODES
            else self._selected_stress_mode()
        )
        self._stress_combo_vram.set_sensitive(not running and stress_test.needs_vram_buffer(mode_key))
        self._stress_combo_threads.set_sensitive(
            not running and stress_test.needs_cpu(mode_key) and mode_key != "cpu_single"
        )

    def _on_stress_cfg_changed(self, _widget: object, _pspec: object) -> None:
        bench_on = bool(self._stress_sw_bench.get_active())
        if bench_on:
            cat = self._stress_target_cat if self._stress_target_cat in benchmark.BENCH_MODES else "gpu"
            mode_key = benchmark.BENCH_MODES[cat]
            desc = f"Fixed Benchmark workload ({mode_key}, high intensity, finite duration)."
            dur_idx = int(self._stress_combo_duration.get_selected())
            if 0 <= dur_idx < len(stress_test.DURATION_OPTIONS) and stress_test.DURATION_OPTIONS[dur_idx][0] == 0:
                self._syncing_ui = True
                try:
                    for idx, (sec, _lbl) in enumerate(stress_test.DURATION_OPTIONS):
                        if sec >= 120:
                            self._stress_combo_duration.set_selected(idx)
                            break
                finally:
                    self._syncing_ui = False
        else:
            mode_key = self._selected_stress_mode()
            desc = stress_test.STRESS_MODE_DESCS.get(mode_key, "")
        self._stress_combo_mode.set_subtitle(GLib.markup_escape_text(desc, -1))
        running = self._stress_runner is not None and self._stress_runner.snap.state == "RUNNING"
        self._btn_stress_start.set_label("Start Benchmark" if bench_on else "Start Stress Test")
        self._stress_combo_mode.set_sensitive(not running and not bench_on)
        self._stress_combo_intensity.set_sensitive(not running and not bench_on)
        self._stress_combo_vram.set_sensitive(not running and stress_test.needs_vram_buffer(mode_key))
        self._stress_combo_threads.set_sensitive(
            not running and stress_test.needs_cpu(mode_key) and mode_key != "cpu_single"
        )

    def _append_stress_logs(self, lines: list[str]) -> None:
        if not lines:
            return
        stamp = time.strftime("%H:%M:%S")
        for ln in lines:
            self._stress_log_lines.append(f"[{stamp}] {ln}")
        self._stress_log_buf.set_text("\n".join(self._stress_log_lines) + "\n")
        end_iter = self._stress_log_buf.get_end_iter()
        self._stress_log_view.scroll_to_iter(end_iter, 0.0, False, 0.0, 0.0)

    def _on_stress_clear_log_clicked(self, _btn: Gtk.Button) -> None:
        self._stress_log_lines.clear()
        self._stress_log_buf.set_text("")

    def _on_stress_clear_history_clicked(self, _btn: Gtk.Button) -> None:
        stress_test.clear_stress_history()
        self._refresh_stress_history()
        self._refresh_compare_group()
        self._show_toast("Cleared stress test run history.")

    def _refresh_stress_history(self) -> None:
        while True:
            child = self._stress_hist_grid.get_first_child()
            if child is None:
                break
            self._stress_hist_grid.remove(child)

        entries = stress_test.load_stress_history()
        if not entries:
            lbl = Gtk.Label(label="No completed stress runs yet.", xalign=0.0)
            lbl.add_css_class("telemetry-sub")
            self._stress_hist_grid.attach(lbl, 0, 0, 1, 1)
            return

        headers = ("Time", "Mode", "Preset", "Avg/Min MHz", "Avg V", "Peak W / °C", "Errors", "Result")
        for col_idx, htxt in enumerate(headers):
            hl = Gtk.Label(label=htxt, xalign=0.0 if col_idx < 3 else 1.0)
            hl.add_css_class("table-header")
            if col_idx == 1:
                hl.set_hexpand(True)
            self._stress_hist_grid.attach(hl, col_idx, 0, 1, 1)

        for r_idx, item in enumerate(entries[:10], start=1):
            t_s = str(item.get("timestamp", "—"))
            m_s = str(item.get("mode_title", item.get("mode", "—")))
            p_s = str(item.get("preset", "—"))
            avg_c = item.get("avg_clk_mhz")
            min_c = item.get("min_clk_mhz")
            clk_s = (
                f"{avg_c:.0f}/{min_c}"
                if avg_c is not None and min_c is not None
                else (f"{avg_c:.0f}" if avg_c is not None else "—")
            )
            av = item.get("avg_v_mv")
            v_s = f"{av:.0f}mV" if av is not None else "—"
            pw = item.get("peak_w")
            pt = item.get("peak_temp_c")
            wt_s = (
                f"{pw:.1f}W / {pt:.0f}°C"
                if pw is not None and pt is not None
                else (f"{pt:.0f}°C" if pt is not None else "—")
            )
            err_s = str(item.get("errors", 0))
            st_s = str(item.get("state", "—"))
            perf = item.get("perf")
            if isinstance(perf, dict):
                br = benchmark.result_from_perf(perf)
                if br is not None and br.score > 0:
                    st_s = f"{st_s} ({br.score:.0f})"

            vals = (t_s, m_s, p_s, clk_s, v_s, wt_s, err_s, st_s)
            for c_idx, val in enumerate(vals):
                lbl = Gtk.Label(label=val, xalign=0.0 if c_idx < 3 else 1.0)
                if c_idx in (1, 2):
                    lbl.set_ellipsize(Pango.EllipsizeMode.END)
                lbl.add_css_class(
                    "table-cell-changed" if (c_idx == 7 and not st_s.startswith("PASS")) else "table-cell"
                )
                self._stress_hist_grid.attach(lbl, c_idx, r_idx, 1, 1)

    def _on_stress_start_clicked(self, _btn: Gtk.Button) -> None:
        if self._stress_runner is not None and self._stress_runner.snap.state == "RUNNING":
            return
        if self._refuse_during_autotune("Stress test / benchmark"):
            return
        if self._stress_sw_bench.get_active():
            refusal = apply_helper.override_boot_refusal("a benchmark")
            if refusal is not None:
                self._show_toast(refusal)
                return
        cfg = self._build_current_stress_cfg()
        self._stress_cfg = cfg
        try:
            runner = stress_test.StressRunner(cfg)
        except Exception as exc:
            self._show_toast(f"Invalid stress configuration: {exc}")
            return

        self._stress_bench_mode = bool(self._stress_sw_bench.get_active())
        self._bench_samples = []
        self._bench_last_sample_s = -1.0
        self._stress_runner = runner
        snap = runner.start()
        self._append_stress_logs(snap.new_logs)
        if snap.state == "RUNNING":
            self._set_stress_controls_running(True)
            self._render_stress_snapshot(snap)
            kind = "Benchmark" if self._stress_bench_mode else "Stress Test"
            self._show_toast(
                f"Started {kind}: {stress_test.STRESS_MODE_TITLES.get(cfg.mode, cfg.mode)}."
            )
        else:
            self._set_stress_controls_running(False)
            self._render_stress_snapshot(snap)
            self._show_toast(snap.stop_reason or "Failed to start stress test.")

    def _on_stress_stop_clicked(self, _btn: Gtk.Button) -> None:
        if self._stress_runner is None:
            return
        snap = self._stress_runner.stop("Stopped by user")
        self._append_stress_logs(snap.new_logs)
        self._record_finished_stress(snap)
        self._set_stress_controls_running(False)
        self._render_stress_snapshot(snap)
        self._show_toast("Stress test stopped (dGPU will auto-sleep in D3cold when idle).")

    def _record_finished_stress(self, snap: stress_test.StressSnapshot) -> None:
        _gk, gpu_lbl = pptable.identify_gpu_preset(self._live_cfg)
        _ck, cpu_lbl = cpu_control.identify_cpu_preset(self._cpu_live_cfg)
        if stress_test.normalize_mode(snap.mode) == "combined":
            preset_lbl = f"{gpu_lbl} / {cpu_lbl}"
        elif stress_test.needs_gpu(snap.mode):
            preset_lbl = gpu_lbl
        else:
            preset_lbl = cpu_lbl

        perf_dict: dict[str, object] | None = None
        if self._stress_bench_mode and snap.state in ("PASS", "FAIL", "THERMAL_STOP"):
            res = benchmark.score_run(self._bench_samples, snap, preset_lbl)
            perf_dict = dataclasses.asdict(res)

        stress_test.append_stress_history(snap, preset_lbl, perf=perf_dict)
        self._refresh_stress_history()
        self._refresh_compare_group()

    def _poll_stress_runner(
        self,
        gpu_tel: sensors.GpuTelemetry,
        cpu_tel: cpu_control.CpuTelemetry,
        sys_tel: system_control.SystemTelemetry,
    ) -> None:
        if self._stress_runner is None or self._stress_runner.snap.state != "RUNNING":
            # Keep Stress live tiles updated passively if user views Stress tab while idle
            self._update_stress_passive_tiles(gpu_tel, cpu_tel, sys_tel)
            return

        snap = self._stress_runner.poll(
            gpu_tel=gpu_tel,
            cpu_tel=cpu_tel,
            sys_tel=sys_tel,
            live_gpu_cfg=self._live_cfg if not self._gpu_sleeping else None,
        )
        if self._stress_bench_mode:
            self._bench_samples.append(benchmark._sample_from(snap, smc_zone.read_zone()))
        self._append_stress_logs(snap.new_logs)
        self._render_stress_snapshot(snap)
        if snap.state != "RUNNING":
            self._record_finished_stress(snap)
            self._set_stress_controls_running(False)
            if snap.state == "PASS":
                self._show_toast(
                    f"Stress test PASSED ({snap.elapsed_s:.1f} s, 0 artifacts, 0 errors)."
                )
            elif snap.state == "THERMAL_STOP":
                self._show_toast(snap.stop_reason or "Stopped by thermal safety limit.")
            else:
                self._show_toast(snap.stop_reason or f"Stress test ended: {snap.state}")

    def _update_stress_passive_tiles(
        self,
        gpu_tel: sensors.GpuTelemetry,
        cpu_tel: cpu_control.CpuTelemetry,
        sys_tel: system_control.SystemTelemetry,
    ) -> None:
        if self._stress_runner is not None and self._stress_runner.snap.state in ("PASS", "FAIL", "THERMAL_STOP", "ABORTED"):
            return
        if gpu_tel.is_sleeping:
            self._st_gpu_clk.set_text("Sleeping (D3cold)")
            self._st_gpu_clk_sub.set_text("Target: —")
            self._st_gpu_vdd.set_text("Sleeping")
            self._st_gpu_vdd_sub.set_text("0 mV")
            self._st_gpu_pwr.set_text("0.0 W (Sleep)")
            self._st_gpu_pwr_sub.set_text("Peak: —")
            self._st_gpu_tmp.set_text("Sleeping")
            self._st_gpu_tmp_sub.set_text("Idle D3cold")
        else:
            idle_gfx = gfx_is_power_gated(gpu_tel.vddgfx_mv, gpu_tel.gfx_mhz)
            gclk = "Idle" if idle_gfx else (f"{gpu_tel.gfx_mhz}" if gpu_tel.gfx_mhz is not None else "—")
            mclk = f"{gpu_tel.mem_mhz}" if gpu_tel.mem_mhz is not None else "—"
            self._st_gpu_clk.set_text(f"{gclk} / {mclk} MHz")
            self._st_gpu_clk_sub.set_text(f"Target: {self._live_cfg.max_gfx_clock_mhz} MHz")
            self._st_gpu_vdd.set_text("Idle" if idle_gfx else f"{gpu_tel.vddgfx_mv:.0f} mV" if gpu_tel.vddgfx_mv is not None else "—")
            self._st_gpu_vdd_sub.set_text(f"Cap: {self._live_cfg.max_voltage_gfx_mv:.0f} mV")
            gpwr = f"{gpu_tel.power_w:.1f}" if gpu_tel.power_w is not None else "—"
            gcap = f"{gpu_tel.power_cap_w:.0f}" if gpu_tel.power_cap_w is not None else "—"
            self._st_gpu_pwr.set_text(f"{gpwr} / {gcap} W")
            vram = f"{gpu_tel.vram_used_mb:.0f} MB" if gpu_tel.vram_used_mb is not None else "—"
            self._st_gpu_pwr_sub.set_text(f"VRAM: {vram}")
            ge = f"{gpu_tel.temp_edge_c:.0f}" if gpu_tel.temp_edge_c is not None else "—"
            gh = f"{gpu_tel.temp_junction_c:.0f}" if gpu_tel.temp_junction_c is not None else "—"
            self._st_gpu_tmp.set_text(f"{ge} / {gh} °C")
            self._st_gpu_tmp_sub.set_text(f"Load: {gpu_tel.gpu_busy_percent or 0}%")

        cavg = f"{cpu_tel.avg_cur_mhz:.0f}" if cpu_tel.avg_cur_mhz is not None else "—"
        cmax = f"{cpu_tel.max_cur_mhz}" if cpu_tel.max_cur_mhz is not None else "—"
        self._st_cpu_clk.set_text(f"{cavg} / {cmax} MHz")
        self._st_cpu_clk_sub.set_text(f"Cap: {cpu_tel.scaling_max_mhz or '—'} MHz")
        self._st_cpu_vdd.set_text(f"{cpu_tel.vcore_mv:.0f} mV" if cpu_tel.vcore_mv is not None else "—")
        self._st_cpu_vdd_sub.set_text("T2 SMC VCAC")
        cpwr = f"{cpu_tel.pkg_power_w:.1f}" if cpu_tel.pkg_power_w is not None else "—"
        ct = f"{cpu_tel.pkg_temp_c:.0f}" if cpu_tel.pkg_temp_c is not None else "—"
        self._st_cpu_pwr.set_text(f"{cpwr} W • {ct} °C")
        self._st_cpu_pwr_sub.set_text(
            f"PL1/PL2: {cpu_tel.pl1_watts or 0:.0f}/{cpu_tel.pl2_watts or 0:.0f} W"
        )
        f1 = f"{sys_tel.fan1_rpm}" if sys_tel.fan1_rpm is not None else "—"
        f2 = f"{sys_tel.fan2_rpm}" if sys_tel.fan2_rpm is not None else "—"
        sp = f"{sys_tel.sys_power_w:.1f}" if sys_tel.sys_power_w is not None else "—"
        self._st_fans.set_text(f"{f1}/{f2} RPM")
        self._st_fans_sub.set_text(f"PSTR: {sp} W • Ch: {sys_tel.chassis_mean_temp_c or '—'}°C")

    def _render_stress_snapshot(self, snap: stress_test.StressSnapshot) -> None:
        self._stress_pill_state.remove_css_class("pill-stock")
        self._stress_pill_state.remove_css_class("pill-modified")
        self._stress_pill_state.remove_css_class("pill-sleep")
        self._stress_pill_state.remove_css_class("pill-error")

        if snap.state == "PASS":
            self._stress_lbl_verdict.set_text("PASS — Zero Artifacts / Hardware Errors")
            self._stress_pill_state.set_text("PASS")
            self._stress_pill_state.add_css_class("pill-stock")
        elif snap.state == "RUNNING":
            title = stress_test.STRESS_MODE_TITLES.get(snap.mode, snap.mode)
            self._stress_lbl_verdict.set_text(f"Running: {title}")
            self._stress_pill_state.set_text("RUNNING")
            self._stress_pill_state.add_css_class("pill-sleep")
        elif snap.state == "THERMAL_STOP":
            self._stress_lbl_verdict.set_text("Stopped by Thermal Protection")
            self._stress_pill_state.set_text("THERMAL")
            self._stress_pill_state.add_css_class("pill-modified")
        elif snap.state == "ABORTED":
            self._stress_lbl_verdict.set_text("Test Aborted Before Completion")
            self._stress_pill_state.set_text("ABORTED")
            self._stress_pill_state.add_css_class("pill-modified")
        elif snap.state in ("FAIL", "ERROR"):
            self._stress_lbl_verdict.set_text("FAIL — Artifacts or Hardware Faults Detected")
            self._stress_pill_state.set_text(snap.state)
            self._stress_pill_state.add_css_class("pill-error")
        else:
            self._stress_lbl_verdict.set_text("Stress Test Ready")
            self._stress_pill_state.set_text("READY")
            self._stress_pill_state.add_css_class("pill-stock")

        if "stress" in self._nav_subtitles:
            if snap.state == "RUNNING":
                self._nav_subtitles["stress"].set_text(f"Running {snap.elapsed_s:.0f}s")
            elif snap.state in ("PASS", "FAIL", "THERMAL_STOP"):
                self._nav_subtitles["stress"].set_text(f"Last: {snap.state}")
            else:
                self._nav_subtitles["stress"].set_text("Ready")

        if snap.stop_reason and snap.state != "RUNNING":
            self._stress_lbl_summary.set_text(snap.stop_reason)
        else:
            dev_txt = snap.renderer or (
                f"{snap.cpu_workers} CPU workers" if snap.cpu_workers > 0 else "Initializing worker..."
            )
            self._stress_lbl_summary.set_text(f"Target: {dev_txt} • Elapsed {snap.elapsed_s:.1f} s")

        if snap.state == "RUNNING":
            if snap.duration_s > 0:
                frac = max(0.0, min(1.0, snap.elapsed_s / float(snap.duration_s)))
                self._stress_progress.set_fraction(frac)
                rem = max(0.0, float(snap.duration_s) - snap.elapsed_s)
                self._stress_progress.set_text(
                    f"{snap.elapsed_s:.1f} / {snap.duration_s} s (remaining {rem:.0f} s)"
                )
            else:
                self._stress_progress.pulse()
                self._stress_progress.set_text(f"Continuous run: {snap.elapsed_s:.1f} s elapsed")
        else:
            self._stress_progress.set_fraction(1.0 if snap.state == "PASS" else 0.0)
            self._stress_progress.set_text(f"{snap.state} ({snap.elapsed_s:.1f} s)")

        # Live hardware strip during stress test
        if stress_test.needs_gpu(snap.mode):
            gclk = f"{snap.live_gpu_clk_mhz}" if snap.live_gpu_clk_mhz is not None else "—"
            mclk = f"{snap.live_gpu_mclk_mhz}" if snap.live_gpu_mclk_mhz is not None else "—"
            avg_g = f"{snap.avg_gpu_clk_mhz:.0f}" if snap.avg_gpu_clk_mhz is not None else "—"
            self._st_gpu_clk.set_text(f"{gclk} / {mclk} MHz")
            self._st_gpu_clk_sub.set_text(
                f"Avg/Min: {avg_g}/{snap.min_gpu_clk_mhz or '—'} (Target {self._live_cfg.max_gfx_clock_mhz})"
            )

            gv = f"{snap.live_gpu_vdd_mv:.0f} mV" if snap.live_gpu_vdd_mv is not None else "—"
            gv_min = f"{snap.min_gpu_vdd_mv:.0f}" if snap.min_gpu_vdd_mv is not None else "—"
            gv_max = f"{snap.max_gpu_vdd_mv:.0f}" if snap.max_gpu_vdd_mv is not None else "—"
            self._st_gpu_vdd.set_text(gv)
            self._st_gpu_vdd_sub.set_text(f"Min/Max: {gv_min}/{gv_max} mV")

            gp = f"{snap.live_gpu_w:.1f}" if snap.live_gpu_w is not None else "—"
            gc = f"{snap.live_gpu_cap_w:.0f}" if snap.live_gpu_cap_w is not None else "—"
            gpk = f"{snap.peak_gpu_w:.1f}" if snap.peak_gpu_w is not None else "—"
            self._st_gpu_pwr.set_text(f"{gp} / {gc} W")
            self._st_gpu_pwr_sub.set_text(f"Peak: {gpk} W")

            ge = f"{snap.live_gpu_edge_c:.0f}" if snap.live_gpu_edge_c is not None else "—"
            gh = f"{snap.live_gpu_hot_c:.0f}" if snap.live_gpu_hot_c is not None else "—"
            self._st_gpu_tmp.set_text(f"{ge} / {gh} °C")
            self._st_gpu_tmp_sub.set_text(
                f"Load: {snap.live_gpu_busy_pct or 0}% • VRAM: {snap.live_gpu_vram_mb or 0:.0f} MB"
            )
        else:
            self._st_gpu_clk.set_text("D3cold Sleep")
            self._st_gpu_clk_sub.set_text("GPU not woken by CPU test")
            self._st_gpu_vdd.set_text("Sleeping")
            self._st_gpu_vdd_sub.set_text("0 mV")
            self._st_gpu_pwr.set_text("0.0 W")
            self._st_gpu_pwr_sub.set_text("Idle power saved")
            self._st_gpu_tmp.set_text("Sleeping")
            self._st_gpu_tmp_sub.set_text("Idle")

        cavg = f"{snap.live_cpu_avg_mhz:.0f}" if snap.live_cpu_avg_mhz is not None else "—"
        cmax = f"{snap.live_cpu_max_mhz}" if snap.live_cpu_max_mhz is not None else "—"
        c_avg_run = f"{snap.avg_cpu_clk_mhz:.0f}" if snap.avg_cpu_clk_mhz is not None else "—"
        self._st_cpu_clk.set_text(f"{cavg} / peak {cmax} MHz")
        self._st_cpu_clk_sub.set_text(f"Run Avg: {c_avg_run} MHz • {snap.cpu_limiter_status}")

        cv = f"{snap.live_cpu_vcore_mv:.0f} mV" if snap.live_cpu_vcore_mv is not None else "—"
        cv_min = f"{snap.min_cpu_vcore_mv:.0f}" if snap.min_cpu_vcore_mv is not None else "—"
        cv_max = f"{snap.max_cpu_vcore_mv:.0f}" if snap.max_cpu_vcore_mv is not None else "—"
        self._st_cpu_vdd.set_text(cv)
        self._st_cpu_vdd_sub.set_text(f"Min/Max: {cv_min}/{cv_max} mV")

        cpwr = f"{snap.live_cpu_w:.1f} W" if snap.live_cpu_w is not None else "—"
        ctmp = f"{snap.live_cpu_temp_c:.0f}°C" if snap.live_cpu_temp_c is not None else "—"
        cpk_w = f"{snap.peak_cpu_w:.1f}" if snap.peak_cpu_w is not None else "—"
        cpk_t = f"{snap.peak_cpu_temp_c:.0f}" if snap.peak_cpu_temp_c is not None else "—"
        self._st_cpu_pwr.set_text(f"{cpwr} • {ctmp}")
        self._st_cpu_pwr_sub.set_text(f"Peak: {cpk_w}W / {cpk_t}°C")

        f1 = f"{snap.live_fan1_rpm}" if snap.live_fan1_rpm is not None else "—"
        f2 = f"{snap.live_fan2_rpm}" if snap.live_fan2_rpm is not None else "—"
        sp = f"{snap.live_sys_power_w:.1f}" if snap.live_sys_power_w is not None else "—"
        self._st_fans.set_text(f"{f1}/{f2} RPM")
        self._st_fans_sub.set_text(f"PSTR: {sp}W • Ch: {snap.live_chassis_temp_c or '—'}°C")

        self._stress_chart.update_series(snap.series, snap.mode)

        self._stress_lbl_art.set_text(f"{snap.artifact_pixels} px")
        self._stress_lbl_art_sub.set_text(
            f"Max delta: {snap.max_pixel_delta} • {snap.gpu_frames} frames ({snap.gpu_passes} passes)"
        )
        self._stress_lbl_vram.set_text(f"{snap.vram_errors} / {snap.alu_errors}")
        vram_tag = f"{snap.vram_mb} MB SSBO" if snap.vram_mb > 0 else "SSBO not used"
        self._stress_lbl_vram_sub.set_text(f"{vram_tag} • GL err: {snap.gl_errors}")
        k_cnt = len(snap.kernel_errors)
        self._stress_lbl_cpu.set_text(f"{snap.cpu_errors} / {k_cnt}")
        k_txt = "dmesg clean" if k_cnt == 0 else f"{k_cnt} dmesg fault(s)!"
        self._stress_lbl_cpu_sub.set_text(f"{snap.cpu_passes} CPU passes • {k_txt}")

        fps_s = f"{snap.fps:.1f} fps" if snap.fps > 0 else f"{snap.gpu_passes + snap.cpu_passes} passes"
        self._stress_lbl_perf.set_text(fps_s)
        ge_s = f"{snap.peak_gpu_edge_c:.0f}" if snap.peak_gpu_edge_c is not None else "—"
        gh_s = f"{snap.peak_gpu_hot_c:.0f}" if snap.peak_gpu_hot_c is not None else "—"
        cp_s = f"{snap.peak_cpu_temp_c:.0f}" if snap.peak_cpu_temp_c is not None else "—"
        self._stress_lbl_perf_sub.set_text(f"Peaks: GPU {ge_s}/{gh_s}°C • CPU {cp_s}°C")

        self._refresh_uv_advisor_banners()


class UndervoltApp(Adw.Application):
    def __init__(
        self,
        app_id: str = APP_ID,
        flags: Gio.ApplicationFlags = Gio.ApplicationFlags.FLAGS_NONE,
        enable_tray: bool = False,
        start_hidden: bool = False,
    ) -> None:
        super().__init__(application_id=app_id, flags=flags)
        self._enable_tray = enable_tray
        self._start_hidden = start_hidden and enable_tray
        self._tray_proc: subprocess.Popen[bytes] | None = None
        self._stopping_tray = False
        self._preset_state_action: Gio.SimpleAction | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS_DATA)
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
        self._add_actions()
        if self._enable_tray:
            self._start_tray()

    def _add_actions(self) -> None:
        act_show = Gio.SimpleAction.new("show", None)
        act_show.connect("activate", lambda *_a: self._main_window().show_from_tray())
        act_quit = Gio.SimpleAction.new("quit", None)
        act_quit.connect("activate", lambda *_a: self.quit_fully())
        act_apply = Gio.SimpleAction.new("apply-preset", GLib.VariantType.new("s"))
        act_apply.connect(
            "activate", lambda _a, param: self._main_window().apply_master_preset(param.get_string())
        )
        act_state = Gio.SimpleAction.new_stateful("current-preset", None, GLib.Variant("s", "unknown"))
        # Read-only mirror for the tray: remote state changes are ignored.
        act_state.connect("change-state", lambda *_a: None)
        act_state.connect("activate", lambda *_a: None)
        self._preset_state_action = act_state
        for act in (act_show, act_quit, act_apply, act_state):
            self.add_action(act)
        self.set_accels_for_action("app.quit", ["<Control>q"])

    def set_current_preset_state(self, value: str) -> None:
        # An unchanged value emits no signal: after a refused switch the tray reverts
        # its clicked item itself (Tray._resync).
        act = self._preset_state_action
        if act is not None and act.get_state().get_string() != value:
            act.set_state(GLib.Variant("s", value))

    def _start_tray(self) -> None:
        root = str(Path(__file__).resolve().parent.parent)
        env = dict(os.environ)
        env.pop("LD_PRELOAD", None)
        env["DISABLE_MANGOHUD"] = "1"
        env["MANGOHUD"] = "0"
        env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        try:
            self._tray_proc = subprocess.Popen(
                [sys.executable, "-m", "radeon5300m_uv.tray", "--app-id", self.get_application_id()],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            print(f"Tray not started: {exc}", file=sys.stderr)
            self._tray_proc = None
            return
        GLib.child_watch_add(GLib.PRIORITY_DEFAULT, self._tray_proc.pid, self._on_tray_exited)

    def _on_tray_exited(self, _pid: int, _status: int) -> None:
        """The tray process ended (no StatusNotifierWatcher, crash): never leave the app invisible."""
        if self._stopping_tray:
            return
        self._tray_proc = None
        win = self._main_window()
        if not win.is_visible():
            win.show_from_tray()

    def tray_running(self) -> bool:
        return self._tray_proc is not None and self._tray_proc.poll() is None

    def _stop_tray(self) -> None:
        self._stopping_tray = True
        proc = self._tray_proc
        self._tray_proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _main_window(self) -> MainWindow:
        for win in self.get_windows():
            if isinstance(win, MainWindow):
                return win
        return MainWindow(self)

    def quit_fully(self) -> None:
        for win in list(self.get_windows()):
            if isinstance(win, MainWindow):
                win.shutdown_cleanup()
        self._stop_tray()
        self.quit()

    def do_shutdown(self) -> None:
        self._stop_tray()
        Adw.Application.do_shutdown(self)

    def do_activate(self) -> None:
        win = self._main_window()
        if self._start_hidden:
            # Only the first activation (login autostart) stays hidden; launching
            # the app again from the menu opens the window.
            self._start_hidden = False
            win.start_hidden_in_tray()
            GLib.timeout_add_seconds(8, self._show_if_tray_missing)
            return
        win.show_from_tray()

    def _show_if_tray_missing(self) -> bool:
        if not self.tray_running():
            self._main_window().show_from_tray()
        return False


def run_gui(argv: list[str] | None = None, background: bool = False) -> int:
    app = UndervoltApp(
        enable_tray=os.environ.get("RADEON_UV_NO_TRAY") != "1",
        start_hidden=background,
    )
    return app.run(argv if argv is not None else [])
