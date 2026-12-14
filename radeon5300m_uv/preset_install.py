"""Install or remove the passwordless tray preset switcher (root-owned copy + polkit action).

Everything the passwordless path runs must be root-owned: a copy of this
package under /usr/local/lib, a wrapper in /usr/local/bin that accepts only a
preset name, and a polkit action that lets the active local user run exactly
that wrapper through pkexec without a password.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

LIB_DIR = Path("/usr/local/lib/radeon5300m-uv")
# Real path, not /usr/local/sbin: Fedora links sbin to bin and pkexec matches
# the polkit exec.path annotation against the resolved path.
WRAPPER_PATH = Path("/usr/local/bin/mbp16-preset-apply")
POLICY_PATH = Path("/usr/share/polkit-1/actions/local.radeon5300m.uv.preset.policy")
PACKAGE_NAME = "radeon5300m_uv"
VERSION_FILE = "SOURCE_SHA256"

WRAPPER_TEXT = f"""#!/usr/bin/python3 -I
# Passwordless master preset switcher for radeon5300m-uv (installed by preset_install.py).
import sys
sys.path.insert(0, "{LIB_DIR}")
from radeon5300m_uv import preset_apply
raise SystemExit(preset_apply.main_installed(sys.argv[1:]))
"""

POLICY_TEXT = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
<policyconfig>
  <action id="local.radeon5300m.uv.apply-preset">
    <description>Switch the MacBook Pro GPU, CPU and fan preset</description>
    <message>Authentication is required to switch the hardware preset</message>
    <defaults>
      <allow_any>no</allow_any>
      <allow_inactive>no</allow_inactive>
      <allow_active>yes</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">{WRAPPER_PATH}</annotate>
  </action>
</policyconfig>
"""


def package_sources(pkg_dir: Path) -> list[Path]:
    """Regular top-level .py files of the package, sorted (symlinks are ignored)."""
    return sorted(
        p for p in pkg_dir.iterdir() if p.suffix == ".py" and p.is_file() and not p.is_symlink()
    )


def _digest_of(items: list[tuple[str, bytes]]) -> str:
    h = hashlib.sha256()
    for name, data in items:
        h.update(name.encode())
        h.update(b"\0")
        h.update(data)
        h.update(b"\0")
    return h.hexdigest()


