"""Hardware stability, 3D artifact, VRAM/ALU, and CPU verification stress engine."""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from radeon5300m_uv import cpu_control, pptable, sensors, uv_advisor

# (key, title, description, category)
STRESS_MODES: tuple[tuple[str, str, str, str], ...] = (
    (
        "gpu_all",
        "GPU Full Suite (3D + VRAM)",
        "Alternates raymarched 3D pixel verification with GDDR6 VRAM SSBO and ALU compute checks.",
        "gpu",
    ),
    (
        "shader",
        "GPU 3D Artifact Scan",
        "Renders heavy FMA/trig shaders into offscreen FBOs and compares against golden RGBA pixels.",
        "gpu",
    ),
    (
        "vram",
        "GPU VRAM & ALU Integrity",
        "Fills and verifies rotating bit patterns in GDDR6 VRAM alongside Feistel/trig ALU checks.",
        "gpu",
    ),
    (
        "transient",
        "GPU Transient V/F Droop",
        "Alternates heavy shader bursts and short idle valleys to catch Vdroop undervolt crashes.",
        "gpu",
    ),
    (
        "cpu_all",
        "CPU All-Core AVX2/FMA Burn & Verify",
        "All-core float64 matrix multiply and SHA-256 verification under active RAPL PL1/PL2 limits.",
        "cpu",
    ),
    (
        "cpu_single",
        "CPU Single-Core Turbo Check (1T)",
        "Runs 1 heavy thread to verify peak 4.0-4.5 GHz Turbo Boost, Vcore, and no 2.6 GHz lock.",
        "cpu",
    ),
    (
        "cpu_burst",
        "CPU Gaming Burst (4T-6T Pulse)",
        "Alternates 550 ms multi-core bursts and 220 ms idle valleys to test HWP Dynamic Boost & PL2.",
        "cpu",
    ),
    (
        "cpu_ram",
        "CPU RAM & Cache Integrity",
        "Allocates deterministic multi-MB uint64 RAM buffers and checks XOR/pattern bit integrity.",
        "cpu",
    ),
    (
        "combined",
        "Combined CPU + GPU Torture",
        "Runs GPU Full Suite and CPU All-Core Burn together to stress shared cooling and power delivery.",
        "combined",
    ),
)

STRESS_MODE_KEYS = {k for k, _t, _d, _c in STRESS_MODES} | {"cpu"}
STRESS_MODE_TITLES = {k: title for k, title, _d, _c in STRESS_MODES}
STRESS_MODE_TITLES["cpu"] = STRESS_MODE_TITLES["cpu_all"]
STRESS_MODE_DESCS = {k: desc for k, _t, desc, _c in STRESS_MODES}
STRESS_MODE_DESCS["cpu"] = STRESS_MODE_DESCS["cpu_all"]

CPU_CLI_MODE_MAP: dict[str, str] = {
    "all_core": "cpu_all",
    "single_core": "cpu_single",
    "gaming_burst": "cpu_burst",
    "ram": "cpu_ram",
}

INTENSITY_LEVELS: dict[str, int] = {"medium": 1, "high": 2, "extreme": 3}
VRAM_SIZES_MB: tuple[int, ...] = (128, 256, 512)
THREAD_OPTIONS: tuple[tuple[int, str], ...] = (
    (0, "Auto"),
    (1, "1 Thread"),
    (4, "4 Threads"),
    (6, "6 Threads"),
    (8, "8 Threads"),
    (12, "12 Threads"),
)
DURATION_OPTIONS: tuple[tuple[int, str], ...] = (
    (30, "30 s (Quick)"),
    (60, "60 s (Standard)"),
    (180, "3 min"),
    (300, "5 min"),
    (600, "10 min"),
    (0, "Continuous (manual stop)"),
)

NATIVE_DIR = Path(__file__).resolve().parent / "native"
GPU_STRESS_SRC = NATIVE_DIR / "gpu_stress.c"
GPU_STRESS_BIN = NATIVE_DIR / "gpu_stress"
STRESS_HISTORY_PATH = Path.home() / ".local" / "share" / "radeon5300m-uv" / "stress_history.json"

_KERNEL_ERR_RE = re.compile(
    r"(?:"
    r"amdgpu.*(?:ring .* timeout|gpu reset|hard reset|page fault|vm_fault|vram lost|job timed out|failed to resume|smc.*fail)|"
    r"\*ERROR\*.*(?:ring|gfx|sdma|vcn|smu)|"
    r"mce:\s*\[hardware error\]|"
    r"machine check events"
    r")",
    re.IGNORECASE,
)


def normalize_mode(mode: str) -> str:
    return "cpu_all" if mode == "cpu" else mode


def mode_category(mode: str) -> str:
    norm = normalize_mode(mode)
    for k, _t, _d, cat in STRESS_MODES:
        if k == norm:
            return cat
    return "gpu"


def modes_for_category(category: str) -> list[tuple[str, str, str]]:
    return [(k, t, d) for k, t, d, cat in STRESS_MODES if cat == category]


@dataclass
class StressConfig:
    mode: str = "gpu_all"
    duration_s: int = 60
    intensity: str = "high"
    vram_mb: int = 256
    threads: int = 0
    thermal_auto_stop: bool = True
    max_gpu_edge_c: float = 92.0
    max_gpu_hotspot_c: float = 102.0
    max_cpu_pkg_c: float = 99.0
    bench: bool = False


@dataclass
class TelemetrySample:
    elapsed_s: float
    gpu_clk_mhz: float | None = None
    gpu_temp_c: float | None = None
    gpu_w: float | None = None
    cpu_clk_mhz: float | None = None
    cpu_temp_c: float | None = None
    cpu_w: float | None = None


@dataclass
class StressSnapshot:
    state: str = "READY"
    mode: str = "gpu_all"
    renderer: str | None = None
    elapsed_s: float = 0.0
    duration_s: int = 60
    gpu_passes: int = 0
    gpu_frames: int = 0
    fps: float = 0.0
    artifact_pixels: int = 0
    max_pixel_delta: int = 0
    vram_errors: int = 0
    alu_errors: int = 0
    gl_errors: int = 0
    max_frame_ms: float = 0.0
    frame_ms_p50: float = 0.0
    frame_ms_p99: float = 0.0
    vram_mb: int = 0
    cpu_passes: int = 0
    cpu_errors: int = 0
    cpu_workers: int = 0
    kernel_errors: list[str] = field(default_factory=list)

    # Live + summary GPU telemetry
    live_gpu_clk_mhz: int | None = None
    avg_gpu_clk_mhz: float | None = None
    min_gpu_clk_mhz: int | None = None
    max_gpu_clk_mhz: int | None = None
    live_gpu_mclk_mhz: int | None = None
    live_gpu_vdd_mv: float | None = None
    min_gpu_vdd_mv: float | None = None
    max_gpu_vdd_mv: float | None = None
    avg_gpu_vdd_mv: float | None = None
    live_gpu_w: float | None = None
    live_gpu_cap_w: float | None = None
    peak_gpu_w: float | None = None
    live_gpu_edge_c: float | None = None
    live_gpu_hot_c: float | None = None
    peak_gpu_edge_c: float | None = None
    peak_gpu_hot_c: float | None = None
    live_gpu_busy_pct: int | None = None
    live_gpu_vram_mb: float | None = None
    live_gpu_vram_total_mb: float | None = None

    # Live + summary CPU telemetry
    live_cpu_avg_mhz: float | None = None
    avg_cpu_clk_mhz: float | None = None
    live_cpu_min_mhz: int | None = None
    live_cpu_max_mhz: int | None = None
    min_cpu_clk_mhz: int | None = None
    max_cpu_clk_mhz: int | None = None
    live_cpu_cap_mhz: int | None = None
    live_cpu_vcore_mv: float | None = None
    min_cpu_vcore_mv: float | None = None
    max_cpu_vcore_mv: float | None = None
    avg_cpu_vcore_mv: float | None = None
    live_cpu_w: float | None = None
    live_cpu_pl1_w: float | None = None
    live_cpu_pl2_w: float | None = None
    peak_cpu_w: float | None = None
    live_cpu_temp_c: float | None = None
    peak_cpu_temp_c: float | None = None
    cpu_limiter_status: str = "—"

    # Live fans / system telemetry
    live_fan1_rpm: int | None = None
    live_fan2_rpm: int | None = None
    live_fan1_pct: int | None = None
    live_fan2_pct: int | None = None
    live_sys_power_w: float | None = None
    live_chassis_temp_c: float | None = None

    # Chart & advisor
    series: list[TelemetrySample] = field(default_factory=list)
    uv_advice: uv_advisor.UvAdvice | None = None

    new_logs: list[str] = field(default_factory=list)
    stop_reason: str | None = None

    @property
    def total_hardware_errors(self) -> int:
        return (
            self.artifact_pixels
            + self.vram_errors
            + self.alu_errors
            + self.gl_errors
            + self.cpu_errors
            + len(self.kernel_errors)
        )


