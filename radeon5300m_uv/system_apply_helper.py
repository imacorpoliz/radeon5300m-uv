"""Privileged helper to validate, apply, or restore `/etc/t2-fancontrol/config.txt`."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Allow running directly via `pkexec python3 .../system_apply_helper.py`
_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from radeon5300m_uv import system_control  # noqa: E402


def _write_atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def apply_fan_config(
    cfg: system_control.FanConfig,
    conf_path: Path = system_control.FAN_CONF_PATH,
    bak_path: Path = system_control.FAN_CONF_BAK_PATH,
    restart_service: bool = True,
) -> dict[str, object]:
    """Validate and apply FanConfig atomically, preserving a `.bak` and restarting `t2-fancontrol`."""
    errors, warnings = system_control.validate_fan_config(cfg)
    if errors:
        raise ValueError("; ".join(errors))
    for w in warnings:
        print(f"WARN: {w}", file=sys.stderr, flush=True)

    if conf_path.exists() and not bak_path.exists():
        shutil.copy2(conf_path, bak_path)

    _write_atomic_text(conf_path, system_control.fan_config_to_text(cfg))
    if restart_service:
        subprocess.run(["systemctl", "restart", system_control.FAN_SERVICE_NAME], check=True)

    return {
        "system_temp_target_c": cfg.system_temp_target_c,
        "automatic_control_enabled": cfg.automatic_control_enabled,
        "curve": f"{cfg.curve_t1}:{cfg.curve_s1},{cfg.curve_t2}:{cfg.curve_s2},{cfg.curve_t3}:{cfg.curve_s3}",
        "restarted_service": restart_service,
    }


def restore_fan_backup(
    conf_path: Path = system_control.FAN_CONF_PATH,
    bak_path: Path = system_control.FAN_CONF_BAK_PATH,
    restart_service: bool = True,
) -> dict[str, object]:
    """Restore `/etc/t2-fancontrol/config.txt` from `.bak` and restart `t2-fancontrol`."""
    if not bak_path.exists():
        raise FileNotFoundError(f"Backup file not found: {bak_path}")
    cfg = system_control.fan_config_from_text(bak_path.read_text(encoding="utf-8"))
    errors, _warnings = system_control.validate_fan_config(cfg)
    if errors:
        raise ValueError(f"Backup config is invalid: {'; '.join(errors)}")

    shutil.copy2(bak_path, conf_path)
    os.chmod(conf_path, 0o644)
    if restart_service:
        subprocess.run(["systemctl", "restart", system_control.FAN_SERVICE_NAME], check=True)

    return {
        "restored_from": str(bak_path),
        "system_temp_target_c": cfg.system_temp_target_c,
        "restarted_service": restart_service,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely apply or restore `/etc/t2-fancontrol/config.txt`."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--fan-json", type=Path, help="Path to FanConfig JSON file.")
    group.add_argument(
        "--restore-fan-backup",
        action="store_true",
        help="Restore `/etc/t2-fancontrol/config.txt` from `.bak`.",
    )
    args = parser.parse_args(argv)

    if args.restore_fan_backup:
        summary = restore_fan_backup()
    else:
        data = json.loads(args.fan_json.read_text(encoding="utf-8"))
        cfg = system_control.fan_config_from_dict(data)
        summary = apply_fan_config(cfg)

    print(f"APPLIED_SYSTEM {json.dumps(summary)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
