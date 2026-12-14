"""Keep the dGPU asleep in the Quiet and Battery presets.

Any process that opens a dGPU DRM node (a Vulkan device scan, a browser, DRI_PRIME)
wakes the Radeon from D3cold. While the lock is on, only root may open its nodes,
so apps fall back to the Intel iGPU and the Radeon stays off. Root users (the boot
pp_table applier, mutter via logind) are unaffected; fds opened before the lock
keep working.

Exception: SERVICE_USERS (the local LLM and image-generation servers) keep read/write on the render node,
so they can still compute on the Radeon. The GPU wakes only while such a service
actually runs a job and autosuspends afterwards; desktop apps stay on the iGPU.

The lock survives reboot: a udev rule acts only while FLAG_PATH exists. It runs
after 70-uaccess.rules and before 73-seat-late.rules, so it can drop the uaccess
tag and logind will not hand the card node back to the user at login.
"""

from __future__ import annotations

import os
import pwd
import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path

PCI_SLOT = "0000:03:00.0"
PCI_DIR = Path("/sys/bus/pci/devices") / PCI_SLOT
DEV_DIR = Path("/dev/dri")
FLAG_PATH = Path("/etc/mbp16-dgpu-lock")
RULE_PATH = Path("/etc/udev/rules.d/72-mbp16-dgpu-lock.rules")
LOCKED_PRESETS = frozenset({"quiet", "battery"})
SERVICE_USERS = ("ollama", "localai")

Runner = Callable[..., object]


def _user_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def active_service_users(user_exists: Callable[[str], bool] = _user_exists) -> tuple[str, ...]:
    """Return SERVICE_USERS entries that actually exist on this host."""
    return tuple(user for user in SERVICE_USERS if user_exists(user))


def rule_text(flag_path: Path = FLAG_PATH, *, service_users: Iterable[str] | None = None) -> str:
    users = tuple(service_users) if service_users is not None else active_service_users()
    return (
        "# Installed by radeon5300m-uv (dgpu_lock.py). Inert unless the flag file exists:\n"
        f"# while {flag_path} exists (Quiet/Battery preset), only root may open the\n"
        "# Radeon DRM nodes, so apps use the Intel iGPU and the Radeon stays asleep.\n"
        f'SUBSYSTEM=="drm", KERNEL=="card[0-9]*|renderD[0-9]*", KERNELS=="{PCI_SLOT}", '
        f'TEST=="{flag_path}", TAG-="uaccess", MODE="0600"\n'
        + "".join(
            f'SUBSYSTEM=="drm", KERNEL=="renderD[0-9]*", KERNELS=="{PCI_SLOT}", '
            f'TEST=="{flag_path}", RUN+="/usr/bin/setfacl -m u:{user}:rw /dev/%k"\n'
            for user in users
        )
    )


def dgpu_nodes(pci_dir: Path = PCI_DIR, dev_dir: Path = DEV_DIR) -> list[Path]:
    """Device nodes (card*, renderD*) that belong to the dGPU."""
    drm = pci_dir / "drm"
    if not drm.is_dir():
        return []
    nodes = []
    for entry in sorted(drm.iterdir()):
        name = entry.name
        if (name.startswith("card") and name[4:].isdigit()) or (
            name.startswith("renderD") and name[7:].isdigit()
        ):
            node = dev_dir / name
            if node.exists():
                nodes.append(node)
    return nodes


def _ensure_rule(
    rule_path: Path,
    flag_path: Path,
    *,
    service_users: Iterable[str] | None = None,
) -> None:
    text = rule_text(flag_path, service_users=service_users)
    try:
        if rule_path.read_text(encoding="utf-8") == text:
            return
    except OSError:
        pass
    rule_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = rule_path.with_name(f".{rule_path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, rule_path)


def is_locked(flag_path: Path = FLAG_PATH) -> bool:
    return flag_path.exists()


def lock(
    *,
    pci_dir: Path = PCI_DIR,
    dev_dir: Path = DEV_DIR,
    flag_path: Path = FLAG_PATH,
    rule_path: Path = RULE_PATH,
    run: Runner = subprocess.run,
    user_exists: Callable[[str], bool] = _user_exists,
) -> list[Path]:
    users = active_service_users(user_exists)
    _ensure_rule(rule_path, flag_path, service_users=users)
    flag_path.parent.mkdir(parents=True, exist_ok=True)
    flag_path.write_text("1\n", encoding="utf-8")
    run(["udevadm", "control", "--reload"], check=False)
    nodes = dgpu_nodes(pci_dir, dev_dir)
    if nodes:
        # Re-run the rules now so the uaccess tag is dropped (logind re-adds ACLs from it).
        run(["udevadm", "trigger", "--settle", "--action=change", *map(str, nodes)], check=False)
    for node in nodes:
        os.chmod(node, 0o600)
        # The ACL logind already granted is not removed by udev: drop it explicitly.
        run(["setfacl", "-b", str(node)], check=False)
        if node.name.startswith("renderD"):
            for user in users:
                run(["setfacl", "-m", f"u:{user}:rw", str(node)], check=False)
    return nodes


def unlock(
    *,
    pci_dir: Path = PCI_DIR,
    dev_dir: Path = DEV_DIR,
    flag_path: Path = FLAG_PATH,
    rule_path: Path = RULE_PATH,
    run: Runner = subprocess.run,
    user_exists: Callable[[str], bool] = _user_exists,
) -> list[Path]:
    _ensure_rule(rule_path, flag_path, service_users=active_service_users(user_exists))
    flag_path.unlink(missing_ok=True)
    run(["udevadm", "control", "--reload"], check=False)
    nodes = dgpu_nodes(pci_dir, dev_dir)
    for node in nodes:
        # udevd does not re-apply MODE on change events, so restore the Fedora defaults
        # (50-udev-default.rules) here: render nodes 0666, card nodes 0660 group video.
        os.chmod(node, 0o666 if node.name.startswith("renderD") else 0o660)
    if nodes:
        # Re-running the rules restores the uaccess tag and with it the user's ACL.
        run(["udevadm", "trigger", "--settle", "--action=change", *map(str, nodes)], check=False)
    return nodes


def apply(locked: bool) -> None:
    (lock if locked else unlock)()