def validate_stress_config(cfg: StressConfig) -> list[str]:
    errors: list[str] = []
    if cfg.mode not in STRESS_MODE_KEYS:
        errors.append(f"Unsupported stress mode: {cfg.mode}")
    if cfg.duration_s < 0 or cfg.duration_s > 86400:
        errors.append(f"Duration {cfg.duration_s} s must be 0 (continuous) or between 1 and 86400.")
    if cfg.intensity not in INTENSITY_LEVELS:
        errors.append(f"Unsupported intensity: {cfg.intensity}")
    if cfg.vram_mb < 32 or cfg.vram_mb > 1024:
        errors.append(f"VRAM test size {cfg.vram_mb} MB must be within [32; 1024].")
    if cfg.threads < 0 or cfg.threads > 64:
        errors.append(f"Thread count {cfg.threads} must be 0 (auto) or [1; 64].")
    if cfg.max_gpu_edge_c < 60.0 or cfg.max_gpu_edge_c > 105.0:
        errors.append("GPU Edge thermal limit must be within [60; 105] °C.")
    if cfg.max_gpu_hotspot_c < 70.0 or cfg.max_gpu_hotspot_c > 115.0:
        errors.append("GPU Hotspot thermal limit must be within [70; 115] °C.")
    if cfg.max_cpu_pkg_c < 70.0 or cfg.max_cpu_pkg_c > 105.0:
        errors.append("CPU Package thermal limit must be within [70; 105] °C.")
    return errors


def needs_gpu(mode: str) -> bool:
    return normalize_mode(mode) in {"gpu_all", "shader", "vram", "transient", "combined"}


def needs_vram_buffer(mode: str) -> bool:
    return normalize_mode(mode) in {"gpu_all", "vram", "combined"}


def needs_cpu(mode: str) -> bool:
    return normalize_mode(mode) in {"cpu_all", "cpu_single", "cpu_burst", "cpu_ram", "combined"}


