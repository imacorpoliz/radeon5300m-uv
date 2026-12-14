"""Privileged helper to apply pp_table with strict validation and safe auto-revert."""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

# Allow running directly via `pkexec python3 .../apply_helper.py`
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from radeon5300m_uv import pptable, sensors  # noqa: E402

SYSFS_GPU_DIR = Path("/sys/bus/pci/devices/0000:03:00.0")
SYSFS_PP_TABLE = SYSFS_GPU_DIR / "pp_table"
SESSION_LOCK_PATH = Path("/run/radeon5300m-uv-session.lock")
# Root-owned marker on tmpfs (cleared at boot). A runtime OverrideAvfsGb apply pinned the
# AVFS voltage curve until a full reboot, so Auto-Tune and benchmarks refuse while it exists.
OVERRIDE_MARKER_PATH = Path("/run/radeon5300m-uv-override-applied")
OVERRIDE_REBOOT_HINT = (
    "An OverrideAvfsGb table was applied earlier in this boot, and the GPU voltage curve "
    "stays pinned until a full reboot."
)
BOOT_OVERRIDE_REFUSAL = (
    "OverrideAvfsGb tables cannot be saved for boot: the boot applier does not write the "
    "override marker, so the Auto-Tune and benchmark guards would be bypassed. Turn "
    "OverrideAvfsGb off before applying permanently."
)

_BOOT_APPLY_SCRIPT = '''#!/usr/bin/env python3
"""Boot-time Radeon Pro 5300M pp_table applier installed by radeon5300m-uv."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

PCI_DIR = Path("/sys/bus/pci/devices/0000:03:00.0")
PP_PATH = PCI_DIR / "pp_table"
BIN_PATH = Path("/etc/mbp16-gpu-uv.bin")
STOCK_PATH = Path("/etc/mbp16-gpu-stock.bin")
META_PATH = Path("/etc/mbp16-gpu-uv.meta.json")


def find_render_node() -> Path | None:
    drm = PCI_DIR / "drm"
    if not drm.is_dir():
        return None
    for entry in sorted(drm.iterdir()):
        if entry.name.startswith("renderD"):
            node = Path("/dev/dri") / entry.name
            if node.exists():
                return node
    return None


def runtime_status() -> str | None:
    try:
        return (PCI_DIR / "power" / "runtime_status").read_text(encoding="utf-8").strip()
    except OSError:
        return None


def main() -> int:
    if not PP_PATH.exists() or not BIN_PATH.exists():
        print("dGPU pp_table or /etc/mbp16-gpu-uv.bin missing", file=sys.stderr)
        return 1

    payload = BIN_PATH.read_bytes()
    if STOCK_PATH.exists() and len(payload) != len(STOCK_PATH.read_bytes()):
        print("Boot pp_table binary length does not match stock size", file=sys.stderr)
        return 1

    meta: dict[str, object] = {}
    if META_PATH.exists():
        try:
            meta = json.loads(META_PATH.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    expected_sha = meta.get("sha256")
    if expected_sha and hashlib.sha256(payload).hexdigest() != expected_sha:
        print("Boot pp_table SHA-256 mismatch vs metadata", file=sys.stderr)
        return 1

    render_fd = None
    ctrl_path = PCI_DIR / "power" / "control"
    orig_ctrl = None
    node = find_render_node()
    if node is not None:
        try:
            render_fd = os.open(str(node), os.O_RDWR)
        except OSError:
            render_fd = None

    try:
        deadline = time.monotonic() + 2.0
        while runtime_status() == "suspended" and time.monotonic() < deadline:
            time.sleep(0.05)

        if runtime_status() == "suspended" and ctrl_path.exists():
            orig_ctrl = ctrl_path.read_text(encoding="utf-8")
            if orig_ctrl.strip() != "on":
                ctrl_path.write_text("on\\n", encoding="utf-8")
            deadline = time.monotonic() + 2.0
            while runtime_status() == "suspended" and time.monotonic() < deadline:
                time.sleep(0.05)

        fd = os.open(str(PP_PATH), os.O_WRONLY)
        try:
            view = memoryview(payload)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short sysfs write")
                written += n
        finally:
            os.close(fd)

        power_w = meta.get("power_limit_w")
        if meta.get("sync_power_cap", True) and isinstance(power_w, int) and 20 <= power_w <= 50:
            hwmon_root = PCI_DIR / "hwmon"
            if hwmon_root.is_dir():
                for hw in sorted(hwmon_root.iterdir()):
                    cap = hw / "power1_cap"
                    if cap.exists():
                        cap.write_text(f"{power_w * 1_000_000}\\n", encoding="utf-8")
                        break
        print("Applied /etc/mbp16-gpu-uv.bin cleanly")
        return 0
    finally:
        if orig_ctrl is not None:
            try:
                ctrl_path.write_text(orig_ctrl, encoding="utf-8")
            except OSError:
                pass
        if render_fd is not None:
            try:
                os.close(render_fd)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
'''

