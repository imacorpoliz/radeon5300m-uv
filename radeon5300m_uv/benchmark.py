"""Benchmark scoring and preset comparison for the CPU/GPU/fan tuning presets."""

from __future__ import annotations

import dataclasses
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from radeon5300m_uv import cpu_control, sensors, stress_test
from radeon5300m_uv.smc_zone import ZoneSample, read_zone

WARMUP_S = 5.0
SAMPLE_INTERVAL_S = 0.5
SCORE_BAND_PCT = 3.0
LOW_BAND_PCT = 3.0
CPU_800_BAND_PP = 1.0
START_LIMIT_TOLERANCE_W = 5.0
GATED_GPU_MHZ = 150
GATED_GPU_MV = 500
LOW_CPU_MHZ = 1000

BENCH_MODES: dict[str, str] = {"gpu": "shader", "cpu": "cpu_all", "combined": "combined"}


@dataclass
class BenchSample:
    elapsed_s: float
    frames: int
    cpu_passes: int
    gpu_w: float | None = None
    cpu_w: float | None = None
    total_w: float | None = None
    gpu_mhz: float | None = None
    cpu_mhz: float | None = None
    gpu_mv: float | None = None
    gpu_hot_c: float | None = None
    cpu_c: float | None = None
    fan_rpm: float | None = None
    zone: ZoneSample | None = None


@dataclass
class BenchResult:
    preset: str
    mode: str  # "gpu" | "cpu" | "combined"
    gpu_fps: float
    fps_1pct_low: float
    cpu_ops_s: float
    score: float
    gpu_fps_per_w: float
    score_per_total_w: float
    sustained_ratio: float
    avg_gpu_mhz: float | None
    avg_cpu_mhz: float | None
    avg_gpu_mv: float | None
    peak_gpu_hot_c: float | None
    peak_cpu_c: float | None
    avg_fan_rpm: float | None
    cpu_800mhz_pct: float
    plimit_pct: float
    over_budget_pct: float
    start_zone_limit_w: float | None
    errors: int


@dataclass
class Comparison:
    winner: str | None  # "a", "b" or None
    comparable: bool
    reasons: list[str] = field(default_factory=list)


def _avg(vals: list[float]) -> float | None:
    return sum(vals) / len(vals) if vals else None


def _rate(samples: Sequence[BenchSample], attr: str) -> float | None:
    if len(samples) < 2:
        return None
    dt = samples[-1].elapsed_s - samples[0].elapsed_s
    if dt <= 0:
        return None
    return (getattr(samples[-1], attr) - getattr(samples[0], attr)) / dt


def _window_rate(samples: Sequence[BenchSample], attr: str, total: float, elapsed: float) -> float:
    """Work rate excluding the warm-up period when enough samples allow it."""
    warm = [s for s in samples if s.elapsed_s >= WARMUP_S]
    rate = _rate(warm, attr)
    if rate is None:
        rate = _rate(samples, attr)
    if rate is None:
        rate = total / elapsed if elapsed > 0 else 0.0
    return rate


def _sustained_ratio(samples: Sequence[BenchSample], attr: str) -> float:
    if len(samples) < 4:
        return 1.0
    t0, t1 = samples[0].elapsed_s, samples[-1].elapsed_s
    span = t1 - t0
    if span <= 0:
        return 1.0
    first = [s for s in samples if s.elapsed_s <= t0 + span * 0.25]
    last = [s for s in samples if s.elapsed_s >= t1 - span * 0.25]
    r_first, r_last = _rate(first, attr), _rate(last, attr)
    if r_first is None or r_last is None or r_first <= 0:
        return 1.0
    return r_last / r_first


def _bench_mode(snap_mode: str) -> str:
    norm = stress_test.normalize_mode(snap_mode)
    if norm == "combined":
        return "combined"
    return "gpu" if stress_test.needs_gpu(norm) else "cpu"