def _read_nofollow(path: Path) -> bytes:
    """Read a regular file without following a symlink (raises OSError on a link)."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path} is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read()
    finally:
        os.close(fd)


def source_digest(pkg_dir: Path) -> str:
    return _digest_of([(p.name, _read_nofollow(p)) for p in package_sources(pkg_dir)])


def installed_digest(lib_dir: Path = LIB_DIR) -> str | None:
    try:
        return (lib_dir / VERSION_FILE).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def install_status(
    pkg_dir: Path,
    lib_dir: Path = LIB_DIR,
    wrapper_path: Path = WRAPPER_PATH,
    policy_path: Path = POLICY_PATH,
) -> str:
    """'missing', 'outdated' or 'current'."""
    have = installed_digest(lib_dir)
    if have is None or not wrapper_path.exists() or not policy_path.exists():
        return "missing"
    return "current" if have == source_digest(pkg_dir) else "outdated"


def _write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _restorecon(*paths: Path) -> None:
    if shutil.which("restorecon"):
        subprocess.run(
            ["restorecon", "-R", *map(str, paths)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def ensure_root_stock_table(
    source_pkg_dir: Path,
    root_stock_path: Path | None = None,
    *,
    boot_bin_path: Path | None = None,
    pci_dir: Path | None = None,
    read_live_fn=None,
) -> bool:
    """Ensure root-owned /etc/mbp16-gpu-stock.bin exists for passwordless tray preset switches."""
    from radeon5300m_uv import pptable, sensors

    target = root_stock_path or pptable.GPU_BOOT_STOCK_PATH
    boot_bin = pptable.GPU_BOOT_BIN_PATH if boot_bin_path is None else boot_bin_path
    gpu_dir = pci_dir or sensors.PCI_DIR

    if target.exists():
        try:
            pptable.check_header(target.read_bytes())
            return True
        except (OSError, ValueError):
            pass

    hw_ok, hw_msg = sensors.check_gpu_hardware_identity(gpu_dir)
    if not hw_ok:
        print(f"WARN: skipping {target}: {hw_msg}", file=sys.stderr, flush=True)
        return False

    payload: bytes | None = None
    if not boot_bin.exists():
        if read_live_fn is not None:
            payload = read_live_fn()
        else:
            try:
                with sensors.open_gpu_wake_handle():
                    payload = sensors.read_live_pp_table_bytes()
            except OSError:
                payload = None
        if payload is not None:
            try:
                pptable.check_header(payload)
            except ValueError:
                payload = None

    if payload is None:
        bundled = source_pkg_dir.parent / "data" / "stock_pp_table.bin"
        if bundled.is_file():
            try:
                cand = bundled.read_bytes()
                pptable.check_header(cand)
                payload = cand
            except (OSError, ValueError):
                payload = None

    if payload is None:
        return False

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_bytes(payload)
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
    _restorecon(target)
    return True


def install(
    pkg_dir: Path,
    lib_dir: Path = LIB_DIR,
    wrapper_path: Path = WRAPPER_PATH,
    policy_path: Path = POLICY_PATH,
) -> str:
    """Copy the package, write wrapper and policy. Returns the installed digest."""
    sources = package_sources(pkg_dir)
    if not any(p.name == "preset_apply.py" for p in sources):
        raise FileNotFoundError(f"{pkg_dir} does not contain preset_apply.py")
    lib_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(lib_dir, 0o755)
    staging = lib_dir / f".{PACKAGE_NAME}.new"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(mode=0o755)
    copied: list[tuple[str, bytes]] = []
    for src in sources:
        data = _read_nofollow(src)  # the digest covers exactly the bytes copied below
        dst = staging / src.name
        dst.write_bytes(data)
        os.chmod(dst, 0o644)
        copied.append((src.name, data))
    final = lib_dir / PACKAGE_NAME
    old = lib_dir / f".{PACKAGE_NAME}.old"
    shutil.rmtree(old, ignore_errors=True)
    if final.exists():
        os.replace(final, old)
    os.replace(staging, final)
    shutil.rmtree(old, ignore_errors=True)
    digest = _digest_of(copied)
    _write(lib_dir / VERSION_FILE, digest + "\n", 0o644)
    _write(wrapper_path, WRAPPER_TEXT, 0o755)
    _write(policy_path, POLICY_TEXT, 0o644)
    _restorecon(lib_dir, wrapper_path, policy_path)
    return digest


def uninstall(
    lib_dir: Path = LIB_DIR,
    wrapper_path: Path = WRAPPER_PATH,
    policy_path: Path = POLICY_PATH,
) -> None:
    for p in (policy_path, wrapper_path):
        p.unlink(missing_ok=True)
    shutil.rmtree(lib_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install the passwordless tray preset switcher.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--install", action="store_true")
    group.add_argument("--uninstall", action="store_true")
    parser.add_argument(
        "--source",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Package directory to install (default: this package).",
    )
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        print("Error: must run as root (via pkexec).", file=sys.stderr)
        return 1
    if args.uninstall:
        uninstall()
        Path("/usr/local/bin/mbp16-power-auto").unlink(missing_ok=True)
        Path("/etc/udev/rules.d/85-mbp16-power-auto.rules").unlink(missing_ok=True)
        print("UNINSTALLED_PRESET_SWITCHER", flush=True)
        return 0
    digest = install(args.source)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a plain script
    from radeon5300m_uv import power_auto  # noqa: PLC0415

    ensure_root_stock_table(args.source)
    power_auto.install()
    subprocess.run(["udevadm", "control", "--reload"], check=False)
    print(f"INSTALLED_PRESET_SWITCHER {digest}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
