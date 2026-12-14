"""Automated GPU static voltage offset search, preflight checks, and crash-safe journal."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from radeon5300m_uv import apply_helper, benchmark, cpu_control, pptable, sensors, stress_test

STEP_MV = -5.0
MIN_OFFSET_MV = -85.0
GUARD_MARGIN_MV = 15.0
MAX_AUTOTUNE_CLOCK_MHZ = 1250
MIN_CLOCK_MHZ = 1100.0
MAX_FPS_DROP_PCT = 2.0
MAX_START_HOTSPOT_C = 70.0
SOAK_DURATION_S = 600

GATE_STAGES: tuple[tuple[str, str, int], ...] = (
    ("shader", "medium", 5),
    ("shader", "extreme", 20),
    ("transient", "high", 20),
)

DEFAULT_JOURNAL_PATH = Path.home() / ".config" / "radeon5300m-uv" / "autotune_journal.json"
JOURNAL_VERSION = 2
# Unfinished steps from the unscoped v1 journal: they apply to every base config.
LEGACY_SCOPE = "*"

# Returned by the default hotspot probe while the dGPU is in D3cold (it is cool then).
GPU_ASLEEP = "asleep"

OVERRIDE_BOOT_MESSAGE = (
    f"{apply_helper.OVERRIDE_REBOOT_HINT} Do a full reboot before running Auto-Tune."
)

_HELPER_OUTPUT_LIMIT = 64 * 1024

_GAME_PROC_RE = re.compile(
    r"(?:^|/|\s)(?:RyGT|wine(?:64)?-preloader|wineserver|proton|gamescope|vkcube)(?:\s|$|\.exe)",
    re.IGNORECASE,
)


def _norm_offset(val: float) -> float:
    rounded = round(float(val), 2)
    return 0.0 if abs(rounded) < 1e-9 else rounded


def _offset_key(offset_mv: float) -> str:
    return f"{_norm_offset(offset_mv):.1f}"


def _atomic_write_bytes(
    path: Path, data: bytes, mode: int = 0o644, *, create_parent: bool = True
) -> None:
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(f"Short write to {tmp_path}")
            written += n
        os.fchmod(fd, mode)
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp_path, path)
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class GateResult:
    passed: bool
    reason: str = ""
    fps: float = 0.0
    avg_gpu_mhz: float | None = None
    errors: int = 0


@dataclass(frozen=True)
class StepRecord:
    offset_mv: float
    passed: bool
    reason: str
    fps: float = 0.0
    avg_gpu_mhz: float | None = None


@dataclass
class TuneResult:
    """Search outcome. `config` is set only after the long gate passed on the guarded table."""

    best_offset_mv: float | None
    floor_offset_mv: float | None
    steps: list[StepRecord]
    config: pptable.TuningConfig | None
    aborted: bool = False
    profile_path: Path | None = None
    long_gate_passed: bool | None = None
    long_gate_reason: str = ""


class TuneHooks(Protocol):
    """Applies candidate tables and runs the gates.

    When run_offset_search returns config=None or raises, the caller must restore the
    original table (for a session: cancel it), because the guarded table may be confirmed.
    """

    def apply(self, offset_mv: float) -> None: ...

    def confirm(self) -> None: ...

    def revert(self) -> None: ...

    def gate(self) -> GateResult: ...

    def long_gate(self) -> GateResult:
        """10-minute combined stress on the confirmed table, keeping the session alive."""
        ...


def journal_scope(cfg: pptable.TuningConfig) -> str:
    """Journal scope for a base config: hash of the sanitized config without its start offset.

    The start offset is left out so a crash record still applies when a later run starts
    from a different offset on the same base.
    """
    clean = replace(sanitized_autotune_base(cfg), static_voltage_offset_gfx_mv=0.0)
    blob = json.dumps(dataclasses.asdict(clean), sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


class JournalError(Exception):
    """The Auto-Tune journal exists but cannot be read or parsed; Auto-Tune must not run."""


def _journal_error(path: Path, detail: object) -> JournalError:
    return JournalError(
        f"Auto-Tune history {path} is unreadable or corrupt ({detail}). Auto-Tune will not "
        'run until you use "Reset Auto-Tune history".'
    )


def _strict_entries(raw: Any, where: str) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} is not an object")
    entries: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(value, dict):
            raise ValueError(f"{where} entry {key!r} is not an object")
        entries[str(key)] = dict(value)
    return entries


def _parse_journal(raw: Any) -> dict[str, dict[str, dict[str, Any]]]:
    if not isinstance(raw, dict):
        raise ValueError("top level is not an object")
    version = raw.get("version")
    scopes: dict[str, dict[str, dict[str, Any]]] = {}
    if version == JOURNAL_VERSION:
        raw_scopes = raw.get("scopes", {})
        if not isinstance(raw_scopes, dict):
            raise ValueError("scopes is not an object")
        for key, value in raw_scopes.items():
            entries = _strict_entries(value, f"scope {key!r}")
            if entries:
                scopes[str(key)] = entries
    elif version == 1:
        # v1 was not scoped and stored infrastructure errors as failures. Keep only its
        # crash leftovers, and apply them to every base until history is reset.
        legacy = {
            k: v
            for k, v in _strict_entries(raw.get("entries", {}), "entries").items()
            if v.get("status") == "started"
        }
        if legacy:
            scopes[LEGACY_SCOPE] = legacy
    else:
        raise ValueError(f"unknown journal version {version!r}")
    return scopes


def reset_journal(path: Path = DEFAULT_JOURNAL_PATH) -> None:
    """Delete the Auto-Tune history without parsing it, so a corrupt file can be reset."""
    TuneJournal(path=path).clear()


class TuneJournal:
    """Crash-safe offset journal, scoped to the base config (see journal_scope).

    Only gate verdicts ('failed') and crash leftovers ('started') count as failures. A user
    stop or an infrastructure error removes the step's entry (discard). Phase "long" keys the
    10-minute long gate separately from the short per-step gate.
    """

    def __init__(
        self,
        path: Path,
        scopes: dict[str, dict[str, dict[str, Any]]] | None = None,
        scope: str = "",
    ) -> None:
        self.path = path
        self.scopes: dict[str, dict[str, dict[str, Any]]] = scopes if scopes is not None else {}
        self.scope = scope

    @property
    def entries(self) -> dict[str, dict[str, Any]]:
        return self.scopes.setdefault(self.scope, {})

    @classmethod
    def load(cls, path: Path = DEFAULT_JOURNAL_PATH, *, scope: str = "") -> TuneJournal:
        """Load the journal. A missing file is empty; an unreadable or corrupt one raises
        JournalError, because losing crash records would let Auto-Tune retry them."""
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return cls(path=path, scope=scope)
        except (OSError, UnicodeDecodeError) as exc:
            raise _journal_error(path, exc) from exc
        try:
            scopes = _parse_journal(json.loads(text))
        except ValueError as exc:  # includes json.JSONDecodeError
            raise _journal_error(path, exc) from exc
        return cls(path=path, scopes=scopes, scope=scope)

    def use_scope(self, scope: str) -> None:
        self.scope = scope

    def _save(self) -> None:
        payload = {
            "version": JOURNAL_VERSION,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scopes": {k: v for k, v in self.scopes.items() if v},
        }
        data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_bytes(self.path, data)

    @staticmethod
    def _key(offset_mv: float, phase: str) -> str:
        key = _offset_key(offset_mv)
        return key if phase == "step" else f"{phase}:{key}"

    def status_of(self, offset_mv: float, *, phase: str = "step") -> str | None:
        entry = self.entries.get(self._key(offset_mv, phase))
        if not isinstance(entry, dict):
            return None
        status = entry.get("status")
        return str(status) if status is not None else None

    def is_failed(self, offset_mv: float, *, phase: str = "step") -> bool:
        """True if this offset failed its gate OR was left unfinished ('started')."""
        if self.status_of(offset_mv, phase=phase) in ("started", "failed"):
            return True
        legacy = self.scopes.get(LEGACY_SCOPE, {}).get(self._key(offset_mv, phase))
        return isinstance(legacy, dict) and legacy.get("status") == "started"

    def _set(self, offset_mv: float, phase: str, status: str, reason: str) -> None:
        self.entries[self._key(offset_mv, phase)] = {
            "offset_mv": _norm_offset(offset_mv),
            "phase": phase,
            "status": status,
            "reason": reason,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self._save()

    def mark_started(self, offset_mv: float, *, phase: str = "step") -> None:
        self._set(offset_mv, phase, "started", "step in progress")

    def mark_result(
        self, offset_mv: float, passed: bool, reason: str = "", *, phase: str = "step"
    ) -> None:
        self._set(offset_mv, phase, "passed" if passed else "failed", reason)

    def discard(self, offset_mv: float, *, phase: str = "step") -> None:
        """Forget a step that ended by user stop or infrastructure error."""
        if self.entries.pop(self._key(offset_mv, phase), None) is not None:
            self._save()

    def clear(self) -> None:
        """Reset Auto-Tune history for every base config."""
        self.scopes.clear()
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


def _scan_running_games() -> list[str]:
    found: list[str] = []
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return found
    my_pid = str(os.getpid())
    for entry in proc_root.iterdir():
        if not entry.name.isdigit() or entry.name == my_pid:
            continue
        try:
            raw_cmd = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        cmd = raw_cmd.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()
        if not cmd:
            continue
        if _GAME_PROC_RE.search(cmd):
            name = Path(cmd.split()[0]).name
            if name not in found:
                found.append(name)
    return found


def _read_ac_online() -> bool | None:
    ps_root = Path("/sys/class/power_supply")
    if not ps_root.is_dir():
        return None
    saw_mains = False
    for entry in sorted(ps_root.iterdir()):
        try:
            ptype = (entry / "type").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if ptype != "Mains":
            continue
        saw_mains = True
        try:
            if (entry / "online").read_text(encoding="utf-8").strip() == "1":
                return True
        except OSError:
            continue
    return False if saw_mains else None


def _is_zonepowerd_active() -> bool | None:
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", "t2-zonepowerd.service"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        return proc.stdout.strip() == "active"
    except Exception:
        return None


def _read_gpu_hotspot_c() -> float | str | None:
    """Hotspot in C, GPU_ASLEEP while the dGPU is in D3cold, or None if unreadable while awake."""
    tel = sensors.read_telemetry()
    if tel.is_sleeping:
        return GPU_ASLEEP
    return tel.temp_junction_c


def _is_udmabuf_busy() -> bool:
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return False
    my_pid = str(os.getpid())
    for entry in proc_root.iterdir():
        if not entry.name.isdigit() or entry.name == my_pid:
            continue
        fd_dir = entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except OSError:
            continue
        for fd_link in fds:
            try:
                target = os.readlink(fd_link)
            except OSError:
                continue
            if target == "/dev/udmabuf":
                return True
    return False


def _is_live_override_avfs_active() -> bool | None:
    tel = sensors.read_telemetry()
    if tel.is_sleeping or tel.live_pp_bytes is None:
        return None
    try:
        return bool(pptable.parse_pp_table(tel.live_pp_bytes).override_avfs_gb)
    except ValueError:
        return None


def _resolve_probe(probe: Any) -> Any:
    return probe() if callable(probe) else probe


def preflight(
    *,
    running_games: Callable[[], Sequence[str]] | Sequence[str] | None = None,
    ac_online: Callable[[], bool | None] | bool | None = None,
    zonepowerd_active: Callable[[], bool | None] | bool | None = None,
    hotspot_c: Callable[[], float | str | None] | float | str | None = None,
    udmabuf_busy: Callable[[], bool] | bool | None = None,
    override_avfs_active: Callable[[], bool | None] | bool | None = None,
    override_marker: Callable[[], bool] | bool | None = None,
    sync_fn: Callable[[], None] = os.sync,
) -> list[str]:
    """Return a list of English blocking issues; empty list means safe to run Auto-Tune."""
    issues: list[str] = []

    games = list(
        _resolve_probe(running_games) if running_games is not None else _scan_running_games()
    )
    if games:
        issues.append(f"Close active game/3D processes first: {', '.join(games)}.")

    is_ac = _resolve_probe(ac_online) if ac_online is not None else _read_ac_online()
    if is_ac is not True:
        issues.append("Connect AC power before running Auto-Tune (battery mode blocked).")

    zp = (
        _resolve_probe(zonepowerd_active)
        if zonepowerd_active is not None
        else _is_zonepowerd_active()
    )
    if zp is not True:
        issues.append("t2-zonepowerd.service is not active; start it before Auto-Tune.")

    hot = _resolve_probe(hotspot_c) if hotspot_c is not None else _read_gpu_hotspot_c()
    if hot is None:
        issues.append(
            "GPU hotspot temperature is unreadable while the GPU is awake; "
            "check amdgpu telemetry before Auto-Tune."
        )
    elif hot != GPU_ASLEEP and float(hot) >= MAX_START_HOTSPOT_C:
        issues.append(
            f"GPU hotspot is {hot:.0f} C (>= {MAX_START_HOTSPOT_C:.0f} C); let it cool first."
        )

    dmabuf = (
        bool(_resolve_probe(udmabuf_busy))
        if udmabuf_busy is not None
        else _is_udmabuf_busy()
    )
    if dmabuf:
        issues.append("/dev/udmabuf is currently held open by another process (close RyGT).")

    marker = (
        _resolve_probe(override_marker)
        if override_marker is not None
        else apply_helper.override_marker_present()
    )
    if marker is not False:
        issues.append(OVERRIDE_BOOT_MESSAGE)

    ov_active = (
        _resolve_probe(override_avfs_active)
        if override_avfs_active is not None
        else _is_live_override_avfs_active()
    )
    if ov_active is True:
        issues.append(
            "OverrideAvfsGb is currently active on the GPU; reboot cleanly before running Auto-Tune."
        )

    if not issues:
        sync_fn()
    return issues


def sanitized_autotune_base(base_cfg: pptable.TuningConfig) -> pptable.TuningConfig:
    """Strip unsafe runtime overrides and enforce the <= 1250 MHz ceiling."""
    return replace(
        base_cfg,
        override_avfs_gb=False,
        max_gfx_clock_mhz=min(int(base_cfg.max_gfx_clock_mhz), MAX_AUTOTUNE_CLOCK_MHZ),
    )


def build_candidate_offsets(start_offset_mv: float) -> list[float]:
    start = max(MIN_OFFSET_MV, min(0.0, _norm_offset(start_offset_mv)))
    # Walk down in STEP_MV steps from the clamped start; the start itself is not snapped to a grid.
    offsets: list[float] = []
    cur = start
    while cur >= MIN_OFFSET_MV - 1e-6:
        offsets.append(_norm_offset(cur))
        cur += STEP_MV
    return offsets


def evaluate_gate(res: GateResult, baseline_fps: float | None) -> tuple[bool, str]:
    """Validate hardware errors, clock floor (>= 1100 MHz), and FPS drop (<= 2%)."""
    if res.errors > 0:
        if res.reason and not res.passed:
            return False, res.reason
        return False, f"Detected {res.errors} hardware error(s)"
    if not res.passed:
        return False, res.reason or "Stability gate failed"
    if res.avg_gpu_mhz is None:
        return False, "Average GPU clock was not measured; cannot verify the 1100 MHz floor"
    if res.avg_gpu_mhz < MIN_CLOCK_MHZ:
        return (
            False,
            f"Average GPU clock {res.avg_gpu_mhz:.0f} MHz dropped below {MIN_CLOCK_MHZ:.0f} MHz",
        )
    if baseline_fps is not None and baseline_fps > 0.0:
        drop_pct = (baseline_fps - res.fps) / baseline_fps * 100.0
        if drop_pct > MAX_FPS_DROP_PCT:
            return (
                False,
                f"Performance dropped {drop_pct:.1f}% ({res.fps:.1f} vs {baseline_fps:.1f} FPS, limit {MAX_FPS_DROP_PCT:.0f}%)",
            )
    return True, res.reason or "PASS"


def evaluate_long_gate(res: GateResult) -> tuple[bool, str]:
    """Judge the long gate on stability only: no clock floor and no FPS baseline.

    Combined CPU+GPU load averaged 1002-1103 MHz on this laptop, so the step gate's
    1100 MHz floor would fail almost every run. `errors` counts shader/VRAM/ALU/GL/CPU and
    kernel GPU errors; `passed` is False unless the runner ended PASS, which also covers a
    hotspot-limit thermal stop.
    """
    if res.errors > 0:
        if res.reason and not res.passed:
            return False, res.reason
        return False, f"Detected {res.errors} hardware error(s)"
    if not res.passed:
        return False, res.reason or "Long gate failed"
    return True, res.reason or "PASS"


def long_gate_block_reason(journal: TuneJournal, base_cfg: pptable.TuningConfig) -> str | None:
    """Reason to refuse a run if a long gate failed or lost power for this base config."""
    entries = journal.scopes.get(journal_scope(base_cfg), {})
    for key, entry in sorted(entries.items()):
        if not key.startswith("long:") or entry.get("status") not in ("started", "failed"):
            continue
        try:
            offset = float(entry.get("offset_mv", key.split(":", 1)[1]))
        except (TypeError, ValueError):
            offset = 0.0
        return (
            f"Skipped: a previous long gate at {offset:+.0f} mV failed or lost power. "
            "Reset Auto-Tune history to retry."
        )
    return None


def _stopped(stop_event: threading.Event | None) -> bool:
    return stop_event is not None and stop_event.is_set()


def _abandon_step(hooks: TuneHooks, journal: TuneJournal, offset_mv: float, phase: str) -> None:
    """Undo a step ended by a user stop or an infrastructure error, then forget it.

    Neither is a verdict on the offset. Errors here are swallowed so the original
    exception survives; the caller restores the original table anyway.
    """
    try:
        hooks.revert()
    except Exception:  # noqa: BLE001
        pass
    try:
        journal.discard(offset_mv, phase=phase)
    except OSError:
        pass  # The 'started' entry stays and counts as failed, which is safe.


def run_offset_search(
    base_cfg: pptable.TuningConfig,
    hooks: TuneHooks,
    journal: TuneJournal,
    *,
    guard_mv: float = GUARD_MARGIN_MV,
    stop_event: threading.Event | None = None,
    on_progress: Callable[[int, int, float, StepRecord | None], None] | None = None,
    on_long_gate: Callable[[float], None] | None = None,
) -> TuneResult:
    """Step the static GFX offset by -5 mV down to -85 mV until the first failure, back off
    by guard_mv, then run the mandatory long gate on that guarded table.

    Infrastructure errors from the hooks propagate after their journal entry is removed.
    """
    clean_base = sanitized_autotune_base(base_cfg)
    journal.use_scope(journal_scope(clean_base))
    # Checked before the step search, so a known long-gate crash or failure costs no steps.
    blocked = long_gate_block_reason(journal, clean_base)
    if blocked is not None:
        return TuneResult(None, None, [], None, long_gate_passed=False, long_gate_reason=blocked)
    candidates = build_candidate_offsets(clean_base.static_voltage_offset_gfx_mv)

    floor_offset: float | None = None
    baseline_fps: float | None = None
    steps: list[StepRecord] = []
    aborted = False

    total = len(candidates)
    for idx, offset in enumerate(candidates, start=1):
        if _stopped(stop_event):
            aborted = True
            break

        if journal.is_failed(offset):
            rec = StepRecord(
                offset_mv=offset,
                passed=False,
                reason="Skipped: previous run failed or lost power during this step",
            )
            steps.append(rec)
            if on_progress is not None:
                on_progress(idx, total, offset, rec)
            break

        if on_progress is not None:
            on_progress(idx, total, offset, None)

        journal.mark_started(offset)
        try:
            hooks.apply(offset)
            gate_res = hooks.gate()
        except BaseException:
            _abandon_step(hooks, journal, offset, "step")
            raise

        if _stopped(stop_event):
            _abandon_step(hooks, journal, offset, "step")
            aborted = True
            rec = StepRecord(
                offset_mv=offset,
                passed=False,
                reason="Aborted by user",
                fps=gate_res.fps,
                avg_gpu_mhz=gate_res.avg_gpu_mhz,
            )
            steps.append(rec)
            if on_progress is not None:
                on_progress(idx, total, offset, rec)
            break

        passed, reason = evaluate_gate(gate_res, baseline_fps)
        journal.mark_result(offset, passed, reason)
        rec = StepRecord(
            offset_mv=offset,
            passed=passed,
            reason=reason,
            fps=gate_res.fps,
            avg_gpu_mhz=gate_res.avg_gpu_mhz,
        )
        steps.append(rec)
        if on_progress is not None:
            on_progress(idx, total, offset, rec)

        if passed:
            hooks.confirm()
            floor_offset = offset
            if baseline_fps is None and gate_res.fps > 0.0:
                baseline_fps = gate_res.fps
        else:
            hooks.revert()
            break

    if floor_offset is None:
        return TuneResult(None, None, steps, None, aborted=aborted)
    best_offset = _norm_offset(min(0.0, floor_offset + guard_mv))
    if aborted or _stopped(stop_event):
        return TuneResult(best_offset, floor_offset, steps, None, aborted=True)

    if on_long_gate is not None:
        on_long_gate(best_offset)
    journal.mark_started(best_offset, phase="long")
    try:
        hooks.apply(best_offset)
        # Confirmed first: the helper reverts an unconfirmed step after 120 s, and the
        # long gate keeps the session alive with keepalive pings instead.
        hooks.confirm()
        long_res = hooks.long_gate()
    except BaseException:
        _abandon_step(hooks, journal, best_offset, "long")
        raise

    if _stopped(stop_event):
        _abandon_step(hooks, journal, best_offset, "long")
        return TuneResult(
            best_offset, floor_offset, steps, None, aborted=True, long_gate_reason="Aborted by user"
        )

    long_passed, long_reason = evaluate_long_gate(long_res)
    journal.mark_result(best_offset, long_passed, long_reason, phase="long")
    final_cfg = replace(
        clean_base,
        static_voltage_offset_gfx_mv=best_offset,
        override_avfs_gb=False,
    )
    return TuneResult(
        best_offset_mv=best_offset,
        floor_offset_mv=floor_offset,
        steps=steps,
        config=final_cfg if long_passed else None,
        long_gate_passed=long_passed,
        long_gate_reason=long_reason,
    )


def save_autotuned_profile(
    cfg: pptable.TuningConfig,
    *,
    day: date | None = None,
    directory: Path | None = None,
) -> Path:
    """Save final safe config as `Auto-Tuned YYYY-MM-DD` user profile without touching boot config."""
    safe_cfg = sanitized_autotune_base(cfg)
    stamp = (day or date.today()).isoformat()
    return pptable.save_profile_json(f"Auto-Tuned {stamp}", safe_cfg, directory=directory)


def run_step_gate(
    *,
    stages: Sequence[tuple[str, str, int]] = GATE_STAGES,
    runner_factory: Callable[[stress_test.StressConfig], Any] = stress_test.StressRunner,
    sleep: Callable[[float], None] = time.sleep,
    stop_event: threading.Event | None = None,
    poll_interval_s: float = 0.25,
) -> GateResult:
    """Run stepped stability verification (`shader medium 5s`, `shader extreme 20s`, `transient high 20s`)."""
    cpu_reader = cpu_control.CpuTelemetryReader()
    measured_fps = 0.0
    sustained_clk_mhz: float | None = None
    fallback_clocks: list[float] = []

    for mode, intensity, dur_s in stages:
        if stop_event is not None and stop_event.is_set():
            return GateResult(passed=False, reason="Aborted by user", fps=measured_fps)

        cfg = stress_test.StressConfig(
            mode=mode,
            duration_s=dur_s,
            intensity=intensity,
            bench=(mode == "shader" and intensity == "extreme"),
        )
        runner = runner_factory(cfg)
        snap = runner.start()
        try:
            while snap.state == "RUNNING":
                if stop_event is not None and stop_event.is_set():
                    snap = runner.stop("Aborted by user")
                    return GateResult(passed=False, reason="Aborted by user", fps=measured_fps)
                sleep(poll_interval_s)
                gpu_tel = sensors.read_telemetry() if runner_factory is stress_test.StressRunner else None
                cpu_tel = cpu_reader.read() if runner_factory is stress_test.StressRunner else None
                snap = runner.poll(gpu_tel=gpu_tel, cpu_tel=cpu_tel)
        except BaseException:
            if getattr(runner, "snap", snap).state == "RUNNING":
                runner.stop("Auto-Tune gate interrupted")
            raise

        err_count = int(snap.total_hardware_errors)
        if snap.state != "PASS" or err_count > 0:
            detail = snap.stop_reason or f"{mode} {intensity} ended {snap.state}"
            avg_clk = (
                sustained_clk_mhz
                if sustained_clk_mhz is not None
                else (sum(fallback_clocks) / len(fallback_clocks) if fallback_clocks else snap.avg_gpu_clk_mhz)
            )
            return GateResult(
                passed=False,
                reason=detail,
                fps=measured_fps,
                avg_gpu_mhz=avg_clk,
                errors=max(err_count, 1 if snap.state != "PASS" else 0),
            )

        if snap.avg_gpu_clk_mhz is not None:
            if mode == "shader" and intensity == "extreme":
                sustained_clk_mhz = float(snap.avg_gpu_clk_mhz)
            elif mode != "transient":
                fallback_clocks.append(float(snap.avg_gpu_clk_mhz))
        if mode == "shader" and intensity == "extreme" and snap.fps > 0:
            measured_fps = float(snap.fps)
        elif measured_fps <= 0 and snap.fps > 0:
            measured_fps = float(snap.fps)

    avg_clk = (
        sustained_clk_mhz
        if sustained_clk_mhz is not None
        else (sum(fallback_clocks) / len(fallback_clocks) if fallback_clocks else None)
    )
    return GateResult(passed=True, reason="PASS", fps=measured_fps, avg_gpu_mhz=avg_clk, errors=0)


def run_soak_check(
    duration_s: int = SOAK_DURATION_S,
    *,
    preset_label: str = "Auto-Tuned",
    runner_factory: Callable[[stress_test.StressConfig], Any] = stress_test.StressRunner,
    stop_event: threading.Event | None = None,
    sleep: Callable[[float], None] = time.sleep,
    on_heartbeat: Callable[[], None] | None = None,
) -> GateResult:
    """Run final sustained combined verification after selecting the guarded offset."""
    cfg = stress_test.StressConfig(
        mode="combined",
        duration_s=duration_s,
        intensity="high",
        bench=True,
    )
    runner = runner_factory(cfg)
    cpu_reader = cpu_control.CpuTelemetryReader()
    samples: list[benchmark.BenchSample] = []
    snap = runner.start()
    last_hb = time.monotonic()
    try:
        while snap.state == "RUNNING":
            if stop_event is not None and stop_event.is_set():
                snap = runner.stop("Aborted by user")
                return GateResult(passed=False, reason="Soak aborted by user")
            if on_heartbeat is not None and time.monotonic() - last_hb >= 30.0:
                on_heartbeat()
                last_hb = time.monotonic()
            sleep(0.5)
            gpu_tel = sensors.read_telemetry() if runner_factory is stress_test.StressRunner else None
            cpu_tel = cpu_reader.read() if runner_factory is stress_test.StressRunner else None
            snap = runner.poll(gpu_tel=gpu_tel, cpu_tel=cpu_tel)
            samples.append(benchmark._sample_from(snap, None))
    except BaseException:
        if getattr(runner, "snap", snap).state == "RUNNING":
            runner.stop("Soak check failed")
        raise

    result = benchmark.score_run(samples, snap, preset_label)
    if snap.state != "PASS" or result.errors > 0:
        return GateResult(
            passed=False,
            reason=snap.stop_reason or f"Combined soak ended {snap.state} ({result.errors} errors)",
            fps=result.gpu_fps,
            avg_gpu_mhz=result.avg_gpu_mhz,
            errors=result.errors,
        )
    return GateResult(
        passed=True,
        reason=f"Combined {duration_s}s soak PASSED ({result.gpu_fps:.1f} FPS, 0 errors)",
        fps=result.gpu_fps,
        avg_gpu_mhz=result.avg_gpu_mhz,
        errors=0,
    )


def run_long_gate(
    *,
    stop_event: threading.Event | None = None,
    on_heartbeat: Callable[[], None] | None = None,
) -> GateResult:
    """The mandatory long gate: SOAK_DURATION_S of `combined` stress with keepalive pings."""
    return run_soak_check(
        SOAK_DURATION_S,
        preset_label="Auto-Tune long gate",
        stop_event=stop_event,
        on_heartbeat=on_heartbeat,
    )


class _PipeDrain:
    """Reads a helper pipe on a thread so a full pipe can never block the root helper.

    Keeps only the last _HELPER_OUTPUT_LIMIT bytes.
    """

    def __init__(self, stream: Any, name: str) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, args=(stream,), name=name, daemon=True)
        self._thread.start()

    def _run(self, stream: Any) -> None:
        read = getattr(stream, "read1", None) or stream.read
        try:
            while True:
                chunk = read(65536)
                if not chunk:
                    break
                with self._lock:
                    self._buf.extend(chunk)
                    if len(self._buf) > _HELPER_OUTPUT_LIMIT:
                        del self._buf[:-_HELPER_OUTPUT_LIMIT]
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def text(self, wait_s: float = 0.0) -> str:
        if wait_s > 0.0:
            self._thread.join(timeout=wait_s)
        with self._lock:
            return bytes(self._buf).decode("utf-8", errors="replace")


class PrivilegedSessionClient:
    """Controller for one `apply_helper.py --session-dir` privileged session."""

    def __init__(
        self,
        session_dir: Path,
        proc: subprocess.Popen[bytes] | None = None,
        *,
        poll_interval_s: float = 0.05,
        timeout_s: float = 60.0,
        abort_timeout_s: float = 15.0,
        cleanup_dir: bool = True,
    ) -> None:
        self.session_dir = session_dir
        self.proc = proc
        self.poll_interval_s = poll_interval_s
        self.timeout_s = timeout_s
        self.abort_timeout_s = abort_timeout_s
        self.cleanup_dir = cleanup_dir
        self._step = 0
        self._active_step: int | None = None
        self._closed = False
        self._lock = threading.Lock()
        self._stdout_drain: _PipeDrain | None = None
        self._stderr_drain: _PipeDrain | None = None
        if proc is not None and proc.stdout is not None:
            self._stdout_drain = _PipeDrain(proc.stdout, "session-helper-stdout")
        if proc is not None and proc.stderr is not None:
            self._stderr_drain = _PipeDrain(proc.stderr, "session-helper-stderr")

    @classmethod
    def start_pkexec(
        cls,
        stock_bytes: bytes,
        *,
        sync_power_cap: bool = True,
        helper_path: Path | None = None,
        timeout_s: float = 120.0,
    ) -> PrivilegedSessionClient:
        session_dir = Path(tempfile.mkdtemp(prefix="r5300m_sess_"))
        os.chmod(session_dir, 0o700)
        stock_file = session_dir / "stock.bin"
        _atomic_write_bytes(stock_file, stock_bytes, mode=0o600)

        helper = helper_path or Path(apply_helper.__file__).resolve()
        cmd = [
            "pkexec",
            sys.executable,
            str(helper),
            "--stock-bin",
            str(stock_file),
            "--session-dir",
            str(session_dir),
        ]
        if sync_power_cap:
            cmd.append("--sync-power-cap")

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except Exception:
            shutil.rmtree(session_dir, ignore_errors=True)
            raise
        return cls(session_dir, proc=proc, timeout_s=timeout_s, cleanup_dir=True)

    def _write_control(self, name: str, text: str = "1\n") -> None:
        # Never recreate a session directory that cancel() or cleanup already removed.
        _atomic_write_bytes(
            self.session_dir / name, text.encode("utf-8"), mode=0o644, create_parent=False
        )

    @staticmethod
    def _read_status(path: Path) -> str | None:
        """Return a helper status line once it is complete (newline-terminated), else None."""
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            return None
        if not text.endswith("\n"):
            return None  # Created but still being written.
        return text.strip()

    def ping(self) -> None:
        """Reset the privileged helper's idle timer while long work runs between applies."""
        with self._lock:
            if self._closed or not self.session_dir.exists():
                return
            self._write_control("keepalive", f"{time.time_ns()}\n")

    def _check_proc_alive(self) -> None:
        if self.proc is not None:
            rc = self.proc.poll()
            if rc is not None:
                stderr = ""
                if self._stderr_drain is not None:
                    stderr = self._stderr_drain.text(wait_s=1.0).strip()[-2000:]
                if rc in (126, 127):
                    raise RuntimeError("pkexec authentication canceled")
                raise RuntimeError(stderr or f"Helper session exited early (code {rc})")

    def apply_table(self, table_bytes: bytes) -> str:
        """Send request-N.bin and wait for applied-N or rejected-N.

        Returns the SHA-256 the helper reports, which must match the request's SHA-256.
        """
        expected = pptable.sha256_hex(table_bytes)
        with self._lock:
            if self._closed:
                raise RuntimeError("Privileged session already closed")
            self._step += 1
            n = self._step
            _atomic_write_bytes(
                self.session_dir / f"request-{n}.bin", table_bytes, mode=0o644, create_parent=False
            )

        applied_path = self.session_dir / f"applied-{n}"
        rejected_path = self.session_dir / f"rejected-{n}"
        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            applied = self._read_status(applied_path)
            if applied is not None:
                # Active even on a mismatch, so revert() can still ask the helper to abort.
                self._active_step = n
                if applied != expected:
                    raise RuntimeError(
                        f"Helper reported SHA-256 {applied[:16]!r} for request {n}, "
                        f"expected {expected[:16]}"
                    )
                return applied
            rejected = self._read_status(rejected_path)
            if rejected is not None:
                self._active_step = None
                raise ValueError(rejected or f"Session rejected request {n}")
            self._check_proc_alive()
            time.sleep(self.poll_interval_s)
        if applied_path.exists():
            self._active_step = n  # The helper wrote the table; let revert() abort it.
        raise TimeoutError(f"Timed out waiting for applied-{n}")

    def confirm_step(self) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("Privileged session already closed; cannot confirm")
            if self._active_step is None:
                return
            n = self._active_step
            self._write_control(f"confirm-{n}")
            self._active_step = None

    def abort_step(self) -> None:
        """Ask the helper to revert the active step and check its reverted-N status."""
        with self._lock:
            if self._active_step is None:
                return
            n = self._active_step
            if self._closed:
                # cancel() already asked the helper to restore the original table.
                self._active_step = None
                return
            self._write_control(f"abort-{n}")
        reverted_path = self.session_dir / f"reverted-{n}"
        deadline = time.monotonic() + self.abort_timeout_s
        try:
            while time.monotonic() < deadline:
                status = self._read_status(reverted_path)
                if status is not None:
                    if "power1_cap_failed" in status:
                        raise RuntimeError(
                            f"Step {n} reverted, but restoring power1_cap failed ({status})"
                        )
                    word = status.split()[0] if status else ""
                    if word not in ("revert", "stopped"):
                        raise RuntimeError(f"Unexpected revert status for step {n}: {status!r}")
                    return
                if self.proc is not None and self.proc.poll() is not None:
                    self._check_proc_alive()
                time.sleep(self.poll_interval_s)
            raise TimeoutError(f"Timed out waiting for reverted-{n}")
        finally:
            self._active_step = None

    def finish(self) -> int:
        """Keep the last confirmed table live and end the helper session cleanly."""
        with self._lock:
            if self._closed:
                return 0
            self._closed = True
            self._write_control("finish")
        try:
            if self.proc is not None:
                return int(self.proc.wait(timeout=15.0))
            return 0
        finally:
            self._cleanup()

    def cancel(self) -> int:
        """Restore the original pp_table and end the helper session."""
        # Always allow writing `cancel` immediately so an in-flight stop/close wins.
        try:
            if self.session_dir.exists():
                self._write_control("cancel")
        except OSError:
            pass
        with self._lock:
            self._closed = True
        try:
            if self.proc is not None:
                return int(self.proc.wait(timeout=15.0))
            return 2
        finally:
            self._cleanup()

    def _cleanup(self) -> None:
        if not self.cleanup_dir:
            return
        if self.proc is not None and self.proc.poll() is None:
            return
        if self.session_dir.exists():
            shutil.rmtree(self.session_dir, ignore_errors=True)