def score_run(samples: Sequence[BenchSample], snapshot: stress_test.StressSnapshot, preset: str) -> BenchResult:
    mode = _bench_mode(snapshot.mode)
    has_gpu = mode in ("gpu", "combined")
    elapsed = snapshot.elapsed_s

    gpu_fps = _window_rate(samples, "frames", snapshot.gpu_frames, elapsed) if has_gpu else 0.0
    cpu_ops = (
        _window_rate(samples, "cpu_passes", snapshot.cpu_passes, elapsed)
        if mode in ("cpu", "combined")
        else 0.0
    )
    p99 = snapshot.frame_ms_p99
    low = 1000.0 / p99 if p99 > 0 else 0.0
    if mode == "gpu":
        score = gpu_fps
    elif mode == "cpu":
        score = cpu_ops
    else:
        score = math.sqrt(gpu_fps * cpu_ops) if gpu_fps > 0 and cpu_ops > 0 else 0.0

    gpu_w = _avg([s.gpu_w for s in samples if s.gpu_w is not None])
    total_w = _avg([s.total_w for s in samples if s.total_w is not None])
    active = [
        s
        for s in samples
        if s.gpu_mhz is not None
        and s.gpu_mv is not None
        and s.gpu_mhz >= GATED_GPU_MHZ
        and s.gpu_mv >= GATED_GPU_MV
    ]
    cpu_mhz = [s.cpu_mhz for s in samples if s.cpu_mhz is not None]
    zones = [s.zone for s in samples if s.zone is not None]
    limits = [z.zone_limit_w for z in zones if z.zone_limit_w is not None]
    hot = [s.gpu_hot_c for s in samples if s.gpu_hot_c is not None]
    cpu_c = [s.cpu_c for s in samples if s.cpu_c is not None]

    def pct(n: int, d: int) -> float:
        return 100.0 * n / d if d else 0.0

    return BenchResult(
        preset=preset,
        mode=mode,
        gpu_fps=gpu_fps,
        fps_1pct_low=low,
        cpu_ops_s=cpu_ops,
        score=score,
        gpu_fps_per_w=gpu_fps / gpu_w if gpu_w else 0.0,
        score_per_total_w=score / total_w if total_w else 0.0,
        sustained_ratio=_sustained_ratio(samples, "frames" if has_gpu else "cpu_passes"),
        avg_gpu_mhz=_avg([s.gpu_mhz for s in active]),
        avg_cpu_mhz=_avg(cpu_mhz),
        avg_gpu_mv=_avg([s.gpu_mv for s in active]),
        peak_gpu_hot_c=max(hot) if hot else None,
        peak_cpu_c=max(cpu_c) if cpu_c else None,
        avg_fan_rpm=_avg([s.fan_rpm for s in samples if s.fan_rpm is not None]),
        cpu_800mhz_pct=(
            pct(sum(1 for m in cpu_mhz if m <= LOW_CPU_MHZ), len(cpu_mhz))
            if mode in ("cpu", "combined")
            else 0.0
        ),
        plimit_pct=pct(sum(1 for z in zones if z.plimit_active), len(zones)),
        over_budget_pct=pct(
            sum(
                1
                for z in zones
                if z.zone_avg_w is not None and z.zone_limit_w is not None and z.zone_avg_w > z.zone_limit_w
            ),
            len(zones),
        ),
        start_zone_limit_w=limits[0] if limits else None,
        errors=int(snapshot.total_hardware_errors),
    )


def compare_results(a: BenchResult, b: BenchResult) -> Comparison:
    """Compare two runs; winner is "a", "b" or None."""
    reasons: list[str] = []
    comparable = True
    if a.start_zone_limit_w is not None and b.start_zone_limit_w is not None:
        if abs(a.start_zone_limit_w - b.start_zone_limit_w) > START_LIMIT_TOLERANCE_W:
            comparable = False
            reasons.append(
                f"Start SMC zone limit differs by more than {START_LIMIT_TOLERANCE_W:.0f} W "
                f"({a.start_zone_limit_w:.1f} vs {b.start_zone_limit_w:.1f}): runs started at "
                "different thermal states."
            )

    if a.errors > 0 and b.errors > 0:
        reasons.append("Both runs had hardware errors: no winner.")
        return Comparison(None, comparable, reasons)
    if a.errors > 0 or b.errors > 0:
        bad, good = ("a", "b") if a.errors > 0 else ("b", "a")
        reasons.append(f"Run {bad} had hardware errors and cannot win.")
        return Comparison(good, comparable, reasons)
    if not comparable:
        return Comparison(None, False, reasons)

    top = max(a.score, b.score)
    if top <= 0:
        reasons.append("No score recorded.")
        return Comparison(None, True, reasons)
    diff = abs(a.score - b.score) / top * 100.0
    if diff >= SCORE_BAND_PCT:
        win = "a" if a.score > b.score else "b"
        reasons.append(f"Score differs by {diff:.1f}%: {win} is faster.")
        return Comparison(win, True, reasons)

    reasons.append(f"Scores within {SCORE_BAND_PCT:.0f}% ({diff:.1f}%).")
    low_top = max(a.fps_1pct_low, b.fps_1pct_low)
    if low_top > 0:
        low_diff = abs(a.fps_1pct_low - b.fps_1pct_low) / low_top * 100.0
        if low_diff > LOW_BAND_PCT:
            win = "a" if a.fps_1pct_low > b.fps_1pct_low else "b"
            reasons.append(f"Tie-break: 1% low differs by {low_diff:.1f}%: {win} wins.")
            return Comparison(win, True, reasons)
    cpu_work = a.mode != "gpu" and b.mode != "gpu"  # idle CPU is meaningless for GPU-only runs
    if cpu_work and abs(a.cpu_800mhz_pct - b.cpu_800mhz_pct) >= CPU_800_BAND_PP:
        win = "a" if a.cpu_800mhz_pct < b.cpu_800mhz_pct else "b"
        reasons.append(f"Tie-break: fewer CPU samples at 800 MHz: {win} wins.")
        return Comparison(win, True, reasons)
    reasons.append("No decisive difference.")
    return Comparison(None, True, reasons)


