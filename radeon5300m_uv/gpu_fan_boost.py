"""Automatic GPU-wake fan pre-ramp controller over t2-fancontrol's Unix socket."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from radeon5300m_uv import dgpu_lock, sensors

T2_FANCONTROL_SOCK = Path("/run/t2-fancontrol/daemon.sock")
CONFIG_DIR = Path.home() / ".config" / "radeon5300m-uv"
BOOST_CONFIG_PATH = CONFIG_DIR / "gpu_fan_boost.json"
BOOST_STATUS_PATH = CONFIG_DIR / "gpu_fan_boost_status.json"
USER_SYSTEMD_DIR = Path.home() / ".config" / "systemd" / "user"
USER_SERVICE_NAME = "mbp16-gpu-fan-boost.service"
USER_SERVICE_PATH = USER_SYSTEMD_DIR / USER_SERVICE_NAME
PASSIVE_POWER_PROBE_MAX_W = 8.0
FALLBACK_ACTIVE_PROBE_INTERVAL_S = 8.0


@dataclass
class GpuFanBoostConfig:
    enabled: bool = True
    wake_floor_pct: int = 32
    load_floor_pct: int = 45
    wake_debounce_s: int = 3
    load_trigger_busy_pct: int = 35
    load_trigger_watts: float = 20.0
    cooldown_s: int = 15


@dataclass
class BoostPersistedState:
    config: GpuFanBoostConfig = field(default_factory=GpuFanBoostConfig)
    boost_active: bool = False
    base_soak_temp_c: int = 58
    base_curve: list[tuple[int, int]] = field(
        default_factory=lambda: [(50, 15), (72, 40), (92, 80)]
    )


@dataclass
class BoostRuntimeStatus:
    phase: str = "IDLE"  # IDLE, DEBOUNCING, PRE_RAMP, LOAD_BOOST, COOLDOWN, NATIVE_SMC, DISABLED, NO_SOCKET
    boost_active: bool = False
    applied_floor_pct: int = 0
    cooldown_remaining_s: int = 0
    gpu_runtime_status: str | None = None
    updated_at: float = 0.0
    message: str = "Idle (using base fan curve)"


def validate_boost_config(cfg: GpuFanBoostConfig) -> list[str]:
    errors: list[str] = []
    if not (15 <= int(cfg.wake_floor_pct) <= 70):
        errors.append(f"Wake floor {cfg.wake_floor_pct}% must be within [15; 70]%.")
    if not (int(cfg.wake_floor_pct) <= int(cfg.load_floor_pct) <= 85):
        errors.append(
            f"Load floor {cfg.load_floor_pct}% must be >= wake floor ({cfg.wake_floor_pct}%) and <= 85%."
        )
    if not (1 <= int(cfg.wake_debounce_s) <= 30):
        errors.append(f"Wake debounce {cfg.wake_debounce_s} s must be within [1; 30] s.")
    if not (3 <= int(cfg.cooldown_s) <= 120):
        errors.append(f"Cooldown {cfg.cooldown_s} s must be within [3; 120] s.")
    if not (10 <= int(cfg.load_trigger_busy_pct) <= 95):
        errors.append("Load trigger busy % must be within [10; 95]%.")
    if not (5.0 <= float(cfg.load_trigger_watts) <= 45.0):
        errors.append("Load trigger watts must be within [5; 45] W.")
    return errors


def parse_curve_points(raw: str) -> list[tuple[int, int]] | None:
    pts: list[tuple[int, int]] = []
    for item in raw.strip().split(","):
        item = item.strip()
        if ":" not in item:
            continue
        t_s, p_s = item.split(":", 1)
        try:
            pts.append((max(0, min(100, int(t_s))), max(0, min(100, int(p_s)))))
        except ValueError:
            return None
    return pts if len(pts) == 3 else None


def format_curve_points(points: list[tuple[int, int]]) -> str:
    return ",".join(f"{int(t)}:{int(s)}" for t, s in points[:3])


def compute_boosted_curve(
    base_points: list[tuple[int, int]], floor_pct: int
) -> list[tuple[int, int]]:
    """Return monotonic 3-point curve keeping base temps and lifting minimum floor."""
    if len(base_points) != 3:
        base_points = [(50, 15), (72, 40), (92, 80)]
    floor = max(0, min(100, int(floor_pct)))
    (t1, b1), (t2, b2), (t3, b3) = base_points
    s1 = max(int(b1), floor)
    s2 = max(int(b2), min(100, s1 + 8))
    s3 = max(int(b3), min(100, max(s2 + 5, floor + 15)))
    s2 = max(s1, min(s2, s3))
    return [(int(t1), s1), (int(t2), s2), (int(t3), s3)]


def query_fancontrol_state(
    sock_path: Path = T2_FANCONTROL_SOCK, timeout_s: float = 1.5
) -> dict[str, str] | None:
    """Query live t2-fancontrol state over its unprivileged Unix socket."""
    if not sock_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout_s)
            sock.connect(str(sock_path))
            sock.sendall(b"GET_STATE\n")
            chunks: list[bytes] = []
            while True:
                data = sock.recv(4096)
                if not data:
                    break
                chunks.append(data)
                if b"\n\n" in b"".join(chunks):
                    break
    except OSError:
        return None

    raw = b"".join(chunks).decode("utf-8", errors="replace")
    out: dict[str, str] = {}
    for line in raw.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out if out.get("ok") == "1" else None


def send_fancontrol_curve(
    soak_temp_c: int,
    points: list[tuple[int, int]],
    sock_path: Path = T2_FANCONTROL_SOCK,
    timeout_s: float = 1.5,
) -> bool:
    """Send SET_CURVE command to t2-fancontrol Unix socket."""
    if not sock_path.exists() or len(points) != 3:
        return False
    soak = max(30, min(100, int(soak_temp_c)))
    cmd = f"SET_CURVE {soak} {format_curve_points(points)}\n".encode("utf-8")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout_s)
            sock.connect(str(sock_path))
            sock.sendall(cmd)
            data = sock.recv(4096).decode("utf-8", errors="replace")
            return "ok=1" in data
    except OSError:
        return False


def load_boost_state(path: Path = BOOST_CONFIG_PATH) -> BoostPersistedState:
    if not path.exists():
        return BoostPersistedState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return BoostPersistedState()
        cfg_raw = raw.get("config", {})
        defaults = GpuFanBoostConfig()
        cfg = GpuFanBoostConfig(
            enabled=bool(cfg_raw.get("enabled", defaults.enabled)),
            wake_floor_pct=int(cfg_raw.get("wake_floor_pct", defaults.wake_floor_pct)),
            load_floor_pct=int(cfg_raw.get("load_floor_pct", defaults.load_floor_pct)),
            wake_debounce_s=int(cfg_raw.get("wake_debounce_s", defaults.wake_debounce_s)),
            load_trigger_busy_pct=int(
                cfg_raw.get("load_trigger_busy_pct", defaults.load_trigger_busy_pct)
            ),
            load_trigger_watts=float(
                cfg_raw.get("load_trigger_watts", defaults.load_trigger_watts)
            ),
            cooldown_s=int(cfg_raw.get("cooldown_s", defaults.cooldown_s)),
        )
        raw_curve = raw.get("base_curve", [[50, 15], [72, 40], [92, 80]])
        curve = [
            (int(pt[0]), int(pt[1])) for pt in raw_curve if isinstance(pt, (list, tuple)) and len(pt) == 2
        ]
        if len(curve) != 3:
            curve = [(50, 15), (72, 40), (92, 80)]
        return BoostPersistedState(
            config=cfg,
            boost_active=bool(raw.get("boost_active", False)),
            base_soak_temp_c=max(30, min(100, int(raw.get("base_soak_temp_c", 58)))),
            base_curve=curve,
        )
    except Exception:
        return BoostPersistedState()


def save_boost_state(state: BoostPersistedState, path: Path = BOOST_CONFIG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "config": asdict(state.config),
        "boost_active": bool(state.boost_active),
        "base_soak_temp_c": int(state.base_soak_temp_c),
        "base_curve": [[int(t), int(s)] for t, s in state.base_curve],
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def save_boost_config_only(cfg: GpuFanBoostConfig, path: Path = BOOST_CONFIG_PATH) -> None:
    errors = validate_boost_config(cfg)
    if errors:
        raise ValueError(errors[0])
    cur = load_boost_state(path)
    cur.config = cfg
    save_boost_state(cur, path)


def sync_manual_base_curve(
    soak_temp_c: int,
    curve: list[tuple[int, int]],
    path: Path = BOOST_CONFIG_PATH,
) -> None:
    """Update stored baseline fan curve when user manually changes t2-fancontrol settings."""
    if len(curve) != 3:
        return
    cur = load_boost_state(path)
    cur.base_soak_temp_c = max(30, min(100, int(soak_temp_c)))
    cur.base_curve = [(int(t), int(s)) for t, s in curve]
    cur.boost_active = False
    save_boost_state(cur, path)


def write_runtime_status(status: BoostRuntimeStatus, path: Path = BOOST_STATUS_PATH) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(status)) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def read_runtime_status_file(path: Path = BOOST_STATUS_PATH) -> BoostRuntimeStatus | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return BoostRuntimeStatus(
            phase=str(raw.get("phase", "IDLE")),
            boost_active=bool(raw.get("boost_active", False)),
            applied_floor_pct=int(raw.get("applied_floor_pct", 0)),
            cooldown_remaining_s=int(raw.get("cooldown_remaining_s", 0)),
            gpu_runtime_status=raw.get("gpu_runtime_status"),
            updated_at=float(raw.get("updated_at", 0.0)),
            message=str(raw.get("message", "")),
        )
    except Exception:
        return None


class GpuFanBoostController:
    """Pure state machine managing GPU wake/load fan pre-ramp cleanly."""

    def __init__(
        self,
        state: BoostPersistedState,
        query_fn: Callable[[], dict[str, str] | None] = query_fancontrol_state,
        set_curve_fn: Callable[[int, list[tuple[int, int]]], bool] = send_fancontrol_curve,
        persist_fn: Callable[[BoostPersistedState], None] | None = None,
    ) -> None:
        self.state = state
        self._query_fn = query_fn
        self._set_curve_fn = set_curve_fn
        self._persist_fn = persist_fn
        self._initialized = False
        self._applied_floor_pct = 0
        self._wake_pre_ramp_consumed = False
        self._wake_since: float | None = None
        self._heavy_since: float | None = None
        self._idle_since: float | None = None
        self._light_since: float | None = None
        self.status = BoostRuntimeStatus()

    def _save_state(self) -> None:
        if self._persist_fn is not None:
            self._persist_fn(self.state)

    def _restore_base(self) -> bool:
        ok = self._set_curve_fn(self.state.base_soak_temp_c, self.state.base_curve)
        if ok:
            self.state.boost_active = False
            self._applied_floor_pct = 0
            self._idle_since = None
            self._light_since = None
            self._save_state()
        return ok

    def _apply_floor(self, floor_pct: int) -> bool:
        boosted = compute_boosted_curve(self.state.base_curve, floor_pct)
        ok = self._set_curve_fn(self.state.base_soak_temp_c, boosted)
        if ok:
            was = self.state.boost_active
            self.state.boost_active = True
            self._applied_floor_pct = int(floor_pct)
            if not was:
                self._save_state()
        return ok

    def reload_config(self, cfg: GpuFanBoostConfig) -> None:
        self.state.config = cfg
        if self.state.boost_active and not cfg.enabled:
            self._restore_base()

    def step(
        self,
        now: float,
        gpu_runtime_status: str | None,
        gpu_busy_pct: int | None,
        gpu_power_w: float | None,
    ) -> BoostRuntimeStatus:
        cfg = self.state.config
        daemon_state = self._query_fn()

        if daemon_state is None:
            self.status = BoostRuntimeStatus(
                phase="NO_SOCKET",
                boost_active=self.state.boost_active,
                applied_floor_pct=self._applied_floor_pct,
                gpu_runtime_status=gpu_runtime_status,
                updated_at=now,
                message="t2-fancontrol socket unavailable",
            )
            return self.status

        if daemon_state.get("control_active") != "1":
            if self.state.boost_active:
                self.state.boost_active = False
                self._applied_floor_pct = 0
                self._save_state()
            self._wake_since = None
            self._heavy_since = None
            self._idle_since = None
            self.status = BoostRuntimeStatus(
                phase="NATIVE_SMC",
                boost_active=False,
                gpu_runtime_status=gpu_runtime_status,
                updated_at=now,
                message="Native Apple SMC fan control active (Pre-Ramp paused)",
            )
            return self.status

        live_pts = parse_curve_points(daemon_state.get("custom_curve", ""))
        live_soak_raw = daemon_state.get("system_temp_target_c", "")
        live_soak = int(live_soak_raw) if live_soak_raw.isdigit() else self.state.base_soak_temp_c

        gpu_active = gpu_runtime_status == "active"
        heavy_load = gpu_active and (
            (gpu_busy_pct is not None and gpu_busy_pct >= cfg.load_trigger_busy_pct)
            or (gpu_power_w is not None and gpu_power_w >= cfg.load_trigger_watts)
        )
        gpu_idle = (not gpu_active) or (
            (gpu_busy_pct is not None and gpu_busy_pct < 10)
            and (gpu_power_w is None or gpu_power_w < 12.0)
        )

        if not self._initialized:
            self._initialized = True
            if self.state.boost_active and (not gpu_active or gpu_idle):
                # Recover base curve if host/user restarted while boost was active
                self._restore_base()
            elif not self.state.boost_active and live_pts is not None:
                self.state.base_soak_temp_c = live_soak
                self.state.base_curve = live_pts
                self._save_state()
            if gpu_active and gpu_idle:
                # Starting while dGPU is already sitting idle at active: don't pre-ramp until next load or sleep/wake
                self._wake_pre_ramp_consumed = True

        if not cfg.enabled:
            if self.state.boost_active:
                self._restore_base()
            self._wake_since = None
            self._heavy_since = None
            self.status = BoostRuntimeStatus(
                phase="DISABLED",
                boost_active=False,
                gpu_runtime_status=gpu_runtime_status,
                updated_at=now,
                message="GPU Wake Fan Pre-Ramp disabled",
            )
            return self.status

        if not self.state.boost_active and live_pts is not None:
            if live_pts != self.state.base_curve or live_soak != self.state.base_soak_temp_c:
                self.state.base_soak_temp_c = live_soak
                self.state.base_curve = live_pts
                self._save_state()

        if not gpu_active:
            self._wake_pre_ramp_consumed = False

        if not self.state.boost_active:
            should_boost = gpu_active and ((not gpu_idle) or (not self._wake_pre_ramp_consumed))
            if not should_boost:
                self._wake_since = None
                idle_msg = (
                    f"Idle (dGPU active, low load) — base curve ({format_curve_points(self.state.base_curve)})"
                    if gpu_active
                    else f"Idle — base curve active ({format_curve_points(self.state.base_curve)})"
                )
                self.status = BoostRuntimeStatus(
                    phase="IDLE",
                    boost_active=False,
                    gpu_runtime_status=gpu_runtime_status,
                    updated_at=now,
                    message=idle_msg,
                )
                return self.status

            if self._wake_since is None:
                self._wake_since = now
            waited = now - self._wake_since
            if waited < float(cfg.wake_debounce_s):
                self.status = BoostRuntimeStatus(
                    phase="DEBOUNCING",
                    boost_active=False,
                    gpu_runtime_status=gpu_runtime_status,
                    updated_at=now,
                    message=f"dGPU active ({waited:.1f}/{cfg.wake_debounce_s} s debounce)",
                )
                return self.status

            target_floor = cfg.load_floor_pct if heavy_load else cfg.wake_floor_pct
            if heavy_load:
                self._heavy_since = now
            self._apply_floor(target_floor)
            phase = "LOAD_BOOST" if target_floor >= cfg.load_floor_pct else "PRE_RAMP"
            self.status = BoostRuntimeStatus(
                phase=phase,
                boost_active=True,
                applied_floor_pct=self._applied_floor_pct,
                gpu_runtime_status=gpu_runtime_status,
                updated_at=now,
                message=f"GPU active — floor raised to {self._applied_floor_pct}%",
            )
            return self.status

        # Currently boost_active == True
        if heavy_load:
            self._idle_since = None
            self._light_since = None
            if self._heavy_since is None:
                self._heavy_since = now
            if self._applied_floor_pct != cfg.load_floor_pct and (now - self._heavy_since >= 2.0):
                self._apply_floor(cfg.load_floor_pct)
            elif self._applied_floor_pct < cfg.wake_floor_pct:
                self._apply_floor(cfg.wake_floor_pct)
            phase = "LOAD_BOOST" if self._applied_floor_pct >= cfg.load_floor_pct else "PRE_RAMP"
            self.status = BoostRuntimeStatus(
                phase=phase,
                boost_active=True,
                applied_floor_pct=self._applied_floor_pct,
                gpu_runtime_status=gpu_runtime_status,
                updated_at=now,
                message=f"GPU loaded — min fan floor {self._applied_floor_pct}%",
            )
            return self.status

        if not gpu_idle:
            # Light GPU activity (10–34% busy or 12–19W): keep at least wake_floor_pct
            self._idle_since = None
            self._heavy_since = None
            if self._applied_floor_pct > cfg.wake_floor_pct:
                if self._light_since is None:
                    self._light_since = now
                if now - self._light_since >= float(cfg.cooldown_s):
                    self._apply_floor(cfg.wake_floor_pct)
                    self._light_since = None
            elif self._applied_floor_pct != cfg.wake_floor_pct:
                self._apply_floor(cfg.wake_floor_pct)

            self.status = BoostRuntimeStatus(
                phase="PRE_RAMP",
                boost_active=True,
                applied_floor_pct=self._applied_floor_pct,
                gpu_runtime_status=gpu_runtime_status,
                updated_at=now,
                message=f"GPU awake — Pre-Ramp floor {self._applied_floor_pct}%",
            )
            return self.status

        # GPU is sleeping or idle
        self._heavy_since = None
        self._light_since = None
        if self._idle_since is None:
            self._idle_since = now
        idle_elapsed = now - self._idle_since
        rem = max(0, int(round(float(cfg.cooldown_s) - idle_elapsed)))
        if idle_elapsed >= float(cfg.cooldown_s):
            self._restore_base()
            self._wake_since = None
            if gpu_active:
                self._wake_pre_ramp_consumed = True
            self.status = BoostRuntimeStatus(
                phase="IDLE",
                boost_active=False,
                applied_floor_pct=0,
                cooldown_remaining_s=0,
                gpu_runtime_status=gpu_runtime_status,
                updated_at=now,
                message=f"Cooldown complete — restored {format_curve_points(self.state.base_curve)}",
            )
            return self.status

        self.status = BoostRuntimeStatus(
            phase="COOLDOWN",
            boost_active=True,
            applied_floor_pct=self._applied_floor_pct,
            cooldown_remaining_s=rem,
            gpu_runtime_status=gpu_runtime_status,
            updated_at=now,
            message=f"Cooling down ({rem}s remaining before restoring base curve)",
        )
        return self.status


def build_user_service_unit(
    python_exe: str | None = None,
    repo_root: Path | None = None,
) -> str:
    py = python_exe or sys.executable or "/usr/bin/python3"
    root = str(repo_root or Path(__file__).resolve().parent.parent)
    return (
        "[Unit]\n"
        "Description=MacBookPro16,1 GPU Wake Fan Pre-Ramp Controller (unprivileged)\n"
        "After=graphical-session.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={root}\n"
        f"ExecStart={py} -m radeon5300m_uv.gpu_fan_boost --daemon\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def install_and_enable_user_service(
    unit_path: Path = USER_SERVICE_PATH,
    service_name: str = USER_SERVICE_NAME,
) -> None:
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(build_user_service_unit(), encoding="utf-8")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True, text=True)
    subprocess.run(
        ["systemctl", "--user", "enable", "--now", service_name],
        check=True,
        capture_output=True,
        text=True,
    )


def disable_user_service(
    unit_path: Path = USER_SERVICE_PATH,
    service_name: str = USER_SERVICE_NAME,
) -> None:
    subprocess.run(
        ["systemctl", "--user", "disable", "--now", service_name],
        check=False,
        capture_output=True,
        text=True,
    )
    if unit_path.exists():
        try:
            unit_path.unlink()
        except OSError:
            pass
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, capture_output=True, text=True)


def is_user_service_active(service_name: str = USER_SERVICE_NAME) -> bool:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", service_name],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        return proc.stdout.strip() == "active"
    except Exception:
        return False


def sample_gpu_for_boost(
    *,
    now: float,
    last_sysfs_probe_at: float,
    load_trigger_watts: float,
    read_runtime_status_fn: Callable[[], str | None] = sensors.read_runtime_status,
    read_smc_power_w_fn: Callable[[], float | None] = sensors.read_t2smc_gpu_power_w,
    read_telemetry_fn: Callable[[], sensors.GpuTelemetry] = sensors.read_telemetry,
    is_locked_fn: Callable[[], bool] = dgpu_lock.is_locked,
) -> tuple[str | None, int | None, float | None, float]:
    """Sample GPU state for fan boost without resetting amdgpu autosuspend timer."""
    if is_locked_fn():
        # Quiet/Battery: apps cannot use the dGPU, so root wakes (table writes) must not ramp fans.
        return ("suspended", None, None, last_sysfs_probe_at)
    status = read_runtime_status_fn()
    if status != "active":
        return (status, None, None, last_sysfs_probe_at)

    smc_w = read_smc_power_w_fn()
    probe_threshold_w = min(PASSIVE_POWER_PROBE_MAX_W, max(4.5, float(load_trigger_watts) * 0.7))

    if smc_w is not None:
        if smc_w < probe_threshold_w:
            return ("active", 0, smc_w, last_sysfs_probe_at)
        tel = read_telemetry_fn()
        return (
            tel.runtime_status or "active",
            tel.gpu_busy_percent,
            tel.power_w if tel.power_w is not None else smc_w,
            now,
        )

    if (now - last_sysfs_probe_at) < FALLBACK_ACTIVE_PROBE_INTERVAL_S:
        return ("active", 0, None, last_sysfs_probe_at)
    tel = read_telemetry_fn()
    return (
        tel.runtime_status or "active",
        tel.gpu_busy_percent,
        tel.power_w,
        now,
    )


def _run_daemon(poll_interval_s: float = 1.0) -> int:
    stop_flag = False

    def _on_sig(_sig: int, _frame: object) -> None:
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGTERM, _on_sig)
    signal.signal(signal.SIGINT, _on_sig)

    persisted = load_boost_state()
    if not BOOST_CONFIG_PATH.exists():
        save_boost_state(persisted)
    last_mtime = BOOST_CONFIG_PATH.stat().st_mtime if BOOST_CONFIG_PATH.exists() else 0.0

    ctrl = GpuFanBoostController(
        state=persisted,
        persist_fn=lambda st: save_boost_state(st, BOOST_CONFIG_PATH),
    )
    last_sysfs_probe_at = -FALLBACK_ACTIVE_PROBE_INTERVAL_S

    try:
        while not stop_flag:
            try:
                cur_mtime = BOOST_CONFIG_PATH.stat().st_mtime
                if cur_mtime > last_mtime + 1e-6:
                    last_mtime = cur_mtime
                    reloaded = load_boost_state()
                    ctrl.reload_config(reloaded.config)
            except OSError:
                pass

            now = time.monotonic()
            gpu_status, gpu_busy, gpu_power_w, last_sysfs_probe_at = sample_gpu_for_boost(
                now=now,
                last_sysfs_probe_at=last_sysfs_probe_at,
                load_trigger_watts=ctrl.state.config.load_trigger_watts,
            )
            st = ctrl.step(
                now=now,
                gpu_runtime_status=gpu_status,
                gpu_busy_pct=gpu_busy,
                gpu_power_w=gpu_power_w,
            )
            write_runtime_status(
                BoostRuntimeStatus(
                    phase=st.phase,
                    boost_active=st.boost_active,
                    applied_floor_pct=st.applied_floor_pct,
                    cooldown_remaining_s=st.cooldown_remaining_s,
                    gpu_runtime_status=st.gpu_runtime_status,
                    updated_at=time.time(),
                    message=st.message,
                )
            )
            time.sleep(poll_interval_s)
    finally:
        if ctrl.state.boost_active:
            ctrl._restore_base()
            write_runtime_status(
                BoostRuntimeStatus(
                    phase="IDLE",
                    boost_active=False,
                    applied_floor_pct=0,
                    updated_at=time.time(),
                    message="Daemon stopped — base fan curve restored",
                )
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GPU Wake Fan Pre-Ramp background controller.")
    parser.add_argument("--daemon", action="store_true", help="Run fan pre-ramp polling daemon.")
    parser.add_argument("--status", action="store_true", help="Print live status JSON and exit.")
    args = parser.parse_args(argv)
    if args.daemon:
        return _run_daemon()
    if args.status:
        st = read_runtime_status_file()
        print(json.dumps(asdict(st) if st else {"phase": "STOPPED"}, indent=2))
        return 0
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