class SessionTuneHooks:
    """TuneHooks adapter backed by PrivilegedSessionClient + run_step_gate."""

    def __init__(
        self,
        session: PrivilegedSessionClient,
        stock_bytes: bytes,
        base_cfg: pptable.TuningConfig,
        *,
        stop_event: threading.Event | None = None,
        gate_fn: Callable[..., GateResult] = run_step_gate,
        long_gate_fn: Callable[..., GateResult] | None = None,
    ) -> None:
        self._session = session
        self._stock_bytes = stock_bytes
        self._base_cfg = sanitized_autotune_base(base_cfg)
        self._stop_event = stop_event
        self._gate_fn = gate_fn
        self._long_gate_fn = long_gate_fn or run_long_gate

    def apply(self, offset_mv: float) -> None:
        cfg = replace(
            self._base_cfg,
            static_voltage_offset_gfx_mv=_norm_offset(offset_mv),
            override_avfs_gb=False,
        )
        raw = pptable.apply_config_to_bytes(self._stock_bytes, cfg)
        pptable.validate_binary_against_stock(self._stock_bytes, raw)
        self._session.apply_table(raw)

    def confirm(self) -> None:
        self._session.confirm_step()

    def revert(self) -> None:
        self._session.abort_step()

    def gate(self) -> GateResult:
        return self._gate_fn(stop_event=self._stop_event)

    def long_gate(self) -> GateResult:
        return self._long_gate_fn(stop_event=self._stop_event, on_heartbeat=self._session.ping)