_BOOT_SYSTEMD_UNIT = """[Unit]
Description=Apply persisted AMD Radeon Pro 5300M pp_table undervolt at boot
After=multi-user.target systemd-udev-settle.service
ConditionPathExists=/etc/mbp16-gpu-uv.bin

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/mbp16-gpu-uv-apply

[Install]
WantedBy=multi-user.target
"""


def _write_binary_single(path: Path, payload: bytes) -> None:
    is_sysfs = str(path).startswith("/sys/")
    flags = os.O_WRONLY if is_sysfs else (os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    fd = os.open(str(path), flags, 0o644)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(f"Failed to write full payload to {path}")
            written += n
    finally:
        os.close(fd)


class OverrideMarkerError(OSError):
    """The override marker could not be written, so the override table was not applied."""


def mark_override_applied(table_sha256: str) -> None:
    """Create or refresh the override marker; raise OSError if it cannot be written.

    Reads OVERRIDE_MARKER_PATH at call time so tests can patch it. O_NOFOLLOW refuses a
    symlink and O_NONBLOCK keeps a planted FIFO from hanging the privileged process.
    """
    path = OVERRIDE_MARKER_PATH
    fd = os.open(
        str(path),
        os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
        0o644,
    )
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{path} is not a regular file")
        if st.st_uid != os.geteuid():
            raise OSError(f"{path} has an unexpected owner")
        os.fchmod(fd, 0o644)
        os.ftruncate(fd, 0)
        os.write(fd, f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {table_sha256}\n".encode("ascii"))
    finally:
        os.close(fd)


def override_marker_present() -> bool:
    """True if an override table was applied this boot. Unreadable state counts as present."""
    try:
        os.lstat(OVERRIDE_MARKER_PATH)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def override_boot_refusal(action: str) -> str | None:
    """Return a refusal message for `action` while the override marker exists, else None."""
    if not override_marker_present():
        return None
    return f"{OVERRIDE_REBOOT_HINT} Do a full reboot before running {action}."


def _validate_power_cap(watts: int) -> None:
    lo, hi = pptable.BOUNDS["power_limit_w"]
    if watts < lo or watts > hi:
        raise ValueError(f"Power limit {watts} W is outside range [{lo}; {hi}].")


def _write_power_cap(path: Path, watts: int) -> None:
    _validate_power_cap(watts)
    path.write_text(f"{int(watts) * 1_000_000}\n", encoding="utf-8")


def apply_and_maybe_revert(
    target_pp_path: Path,
    stock_bytes: bytes,
    new_bytes: bytes,
    prev_bytes: bytes,
    power_cap_path: Path | None = None,
    power_cap_w: int | None = None,
    prev_power_cap_w: int | None = None,
    confirm_timeout: float = 0.0,
    confirm_file: Path | None = None,
    abort_file: Path | None = None,
    poll_interval: float = 0.2,
) -> int:
    """Validate new_bytes against stock_bytes, apply, and optionally wait for confirmation."""
    pptable.validate_binary_against_stock(stock_bytes, new_bytes)
    if power_cap_path is not None and power_cap_w is not None:
        _validate_power_cap(int(power_cap_w))

    revert_bytes = stock_bytes
    if confirm_timeout > 0.0:
        try:
            pptable.check_header(prev_bytes)
            revert_bytes = prev_bytes
        except ValueError:
            revert_bytes = stock_bytes

    try:
        override_on = pptable.parse_pp_table(new_bytes).override_avfs_gb
    except ValueError:
        override_on = True  # cannot tell: mark the boot as tainted
    if override_on:
        # Written before the table, so even a crash mid-write leaves the boot marked.
        try:
            mark_override_applied(pptable.sha256_hex(new_bytes))
        except OSError as exc:
            raise OverrideMarkerError(
                f"Cannot write override marker {OVERRIDE_MARKER_PATH}: {exc}. "
                "The table was not applied."
            ) from exc

    _write_binary_single(target_pp_path, new_bytes)
    if power_cap_path is not None and power_cap_w is not None:
        try:
            _write_power_cap(power_cap_path, int(power_cap_w))
        except OSError as exc:
            print(f"WARN: power1_cap: {exc}", file=sys.stderr, flush=True)

    print("APPLIED", flush=True)
    print(f"LIVE_PP_SHA256 {pptable.sha256_hex(new_bytes)}", flush=True)

    if confirm_timeout <= 0.0:
        return 0

    deadline = time.monotonic() + float(confirm_timeout)
    while True:
        if confirm_file is not None and confirm_file.exists():
            print("CONFIRMED", flush=True)
            return 0
        if abort_file is not None and abort_file.exists():
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        time.sleep(min(poll_interval, remaining))

    _write_binary_single(target_pp_path, revert_bytes)
    if power_cap_path is not None and prev_power_cap_w is not None:
        try:
            _write_power_cap(power_cap_path, int(prev_power_cap_w))
        except OSError as exc:
            print(f"WARN: power1_cap revert: {exc}", file=sys.stderr, flush=True)

    print("REVERTED", flush=True)
    print(f"LIVE_PP_SHA256 {pptable.sha256_hex(revert_bytes)}", flush=True)
    return 2


@contextlib.contextmanager
def _hold_gpu_awake(pci_dir: Path, timeout_s: float = 3.0) -> Iterator[bool]:
    """Hold dGPU in active state via DRM render node (or power/control fallback), then release."""
    was_sleeping = sensors.read_runtime_status(pci_dir) == "suspended"
    render_fd: int | None = None
    power_ctrl_path = pci_dir / "power" / "control"
    orig_power_ctrl: str | None = None

    render_node = sensors.find_drm_render_node(pci_dir)
    if render_node is not None:
        try:
            render_fd = os.open(str(render_node), os.O_RDWR)
        except OSError:
            render_fd = None

    try:
        if render_fd is not None:
            deadline = time.monotonic() + min(1.5, max(0.0, timeout_s))
            while True:
                if sensors.read_runtime_status(pci_dir) in (None, "active"):
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)

        if sensors.read_runtime_status(pci_dir) == "suspended" and power_ctrl_path.exists():
            try:
                orig_power_ctrl = power_ctrl_path.read_text(encoding="utf-8")
                if orig_power_ctrl.strip() != "on":
                    power_ctrl_path.write_text("on\n", encoding="utf-8")
                deadline = time.monotonic() + max(0.0, timeout_s)
                while True:
                    if sensors.read_runtime_status(pci_dir) in (None, "active"):
                        break
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
            except OSError:
                orig_power_ctrl = None

        yield was_sleeping
    finally:
        if orig_power_ctrl is not None:
            try:
                power_ctrl_path.write_text(orig_power_ctrl, encoding="utf-8")
            except OSError:
                pass
        if render_fd is not None:
            try:
                os.close(render_fd)
            except OSError:
                pass


def _read_pp_table_with_retry(pp_path: Path, retries: int = 5, delay_s: float = 0.1) -> bytes:
    last_exc: OSError | None = None
    for idx in range(max(1, retries)):
        try:
            return pp_path.read_bytes()
        except OSError as exc:
            last_exc = exc
            if idx + 1 < retries:
                time.sleep(delay_s)
    assert last_exc is not None
    raise last_exc


def install_boot_persistence(
    stock_bytes: bytes,
    new_bytes: bytes,
    preset_label: str = "",
    sync_power_cap: bool = True,
    bin_path: Path = pptable.GPU_BOOT_BIN_PATH,
    stock_path: Path = pptable.GPU_BOOT_STOCK_PATH,
    meta_path: Path = pptable.GPU_BOOT_META_PATH,
    apply_bin_path: Path = pptable.GPU_BOOT_APPLY_BIN,
    unit_path: Path = pptable.GPU_BOOT_UNIT_PATH,
    service_name: str = pptable.GPU_BOOT_SERVICE_NAME,
    run_systemctl: bool = True,
) -> None:
    """Validate and install boot-time GPU pp_table persistence and enable systemd unit."""
    pptable.validate_binary_against_stock(stock_bytes, new_bytes)
    new_cfg = pptable.parse_pp_table(new_bytes)
    if new_cfg.override_avfs_gb:
        raise ValueError(BOOT_OVERRIDE_REFUSAL)
    resolved_preset = preset_label.strip()
    if not resolved_preset:
        _k, resolved_preset = pptable.identify_gpu_preset(new_cfg)

    for p in (bin_path, stock_path, meta_path, apply_bin_path, unit_path):
        p.parent.mkdir(parents=True, exist_ok=True)

    stock_path.write_bytes(stock_bytes)
    os.chmod(stock_path, 0o644)
    bin_path.write_bytes(new_bytes)
    os.chmod(bin_path, 0o644)

    meta = {
        "preset": resolved_preset,
        "sha256": hashlib.sha256(new_bytes).hexdigest(),
        "power_limit_w": int(new_cfg.power_limit_w),
        "sync_power_cap": bool(sync_power_cap),
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    os.chmod(meta_path, 0o644)

    apply_bin_path.write_text(_BOOT_APPLY_SCRIPT, encoding="utf-8")
    os.chmod(apply_bin_path, 0o755)

    unit_path.write_text(_BOOT_SYSTEMD_UNIT, encoding="utf-8")
    os.chmod(unit_path, 0o644)

    if run_systemctl:
        restorecon = shutil.which("restorecon")
        if restorecon:
            subprocess.run(
                [restorecon, str(apply_bin_path), str(unit_path)],
                check=False,
                capture_output=True,
                text=True,
            )
        subprocess.run(["systemctl", "daemon-reload"], check=True, capture_output=True, text=True)
        subprocess.run(
            ["systemctl", "enable", service_name], check=True, capture_output=True, text=True
        )


def clear_boot_persistence(
    bin_path: Path = pptable.GPU_BOOT_BIN_PATH,
    stock_path: Path = pptable.GPU_BOOT_STOCK_PATH,
    meta_path: Path = pptable.GPU_BOOT_META_PATH,
    apply_bin_path: Path = pptable.GPU_BOOT_APPLY_BIN,
    unit_path: Path = pptable.GPU_BOOT_UNIT_PATH,
    service_name: str = pptable.GPU_BOOT_SERVICE_NAME,
    run_systemctl: bool = True,
) -> None:
    """Disable boot-time GPU pp_table systemd service and remove installed files."""
    if run_systemctl:
        subprocess.run(
            ["systemctl", "disable", service_name], check=False, capture_output=True, text=True
        )
    for p in (bin_path, stock_path, meta_path, apply_bin_path, unit_path):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
    if run_systemctl:
        subprocess.run(["systemctl", "daemon-reload"], check=False, capture_output=True, text=True)


class SessionRefused(ValueError):
    """The session cannot start safely. The GPU table has not been touched."""


# Set by the CLI's SIGTERM/SIGHUP/SIGINT handler and polled by serve_session, so a signal
# can never interrupt a table write halfway through.
_session_stop_signum: int | None = None

_SESSION_RESTORE_ATTEMPTS = 3
_SESSION_RESTORE_RETRY_S = 0.1


def _session_log(message: str, stream=None) -> None:
    """Log without raising: a dead controller's closed pipe must not abort a restore."""
    try:
        print(message, file=stream if stream is not None else sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _acquire_session_lock(lock_path: Path) -> int:
    """Take the exclusive session lock; the kernel releases it when the process exits.

    Without it, a second session could capture the first one's tuned table as "original".
    The file is left in place, because unlinking a flock path lets two holders coexist.
    """
    try:
        fd = os.open(
            str(lock_path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
    except OSError as exc:
        raise SessionRefused(f"Cannot open session lock {lock_path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SessionRefused(f"Session lock {lock_path} is not a regular file.")
        if st.st_uid != os.geteuid():
            raise SessionRefused(f"Session lock {lock_path} has an unexpected owner.")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise SessionRefused(f"Session lock {lock_path} is group- or world-writable.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SessionRefused("Another GPU tuning session is already running.") from exc
        except OSError as exc:
            raise SessionRefused(f"Cannot lock {lock_path}: {exc}") from exc
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_session_dir(session_dir: Path, owner_uid: int) -> int:
    """Pin the session directory to a descriptor so it cannot be swapped by a rename."""
    # Path() drops a trailing slash, which would otherwise make O_NOFOLLOW follow a symlink.
    path = str(Path(session_dir))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SessionRefused(f"Session directory {path} is not a real directory: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise SessionRefused(f"Session path {path} is not a directory.")
        if st.st_uid != owner_uid:
            raise SessionRefused(f"Session directory {path} is not owned by uid {owner_uid}.")
        if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise SessionRefused(f"Session directory {path} is group- or world-writable.")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_limited(fd: int, max_bytes: int) -> bytes:
    data = bytearray()
    while len(data) < max_bytes:
        chunk = os.read(fd, max_bytes - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return bytes(data)


def _read_session_stock(path: Path) -> bytes:
    """Read the stock table without hanging on a FIFO or draining a device into memory."""
    fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path} is not a regular file.")
        return _read_limited(fd, pptable.PP_TABLE_TOTAL_SIZE + 1)
    finally:
        os.close(fd)


def _read_session_request(dir_fd: int, name: str, owner_uid: int, max_bytes: int) -> bytes | None:
    """Return the request bytes, None if absent; raise ValueError if it is unacceptable.

    Every check and the read use one descriptor, so the file cannot be swapped between them.
    O_NONBLOCK keeps a planted FIFO from hanging the privileged process.
    """
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"{name} is a symlink.") from exc
        raise ValueError(f"Cannot open {name}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{name} is not a regular file.")
        if st.st_uid != owner_uid:
            raise ValueError(f"{name} is not owned by uid {owner_uid}.")
        try:
            return _read_limited(fd, max_bytes)
        except OSError as exc:
            raise ValueError(f"Cannot read {name}: {exc}") from exc
    finally:
        os.close(fd)


def _session_control_present(dir_fd: int, name: str, owner_uid: int) -> bool:
    """True only for a regular file owned by owner_uid; a symlink does not count."""
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_uid == owner_uid


def _session_keepalive_token(dir_fd: int, owner_uid: int) -> tuple[int, int] | None:
    """Return (mtime_ns, ino) for an owner-owned regular `keepalive` file, else None."""
    try:
        st = os.stat("keepalive", dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return None
    if not (stat.S_ISREG(st.st_mode) and st.st_uid == owner_uid):
        return None
    return int(st.st_mtime_ns), int(st.st_ino)


def _session_stop_requested(dir_fd: int, owner_uid: int) -> bool:
    """True when a stop signal or the owner's `cancel` file asks to return to the original."""
    return _session_stop_signum is not None or _session_control_present(
        dir_fd, "cancel", owner_uid
    )


class _StopLatch:
    """Latches `cancel` or a stop signal once seen so later deletions/faults cannot lose it."""

    def __init__(self, dir_fd: int, owner_uid: int) -> None:
        self._dir_fd = dir_fd
        self._owner_uid = owner_uid
        self.triggered = False

    def check(self) -> bool:
        if not self.triggered and _session_stop_requested(self._dir_fd, self._owner_uid):
            self.triggered = True
        return self.triggered


def _write_session_status(dir_fd: int, name: str, text: str) -> None:
    """Create a status file; O_EXCL | O_NOFOLLOW refuse anything already at that path."""
    fd = os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dir_fd
    )
    try:
        # pkexec may run with a strict umask, and the unprivileged owner must read this.
        os.fchmod(fd, 0o644)
        view = memoryview(text.encode("utf-8"))
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)


def _report_session_status(dir_fd: int, name: str, text: str) -> None:
    """Write a status whose loss must not stop the session (the table is already safe)."""
    try:
        _write_session_status(dir_fd, name, text)
    except OSError as exc:
        _session_log(f"WARN: cannot write {name}: {exc}")


def _session_step_files_clear(dir_fd: int, n: int) -> None:
    """Raise ValueError if step n already has control or status files.

    A confirm that predates the write cannot vouch for the table, and a status path
    that is already taken would only fail after the table had been written.
    """
    for prefix in ("confirm", "abort", "applied", "reverted", "rejected"):
        name = f"{prefix}-{n}"
        try:
            os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"Cannot check {name}: {exc}") from exc
        raise ValueError(f"{name} already exists before step {n} was applied.")


class _SessionTable:
    """Tracks what is live on the GPU so that every exit path can restore safely."""

    def __init__(
        self,
        target_pp_path: Path,
        stock_bytes: bytes,
        original_bytes: bytes,
        power_cap_path: Path | None,
    ) -> None:
        self._target = target_pp_path
        self._stock = stock_bytes
        self._cap_path = power_cap_path
        self._live: bytes | None = original_bytes  # None: unknown after a failed write
        self.confirmed = original_bytes

    def apply(self, table: bytes) -> None:
        self._live = None
        _write_binary_single(self._target, table)
        self._live = table
        self._sync_power_cap(table)

    def restore(self, table: bytes) -> bool:
        if self._live == table:
            return True
        self._live = None
        for attempt in range(1, _SESSION_RESTORE_ATTEMPTS + 1):
            try:
                _write_binary_single(self._target, table)
                break
            except OSError as exc:
                _session_log(f"WARN: pp_table restore attempt {attempt} failed: {exc}")
                if attempt == _SESSION_RESTORE_ATTEMPTS:
                    raise
                time.sleep(_SESSION_RESTORE_RETRY_S)
        self._live = table
        return self._sync_power_cap(table)

    def recover(self, preferred: bytes) -> None:
        """Best-effort restore while an exception propagates; falls back to the confirmed table."""
        for table in dict.fromkeys((preferred, self.confirmed)):
            try:
                self.restore(table)
                return
            except BaseException as exc:  # noqa: BLE001 - the original exception must survive
                _session_log(f"CRITICAL: could not restore pp_table: {exc}")

    def _power_limit_w(self, table: bytes) -> int | None:
        for candidate in (table, self._stock):
            try:
                return int(pptable.parse_pp_table(candidate).power_limit_w)
            except ValueError:
                continue
        return None

    def _sync_power_cap(self, table: bytes) -> bool:
        if self._cap_path is None:
            return True
        watts = self._power_limit_w(table)
        if watts is None:
            _session_log("WARN: power1_cap: no readable power limit for this table")
            return False
        try:
            _write_power_cap(self._cap_path, watts)
            return True
        except (OSError, ValueError) as exc:
            _session_log(f"WARN: power1_cap: {exc}")
            return False


def _await_step_verdict(
    dir_fd: int,
    n: int,
    owner_uid: int,
    step_timeout: float,
    poll_interval: float,
    stop_latch: _StopLatch,
) -> str:
    """Wait for the controller's verdict: 'confirm', 'revert', 'finish' or 'stop'."""
    deadline = time.monotonic() + step_timeout
    while True:
        # Sample finish first: a controller that writes confirm and then finish
        # must never be read as finishing without a confirm.
        finishing = _session_control_present(dir_fd, "finish", owner_uid)
        aborting = _session_control_present(dir_fd, f"abort-{n}", owner_uid)
        confirmed = _session_control_present(dir_fd, f"confirm-{n}", owner_uid)
        # Checked last, so a stop or cancel present at decision time always wins.
        if stop_latch.check():
            return "stop"
        if aborting:
            return "revert"
        if confirmed:
            return "confirm"
        if finishing:
            return "finish"
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            return "revert"
        time.sleep(min(poll_interval, remaining))


def _run_session(
    dir_fd: int,
    table: _SessionTable,
    stock_bytes: bytes,
    original_bytes: bytes,
    owner_uid: int,
    idle_timeout: float,
    step_timeout: float,
    poll_interval: float,
    stop_latch: _StopLatch,
) -> int:
    n = 1
    idle_deadline = time.monotonic() + idle_timeout
    last_keepalive = _session_keepalive_token(dir_fd, owner_uid)
    while True:
        finishing = _session_control_present(dir_fd, "finish", owner_uid)
        if stop_latch.check():
            table.restore(original_bytes)
            return 2
        if finishing:
            return 0

        try:
            candidate = _read_session_request(
                dir_fd, f"request-{n}.bin", owner_uid, len(stock_bytes) + 1
            )
            if candidate is not None:
                _session_step_files_clear(dir_fd, n)
                pptable.validate_binary_against_stock(stock_bytes, candidate)
                # A runtime override apply left the voltage curve stuck until a full reboot.
                if pptable.parse_pp_table(candidate).override_avfs_gb:
                    raise ValueError("OverrideAvfsGb is not allowed in a session table.")
        except ValueError as exc:
            _report_session_status(dir_fd, f"rejected-{n}", f"{exc}\n")
            n += 1
            idle_deadline = time.monotonic() + idle_timeout
            continue

        if candidate is None:
            keepalive_tok = _session_keepalive_token(dir_fd, owner_uid)
            if keepalive_tok is not None and keepalive_tok != last_keepalive:
                last_keepalive = keepalive_tok
                idle_deadline = time.monotonic() + idle_timeout
            remaining = idle_deadline - time.monotonic()
            if remaining <= 0.0:
                table.restore(original_bytes)
                return 2
            time.sleep(min(poll_interval, remaining))
            continue

        if stop_latch.check():
            continue  # The top of the loop restores the original table.
        # Close any narrow window where confirm-N/abort-N arrived after validation.
        try:
            _session_step_files_clear(dir_fd, n)
        except ValueError as exc:
            _report_session_status(dir_fd, f"rejected-{n}", f"{exc}\n")
            n += 1
            idle_deadline = time.monotonic() + idle_timeout
            continue
        if stop_latch.check():
            continue

        table.apply(candidate)
        _write_session_status(dir_fd, f"applied-{n}", f"{pptable.sha256_hex(candidate)}\n")

        verdict = _await_step_verdict(
            dir_fd, n, owner_uid, step_timeout, poll_interval, stop_latch
        )
        if verdict == "confirm":
            table.confirmed = candidate
        elif verdict == "stop":
            cap_ok = table.restore(original_bytes)
            status = "stopped\n" if cap_ok else "stopped (power1_cap_failed)\n"
            _report_session_status(dir_fd, f"reverted-{n}", status)
            return 2
        else:
            cap_ok = table.restore(table.confirmed)
            # A stop or cancel that lands during this write still wins over finish.
            if stop_latch.check():
                orig_cap_ok = table.restore(original_bytes)
                status = "stopped\n" if orig_cap_ok else "stopped (power1_cap_failed)\n"
                _report_session_status(dir_fd, f"reverted-{n}", status)
                return 2
            status = f"{verdict}\n" if cap_ok else f"{verdict} (power1_cap_failed)\n"
            _report_session_status(dir_fd, f"reverted-{n}", status)
            if verdict == "finish":
                return 0
        n += 1
        idle_deadline = time.monotonic() + idle_timeout


def serve_session(
    session_dir: Path,
    target_pp_path: Path,
    stock_bytes: bytes,
    original_bytes: bytes,
    owner_uid: int,
    idle_timeout: float = 180.0,
    step_timeout: float = 120.0,
    *,
    power_cap_path: Path | None = None,
    poll_interval: float = 0.05,
    _dir_fd: int | None = None,
) -> int:
    """Serve numbered table requests from session_dir under one privileged session.

    Returns 0 after `finish` (the last confirmed table stays live), or 2 after an idle
    timeout, `cancel` or stop signal (original_bytes is restored). Raises SessionRefused,
    without touching the GPU, if the session cannot start safely. Any other exception
    first attempts to restore the last confirmed table, or original_bytes if a stop or
    `cancel` is pending.

    Controllers must create request-N.bin atomically (write elsewhere, then rename),
    because the helper reads it once and rejects a partial table.
    """
    try:
        pptable.check_header(stock_bytes)
        pptable.check_header(original_bytes)
    except ValueError as exc:
        raise SessionRefused(f"Unusable stock or original pp_table: {exc}") from exc

    own_dir_fd = _dir_fd is None
    dir_fd = _open_session_dir(session_dir, owner_uid) if own_dir_fd else _dir_fd
    assert dir_fd is not None
    stop_latch = _StopLatch(dir_fd, owner_uid)
    table = _SessionTable(target_pp_path, stock_bytes, original_bytes, power_cap_path)
    try:
        return _run_session(
            dir_fd,
            table,
            stock_bytes,
            original_bytes,
            owner_uid,
            idle_timeout,
            step_timeout,
            poll_interval,
            stop_latch,
        )
    except BaseException:
        stopping = stop_latch.check()
        table.recover(original_bytes if stopping else table.confirmed)
        # A stop or cancel that arrived while recover() was writing still wins.
        if not stopping and stop_latch.check():
            table.recover(original_bytes)
        raise
    finally:
        if own_dir_fd:
            os.close(dir_fd)


def _session_owner_uid() -> int | None:
    """Return the invoking user's uid from pkexec or sudo, or None if absent or malformed."""
    raw = os.environ.get("PKEXEC_UID")
    if raw is None:
        raw = os.environ.get("SUDO_UID")
    if raw is None or not (raw.isascii() and raw.isdigit()) or len(raw) > 10:
        return None
    uid = int(raw)
    return uid if uid < 0xFFFFFFFF else None


def _serve_session_cli(args: argparse.Namespace) -> int:
    global _session_stop_signum

    if (
        args.new_bin is not None
        or args.persist_boot
        or args.clear_boot_persist
        or args.confirm_timeout
        or args.confirm_file is not None
        or args.abort_file is not None
        or args.preset_name
    ):
        print("Error: --session-dir cannot be combined with single-apply options.", file=sys.stderr)
        return 1
    if args.stock_bin is None:
        print("Error: --session-dir requires --stock-bin.", file=sys.stderr)
        return 1
    owner_uid = _session_owner_uid()
    if owner_uid is None:
        print("Error: --session-dir requires a valid PKEXEC_UID or SUDO_UID.", file=sys.stderr)
        return 1
    if not SYSFS_PP_TABLE.exists():
        print(f"Error: {SYSFS_PP_TABLE} not found", file=sys.stderr)
        return 1

    if str(SYSFS_PP_TABLE).startswith("/sys/bus/pci/devices/"):
        hw_ok, hw_msg = sensors.check_gpu_hardware_identity(SYSFS_GPU_DIR)
        if not hw_ok:
            print(f"Error: {hw_msg}", file=sys.stderr)
            return 1
    try:
        stock_bytes = _read_session_stock(args.stock_bin)
        pptable.check_header(stock_bytes)
    except (OSError, ValueError) as exc:
        print(f"Error: cannot read stock table: {exc}", file=sys.stderr)
        return 1

    def request_stop(signum: int, _frame: object) -> None:
        global _session_stop_signum
        _session_stop_signum = signum

    _session_stop_signum = None
    previous_handlers = {
        sig: signal.signal(sig, request_stop)
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)
    }
    lock_fd: int | None = None
    dir_fd: int | None = None
    try:
        lock_fd = _acquire_session_lock(SESSION_LOCK_PATH)
        dir_fd = _open_session_dir(args.session_dir, owner_uid)
        with _hold_gpu_awake(SYSFS_GPU_DIR) as was_sleeping:
            if was_sleeping:
                _session_log("WOKE_FROM_D3COLD", sys.stdout)
            original_bytes = _read_pp_table_with_retry(SYSFS_PP_TABLE)

            power_cap_path: Path | None = None
            if args.sync_power_cap:
                hwmon = sensors.find_hwmon_dir(SYSFS_GPU_DIR)
                if hwmon is not None and (hwmon / "power1_cap").exists():
                    power_cap_path = hwmon / "power1_cap"

            return serve_session(
                args.session_dir,
                SYSFS_PP_TABLE,
                stock_bytes,
                original_bytes,
                owner_uid,
                power_cap_path=power_cap_path,
                _dir_fd=dir_fd,
            )
    except SessionRefused as exc:
        _session_log(f"Error: {exc}")
        return 1
    finally:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
        _session_stop_signum = None
        if dir_fd is not None:
            os.close(dir_fd)
        if lock_fd is not None:
            os.close(lock_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safe pp_table apply helper for Radeon Pro 5300M (0000:03:00.0)."
    )
    parser.add_argument("--stock-bin", type=Path, default=None, help="Path to stock pp_table backup.")
    parser.add_argument("--new-bin", type=Path, default=None, help="Path to new pp_table binary.")
    parser.add_argument("--confirm-timeout", type=float, default=0.0, help="Confirmation timeout (seconds).")
    parser.add_argument("--confirm-file", type=Path, default=None, help="Confirmation flag file path.")
    parser.add_argument("--abort-file", type=Path, default=None, help="Immediate revert flag file path.")
    parser.add_argument(
        "--sync-power-cap",
        action="store_true",
        help="Sync hwmon power1_cap with SocketPowerLimitAc.",
    )
    parser.add_argument(
        "--persist-boot",
        action="store_true",
        help="Install systemd service and /etc/mbp16-gpu-uv.bin only if apply succeeds/confirms.",
    )
    parser.add_argument(
        "--preset-name",
        default="",
        help="Human-readable preset name stored in boot metadata.",
    )
    parser.add_argument(
        "--clear-boot-persist",
        action="store_true",
        help="Remove boot-time pp_table persistence (standalone or alongside Reset GPU).",
    )
    parser.add_argument(
        "--session-dir",
        type=Path,
        default=None,
        help="Serve a series of table applies from this directory (requires --stock-bin).",
    )
    args = parser.parse_args(argv)

    if args.session_dir is not None:
        return _serve_session_cli(args)

    if args.clear_boot_persist and args.stock_bin is None and args.new_bin is None:
        clear_boot_persistence()
        print("CLEARED_BOOT_PERSIST", flush=True)
        return 0

    if args.stock_bin is None or args.new_bin is None:
        print("Error: --stock-bin and --new-bin are required unless --clear-boot-persist is used alone.", file=sys.stderr)
        return 1

    if not SYSFS_PP_TABLE.exists():
        print(f"Error: {SYSFS_PP_TABLE} not found", file=sys.stderr)
        return 1

    if str(SYSFS_PP_TABLE).startswith("/sys/bus/pci/devices/"):
        hw_ok, hw_msg = sensors.check_gpu_hardware_identity(SYSFS_GPU_DIR)
        if not hw_ok:
            print(f"Error: {hw_msg}", file=sys.stderr)
            return 1

    stock_bytes = args.stock_bin.read_bytes()
    new_bytes = args.new_bin.read_bytes()
    new_cfg = pptable.parse_pp_table(new_bytes)
    if args.persist_boot and new_cfg.override_avfs_gb:
        # Refused before the apply, so the table never goes live half-persisted.
        print(f"Error: {BOOT_OVERRIDE_REFUSAL}", file=sys.stderr)
        return 1

    lock_fd: int | None = None
    try:
        lock_fd = _acquire_session_lock(SESSION_LOCK_PATH)
        with _hold_gpu_awake(SYSFS_GPU_DIR) as was_sleeping:
            if was_sleeping:
                print("WOKE_FROM_D3COLD", flush=True)

            prev_bytes = _read_pp_table_with_retry(SYSFS_PP_TABLE)

            prev_power_cap_w: int | None = None
            try:
                prev_power_cap_w = pptable.parse_pp_table(prev_bytes).power_limit_w
            except ValueError:
                try:
                    prev_power_cap_w = pptable.parse_pp_table(stock_bytes).power_limit_w
                except ValueError:
                    prev_power_cap_w = None

            power_cap_path: Path | None = None
            if args.sync_power_cap:
                hwmon = sensors.find_hwmon_dir(SYSFS_GPU_DIR)
                if hwmon is not None and (hwmon / "power1_cap").exists():
                    power_cap_path = hwmon / "power1_cap"

            rc = apply_and_maybe_revert(
                target_pp_path=SYSFS_PP_TABLE,
                stock_bytes=stock_bytes,
                new_bytes=new_bytes,
                prev_bytes=prev_bytes,
                power_cap_path=power_cap_path,
                power_cap_w=new_cfg.power_limit_w,
                prev_power_cap_w=prev_power_cap_w,
                confirm_timeout=args.confirm_timeout,
                confirm_file=args.confirm_file,
                abort_file=args.abort_file,
            )

        if rc == 0:
            if args.clear_boot_persist:
                clear_boot_persistence()
                print("CLEARED_BOOT_PERSIST", flush=True)
            elif args.persist_boot:
                install_boot_persistence(
                    stock_bytes=stock_bytes,
                    new_bytes=new_bytes,
                    preset_label=args.preset_name,
                    sync_power_cap=bool(args.sync_power_cap),
                )
                print("PERSISTED_BOOT", flush=True)
        return rc
    except (SessionRefused, OverrideMarkerError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