def ensure_gpu_stress_binary() -> Path:
    """Compile native headless EGL/GLES 3.1 worker if missing or older than gpu_stress.c."""
    if not GPU_STRESS_SRC.is_file():
        raise FileNotFoundError(f"Missing native source file: {GPU_STRESS_SRC}")

    rebuild = not GPU_STRESS_BIN.exists()
    if not rebuild:
        try:
            rebuild = GPU_STRESS_SRC.stat().st_mtime > GPU_STRESS_BIN.stat().st_mtime
        except OSError:
            rebuild = True

    if rebuild:
        gcc = shutil.which("gcc")
        if not gcc:
            raise RuntimeError("gcc compiler is not installed.")
        NATIVE_DIR.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [
                gcc,
                "-O2",
                "-Wall",
                "-Wextra",
                str(GPU_STRESS_SRC),
                "-o",
                str(GPU_STRESS_BIN),
                "-lEGL",
                "-lGLESv2",
                "-lm",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise RuntimeError(f"Failed to compile gpu_stress.c: {detail}")
        os.chmod(GPU_STRESS_BIN, 0o755)
    return GPU_STRESS_BIN


def check_kernel_errors_since(since_epoch: float) -> list[str]:
    """Query journalctl kernel ring buffer for amdgpu/MCE faults since timestamp."""
    if shutil.which("journalctl") is None:
        return []
    ts = max(0, int(since_epoch) - 1)
    try:
        proc = subprocess.run(
            [
                "journalctl",
                "-b",
                "-k",
                "--no-pager",
                "--since",
                f"@{ts}",
                "-o",
                "short-iso",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except Exception:
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []

    found: list[str] = []
    seen: set[str] = set()
    for line in proc.stdout.splitlines():
        if _KERNEL_ERR_RE.search(line) and line not in seen:
            seen.add(line)
            found.append(line)
    return found


def _cpu_ram_worker_loop(
    worker_id: int,
    n_workers: int,
    intensity: int,
    stop_event: object,
    out_queue: object,
) -> None:
    import numpy as np  # noqa: PLC0415

    # Keep total RAM buffer around 128 / 192 / 256 MB across all workers safely
    total_mb = 128 if intensity <= 1 else (192 if intensity == 2 else 256)
    per_worker_mb = max(8, min(64, total_mb // max(1, n_workers)))
    elem_count = (per_worker_mb * 1024 * 1024) // 8
    idx = np.arange(elem_count, dtype=np.uint64) + np.uint64(worker_id * 0x1000003)

    batch_passes = 0
    batch_errors = 0
    pass_num = 0
    last_flush = time.monotonic()

    while not stop_event.is_set():  # type: ignore[attr-defined]
        salt = np.uint64((pass_num * 0x9E3779B97F4A7C15 + worker_id * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF)
        mode_sel = pass_num & 3
        if mode_sel == 0:
            expected = idx ^ salt
        elif mode_sel == 1:
            expected = ~(idx + salt)
        elif mode_sel == 2:
            expected = (idx * np.uint64(0x27D4EB2D)) ^ salt
        else:
            expected = np.uint64(0x5555555555555555 if (pass_num & 4) == 0 else 0xAAAAAAAAAAAAAAAA) ^ idx

        buf = np.array(expected, copy=True)
        mismatches = int(np.count_nonzero(buf != expected))
        bad = mismatches > 0
        batch_passes += 1
        if bad:
            batch_errors += mismatches
        pass_num += 1

        now = time.monotonic()
        if now - last_flush >= 0.35 or bad:
            out_queue.put((batch_passes, batch_errors))  # type: ignore[attr-defined]
            batch_passes = 0
            batch_errors = 0
            last_flush = now

    if batch_passes > 0 or batch_errors > 0:
        out_queue.put((batch_passes, batch_errors))  # type: ignore[attr-defined]


def _cpu_core_worker(
    worker_id: int,
    n_workers: int,
    intensity: int,
    cpu_mode: str,
    stop_event: object,
    out_queue: object,
) -> None:
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"

    if cpu_mode == "cpu_ram":
        _cpu_ram_worker_loop(worker_id, n_workers, intensity, stop_event, out_queue)
        return

    import numpy as np  # noqa: PLC0415

    dim = 192 if intensity <= 1 else (256 if intensity == 2 else 320)
    rng = np.random.default_rng(seed=0x5300 + worker_id)
    a = rng.standard_normal((dim, dim), dtype=np.float64)
    b = rng.standard_normal((dim, dim), dtype=np.float64)
    golden_c = a @ b
    golden_sum = float(np.sum(golden_c))

    payload = a.tobytes()[:65536]
    golden_sha = hashlib.sha256(payload).digest()

    batch_passes = 0
    batch_errors = 0
    last_flush = time.monotonic()
    burst_start = last_flush

    while not stop_event.is_set():  # type: ignore[attr-defined]
        cur_c = a @ b
        cur_sum = float(np.sum(cur_c))
        bad = False
        if not np.isfinite(cur_sum) or abs(cur_sum - golden_sum) > 1e-6:
            bad = True
        elif float(np.max(np.abs(cur_c - golden_c))) > 1e-8:
            bad = True
        elif hashlib.sha256(payload).digest() != golden_sha:
            bad = True

        batch_passes += 1
        if bad:
            batch_errors += 1

        now = time.monotonic()
        if now - last_flush >= 0.35 or bad:
            out_queue.put((batch_passes, batch_errors))  # type: ignore[attr-defined]
            batch_passes = 0
            batch_errors = 0
            last_flush = now

        if cpu_mode == "cpu_burst" and (now - burst_start) >= 0.55:
            if batch_passes > 0 or batch_errors > 0:
                out_queue.put((batch_passes, batch_errors))  # type: ignore[attr-defined]
                batch_passes = 0
                batch_errors = 0
            idle_end = time.monotonic() + 0.22
            while not stop_event.is_set() and time.monotonic() < idle_end:  # type: ignore[attr-defined]
                time.sleep(0.02)
            burst_start = time.monotonic()

    if batch_passes > 0 or batch_errors > 0:
        out_queue.put((batch_passes, batch_errors))  # type: ignore[attr-defined]


def _resolve_cpu_worker_count(cpu_mode: str, threads: int) -> int:
    avail = max(1, os.cpu_count() or 4)
    if cpu_mode == "cpu_single":
        return 1
    if threads > 0:
        return max(1, min(threads, max(12, avail)))
    if cpu_mode == "cpu_burst":
        return min(6, avail)
    return min(avail, 12)


def _run_cpu_worker_cli(
    duration_s: int, intensity: int, cpu_mode: str = "cpu_all", threads: int = 0
) -> int:
    stop_flag = False

    def _on_sig(_signum: int, _frame: object) -> None:
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    norm_mode = normalize_mode(cpu_mode)
    n_workers = _resolve_cpu_worker_count(norm_mode, threads)
    ctx = multiprocessing.get_context("fork")
    stop_event = ctx.Event()
    out_queue = ctx.Queue()

    procs = [
        ctx.Process(
            target=_cpu_core_worker,
            args=(wid, n_workers, intensity, norm_mode, stop_event, out_queue),
        )
        for wid in range(n_workers)
    ]
    for p in procs:
        p.start()

    print(
        json.dumps(
            {
                "type": "cpu_init",
                "mode": norm_mode,
                "workers": n_workers,
                "intensity": intensity,
            }
        ),
        flush=True,
    )

    t_start = time.monotonic()
    t_last_emit = t_start
    total_passes = 0
    total_errors = 0

    try:
        while not stop_flag:
            now = time.monotonic()
            if duration_s > 0 and (now - t_start) >= float(duration_s) and total_passes >= n_workers:
                break

            try:
                while True:
                    dp, de = out_queue.get(timeout=0.1)
                    total_passes += int(dp)
                    total_errors += int(de)
            except Exception:
                pass

            now = time.monotonic()
            if now - t_last_emit >= 0.5:
                print(
                    json.dumps(
                        {
                            "type": "progress",
                            "mode": norm_mode,
                            "elapsed_s": round(now - t_start, 2),
                            "passes": total_passes,
                            "cpu_errors": total_errors,
                            "workers": n_workers,
                        }
                    ),
                    flush=True,
                )
                t_last_emit = now
    finally:
        stop_event.set()
        for p in procs:
            p.join(timeout=1.5)
            if p.is_alive():
                p.terminate()
                p.join(timeout=0.5)
                if p.is_alive():
                    p.kill()

        while not out_queue.empty():
            try:
                dp, de = out_queue.get_nowait()
                total_passes += int(dp)
                total_errors += int(de)
            except Exception:
                break

    total_elapsed = time.monotonic() - t_start
    print(
        json.dumps(
            {
                "type": "done",
                "mode": norm_mode,
                "elapsed_s": round(total_elapsed, 2),
                "passes": total_passes,
                "cpu_errors": total_errors,
                "workers": n_workers,
            }
        ),
        flush=True,
    )
    return 2 if total_errors > 0 else 0


def _drain_nonblocking(fd: int, buf: bytearray) -> None:
    while True:
        try:
            chunk = os.read(fd, 8192)
        except BlockingIOError:
            break
        if not chunk:
            break
        buf.extend(chunk)


def _terminate_proc_group(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        deadline = time.monotonic() + 2.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _detect_cpu_limiter(tel: cpu_control.CpuTelemetry) -> str:
    if tel.zonepowerd_stale_cap:
        return "ZonePower 2.6 GHz Cap!"
    if (
        tel.scaling_max_mhz is not None
        and tel.cpuinfo_max_mhz is not None
        and tel.scaling_max_mhz < tel.cpuinfo_max_mhz - 50
        and tel.smc_plimit_raw
        and not tel.smc_plimit_raw.startswith("00000000")
    ):
        return f"T2 SMC PLimit ({tel.scaling_max_mhz} MHz)"
    if tel.pkg_temp_c is not None and tel.pkg_temp_c >= 94.0:
        return "Thermal Near TjMax"
    if tel.pkg_power_w is not None and tel.pl1_watts is not None:
        if tel.pl2_watts is not None and tel.pkg_power_w > tel.pl1_watts + 2.0:
            return f"PL2 Burst ({tel.pl2_watts:.0f} W)"
        if tel.pkg_power_w >= tel.pl1_watts - 1.5:
            return f"PL1 Capped ({tel.pl1_watts:.0f} W)"
    if tel.turbo_enabled:
        return "Boost Active"
    return "Base Clock (Turbo OFF)"


def load_stress_history(path: Path = STRESS_HISTORY_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [item for item in data if isinstance(item, dict)][:10]
    except Exception:
        return []


def append_stress_history(
    snap: StressSnapshot,
    preset_label: str,
    path: Path = STRESS_HISTORY_PATH,
    perf: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Record a completed run summary in stress_history.json (keeps latest 10)."""
    entries = load_stress_history(path)
    cat = mode_category(snap.mode)
    if cat == "cpu":
        avg_clk = round(snap.avg_cpu_clk_mhz, 0) if snap.avg_cpu_clk_mhz is not None else None
        min_clk = snap.min_cpu_clk_mhz
        avg_v = round(snap.avg_cpu_vcore_mv, 0) if snap.avg_cpu_vcore_mv is not None else None
        peak_w = round(snap.peak_cpu_w, 1) if snap.peak_cpu_w is not None else None
        peak_t = round(snap.peak_cpu_temp_c, 0) if snap.peak_cpu_temp_c is not None else None
    else:
        avg_clk = round(snap.avg_gpu_clk_mhz, 0) if snap.avg_gpu_clk_mhz is not None else None
        min_clk = snap.min_gpu_clk_mhz
        avg_v = round(snap.avg_gpu_vdd_mv, 0) if snap.avg_gpu_vdd_mv is not None else None
        peak_w = round(snap.peak_gpu_w, 1) if snap.peak_gpu_w is not None else None
        peak_t = (
            round(snap.peak_gpu_hot_c, 0)
            if snap.peak_gpu_hot_c is not None
            else (round(snap.peak_gpu_edge_c, 0) if snap.peak_gpu_edge_c is not None else None)
        )

    entry = {
        "timestamp": time.strftime("%H:%M:%S"),
        "mode": normalize_mode(snap.mode),
        "mode_title": STRESS_MODE_TITLES.get(snap.mode, snap.mode),
        "preset": preset_label,
        "state": snap.state,
        "elapsed_s": round(snap.elapsed_s, 1),
        "avg_clk_mhz": avg_clk,
        "min_clk_mhz": min_clk,
        "avg_v_mv": avg_v,
        "peak_w": peak_w,
        "peak_temp_c": peak_t,
        "errors": int(snap.total_hardware_errors),
    }
    if perf is not None:
        entry["perf"] = perf
    entries.insert(0, entry)
    entries = entries[:10]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass
    return entries


def clear_stress_history(path: Path = STRESS_HISTORY_PATH) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


class StressRunner:
    """Lifecycle controller for GPU/CPU hardware verification workers."""

    def __init__(self, cfg: StressConfig) -> None:
        errors = validate_stress_config(cfg)
        if errors:
            raise ValueError(errors[0])
        self.cfg = cfg
        self.snap = StressSnapshot(
            state="READY",
            mode=normalize_mode(cfg.mode),
            duration_s=cfg.duration_s,
            vram_mb=cfg.vram_mb if needs_vram_buffer(cfg.mode) else 0,
        )
        self._gpu_proc: subprocess.Popen[bytes] | None = None
        self._cpu_proc: subprocess.Popen[bytes] | None = None
        self._gpu_out_buf = bytearray()
        self._gpu_err_buf = bytearray()
        self._cpu_out_buf = bytearray()
        self._cpu_err_buf = bytearray()
        self._gpu_rc: int | None = None
        self._cpu_rc: int | None = None
        self._t_start_mono = 0.0
        self._t_start_epoch = 0.0
        self._t_last_kernel_chk = 0.0
        self._t_last_gpu_msg = 0.0
        self._seen_kernel_lines: set[str] = set()
        self._gpu_init_seen = False

        self._gpu_clk_sum = 0.0
        self._gpu_clk_cnt = 0
        self._gpu_vdd_sum = 0.0
        self._gpu_vdd_cnt = 0
        self._cpu_clk_sum = 0.0
        self._cpu_clk_cnt = 0
        self._cpu_vcore_sum = 0.0
        self._cpu_vcore_cnt = 0
        self._series: collections.deque[TelemetrySample] = collections.deque(maxlen=120)
        self._advisor = uv_advisor.LiveClockAdvisor()
        self._last_advice_reason: str = "ok"

    def start(self) -> StressSnapshot:
        if self.snap.state == "RUNNING":
            return self.snap

        norm_mode = normalize_mode(self.cfg.mode)
        self._t_start_mono = time.monotonic()
        self._t_start_epoch = time.time()
        self._t_last_kernel_chk = self._t_start_mono
        self._t_last_gpu_msg = self._t_start_mono
        self._gpu_clk_sum = self._gpu_vdd_sum = 0.0
        self._gpu_clk_cnt = self._gpu_vdd_cnt = 0
        self._cpu_clk_sum = self._cpu_vcore_sum = 0.0
        self._cpu_clk_cnt = self._cpu_vcore_cnt = 0
        self._series.clear()
        self._advisor.reset()
        self._last_advice_reason = "ok"

        self.snap = StressSnapshot(
            state="RUNNING",
            mode=norm_mode,
            duration_s=self.cfg.duration_s,
            vram_mb=self.cfg.vram_mb if needs_vram_buffer(norm_mode) else 0,
        )

        intensity_int = INTENSITY_LEVELS[self.cfg.intensity]
        logs: list[str] = []

        if needs_gpu(norm_mode):
            render_node = sensors.find_drm_render_node()
            if render_node is None:
                self.snap.state = "ERROR"
                self.snap.stop_reason = "AMD Radeon Pro 5300M DRM render node (/dev/dri/renderD*) not found."
                self.snap.new_logs = [f"[ERROR] {self.snap.stop_reason}"]
                return self.snap

            try:
                gpu_bin = ensure_gpu_stress_binary()
            except Exception as exc:
                self.snap.state = "ERROR"
                self.snap.stop_reason = str(exc)
                self.snap.new_logs = [f"[ERROR] {exc}"]
                return self.snap

            gpu_mode = "gpu_all" if norm_mode == "combined" else norm_mode
            cmd = [
                str(gpu_bin),
                "--render-node",
                str(render_node),
                "--mode",
                gpu_mode,
                "--duration",
                str(self.cfg.duration_s),
                "--intensity",
                str(intensity_int),
                "--vram-mb",
                str(self.cfg.vram_mb),
            ]
            if self.cfg.bench:
                cmd.append("--bench")
            gpu_env = dict(os.environ)
            gpu_env["mesa_glthread"] = "false"
            gpu_env["DISABLE_MANGOHUD"] = "1"
            gpu_env.pop("MANGOHUD", None)
            self._gpu_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=gpu_env,
                start_new_session=True,
            )
            if self._gpu_proc.stdout is not None:
                os.set_blocking(self._gpu_proc.stdout.fileno(), False)
            if self._gpu_proc.stderr is not None:
                os.set_blocking(self._gpu_proc.stderr.fileno(), False)
            logs.append(
                f"[START] GPU worker launched on {render_node} "
                f"(mode={gpu_mode}, intensity={self.cfg.intensity}, vram={self.cfg.vram_mb} MB)"
            )

        if needs_cpu(norm_mode):
            cpu_submode = "cpu_all" if norm_mode == "combined" else norm_mode
            cmd = [
                sys.executable,
                "-m",
                "radeon5300m_uv.stress_test",
                "--cpu-worker",
                "--cpu-mode",
                cpu_submode,
                "--threads",
                str(int(self.cfg.threads)),
                "--duration",
                str(self.cfg.duration_s),
                "--intensity",
                str(intensity_int),
            ]
            project_root = str(Path(__file__).resolve().parent.parent)
            child_env = dict(os.environ)
            existing_pp = child_env.get("PYTHONPATH", "")
            child_env["PYTHONPATH"] = (
                f"{project_root}{os.pathsep}{existing_pp}" if existing_pp else project_root
            )
            self._cpu_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env,
                start_new_session=True,
            )
            if self._cpu_proc.stdout is not None:
                os.set_blocking(self._cpu_proc.stdout.fileno(), False)
            if self._cpu_proc.stderr is not None:
                os.set_blocking(self._cpu_proc.stderr.fileno(), False)
            logs.append(
                f"[START] CPU worker launched (mode={cpu_submode}, "
                f"threads={self.cfg.threads or 'auto'}, intensity={self.cfg.intensity})"
            )

        self.snap.new_logs = logs
        return self.snap

    def _consume_json_lines(self, buf: bytearray, source: str, logs: list[str]) -> None:
        while b"\n" in buf:
            raw_line, _, rest = buf.partition(b"\n")
            buf[:] = rest
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                logs.append(f"[{source}] {text}")
                continue

            kind = msg.get("type")
            if kind == "init":
                self._gpu_init_seen = True
                self._t_last_gpu_msg = time.monotonic()
                self.snap.renderer = str(msg.get("renderer", ""))
                logs.append(
                    f"[GPU] Initialized {self.snap.renderer} ({msg.get('version', '')}) on {msg.get('render_node', '')}"
                )
            elif kind == "cpu_init":
                self.snap.cpu_workers = int(msg.get("workers", 0))
                logs.append(
                    f"[CPU] Spawned {self.snap.cpu_workers} verification worker process(es) ({msg.get('mode', '')})"
                )
            elif kind == "error":
                err_msg = str(msg.get("message", "Unknown worker error"))
                logs.append(f"[{source} ERROR] {err_msg}")
                if self.snap.stop_reason is None:
                    self.snap.stop_reason = err_msg
                self.snap.state = "ERROR"
            elif kind in ("progress", "done"):
                if source == "GPU":
                    self._t_last_gpu_msg = time.monotonic()
                    self.snap.gpu_passes = int(msg.get("passes", self.snap.gpu_passes))
                    self.snap.gpu_frames = int(msg.get("frames", self.snap.gpu_frames))
                    self.snap.fps = float(msg.get("fps", self.snap.fps))
                    prev_art = self.snap.artifact_pixels
                    prev_vram = self.snap.vram_errors
                    prev_alu = self.snap.alu_errors
                    self.snap.artifact_pixels = int(msg.get("artifact_pixels", self.snap.artifact_pixels))
                    self.snap.max_pixel_delta = max(
                        self.snap.max_pixel_delta, int(msg.get("max_pixel_delta", 0))
                    )
                    self.snap.vram_errors = int(msg.get("vram_errors", self.snap.vram_errors))
                    self.snap.alu_errors = int(msg.get("alu_errors", self.snap.alu_errors))
                    self.snap.gl_errors = int(msg.get("gl_errors", self.snap.gl_errors))
                    self.snap.max_frame_ms = max(
                        self.snap.max_frame_ms, float(msg.get("max_frame_ms", 0.0))
                    )
                    self.snap.frame_ms_p50 = float(msg.get("frame_ms_p50", self.snap.frame_ms_p50))
                    self.snap.frame_ms_p99 = float(msg.get("frame_ms_p99", self.snap.frame_ms_p99))
                    if self.snap.artifact_pixels > prev_art:
                        logs.append(
                            f"[ALERT] GPU 3D ARTIFACT DETECTED: total={self.snap.artifact_pixels} px "
                            f"(max delta={self.snap.max_pixel_delta})"
                        )
                    if self.snap.vram_errors > prev_vram or self.snap.alu_errors > prev_alu:
                        logs.append(
                            f"[ALERT] GPU COMPUTE/VRAM ERROR: vram={self.snap.vram_errors}, "
                            f"alu={self.snap.alu_errors}"
                        )
                else:
                    self.snap.cpu_passes = int(msg.get("passes", self.snap.cpu_passes))
                    prev_cpu = self.snap.cpu_errors
                    self.snap.cpu_errors = int(msg.get("cpu_errors", self.snap.cpu_errors))
                    self.snap.cpu_workers = int(msg.get("workers", self.snap.cpu_workers))
                    if self.snap.cpu_errors > prev_cpu:
                        logs.append(f"[ALERT] CPU VERIFY ERROR: total={self.snap.cpu_errors}")

    def _record_live_telemetry(
        self,
        gpu_tel: sensors.GpuTelemetry | None,
        cpu_tel: cpu_control.CpuTelemetry | None,
        sys_tel: Any,
        live_gpu_cfg: pptable.TuningConfig | None,
        logs: list[str],
    ) -> None:
        gpu_temp_sample: float | None = None
        gpu_clk_sample: float | None = None
        gpu_w_sample: float | None = None

        if gpu_tel is not None and not gpu_tel.is_sleeping and gpu_tel.error is None:
            self.snap.live_gpu_clk_mhz = gpu_tel.gfx_mhz
            self.snap.live_gpu_mclk_mhz = gpu_tel.mem_mhz
            self.snap.live_gpu_vdd_mv = gpu_tel.vddgfx_mv
            self.snap.live_gpu_w = gpu_tel.power_w
            self.snap.live_gpu_cap_w = gpu_tel.power_cap_w
            self.snap.live_gpu_edge_c = gpu_tel.temp_edge_c
            self.snap.live_gpu_hot_c = gpu_tel.temp_junction_c
            self.snap.live_gpu_busy_pct = gpu_tel.gpu_busy_percent
            self.snap.live_gpu_vram_mb = gpu_tel.vram_used_mb
            self.snap.live_gpu_vram_total_mb = gpu_tel.vram_total_mb

            if gpu_tel.gfx_mhz is not None and gpu_tel.gfx_mhz >= 150:
                gpu_clk_sample = float(gpu_tel.gfx_mhz)
                self._gpu_clk_sum += gpu_clk_sample
                self._gpu_clk_cnt += 1
                self.snap.avg_gpu_clk_mhz = self._gpu_clk_sum / self._gpu_clk_cnt
                if self.snap.min_gpu_clk_mhz is None or gpu_tel.gfx_mhz < self.snap.min_gpu_clk_mhz:
                    self.snap.min_gpu_clk_mhz = gpu_tel.gfx_mhz
                if self.snap.max_gpu_clk_mhz is None or gpu_tel.gfx_mhz > self.snap.max_gpu_clk_mhz:
                    self.snap.max_gpu_clk_mhz = gpu_tel.gfx_mhz

            if gpu_tel.vddgfx_mv is not None and gpu_tel.vddgfx_mv > 100.0:
                self._gpu_vdd_sum += gpu_tel.vddgfx_mv
                self._gpu_vdd_cnt += 1
                self.snap.avg_gpu_vdd_mv = self._gpu_vdd_sum / self._gpu_vdd_cnt
                if self.snap.min_gpu_vdd_mv is None or gpu_tel.vddgfx_mv < self.snap.min_gpu_vdd_mv:
                    self.snap.min_gpu_vdd_mv = gpu_tel.vddgfx_mv
                if self.snap.max_gpu_vdd_mv is None or gpu_tel.vddgfx_mv > self.snap.max_gpu_vdd_mv:
                    self.snap.max_gpu_vdd_mv = gpu_tel.vddgfx_mv

            if gpu_tel.power_w is not None:
                gpu_w_sample = gpu_tel.power_w
                if self.snap.peak_gpu_w is None or gpu_tel.power_w > self.snap.peak_gpu_w:
                    self.snap.peak_gpu_w = gpu_tel.power_w
            if gpu_tel.temp_edge_c is not None:
                if self.snap.peak_gpu_edge_c is None or gpu_tel.temp_edge_c > self.snap.peak_gpu_edge_c:
                    self.snap.peak_gpu_edge_c = gpu_tel.temp_edge_c
            if gpu_tel.temp_junction_c is not None:
                gpu_temp_sample = gpu_tel.temp_junction_c
                if self.snap.peak_gpu_hot_c is None or gpu_tel.temp_junction_c > self.snap.peak_gpu_hot_c:
                    self.snap.peak_gpu_hot_c = gpu_tel.temp_junction_c
            elif gpu_tel.temp_edge_c is not None:
                gpu_temp_sample = gpu_tel.temp_edge_c

            if live_gpu_cfg is not None:
                adv = self._advisor.evaluate(
                    live_gpu_cfg,
                    gpu_tel,
                    hardware_errors=self.snap.total_hardware_errors,
                )
                self.snap.uv_advice = adv
                if adv.reason_code != "ok" and adv.reason_code != self._last_advice_reason:
                    self._last_advice_reason = adv.reason_code
                    logs.append(f"[ADVISOR] {adv.title}: {adv.detail}")

        cpu_clk_sample: float | None = None
        cpu_temp_sample: float | None = None
        cpu_w_sample: float | None = None

        if cpu_tel is not None:
            self.snap.live_cpu_avg_mhz = cpu_tel.avg_cur_mhz
            self.snap.live_cpu_min_mhz = cpu_tel.min_cur_mhz
            self.snap.live_cpu_max_mhz = cpu_tel.max_cur_mhz
            self.snap.live_cpu_cap_mhz = cpu_tel.scaling_max_mhz
            self.snap.live_cpu_vcore_mv = cpu_tel.vcore_mv
            self.snap.live_cpu_w = cpu_tel.pkg_power_w
            self.snap.live_cpu_pl1_w = cpu_tel.pl1_watts
            self.snap.live_cpu_pl2_w = cpu_tel.pl2_watts
            self.snap.live_cpu_temp_c = cpu_tel.pkg_temp_c
            self.snap.cpu_limiter_status = _detect_cpu_limiter(cpu_tel)

            if cpu_tel.avg_cur_mhz is not None:
                cpu_clk_sample = float(cpu_tel.avg_cur_mhz)
                self._cpu_clk_sum += cpu_clk_sample
                self._cpu_clk_cnt += 1
                self.snap.avg_cpu_clk_mhz = self._cpu_clk_sum / self._cpu_clk_cnt
            if cpu_tel.min_cur_mhz is not None:
                if self.snap.min_cpu_clk_mhz is None or cpu_tel.min_cur_mhz < self.snap.min_cpu_clk_mhz:
                    self.snap.min_cpu_clk_mhz = cpu_tel.min_cur_mhz
            if cpu_tel.max_cur_mhz is not None:
                if self.snap.max_cpu_clk_mhz is None or cpu_tel.max_cur_mhz > self.snap.max_cpu_clk_mhz:
                    self.snap.max_cpu_clk_mhz = cpu_tel.max_cur_mhz

            if cpu_tel.vcore_mv is not None:
                self._cpu_vcore_sum += cpu_tel.vcore_mv
                self._cpu_vcore_cnt += 1
                self.snap.avg_cpu_vcore_mv = self._cpu_vcore_sum / self._cpu_vcore_cnt
                if self.snap.min_cpu_vcore_mv is None or cpu_tel.vcore_mv < self.snap.min_cpu_vcore_mv:
                    self.snap.min_cpu_vcore_mv = cpu_tel.vcore_mv
                if self.snap.max_cpu_vcore_mv is None or cpu_tel.vcore_mv > self.snap.max_cpu_vcore_mv:
                    self.snap.max_cpu_vcore_mv = cpu_tel.vcore_mv

            if cpu_tel.pkg_temp_c is not None:
                cpu_temp_sample = cpu_tel.pkg_temp_c
                if self.snap.peak_cpu_temp_c is None or cpu_tel.pkg_temp_c > self.snap.peak_cpu_temp_c:
                    self.snap.peak_cpu_temp_c = cpu_tel.pkg_temp_c
            if cpu_tel.pkg_power_w is not None:
                cpu_w_sample = cpu_tel.pkg_power_w
                if self.snap.peak_cpu_w is None or cpu_tel.pkg_power_w > self.snap.peak_cpu_w:
                    self.snap.peak_cpu_w = cpu_tel.pkg_power_w

        if sys_tel is not None:
            self.snap.live_fan1_rpm = getattr(sys_tel, "fan1_rpm", None)
            self.snap.live_fan2_rpm = getattr(sys_tel, "fan2_rpm", None)
            self.snap.live_fan1_pct = getattr(sys_tel, "fan1_pct", None)
            self.snap.live_fan2_pct = getattr(sys_tel, "fan2_pct", None)
            self.snap.live_sys_power_w = getattr(sys_tel, "sys_power_w", None)
            self.snap.live_chassis_temp_c = getattr(sys_tel, "chassis_mean_temp_c", None)

        self._series.append(
            TelemetrySample(
                elapsed_s=self.snap.elapsed_s,
                gpu_clk_mhz=gpu_clk_sample,
                gpu_temp_c=gpu_temp_sample,
                gpu_w=gpu_w_sample,
                cpu_clk_mhz=cpu_clk_sample,
                cpu_temp_c=cpu_temp_sample,
                cpu_w=cpu_w_sample,
            )
        )
        self.snap.series = list(self._series)

    def _drain_proc(
        self,
        proc: subprocess.Popen[bytes] | None,
        out_buf: bytearray,
        err_buf: bytearray,
        src: str,
        logs: list[str],
    ) -> None:
        if proc is None:
            return
        if proc.stdout is not None and not proc.stdout.closed:
            _drain_nonblocking(proc.stdout.fileno(), out_buf)
            self._consume_json_lines(out_buf, src, logs)
        if proc.stderr is not None and not proc.stderr.closed:
            _drain_nonblocking(proc.stderr.fileno(), err_buf)
            while b"\n" in err_buf:
                raw_line, _, rest = err_buf.partition(b"\n")
                err_buf[:] = rest
                txt = raw_line.decode("utf-8", errors="replace").strip()
                if txt:
                    logs.append(f"[{src} STDERR] {txt}")

    def poll(
        self,
        gpu_tel: sensors.GpuTelemetry | None = None,
        cpu_tel: cpu_control.CpuTelemetry | None = None,
        sys_tel: Any = None,
        live_gpu_cfg: pptable.TuningConfig | None = None,
    ) -> StressSnapshot:
        logs: list[str] = []
        self.snap.new_logs = logs

        if self.snap.state != "RUNNING":
            return self.snap

        now = time.monotonic()
        self.snap.elapsed_s = max(0.0, now - self._t_start_mono)

        for proc, out_buf, err_buf, src in (
            (self._gpu_proc, self._gpu_out_buf, self._gpu_err_buf, "GPU"),
            (self._cpu_proc, self._cpu_out_buf, self._cpu_err_buf, "CPU"),
        ):
            self._drain_proc(proc, out_buf, err_buf, src, logs)

        self._record_live_telemetry(gpu_tel, cpu_tel, sys_tel, live_gpu_cfg, logs)

        # Thermal emergency protection
        if self.cfg.thermal_auto_stop:
            therm_msg: str | None = None
            if (
                gpu_tel is not None
                and not gpu_tel.is_sleeping
                and gpu_tel.temp_edge_c is not None
                and gpu_tel.temp_edge_c >= self.cfg.max_gpu_edge_c
            ):
                therm_msg = (
                    f"GPU Edge reached {gpu_tel.temp_edge_c:.1f}°C "
                    f"(limit {self.cfg.max_gpu_edge_c:.0f}°C)"
                )
            elif (
                gpu_tel is not None
                and not gpu_tel.is_sleeping
                and gpu_tel.temp_junction_c is not None
                and gpu_tel.temp_junction_c >= self.cfg.max_gpu_hotspot_c
            ):
                therm_msg = (
                    f"GPU Hotspot reached {gpu_tel.temp_junction_c:.1f}°C "
                    f"(limit {self.cfg.max_gpu_hotspot_c:.0f}°C)"
                )
            elif (
                cpu_tel is not None
                and cpu_tel.pkg_temp_c is not None
                and cpu_tel.pkg_temp_c >= self.cfg.max_cpu_pkg_c
            ):
                therm_msg = (
                    f"CPU Package reached {cpu_tel.pkg_temp_c:.1f}°C "
                    f"(limit {self.cfg.max_cpu_pkg_c:.0f}°C)"
                )
            if therm_msg is not None:
                self._abort_workers("THERMAL_STOP", f"Thermal Emergency Auto-Stop: {therm_msg}", logs)
                return self.snap

        # Periodic kernel ring check (every 2 s)
        if now - self._t_last_kernel_chk >= 2.0:
            self._t_last_kernel_chk = now
            for kline in check_kernel_errors_since(self._t_start_epoch):
                if kline not in self._seen_kernel_lines:
                    self._seen_kernel_lines.add(kline)
                    self.snap.kernel_errors.append(kline)
                    logs.append(f"[KERNEL ERROR] {kline}")

        # GPU hang / stall watchdog (only while GPU process still running)
        if self._gpu_proc is not None and self._gpu_proc.poll() is None:
            stall_limit = 10.0 if self._gpu_init_seen else 15.0
            if now - self._t_last_gpu_msg > stall_limit:
                self._abort_workers(
                    "FAIL",
                    f"GPU worker stalled (no frame/compute progress for >{stall_limit:.0f} s — possible ring hang)",
                    logs,
                )
                return self.snap

        # Check completion
        if self._gpu_proc is not None and self._gpu_rc is None:
            rc = self._gpu_proc.poll()
            if rc is not None:
                self._gpu_rc = rc
                self._drain_proc(self._gpu_proc, self._gpu_out_buf, self._gpu_err_buf, "GPU", logs)
                _terminate_proc_group(self._gpu_proc)
                if needs_cpu(self.cfg.mode) and (self.snap.state == "ERROR" or rc not in (0, 2)):
                    self._abort_workers(
                        "ERROR",
                        self.snap.stop_reason or f"GPU worker exited unexpectedly (rc={rc})",
                        logs,
                    )
                    return self.snap

        if self._cpu_proc is not None and self._cpu_rc is None:
            rc = self._cpu_proc.poll()
            if rc is not None:
                self._cpu_rc = rc
                self._drain_proc(self._cpu_proc, self._cpu_out_buf, self._cpu_err_buf, "CPU", logs)
                _terminate_proc_group(self._cpu_proc)
                if needs_gpu(self.cfg.mode) and (self.snap.state == "ERROR" or rc not in (0, 2)):
                    self._abort_workers(
                        "ERROR",
                        self.snap.stop_reason or f"CPU worker exited unexpectedly (rc={rc})",
                        logs,
                    )
                    return self.snap

        gpu_done = self._gpu_proc is None or self._gpu_rc is not None
        cpu_done = self._cpu_proc is None or self._cpu_rc is not None

        if gpu_done and cpu_done:
            for kline in check_kernel_errors_since(self._t_start_epoch):
                if kline not in self._seen_kernel_lines:
                    self._seen_kernel_lines.add(kline)
                    self.snap.kernel_errors.append(kline)
                    logs.append(f"[KERNEL ERROR] {kline}")

            if self.snap.state == "ERROR":
                return self.snap
            if (self._gpu_rc is not None and self._gpu_rc not in (0, 2)) or (
                self._cpu_rc is not None and self._cpu_rc not in (0, 2)
            ):
                self.snap.state = "ERROR"
                if self.snap.stop_reason is None:
                    self.snap.stop_reason = (
                        f"Worker exited unexpectedly (gpu_rc={self._gpu_rc}, cpu_rc={self._cpu_rc})"
                    )
                logs.append(f"[ERROR] {self.snap.stop_reason}")
                return self.snap

            if self.snap.total_hardware_errors > 0 or self._gpu_rc == 2 or self._cpu_rc == 2:
                if live_gpu_cfg is not None and gpu_tel is not None:
                    self.snap.uv_advice = self._advisor.evaluate(
                        live_gpu_cfg,
                        gpu_tel,
                        hardware_errors=self.snap.total_hardware_errors,
                    )
                self.snap.state = "FAIL"
                self.snap.stop_reason = (
                    f"Hardware errors detected: artifacts={self.snap.artifact_pixels}, "
                    f"vram={self.snap.vram_errors}, alu={self.snap.alu_errors}, "
                    f"cpu={self.snap.cpu_errors}, kernel={len(self.snap.kernel_errors)}"
                )
                logs.append(f"[FAIL] {self.snap.stop_reason}")
            else:
                self.snap.state = "PASS"
                self.snap.stop_reason = "Completed with 0 artifacts and 0 hardware errors."
                logs.append(f"[PASS] {self.snap.stop_reason}")

        return self.snap

    def _abort_workers(self, target_state: str, reason: str, logs: list[str]) -> None:
        _terminate_proc_group(self._gpu_proc)
        _terminate_proc_group(self._cpu_proc)
        self._gpu_rc = self._gpu_proc.poll() if self._gpu_proc is not None else None
        self._cpu_rc = self._cpu_proc.poll() if self._cpu_proc is not None else None
        self.snap.state = target_state
        self.snap.stop_reason = reason
        logs.append(f"[{target_state}] {reason}")

    def stop(self, reason: str = "Stopped by user") -> StressSnapshot:
        logs: list[str] = []
        _terminate_proc_group(self._gpu_proc)
        _terminate_proc_group(self._cpu_proc)
        self._gpu_rc = self._gpu_proc.poll() if self._gpu_proc is not None else None
        self._cpu_rc = self._cpu_proc.poll() if self._cpu_proc is not None else None
        if self.snap.state == "RUNNING":
            self.snap.elapsed_s = max(0.0, time.monotonic() - self._t_start_mono)
            if self.snap.total_hardware_errors > 0:
                self.snap.state = "FAIL"
                self.snap.stop_reason = f"{reason} (errors already detected!)"
            else:
                self.snap.state = "ABORTED"
                self.snap.stop_reason = reason
            logs.append(f"[{self.snap.state}] {self.snap.stop_reason}")
        self.snap.new_logs = logs
        return self.snap


def run_stress_cli(cfg: StressConfig) -> int:
    """Run stress test from CLI with full live telemetry (clocks, mV, W, °C, RPM)."""
    from radeon5300m_uv import system_control  # noqa: PLC0415

    norm_mode = normalize_mode(cfg.mode)
    runner = StressRunner(cfg)
    cpu_reader = cpu_control.CpuTelemetryReader()
    sys_reader = system_control.SystemTelemetryReader()

    live_gpu_cfg: pptable.TuningConfig | None = None
    if needs_gpu(norm_mode):
        with sensors.open_gpu_wake_handle():
            raw = sensors.read_live_pp_table_bytes()
            if raw is not None:
                try:
                    live_gpu_cfg = pptable.parse_pp_table(raw)
                except Exception:
                    live_gpu_cfg = None

    print(
        f"=== Starting Stress Test: {STRESS_MODE_TITLES.get(norm_mode, norm_mode)} ===\n"
        f"Duration: {'continuous' if cfg.duration_s == 0 else f'{cfg.duration_s}s'} | "
        f"Intensity: {cfg.intensity} | Threads: {cfg.threads or 'auto'} | "
        f"VRAM: {cfg.vram_mb} MB | Thermal Auto-Stop: {'ON' if cfg.thermal_auto_stop else 'OFF'}"
    )
    snap = runner.start()
    for line in snap.new_logs:
        print(line, flush=True)
    if snap.state != "RUNNING":
        return 1

    last_print = 0.0
    try:
        while snap.state == "RUNNING":
            time.sleep(0.5)
            gpu_tel = sensors.read_telemetry() if needs_gpu(norm_mode) else None
            cpu_tel = cpu_reader.read()
            sys_tel = sys_reader.read()
            snap = runner.poll(
                gpu_tel=gpu_tel,
                cpu_tel=cpu_tel,
                sys_tel=sys_tel,
                live_gpu_cfg=live_gpu_cfg,
            )
            for line in snap.new_logs:
                print(line, flush=True)
            now = time.monotonic()
            if snap.state == "RUNNING" and now - last_print >= 1.5:
                last_print = now
                parts: list[str] = [f"[{snap.elapsed_s:5.1f}s]"]
                if needs_gpu(norm_mode):
                    gclk = f"{snap.live_gpu_clk_mhz}" if snap.live_gpu_clk_mhz is not None else "—"
                    mclk = f"{snap.live_gpu_mclk_mhz}" if snap.live_gpu_mclk_mhz is not None else "—"
                    gvdd = f"{snap.live_gpu_vdd_mv:.0f}mV" if snap.live_gpu_vdd_mv is not None else "—"
                    gpwr = f"{snap.live_gpu_w:.1f}W" if snap.live_gpu_w is not None else "—"
                    gt = (
                        f"{snap.live_gpu_edge_c:.0f}/{snap.live_gpu_hot_c:.0f}°C"
                        if snap.live_gpu_edge_c is not None and snap.live_gpu_hot_c is not None
                        else "—"
                    )
                    parts.append(
                        f"GPU {gclk}/{mclk}MHz {gvdd} {gpwr} {gt} fps={snap.fps:.1f} art={snap.artifact_pixels} mem={snap.vram_errors}"
                    )
                cclk = f"{snap.live_cpu_avg_mhz:.0f}" if snap.live_cpu_avg_mhz is not None else "—"
                cmax = f"{snap.live_cpu_max_mhz}" if snap.live_cpu_max_mhz is not None else "—"
                cv = f"{snap.live_cpu_vcore_mv:.0f}mV" if snap.live_cpu_vcore_mv is not None else "—"
                cpwr = f"{snap.live_cpu_w:.1f}W" if snap.live_cpu_w is not None else "—"
                ct = f"{snap.live_cpu_temp_c:.0f}°C" if snap.live_cpu_temp_c is not None else "—"
                f1 = f"{snap.live_fan1_rpm}" if snap.live_fan1_rpm is not None else "—"
                f2 = f"{snap.live_fan2_rpm}" if snap.live_fan2_rpm is not None else "—"
                parts.append(
                    f"CPU {cclk}MHz(pk {cmax}) {cv} {cpwr} {ct} [{snap.cpu_limiter_status}] pass={snap.cpu_passes} err={snap.cpu_errors}"
                )
                parts.append(f"Fans {f1}/{f2}RPM")
                print(" | ".join(parts), flush=True)
    except KeyboardInterrupt:
        snap = runner.stop("Interrupted by Ctrl+C")
        for line in snap.new_logs:
            print(line, flush=True)

    preset_lbl = "n/a"
    if needs_gpu(norm_mode) and live_gpu_cfg is not None:
        _, preset_lbl = pptable.identify_gpu_preset(live_gpu_cfg)
    elif needs_cpu(norm_mode):
        _, preset_lbl = cpu_control.identify_cpu_preset(cpu_control.read_live_cpu_config())
    append_stress_history(snap, preset_lbl)

    print(f"\n=== Result: {snap.state} ({snap.elapsed_s:.1f}s) ===")
    if needs_gpu(norm_mode):
        avg_g = f"{snap.avg_gpu_clk_mhz:.0f}" if snap.avg_gpu_clk_mhz is not None else "—"
        avg_v = f"{snap.avg_gpu_vdd_mv:.0f}" if snap.avg_gpu_vdd_mv is not None else "—"
        pk_w = f"{snap.peak_gpu_w:.1f}" if snap.peak_gpu_w is not None else "—"
        pk_t = f"{snap.peak_gpu_edge_c:.0f}/{snap.peak_gpu_hot_c:.0f}" if snap.peak_gpu_edge_c is not None and snap.peak_gpu_hot_c is not None else "—"
        print(
            f"GPU: avgCLK={avg_g} MHz (min {snap.min_gpu_clk_mhz or '—'}), avgVDD={avg_v} mV, "
            f"peakPower={pk_w} W, peakTemp={pk_t} °C | "
            f"Artifacts={snap.artifact_pixels} px, VRAM={snap.vram_errors}, ALU={snap.alu_errors}, GL={snap.gl_errors}"
        )
    avg_c = f"{snap.avg_cpu_clk_mhz:.0f}" if snap.avg_cpu_clk_mhz is not None else "—"
    avg_cv = f"{snap.avg_cpu_vcore_mv:.0f}" if snap.avg_cpu_vcore_mv is not None else "—"
    pk_cw = f"{snap.peak_cpu_w:.1f}" if snap.peak_cpu_w is not None else "—"
    pk_ct = f"{snap.peak_cpu_temp_c:.0f}" if snap.peak_cpu_temp_c is not None else "—"
    print(
        f"CPU: avgCLK={avg_c} MHz (peak {snap.max_cpu_clk_mhz or '—'}), avgVcore={avg_cv} mV, "
        f"peakPower={pk_cw} W, peakTemp={pk_ct} °C | Passes={snap.cpu_passes}, Errors={snap.cpu_errors}"
    )
    print(f"Kernel errors: {len(snap.kernel_errors)}")
    if snap.uv_advice and snap.uv_advice.reason_code != "ok":
        print(f"Advisor [{snap.uv_advice.level.upper()}]: {snap.uv_advice.title} — {snap.uv_advice.detail}")
    if snap.stop_reason:
        print(f"Summary: {snap.stop_reason}")

    if snap.state == "PASS":
        return 0
    if snap.state == "FAIL":
        return 2
    return 1


def _main_worker(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Internal CPU stress worker entry point.")
    parser.add_argument("--cpu-worker", action="store_true")
    parser.add_argument("--cpu-mode", default="cpu_all")
    parser.add_argument("--threads", type=int, default=0)
    parser.add_argument("--duration", type=int, default=10)
    parser.add_argument("--intensity", type=int, default=2)
    args = parser.parse_args(argv)
    if args.cpu_worker:
        return _run_cpu_worker_cli(
            duration_s=args.duration,
            intensity=args.intensity,
            cpu_mode=args.cpu_mode,
            threads=args.threads,
        )
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(_main_worker())
