#!/usr/bin/env python3
"""Read-only host diagnostic for MacBookPro16,1 CPU undervolt lock, boost cap, and hybrid GPU."""

import os
import pathlib
import struct
import subprocess


def run(cmd: list[str]) -> str:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
        out = (res.stdout or "") + (res.stderr or "")
        return out.strip()
    except Exception as exc:
        return f"<ERR: {exc}>"


def read_msr(cpu: int, reg: int) -> int | None:
    p = f"/dev/cpu/{cpu}/msr"
    try:
        fd = os.open(p, os.O_RDONLY)
        try:
            data = os.pread(fd, 8, reg)
            return struct.unpack("<Q", data)[0]
        finally:
            os.close(fd)
    except Exception as exc:
        print(f"MSR 0x{reg:x} read error: {exc}")
        return None


def main() -> None:
    print("=== 1. CPU UNDERVOLT LOCK (MSR 0x194 / 0x150) ===")
    msr194 = read_msr(0, 0x194)
    if msr194 is not None:
        oc_lock = bool(msr194 & (1 << 20))
        flex_ratio = (msr194 >> 8) & 0xFF
        flex_en = bool(msr194 & (1 << 16))
        print(f"MSR 0x194 (FLEX_RATIO): 0x{msr194:016x} | OC_LOCK(bit 20)={int(oc_lock)} | FLEX_EN={int(flex_en)} | FLEX_RATIO=0x{flex_ratio:02x}")

    # Read plane 0 (core) voltage offset via MSR 0x150 read command (write 0x8000001000000000 is a write; skip writing!)
    # Only check rdmsr/read on 0x194 and 0x1a2 (TEMPERATURE_TARGET) and 0x610 (PKG_POWER_LIMIT)
    msr1a2 = read_msr(0, 0x1A2)
    if msr1a2 is not None:
        tjmax = (msr1a2 >> 16) & 0xFF
        tcc_off = (msr1a2 >> 24) & 0x3F
        print(f"MSR 0x1A2 (TEMP_TARGET): 0x{msr1a2:016x} | TjMax={tjmax}C | TCC_Offset={tcc_off}C")

    msr610 = read_msr(0, 0x610)
    if msr610 is not None:
        pl1_raw = msr610 & 0x7FFF
        pl2_raw = (msr610 >> 32) & 0x7FFF
        locked = bool(msr610 & (1 << 63))
        print(f"MSR 0x610 (PKG_POWER_LIMIT): 0x{msr610:016x} | PL1={pl1_raw/8:.2f}W | PL2={pl2_raw/8:.2f}W | LOCK={int(locked)}")

    print("\n=== 2. DAEMONS & PROFILES ===")
    print("systemd active:", run(["systemctl", "is-active", "t2-zonepowerd", "thermald", "tuned", "tuned-ppd", "t2-fancontrol", "intel-lpmd"]))
    print("tuned-adm active:", run(["tuned-adm", "active"]))
    print("powerprofilesctl:", run(["powerprofilesctl", "get"]))

    print("\n=== 3. ZONEPOWERD / THERMALD / TUNED JOURNAL (last 25) ===")
    print(run(["journalctl", "-u", "t2-zonepowerd", "-u", "thermald", "-u", "tuned", "-n", "25", "--no-pager"]))

    print("\n=== 4. DMESG (vga_switcheroo / gmux / i915 / amdgpu / msr / thrott) ===")
    dmesg = run(["dmesg"])
    hits = [
        line for line in dmesg.splitlines()
        if any(k in line.lower() for k in ("switcheroo", "gmux", "i915", "amdgpu", "plundervolt", "oc_lock", "throttl", "rapl", "undervolt", "t2-gpu"))
    ]
    for line in hits[-35:]:
        print(line)

    print("\n=== 5. HYBRID GPU (vga_switcheroo & EFI) ===")
    sw = pathlib.Path("/sys/kernel/debug/vgaswitcheroo/switch")
    print("vga_switcheroo/switch:")
    try:
        print(sw.read_text(encoding="utf-8", errors="replace").strip())
    except Exception as exc:
        print(f"<ERR: {exc}>")

    print("\n/boot/efi/EFI/kait2en:")
    print(run(["ls", "-la", "/boot/efi/EFI/kait2en/"]))

    print("\nefibootmgr -v:")
    print(run(["efibootmgr", "-v"]))

    for name, epath in [
        ("gpu-power-prefs", "/sys/firmware/efi/efivars/gpu-power-prefs-fa4ce28d-b62f-4c99-9cc3-6815686e30f9"),
        ("boot-gpu", "/sys/firmware/efi/efivars/boot-gpu-cf9aa22b-9505-4c88-aed0-5673e31b00c2"),
    ]:
        p = pathlib.Path(epath)
        if p.exists():
            raw = p.read_bytes()
            print(f"efivar {name}: len={len(raw)} hex={raw.hex(' ')}")
        else:
            print(f"efivar {name}: NOT PRESENT")


if __name__ == "__main__":
    main()
