"""CLI entry point and GUI launcher for Radeon Pro 5300M Undervolt."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import sys
from pathlib import Path

from radeon5300m_uv import (
    apply_helper,
    benchmark,
    cpu_control,
    gpu_fan_boost,
    pptable,
    sensors,
    stress_test,
    system_control,
    vf_probe,
)


def cmd_inspect(wake: bool = False) -> int:
    try:
        stock_bytes = pptable.load_stock_bytes()
        stock_sha = pptable.sha256_hex(stock_bytes)
    except FileNotFoundError:
        stock_bytes = None
        stock_sha = None

    ctx = sensors.open_gpu_wake_handle() if wake else contextlib.nullcontext()
    with ctx:
        tel = sensors.read_telemetry(stock_sha256=stock_sha)
        if tel.error:
            print(f"Error: {tel.error}", file=sys.stderr)
            return 1

        print("=== AMD Radeon Pro 5300M (Navi 14) ===")
        print(f"PCI: {tel.pci_addr} | DRM: {tel.drm_card or '—'} | VBIOS: {tel.vbios_version or '—'}")
        if tel.is_sleeping:
            print(
                f"Runtime PM: {tel.runtime_status or 'suspended'} "
                "(D3cold — sleeping; idle power saved)"
            )
            print(
                f"Kernel amdgpu: ppfeaturemask={tel.ppfeaturemask or '—'} "
                f"(OverDrive={'enabled' if tel.overdrive_unlocked else 'disabled'}), "
                f"pp_od_clk_voltage={'present' if tel.od_sysfs_exists else 'absent'}"
            )
            boot_st = pptable.read_gpu_boot_persist_status()
            bp_txt = (
                f"ON ({boot_st.get('preset') or 'Custom'})"
                if boot_st.get("enabled")
                else "OFF (session RAM only)"
            )
            print(f"Boot Persist: {bp_txt}")
            print(
                "dGPU is sleeping in D3cold. Run `./radeon5300m-uv --inspect --wake` "
                "to briefly wake the GPU via DRM render node and decode pp_table."
            )
            return 0

        print(f"Runtime PM: {tel.runtime_status or 'active'}")
        vdd_s = f"{tel.vddgfx_mv:.0f} mV" if tel.vddgfx_mv is not None else "—"
        gfx_s = f"{tel.gfx_mhz} MHz" if tel.gfx_mhz is not None else "—"
        mem_s = f"{tel.mem_mhz} MHz" if tel.mem_mhz is not None else "—"
        pwr_s = f"{tel.power_w:.1f} W" if tel.power_w is not None else "—"
        cap_s = f"{tel.power_cap_w:.0f} W" if tel.power_cap_w is not None else "—"
        te_s = f"{tel.temp_edge_c:.0f} °C" if tel.temp_edge_c is not None else "—"
        tj_s = f"{tel.temp_junction_c:.0f} °C" if tel.temp_junction_c is not None else "—"
        busy_s = f"{tel.gpu_busy_percent}%" if tel.gpu_busy_percent is not None else "—"
        vram_s = (
            f"{tel.vram_used_mb:.0f} / {tel.vram_total_mb:.0f} MB"
            if tel.vram_used_mb is not None and tel.vram_total_mb is not None
            else "—"
        )
        prof_s = tel.power_profile_mode or "—"

        print(f"Sensors: VDDGFX={vdd_s}, GFXCLK={gfx_s}, MCLK={mem_s}, Load={busy_s}")
        print(f"Power/Thermal: Power={pwr_s} (Cap={cap_s}), Edge={te_s}, Hotspot={tj_s}")
        print(f"Memory/Mode: VRAM={vram_s}, Profile={prof_s}")
        print(
            f"Kernel amdgpu: ppfeaturemask={tel.ppfeaturemask or '—'} "
            f"(OverDrive={'enabled' if tel.overdrive_unlocked else 'disabled'}), "
            f"pp_od_clk_voltage={'present' if tel.od_sysfs_exists else 'absent'}"
        )

        live_bytes = tel.live_pp_bytes
        if live_bytes is None:
            live_bytes = sensors.read_live_pp_table_bytes()
        if live_bytes is None:
            print("Failed to read pp_table from sysfs.")
            return 1

    cfg = pptable.parse_pp_table(live_bytes)
    _pkey, plabel = pptable.identify_gpu_preset(cfg)
    status_label = "STOCK" if tel.is_stock else ("MODIFIED" if tel.is_stock is False else "UNKNOWN")
    boot_st = pptable.read_gpu_boot_persist_status()
    bp_txt = f"ON ({boot_st.get('preset') or 'Custom'})" if boot_st.get("enabled") else "OFF (session RAM only)"
    print(f"\n=== Decoded PowerPlay Table ({len(live_bytes)} bytes) ===")
    print(f"Status: {status_label} | Matched Preset: {plabel} | Boot Persist: {bp_txt}")
    print(f"SHA-256: {tel.live_pp_sha256}")
    print(f"MaxVoltageGfx: {cfg.max_voltage_gfx_mv:.1f} mV (MinVoltageGfx: {cfg.min_voltage_gfx_mv:.1f} mV)")
    print(f"MaxVoltageSoc: {cfg.max_voltage_soc_mv:.1f} mV")
    print(f"StaticVoltageOffset[GFX]: {cfg.static_voltage_offset_gfx_mv:.1f} mV")
    print(f"FreqTableGfx: 300..{cfg.max_gfx_clock_mhz} MHz")
    print(f"FreqTableUclk[3] (MEM DPM 3): {cfg.mem_dpm3_clock_mhz} MHz")
    print(f"SocketPowerLimitAc: {cfg.power_limit_w} W | TdcLimitGfx: {cfg.tdc_limit_gfx_a} A")
    print(
        f"VoltageMode: {cfg.voltage_mode} | "
        f"SsCurve: a={cfg.ss_curve_a}, b={cfg.ss_curve_b}, c={cfg.ss_curve_c}"
    )
    print(
        f"OverrideAvfsGb: {cfg.override_avfs_gb} | "
        f"qAvfsGb: a={cfg.avfs_gb_a}, b={cfg.avfs_gb_b}, c={cfg.avfs_gb_c}"
    )
    print(f"OverDrive caps[0..8]: {'enabled' if cfg.unlock_overdrive_caps else 'disabled (0)'}")
    return 0


def cmd_export_bin(out_path: Path, preset_key: str) -> int:
    if preset_key not in pptable.PRESETS:
        avail = ", ".join(pptable.PRESETS.keys())
        print(f"Unknown preset '{preset_key}'. Available: {avail}", file=sys.stderr)
        return 1

    stock_bytes = pptable.load_stock_bytes()
    cfg = pptable.PRESETS[preset_key].config
    new_bytes = pptable.apply_config_to_bytes(stock_bytes, cfg)
    pptable.validate_binary_against_stock(stock_bytes, new_bytes)
    out_path.write_bytes(new_bytes)
    print(
        f"Exported validated binary {out_path} ({len(new_bytes)} bytes, preset '{preset_key}'). "
        "No changes written to /sys."
    )
    return 0


def cmd_inspect_cpu() -> int:
    """Print live CPU telemetry, RAPL limits, TuneD profile, and persisted config."""
    tel = cpu_control.CpuTelemetryReader().read()
    print("=== Intel Core i7-9750H (Coffee Lake-H) CPU Status ===")
    avg_s = f"{tel.avg_cur_mhz:.0f} MHz" if tel.avg_cur_mhz is not None else "—"
    min_s = f"{tel.min_cur_mhz}" if tel.min_cur_mhz is not None else "—"
    max_s = f"{tel.max_cur_mhz}" if tel.max_cur_mhz is not None else "—"
    smax_s = f"{tel.scaling_max_mhz} MHz" if tel.scaling_max_mhz is not None else "—"
    cmax_s = f"{tel.cpuinfo_max_mhz} MHz" if tel.cpuinfo_max_mhz is not None else "—"
    base_s = f"{tel.base_freq_mhz} MHz" if tel.base_freq_mhz is not None else "—"
    print(f"Clocks ({len(tel.core_cur_mhz)} threads): Avg={avg_s}, Min..Max={min_s}..{max_s} MHz")
    print(f"Limits: scaling_max={smax_s} / hw_max={cmax_s} (base={base_s})")

    turbo_s = "ON (no_turbo=0)" if tel.turbo_enabled else ("OFF (no_turbo=1)" if tel.turbo_enabled is False else "—")
    hwp_s = "ON" if tel.hwp_dynamic_boost else ("OFF" if tel.hwp_dynamic_boost is False else "—")
    print(
        f"P-State: Turbo={turbo_s}, HWP_DynBoost={hwp_s}, "
        f"Perf={tel.min_perf_pct}%..{tel.max_perf_pct}%"
    )
    print(
        f"Scheduler: Governor={tel.governor or '—'}, EPP={tel.epp or '—'}, "
        f"TuneD={tel.tuned_profile or '—'}"
    )

    pl1_s = f"{tel.pl1_watts:.0f} W" if tel.pl1_watts is not None else "—"
    pl2_s = f"{tel.pl2_watts:.0f} W" if tel.pl2_watts is not None else "—"
    win_s = f"{tel.pl1_window_s:.1f} s" if tel.pl1_window_s is not None else "—"
    pwr_s = f"{tel.pkg_power_w:.1f} W" if tel.pkg_power_w is not None else "—"
    vcore_s = f"{tel.vcore_mv:.0f} mV" if tel.vcore_mv is not None else "—"
    temp_s = f"{tel.pkg_temp_c:.1f} °C" if tel.pkg_temp_c is not None else "—"
    _ckey, cp_label = cpu_control.identify_cpu_preset(cpu_control.read_live_cpu_config())
    print(
        f"RAPL & Thermal: PkgPower={pwr_s}, Vcore={vcore_s}, "
        f"PL1={pl1_s} (tau={win_s}), PL2={pl2_s}, PkgTemp={temp_s}"
    )
    print(f"Active CPU Preset: {cp_label}")

    zp_s = "active" if tel.zonepowerd_active else ("inactive" if tel.zonepowerd_active is False else "unknown")
    print(
        f"T2 SMC / ZonePower: service={zp_s}, smc_cpu_floor={tel.smc_cpu_floor or '—'}, "
        f"smc_plimit_raw={tel.smc_plimit_raw or '—'}"
    )
    if tel.zonepowerd_stale_cap:
        print(
            "WARNING: t2-zonepowerd appears to hold a stale 2.6 GHz cap while SMC plimit is 0. "
            "Restart t2-zonepowerd.service after setting no_turbo=0."
        )

    persisted = cpu_control.read_persisted_cpu_config()
    if persisted is not None:
        print(
            f"\nPersisted config ({cpu_control.CPU_CONF_PATH}): "
            f"PL1={persisted.pl1_watts}W, PL2={persisted.pl2_watts}W, "
            f"Turbo={'ON' if persisted.turbo_enabled else 'OFF'}, "
            f"Perf={persisted.min_perf_pct}%..{persisted.max_perf_pct}%, "
            f"Gov={persisted.governor}, EPP={persisted.epp}, TuneD={persisted.tuned_profile}"
        )
    else:
        print(f"\nPersisted config ({cpu_control.CPU_CONF_PATH}): absent")
    return 0


def cmd_inspect_system() -> int:
    """Print live fan RPM, chassis temp, battery charge limit, GameMode, and MangoHud status."""
    tel = system_control.SystemTelemetryReader().read()
    fan_cfg = system_control.read_live_fan_config()
    print("=== MacBookPro16,1 Fans, Battery & Gaming Status ===")
    f1_s = f"{tel.fan1_rpm} RPM ({tel.fan1_pct}%)" if tel.fan1_rpm is not None else "—"
    f2_s = f"{tel.fan2_rpm} RPM ({tel.fan2_pct}%)" if tel.fan2_rpm is not None else "—"
    svc_s = (
        "active"
        if tel.fancontrol_service_active
        else ("inactive" if tel.fancontrol_service_active is False else "unknown")
    )
    print(f"Fans: L={f1_s}, R={f2_s} | t2-fancontrol={svc_s}")

    ch_s = f"{tel.chassis_mean_temp_c:.1f} °C" if tel.chassis_mean_temp_c is not None else "—"
    hot_s = (
        f"{tel.hottest_smc_label}={tel.hottest_smc_temp_c:.1f} °C"
        if tel.hottest_smc_temp_c is not None
        else "—"
    )
    pwr_s = f"{tel.sys_power_w:.1f} W" if tel.sys_power_w is not None else "—"
    print(f"Thermal / System: ChassisMean={ch_s}, Hottest={hot_s}, TotalPower(PSTR)={pwr_s}")

    mode_s = "custom curve" if fan_cfg.automatic_control_enabled else "native Apple SMC"
    _fkey, fan_label = system_control.identify_fan_preset(fan_cfg)
    bak_s = "present" if tel.fan_backup_exists else "absent"
    print(
        f"Fan Config ({system_control.FAN_CONF_PATH}): preset={fan_label}, mode={mode_s}, "
        f"target={fan_cfg.system_temp_target_c}°C, overrun={fan_cfg.system_cooling_time_s}s, "
        f"curve={fan_cfg.curve_t1}:{fan_cfg.curve_s1},{fan_cfg.curve_t2}:{fan_cfg.curve_s2},"
        f"{fan_cfg.curve_t3}:{fan_cfg.curve_s3}, backup={bak_s}"
    )
    boost_svc = "active" if gpu_fan_boost.is_user_service_active() else "inactive"
    boost_st = gpu_fan_boost.read_runtime_status_file()
    boost_phase = boost_st.phase if boost_st else "—"
    print(f"GPU Wake Fan Pre-Ramp: service={boost_svc}, phase={boost_phase}")

    cap_s = f"{tel.battery_capacity_pct}%" if tel.battery_capacity_pct is not None else "—"
    lim_s = (
        f"{tel.battery_charge_end_threshold}%"
        if tel.battery_charge_end_threshold is not None
        else "—"
    )
    cal_s = (
        "calibration (limit lifted)"
        if tel.battery_limit_suspended
        else ("normal" if tel.battery_limit_suspended is False else "—")
    )
    print(
        f"Battery (BAT0): Charge={cap_s} ({tel.battery_status or '—'}), "
        f"Limit={lim_s}, State={cal_s}"
    )

    gm_s = (
        "active"
        if tel.gamemode_active
        else ("ready (idle)" if tel.gamemode_active is False else "unavailable")
    )
    mh_s = "configured" if tel.mangohud_configured else "missing"
    print(f"Gaming Tools: GameMode={gm_s}, MangoHud={mh_s}")
    return 0


def cmd_check_gui() -> int:
    from radeon5300m_uv import gui

    if gui.Gtk.init_check() and gui.Gdk.Display.get_default() is not None:
        gui.Adw.init()
        app = gui.UndervoltApp(
            app_id="local.radeon5300m.checkgui",
            flags=gui.Gio.ApplicationFlags.NON_UNIQUE,
        )

        def _on_activate(a: object) -> None:
            win = gui.MainWindow(app)
            for section in ("uv", "avfs", "profiles", "cpu", "system", "stress"):
                win._select_section(section)
            win.close()
            app.quit()

        app.connect("activate", _on_activate)
        rc = app.run([])
        if rc != 0:
            return rc
        print("GUI_CHECK_OK (display)")
    else:
        assert hasattr(gui, "MainWindow") and hasattr(gui, "VfCurveWidget")
        print("GUI_CHECK_OK (headless imports)")
    return 0


def cmd_stress(
    mode: str,
    duration_s: int,
    intensity: str,
    vram_mb: int,
    threads: int,
    thermal_auto_stop: bool,
) -> int:
    cfg = stress_test.StressConfig(
        mode=mode,
        duration_s=duration_s,
        intensity=intensity,
        vram_mb=vram_mb,
        threads=threads,
        thermal_auto_stop=thermal_auto_stop,
    )
    errors = stress_test.validate_stress_config(cfg)
    if errors:
        print(f"Error: {errors[0]}", file=sys.stderr)
        return 1
    return stress_test.run_stress_cli(cfg)


def _preset_label(wake_gpu: bool) -> str:
    """`<GPU preset> / <CPU preset>` from live configs; 'Custom' where unknown."""
    gpu_title = "Custom"
    try:
        ctx = sensors.open_gpu_wake_handle() if wake_gpu else contextlib.nullcontext()
        with ctx:
            raw = sensors.read_live_pp_table_bytes()
        if raw is not None:
            _k, gpu_title = pptable.identify_gpu_preset(pptable.parse_pp_table(raw))
    except Exception:
        gpu_title = "Custom"
    try:
        _k, cpu_title = cpu_control.identify_cpu_preset(cpu_control.read_live_cpu_config())
    except Exception:
        cpu_title = "Custom"
    return f"{gpu_title} / {cpu_title}"


def _fmt(v: float | None, spec: str = ".0f", unit: str = "") -> str:
    return f"{v:{spec}}{unit}" if v is not None else "—"


def print_bench_result(r: benchmark.BenchResult) -> None:
    rows = [
        ("Preset", r.preset),
        ("Mode", r.mode),
        ("GPU FPS", _fmt(r.gpu_fps, ".1f")),
        ("FPS 1% low", _fmt(r.fps_1pct_low, ".1f")),
        ("CPU ops/s", _fmt(r.cpu_ops_s, ".2f")),
        ("Score", _fmt(r.score, ".1f")),
        ("GPU FPS per W", _fmt(r.gpu_fps_per_w, ".2f")),
        ("Score per total W", _fmt(r.score_per_total_w, ".2f")),
        ("Sustained ratio (last/first 25%)", _fmt(r.sustained_ratio, ".2f")),
        ("Avg GPU clock", _fmt(r.avg_gpu_mhz, ".0f", " MHz")),
        ("Avg CPU clock", _fmt(r.avg_cpu_mhz, ".0f", " MHz")),
        ("Avg GPU voltage", _fmt(r.avg_gpu_mv, ".0f", " mV")),
        ("Peak GPU hotspot", _fmt(r.peak_gpu_hot_c, ".0f", " °C")),
        ("Peak CPU", _fmt(r.peak_cpu_c, ".0f", " °C")),
        ("Avg fan", _fmt(r.avg_fan_rpm, ".0f", " RPM")),
        ("CPU samples <=1 GHz", _fmt(r.cpu_800mhz_pct, ".1f", " %")),
        ("SMC plimit active", _fmt(r.plimit_pct, ".1f", " %")),
        ("Zone avg over limit", _fmt(r.over_budget_pct, ".1f", " %")),
        ("Start SMC zone limit", _fmt(r.start_zone_limit_w, ".1f", " W")),
        ("Hardware errors", str(r.errors)),
    ]
    width = max(len(k) for k, _ in rows)
    for k, v in rows:
        print(f"{k:<{width}}  {v}")


def cmd_benchmark(mode: str, duration_s: int) -> int:
    if duration_s <= 0:
        print("Error: --benchmark needs a positive --duration.", file=sys.stderr)
        return 1
    refusal = apply_helper.override_boot_refusal("a benchmark")
    if refusal is not None:
        print(f"Error: {refusal}", file=sys.stderr)
        return 1
    label = _preset_label(wake_gpu=mode != "cpu")
    print(f"=== Benchmark: {mode} | {duration_s}s | {label} ===", flush=True)
    result, snap = benchmark.run_benchmark_with_snapshot(mode, duration_s, label)
    if snap.state in ("ERROR", "READY"):
        print(f"Error: {snap.stop_reason or 'benchmark did not start'}", file=sys.stderr)
        return 1
    print_bench_result(result)
    stress_test.append_stress_history(snap, label, perf=dataclasses.asdict(result))
    print(f"Result: {snap.state} ({snap.elapsed_s:.1f}s)")
    return 2 if result.errors > 0 else 0


def cmd_measure_vf(duration_s: int) -> int:
    """Read-only: apply load, sample the real V/F curve. Never writes a GPU table."""
    if duration_s <= 0:
        print("Error: --measure-vf needs a positive --duration.", file=sys.stderr)
        return 1
    refusal = apply_helper.override_boot_refusal("a V/F measurement")
    if refusal is not None:
        print(f"Error: {refusal}", file=sys.stderr)
        return 1
    print(f"=== Measure V/F curve | {duration_s}s ===", flush=True)
    try:
        bins = vf_probe.measure_curve(duration_s)
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if not bins:
        print("Error: no active samples (GPU idle or telemetry unavailable).", file=sys.stderr)
        return 1
    print(f"{'MHz':>6}  {'samples':>7}  {'median mV':>9}  {'p95 mV':>6}  {'max mV':>6}")
    for b in bins:
        print(f"{b.mhz:>6}  {b.samples:>7}  {b.median_mv:>9}  {b.p95_mv:>6}  {b.max_mv:>6}")
    return 0


def cmd_compare() -> int:
    pair = benchmark.latest_pair(stress_test.load_stress_history())
    if pair is None:
        print("Need at least two stored benchmark runs of the same mode.", file=sys.stderr)
        return 1
    a, b = pair
    c = benchmark.compare_results(a, b)
    print(f"A (older): {a.preset}  score={a.score:.1f}  1% low={a.fps_1pct_low:.1f}")
    print(f"B (newer): {b.preset}  score={b.score:.1f}  1% low={b.fps_1pct_low:.1f}")
    winner = {"a": f"A ({a.preset})", "b": f"B ({b.preset})"}.get(c.winner or "", "none")
    print(f"Comparable: {'yes' if c.comparable else 'NO'} | Winner: {winner}")
    for reason in c.reasons:
        print(f"- {reason}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="radeon5300m-uv",
        description="Undervolt and power-limit editor for AMD Radeon Pro 5300M (Linux).",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Show live GPU sensors and decoded pp_table (read-only).",
    )
    parser.add_argument(
        "--wake",
        action="store_true",
        help="Used with --inspect to briefly wake a sleeping dGPU via its DRM render node.",
    )
    parser.add_argument(
        "--inspect-cpu",
        action="store_true",
        help="Show live CPU clocks, Vcore, RAPL power limits, TuneD profile, and T2 SMC status (read-only).",
    )
    parser.add_argument(
        "--inspect-system",
        action="store_true",
        help="Show live fan speeds, GPU Pre-Ramp status, chassis temps, battery limit, GameMode, and MangoHud.",
    )
    parser.add_argument(
        "--export-bin",
        type=Path,
        default=None,
        help="Export a validated pp_table binary to disk without applying to GPU (Dry-Run).",
    )
    parser.add_argument(
        "--preset",
        default="balanced",
        choices=list(pptable.PRESETS.keys()),
        help="Preset used by --export-bin (default: balanced).",
    )
    parser.add_argument(
        "--stress",
        default=None,
        choices=sorted(stress_test.STRESS_MODE_KEYS),
        help="Run a headless hardware stability / artifact stress test.",
    )
    parser.add_argument(
        "--stress-cpu",
        default=None,
        choices=list(stress_test.CPU_CLI_MODE_MAP.keys()),
        help="Run a dedicated CPU stress test without waking a sleeping dGPU.",
    )
    parser.add_argument(
        "--threads",
        type=int,
        default=0,
        help="Worker thread count for CPU / Combined stress modes (0 = auto; default: 0).",
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=None,
        help="Stress test duration in seconds (0 = continuous until Ctrl+C; default: 30, "
        "120 for --benchmark).",
    )
    parser.add_argument(
        "--intensity",
        default="high",
        choices=list(stress_test.INTENSITY_LEVELS.keys()),
        help="Stress test intensity (default: high).",
    )
    parser.add_argument(
        "--vram-mb",
        type=int,
        default=256,
        help="VRAM buffer size in MB for --stress vram/gpu_all/combined (default: 256).",
    )
    parser.add_argument(
        "--no-thermal-stop",
        action="store_true",
        help="Disable thermal emergency auto-stop during --stress.",
    )
    parser.add_argument(
        "--benchmark",
        default=None,
        choices=sorted(benchmark.BENCH_MODES),
        help="Run a scored benchmark (uses --duration, default 120 s) and store it in history.",
    )
    parser.add_argument(
        "--measure-vf",
        action="store_true",
        help="Apply stepped shader load and print the measured V/F curve (read-only; uses "
        "--duration, default 40 s).",
    )
    parser.add_argument(
        "--compare",
        action="store_true",
        help="Compare the latest two stored benchmark runs of the same mode.",
    )
    parser.add_argument(
        "--background",
        action="store_true",
        help="Start the GUI hidden in the tray (used by the login autostart entry).",
    )
    parser.add_argument(
        "--check-gui",
        action="store_true",
        help="Verify GTK4/Libadwaita initialization without starting the main loop.",
    )
    args = parser.parse_args(argv)
    if args.duration is None:
        args.duration = 120 if args.benchmark else 40 if args.measure_vf else 30

    if args.inspect:
        return cmd_inspect(wake=args.wake)
    if args.inspect_cpu:
        return cmd_inspect_cpu()
    if args.inspect_system:
        return cmd_inspect_system()
    if args.export_bin is not None:
        return cmd_export_bin(args.export_bin, args.preset)
    if args.compare:
        return cmd_compare()
    if args.measure_vf:
        return cmd_measure_vf(args.duration)
    if args.benchmark is not None:
        return cmd_benchmark(args.benchmark, args.duration)
    if args.stress_cpu is not None:
        return cmd_stress(
            mode=stress_test.CPU_CLI_MODE_MAP[args.stress_cpu],
            duration_s=args.duration,
            intensity=args.intensity,
            vram_mb=args.vram_mb,
            threads=args.threads,
            thermal_auto_stop=not args.no_thermal_stop,
        )
    if args.stress is not None:
        return cmd_stress(
            mode=args.stress,
            duration_s=args.duration,
            intensity=args.intensity,
            vram_mb=args.vram_mb,
            threads=args.threads,
            thermal_auto_stop=not args.no_thermal_stop,
        )
    if args.check_gui:
        return cmd_check_gui()

    from radeon5300m_uv import gui

    return gui.run_gui(background=args.background)
