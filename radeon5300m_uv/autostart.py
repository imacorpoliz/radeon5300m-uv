"""Per-user login autostart that starts the control center hidden in the tray."""

from __future__ import annotations

import os
from pathlib import Path

DESKTOP_NAME = "radeon5300m-uv.desktop"


def autostart_path(config_home: Path | None = None) -> Path:
    base = config_home or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "autostart" / DESKTOP_NAME


def default_launcher() -> Path:
    return Path(__file__).resolve().parent.parent / "radeon5300m-uv"


def desktop_text(launcher: Path) -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=MacBook Pro 16 Control Center (tray)\n"
        "Comment=Start the control center hidden in the tray\n"
        f'Exec="{launcher}" --background\n'
        "Icon=preferences-system-power\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        "X-GNOME-Autostart-enabled=true\n"
        "X-GNOME-Autostart-Delay=5\n"
    )


def is_enabled(path: Path | None = None) -> bool:
    p = path or autostart_path()
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return False
    return "--background" in text and "X-GNOME-Autostart-enabled=false" not in text


def enable(launcher: Path | None = None, path: Path | None = None) -> Path:
    p = path or autostart_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp")
    tmp.write_text(desktop_text(launcher or default_launcher()), encoding="utf-8")
    os.replace(tmp, p)
    return p


def disable(path: Path | None = None) -> None:
    (path or autostart_path()).unlink(missing_ok=True)