def result_from_perf(perf: dict[str, Any]) -> BenchResult | None:
    names = {f.name for f in dataclasses.fields(BenchResult)}
    try:
        return BenchResult(**{k: v for k, v in perf.items() if k in names})
    except TypeError:
        return None


def latest_pair(history: Sequence[dict[str, Any]]) -> tuple[BenchResult, BenchResult] | None:
    """Latest two stored benchmark runs of the newest run's mode, older first.

    History is newest-first (as stored by append_stress_history).
    """
    results = [
        r
        for e in history
        if isinstance(e.get("perf"), dict) and (r := result_from_perf(e["perf"])) is not None
    ]
    if not results:
        return None
    same = [r for r in results if r.mode == results[0].mode]
    if len(same) < 2:
        return None
    return same[1], same[0]


def _default_telemetry() -> Callable[[], dict[str, Any]]:
    from radeon5300m_uv import system_control  # noqa: PLC0415

    cpu_reader = cpu_control.CpuTelemetryReader()
    sys_reader = system_control.SystemTelemetryReader()

    def read() -> dict[str, Any]:
        return {
            "gpu_tel": sensors.read_telemetry(),
            "cpu_tel": cpu_reader.read(),
            "sys_tel": sys_reader.read(),
        }

    return read


def _sample_from(snap: stress_test.StressSnapshot, zone: ZoneSample | None) -> BenchSample:
    fans = [r for r in (snap.live_fan1_rpm, snap.live_fan2_rpm) if r is not None]
    total = snap.live_sys_power_w
    if total is None and zone is not None:
        total = zone.adapter_w
    return BenchSample(
        elapsed_s=snap.elapsed_s,
        frames=snap.gpu_frames,
        cpu_passes=snap.cpu_passes,
        gpu_w=snap.live_gpu_w,
        cpu_w=snap.live_cpu_w,
        total_w=total,
        gpu_mhz=snap.live_gpu_clk_mhz,
        cpu_mhz=snap.live_cpu_avg_mhz,
        gpu_mv=snap.live_gpu_vdd_mv,
        gpu_hot_c=snap.live_gpu_hot_c,
        cpu_c=snap.live_cpu_temp_c,
        fan_rpm=sum(fans) / len(fans) if fans else None,
        zone=zone,
    )


def run_benchmark_with_snapshot(
    mode: str,
    duration_s: int,
    preset: str,
    runner_factory: Callable[[stress_test.StressConfig], Any] = stress_test.StressRunner,
    sampler: Callable[[], ZoneSample | None] = read_zone,
    sleep: Callable[[float], None] = time.sleep,
    telemetry: Callable[[], dict[str, Any]] | None = None,
) -> tuple[BenchResult, stress_test.StressSnapshot]:
    if mode not in BENCH_MODES:
        raise ValueError(f"Unknown benchmark mode: {mode}")
    cfg = stress_test.StressConfig(
        mode=BENCH_MODES[mode],
        duration_s=duration_s,
        intensity="high",
        bench=mode in ("gpu", "combined"),
    )
    runner = runner_factory(cfg)
    if telemetry is not None:
        read_tel = telemetry
    elif runner_factory is stress_test.StressRunner:
        read_tel = _default_telemetry()
    else:
        read_tel = dict  # custom runner (fakes): empty telemetry, never touch sysfs
    samples: list[BenchSample] = []
    snap = runner.start()
    try:
        while snap.state == "RUNNING":
            sleep(SAMPLE_INTERVAL_S)
            snap = runner.poll(**read_tel())
            samples.append(_sample_from(snap, sampler()))
            if snap.state == "RUNNING" and duration_s > 0 and snap.elapsed_s > duration_s + 15:
                snap = runner.stop("Benchmark overran its duration")
    except KeyboardInterrupt:
        snap = runner.stop("Interrupted by Ctrl+C")
    except BaseException:
        # Never leave the stress workers loading CPU/GPU after a failure.
        if getattr(runner, "snap", snap).state == "RUNNING":
            runner.stop("Benchmark failed")
        raise
    return score_run(samples, snap, preset), snap


def run_benchmark(
    mode: str,
    duration_s: int,
    preset: str,
    runner_factory: Callable[[stress_test.StressConfig], Any] = stress_test.StressRunner,
    sampler: Callable[[], ZoneSample | None] = read_zone,
    sleep: Callable[[float], None] = time.sleep,
    telemetry: Callable[[], dict[str, Any]] | None = None,
) -> BenchResult:
    return run_benchmark_with_snapshot(
        mode, duration_s, preset, runner_factory, sampler, sleep, telemetry
    )[0]
