"""Measure the real GPU voltage/frequency curve under load (read-only telemetry)."""

from __future__ import annotations

import statistics
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from radeon5300m_uv import sensors, stress_test

MIN_ACTIVE_MHZ = 300
SAMPLE_INTERVAL_S = 0.012
POLL_INTERVAL_S = 0.25

# (mode, intensity, share of duration)
STAGES: tuple[tuple[str, str, float], ...] = (
    ("shader", "medium", 0.20),
    ("shader", "high", 0.20),
    ("shader", "extreme", 0.35),
    ("transient", "high", 0.25),
)


@dataclass(frozen=True)
class VfBin:
    mhz: int
    samples: int
    median_mv: int
    p95_mv: int
    max_mv: int


def bin_vf_samples(
    samples: Iterable[tuple[int, int, int]],
    bin_mhz: int = 25,
    min_busy_pct: int = 25,
    min_mv: int = 600,
    min_samples: int = 4,
) -> list[VfBin]:
    """Group (mhz, mv, busy_pct) samples into frequency bins, dropping GFXOFF/idle."""
    groups: dict[int, list[int]] = defaultdict(list)
    for mhz, mv, busy in samples:
        if busy < min_busy_pct or mv < min_mv or mhz < MIN_ACTIVE_MHZ:
            continue
        groups[int(round(mhz / bin_mhz)) * bin_mhz].append(int(mv))
    bins: list[VfBin] = []
    for mhz in sorted(groups):
        vals = sorted(groups[mhz])
        if len(vals) < min_samples:
            continue
        bins.append(
            VfBin(
                mhz=mhz,
                samples=len(vals),
                median_mv=int(statistics.median(vals)),
                p95_mv=vals[int(0.95 * (len(vals) - 1))],
                max_mv=vals[-1],
            )
        )
    return bins


def offset_response_mv(base: Sequence[VfBin], test: Sequence[VfBin]) -> float | None:
    """Median voltage shift (test - base) over frequencies present in both curves."""
    base_by = {b.mhz: b.median_mv for b in base}
    diffs = [t.median_mv - base_by[t.mhz] for t in test if t.mhz in base_by]
    return float(statistics.median(diffs)) if diffs else None


def _default_read_sample() -> Callable[[], tuple[int, int, int] | None]:
    gpu_dir = sensors.find_gpu_pci_dir()
    hwmon = sensors.find_hwmon_dir(gpu_dir) if gpu_dir is not None else None

    def read() -> tuple[int, int, int] | None:
        if gpu_dir is None or hwmon is None:
            return None
        f1 = sensors._read_int(hwmon / "freq1_input")
        mv = sensors._read_int(hwmon / "in0_input")
        busy = sensors._read_int(gpu_dir / "gpu_busy_percent")
        if f1 is None or mv is None or busy is None:
            return None
        return int(round(f1 / 1_000_000.0)), mv, busy

    return read


def measure_curve(
    duration_s: int = 40,
    runner_factory: Callable[[stress_test.StressConfig], Any] = stress_test.StressRunner,
    read_sample: Callable[[], tuple[int, int, int] | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[VfBin]:
    """Apply stepped shader/transient load and bin the voltage the GPU really uses."""
    if duration_s <= 0:
        raise ValueError("duration_s must be positive")
    reader = read_sample if read_sample is not None else _default_read_sample()
    samples: list[tuple[int, int, int]] = []
    stop_evt = threading.Event()

    def sampler() -> None:
        while not stop_evt.is_set():
            try:
                s = reader()
            except Exception:  # noqa: BLE001 - a bad read must not kill the sampler
                s = None
            if s is not None:
                samples.append(s)
            stop_evt.wait(SAMPLE_INTERVAL_S)

    thread = threading.Thread(target=sampler, name="vf-sampler", daemon=True)
    runner: Any = None
    thread.start()
    try:
        for mode, intensity, share in STAGES:
            cfg = stress_test.StressConfig(
                mode=mode,
                duration_s=max(1, round(duration_s * share)),
                intensity=intensity,
                bench=False,
            )
            runner = runner_factory(cfg)
            snap = runner.start()
            while snap.state == "RUNNING":
                sleep(POLL_INTERVAL_S)
                snap = runner.poll()
            if snap.state != "PASS":
                reason = getattr(snap, "stop_reason", "") or ""
                raise RuntimeError(f"V/F stage {mode} {intensity} ended {snap.state}: {reason}".rstrip(": "))
            runner = None
    except BaseException:
        if runner is not None and getattr(runner, "snap", None) is not None and runner.snap.state == "RUNNING":
            runner.stop("V/F probe failed")
        raise
    finally:
        stop_evt.set()
        thread.join(timeout=2.0)
    return bin_vf_samples(list(samples))
