"""Tests for master preset switching (tray), its installer, and tray helpers. No real sysfs."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from radeon5300m_uv import apply_helper, pptable, preset_apply, preset_install, tray

PKG_DIR = Path(preset_apply.__file__).resolve().parent


class FakeGpu:
    """Temporary pci dir with pp_table and an amdgpu hwmon power1_cap."""

    def __init__(self, root: Path, table: bytes) -> None:
        self.pci = root / "pci"
        hw = self.pci / "hwmon" / "hwmon0"
        hw.mkdir(parents=True)
        (hw / "name").write_text("amdgpu\n")
        self.cap = hw / "power1_cap"
        self.cap.write_text("50000000\n")
        self.pp = self.pci / "pp_table"
        self.pp.write_bytes(table)
        self.lock = root / "session.lock"


class TestMasterModes(unittest.TestCase):
    def test_identify_master_mode(self) -> None:
        self.assertEqual(preset_apply.identify_master_mode("gaming", "gaming", "gaming"), "gaming")
        self.assertEqual(preset_apply.identify_master_mode("quiet", "quiet", "silent"), "quiet")
        self.assertEqual(preset_apply.identify_master_mode("quiet", "battery", "silent"), "battery")
        self.assertIsNone(preset_apply.identify_master_mode("gaming", "balanced", "gaming"))
        self.assertIsNone(preset_apply.identify_master_mode(None, "gaming", "gaming"))

    def test_sub_presets_exist(self) -> None:
        from radeon5300m_uv import cpu_control, system_control

        self.assertEqual(set(preset_apply.MASTER_MODES), set(preset_apply.MASTER_ORDER))
        for _t, _d, gp, cp, fp in preset_apply.MASTER_MODES.values():
            self.assertIn(gp, pptable.PRESETS)
            self.assertIn(cp, cpu_control.CPU_PRESETS)
            self.assertIn(fp, system_control.FAN_PRESETS)
            self.assertFalse(pptable.PRESETS[gp].config.override_avfs_gb)

    def test_gui_uses_same_table(self) -> None:
        from radeon5300m_uv import gui

        self.assertIs(gui._MASTER_MODES, preset_apply.MASTER_MODES)


class TestGpuRenderUsers(unittest.TestCase):
    def test_finds_holders_and_excludes_self(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            node = root / "renderD129"
            node.write_text("")
            other = root / "renderD128"
            other.write_text("")
            proc = root / "proc"
            for pid, comm, target in ((101, "GT7.exe", node), (102, "gnome-shell", other), (103, "me", node)):
                fd_dir = proc / str(pid) / "fd"
                fd_dir.mkdir(parents=True)
                (fd_dir / "5").symlink_to(target)
                (proc / str(pid) / "comm").write_text(comm + "\n")
            (proc / "self").mkdir()
            users = preset_apply.gpu_render_users(node, proc, exclude_pids=(103,))
            self.assertEqual(users, [(101, "GT7.exe")])

    def test_no_node_means_no_users(self) -> None:
        self.assertEqual(preset_apply.gpu_render_users(None), [])


class TestApplyGpuPreset(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stock = pptable.load_stock_bytes()
        cls.gaming = pptable.apply_config_to_bytes(cls.stock, pptable.PRESETS["gaming"].config)

    def _call(self, gpu: FakeGpu, users: list[tuple[int, str]] | None = None) -> dict[str, object]:
        node = gpu.pci / "renderD129"
        node.write_text("")
        with mock.patch.object(preset_apply, "gpu_render_users", return_value=users or []):
            return preset_apply.apply_gpu_preset(
                "gaming", self.stock, pci_dir=gpu.pci, lock_path=gpu.lock, render_node=node
            )

    def test_applies_table_and_power_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gpu = FakeGpu(Path(td), self.stock)
            res = self._call(gpu)
            self.assertEqual(res["gpu"], "applied")
            self.assertEqual(gpu.pp.read_bytes(), self.gaming)
            self.assertEqual(gpu.cap.read_text().strip(), str(pptable.PRESETS["gaming"].config.power_limit_w * 1_000_000))

    def test_skips_while_gpu_in_use(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gpu = FakeGpu(Path(td), self.stock)
            res = self._call(gpu, users=[(4242, "GT7.exe")])
            self.assertEqual(res["gpu"], "skipped")
            self.assertIn("GT7.exe", str(res["reason"]))
            self.assertEqual(gpu.pp.read_bytes(), self.stock)

    def test_unchanged_when_already_live(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gpu = FakeGpu(Path(td), self.gaming)
            before = gpu.pp.stat().st_mtime_ns
            res = self._call(gpu)
            self.assertEqual(res["gpu"], "unchanged")
            self.assertEqual(gpu.pp.stat().st_mtime_ns, before)

    def test_skips_while_tuning_session_holds_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gpu = FakeGpu(Path(td), self.stock)
            fd = apply_helper._acquire_session_lock(gpu.lock)
            try:
                res = self._call(gpu)
            finally:
                os.close(fd)
            self.assertEqual(res["gpu"], "skipped")
            self.assertEqual(gpu.pp.read_bytes(), self.stock)


class TestRenderNodeGuard(unittest.TestCase):
    """Node discovery and the real holder scan, not a mocked gpu_render_users."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.stock = pptable.load_stock_bytes()

    def _gpu_with_drm(self, root: Path, with_node: bool) -> tuple[FakeGpu, Path]:
        gpu = FakeGpu(root, self.stock)
        (gpu.pci / "drm" / "renderD129").mkdir(parents=True)
        dev = root / "dev_dri"
        dev.mkdir()
        if with_node:
            (dev / "renderD129").write_text("")
        return gpu, dev

    def test_missing_render_node_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gpu, dev = self._gpu_with_drm(Path(td), with_node=False)
            res = preset_apply.apply_gpu_preset(
                "gaming", self.stock, pci_dir=gpu.pci, lock_path=gpu.lock, dev_dir=dev
            )
            self.assertEqual(res["gpu"], "skipped")
            self.assertIn("render node", str(res["reason"]))
            self.assertEqual(gpu.pp.read_bytes(), self.stock)

    def test_discovered_node_with_real_holder_skips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gpu, dev = self._gpu_with_drm(root, with_node=True)
            proc = root / "proc"
            fd_dir = proc / "555" / "fd"
            fd_dir.mkdir(parents=True)
            (fd_dir / "7").symlink_to(dev / "renderD129")
            (proc / "555" / "comm").write_text("GT7.exe\n")
            res = preset_apply.apply_gpu_preset(
                "gaming", self.stock, pci_dir=gpu.pci, lock_path=gpu.lock, dev_dir=dev, proc_root=proc
            )
            self.assertEqual(res["gpu"], "skipped")
            self.assertIn("GT7.exe", str(res["reason"]))
            self.assertEqual(gpu.pp.read_bytes(), self.stock)

    def test_discovered_node_without_holder_applies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gpu, dev = self._gpu_with_drm(root, with_node=True)
            (root / "proc").mkdir()
            res = preset_apply.apply_gpu_preset(
                "gaming", self.stock, pci_dir=gpu.pci, lock_path=gpu.lock, dev_dir=dev, proc_root=root / "proc"
            )
            self.assertEqual(res["gpu"], "applied")

    def test_users_compare_rdev_not_path_strings(self) -> None:
        # /dev/null and /dev/zero are different char devices; a hard path alias of
        # one device must match by st_rdev even though realpath strings differ.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proc = root / "proc"
            for pid, target in ((11, "/dev/null"), (12, "/dev/zero")):
                d = proc / str(pid) / "fd"
                d.mkdir(parents=True)
                (d / "3").symlink_to(target)
                (proc / str(pid) / "comm").write_text(f"p{pid}\n")
            alias = root / "alias_null"
            alias.symlink_to("/dev/null")
            users = preset_apply.gpu_render_users(alias, proc)
            self.assertEqual(users, [(11, "p11")])

    def test_recheck_after_wake_blocks_write(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gpu, dev = self._gpu_with_drm(root, with_node=True)
            calls = {"n": 0}

            def users(_node, _proc, exclude_pids=()):
                calls["n"] += 1
                return [] if calls["n"] == 1 else [(9, "late.exe")]

            with mock.patch.object(preset_apply, "gpu_render_users", side_effect=users):
                res = preset_apply.apply_gpu_preset(
                    "gaming", self.stock, pci_dir=gpu.pci, lock_path=gpu.lock, dev_dir=dev
                )
            self.assertEqual(calls["n"], 2)
            self.assertEqual(res["gpu"], "skipped")
            self.assertIn("late.exe", str(res["reason"]))
            self.assertEqual(gpu.pp.read_bytes(), self.stock)


class TestApplyMasterPreset(unittest.TestCase):
    def test_order_and_sub_presets(self) -> None:
        from radeon5300m_uv import cpu_control, system_control

        calls: list[tuple[str, object]] = []
        summary, ok = preset_apply.apply_master_preset(
            "battery",
            b"stock",
            cpu_apply=lambda cfg: calls.append(("cpu", cfg)),
            fan_apply=lambda cfg: calls.append(("fans", cfg)),
            gpu_apply=lambda key, _s: (calls.append(("gpu", key)), {"gpu": "applied"})[1],
            dgpu_lock_apply=lambda locked: calls.append(("lock", locked)),
        )
        self.assertTrue(ok)
        self.assertEqual([c[0] for c in calls], ["cpu", "fans", "gpu", "lock"])
        self.assertEqual(calls[0][1], cpu_control.CPU_PRESETS["battery"][2])
        self.assertEqual(calls[1][1], system_control.FAN_PRESETS["silent"][2])
        self.assertEqual(calls[2][1], "quiet")
        self.assertEqual(summary, {"preset": "battery", "cpu": "applied", "fans": "applied", "gpu": "applied", "dgpu": "locked"})

    def test_failure_in_one_part_is_reported_and_others_still_run(self) -> None:
        def bad_cpu(_cfg):
            raise OSError("rapl busy")

        summary, ok = preset_apply.apply_master_preset(
            "gaming",
            b"stock",
            cpu_apply=bad_cpu,
            fan_apply=lambda _c: None,
            gpu_apply=lambda _k, _s: {"gpu": "skipped", "reason": "GPU in use by GT7.exe"},
            dgpu_lock_apply=lambda _l: None,
        )
        self.assertFalse(ok)
        self.assertTrue(str(summary["cpu"]).startswith("error"))
        self.assertEqual(summary["fans"], "applied")
        self.assertEqual(summary["gpu_reason"], "GPU in use by GT7.exe")

    def test_missing_stock_skips_gpu(self) -> None:
        summary, ok = preset_apply.apply_master_preset(
            "quiet", None, cpu_apply=lambda _c: None, fan_apply=lambda _c: None,
            gpu_apply=lambda _k, _s: self.fail("GPU must not be touched"),
            dgpu_lock_apply=lambda _l: None,
        )
        self.assertTrue(ok)
        self.assertEqual(summary["gpu"], "skipped")

    def test_gpu_profile_mode_hook_args(self) -> None:
        for name, expected in (
            ("gaming", (True, False)),
            ("balanced", (False, False)),
            ("quiet", (False, True)),
        ):
            seen: list[tuple[bool, bool]] = []
            summary, ok = preset_apply.apply_master_preset(
                name,
                b"stock",
                cpu_apply=lambda _c: None,
                fan_apply=lambda _c: None,
                gpu_apply=lambda _k, _s: {"gpu": "unchanged"},
                dgpu_lock_apply=lambda _l: None,
                gpu_profile_apply=lambda g, l: (seen.append((g, l)), "3d_full_screen" if g else ("powersave" if l else "auto"))[1],
            )
            self.assertTrue(ok)
            self.assertEqual(seen, [expected])
            self.assertIn("gpu_profile", summary)

    def test_unknown_preset_rejected(self) -> None:
        with self.assertRaises(ValueError):
            preset_apply.apply_master_preset("turbo", b"", cpu_apply=lambda _c: None, fan_apply=lambda _c: None)

    def test_cli_requires_root_and_installed_entry_rejects_stock_override(self) -> None:
        with mock.patch.object(preset_apply.os, "geteuid", return_value=1000):
            self.assertEqual(preset_apply.main(["gaming"]), 1)
        with self.assertRaises(SystemExit):
            preset_apply.main_installed(["gaming", "--stock-bin", "/tmp/evil.bin"])
        with self.assertRaises(SystemExit):
            preset_apply.main_installed(["turbo"])


class TestPresetInstall(unittest.TestCase):
    def test_install_status_uninstall_and_import(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src" / "radeon5300m_uv"
            src.mkdir(parents=True)
            for f in preset_install.package_sources(PKG_DIR):
                (src / f.name).write_bytes(f.read_bytes())
            (src / "linked.py").symlink_to(src / "pptable.py")
            lib, wrapper, policy = root / "lib", root / "sbin" / "mbp16-preset-apply", root / "policy.xml"
            paths = dict(lib_dir=lib, wrapper_path=wrapper, policy_path=policy)

            self.assertEqual(preset_install.install_status(src, **paths), "missing")
            preset_install.install(src, **paths)
            self.assertEqual(preset_install.install_status(src, **paths), "current")
            self.assertFalse((lib / "radeon5300m_uv" / "linked.py").exists())
            self.assertTrue(os.access(wrapper, os.X_OK))
            self.assertIn("main_installed", wrapper.read_text())
            self.assertTrue(wrapper.read_text().startswith("#!/usr/bin/python3 -I"))
            self.assertIn(str(preset_install.WRAPPER_PATH), policy.read_text())
            self.assertIn("<allow_active>yes</allow_active>", policy.read_text())
            self.assertEqual(os.path.realpath(preset_install.WRAPPER_PATH), str(preset_install.WRAPPER_PATH))

            out = subprocess.run(
                [sys.executable, "-I", "-c",
                 f"import sys; sys.path.insert(0, {str(lib)!r}); "
                 "from radeon5300m_uv import preset_apply; print(sorted(preset_apply.MASTER_MODES))"],
                capture_output=True, text=True, check=True,
            )
            self.assertIn("gaming", out.stdout)

            (src / "pptable.py").write_text((src / "pptable.py").read_text() + "\n# changed\n")
            self.assertEqual(preset_install.install_status(src, **paths), "outdated")
            preset_install.uninstall(**paths)
            self.assertEqual(preset_install.install_status(src, **paths), "missing")
            self.assertFalse(lib.exists() or wrapper.exists() or policy.exists())


class TestTrayHelpers(unittest.TestCase):
    def test_helpers(self) -> None:
        self.assertEqual(tray.object_path_for("local.radeon5300m.uv"), "/local/radeon5300m/uv")
        self.assertEqual(tray.icon_for("gaming"), "power-profile-performance-symbolic")
        self.assertEqual(tray.icon_for(None), tray.DEFAULT_ICON)
        self.assertEqual(tray.status_text("battery"), "Preset: Battery")
        self.assertEqual(tray.status_text(None), "Preset: Custom")
        self.assertEqual(tray.status_text("gaming", busy=True), "Switching preset...")
        self.assertEqual(tray.PRESET_ORDER, preset_apply.MASTER_ORDER)


class TestInstallDigest(unittest.TestCase):
    def test_digest_matches_copied_bytes_and_symlink_refused(self) -> None:
        import hashlib

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src" / "radeon5300m_uv"
            src.mkdir(parents=True)
            for f in preset_install.package_sources(PKG_DIR):
                (src / f.name).write_bytes(f.read_bytes())
            lib = root / "lib"
            kw = dict(lib_dir=lib, wrapper_path=root / "w", policy_path=root / "p.xml")
            digest = preset_install.install(src, **kw)
            h = hashlib.sha256()
            for p in sorted((lib / "radeon5300m_uv").iterdir()):
                h.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
            self.assertEqual(digest, h.hexdigest())
            self.assertEqual(preset_install.installed_digest(lib), digest)

            # A source swapped for a symlink after listing must not be followed.
            real = src / "pptable.py"
            moved = root / "elsewhere.py"
            moved.write_text("evil = 1\n")
            listed = preset_install.package_sources(src)
            real.unlink()
            real.symlink_to(moved)
            with mock.patch.object(preset_install, "package_sources", return_value=listed):
                with self.assertRaises(OSError):
                    preset_install.install(src, **kw)

    def test_docstrings_name_real_wrapper_path(self) -> None:
        for mod in (preset_apply, preset_install):
            self.assertNotIn("/usr/local/sbin/mbp16", mod.__doc__ or "")
            self.assertNotIn("in /usr/local/sbin", mod.__doc__ or "")


class TestTrayWatcherDecision(unittest.TestCase):
    def test_decisions(self) -> None:
        d = tray.watcher_decision
        self.assertEqual(d(present=True, seen_before=False, elapsed_s=0.0), "ok")
        self.assertEqual(d(present=False, seen_before=False, elapsed_s=3.0), "wait")
        self.assertEqual(d(present=False, seen_before=False, elapsed_s=10.0), "exit")
        self.assertEqual(d(present=False, seen_before=True, elapsed_s=1.0), "exit")
        self.assertEqual(d(present=True, seen_before=True, elapsed_s=99.0), "ok")

    def test_constants(self) -> None:
        self.assertEqual(tray.WATCHER_NAME, "org.kde.StatusNotifierWatcher")
        self.assertEqual(tray.WATCHER_GRACE_S, 10.0)


class TestAutostart(unittest.TestCase):
    def test_enable_disable(self) -> None:
        from radeon5300m_uv import autostart

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "autostart" / autostart.DESKTOP_NAME
            self.assertFalse(autostart.is_enabled(path))
            autostart.enable(Path("/opt/uv/radeon5300m-uv"), path)
            text = path.read_text()
            self.assertIn('Exec="/opt/uv/radeon5300m-uv" --background', text)
            self.assertTrue(autostart.is_enabled(path))
            autostart.disable(path)
            self.assertFalse(path.exists())
            autostart.disable(path)

    def test_cli_background_flag_reaches_gui(self) -> None:
        from radeon5300m_uv import cli, gui

        with mock.patch.object(gui, "run_gui", return_value=0) as run:
            self.assertEqual(cli.main(["--background"]), 0)
        run.assert_called_once_with(background=True)

    def test_background_requires_tray(self) -> None:
        from radeon5300m_uv import gui

        app = gui.UndervoltApp.__new__(gui.UndervoltApp)
        gui.UndervoltApp.__init__(app, app_id="local.radeon5300m.test", enable_tray=False, start_hidden=True)
        self.assertFalse(app._start_hidden)


class TestHardwareIdentityAndStockBackup(unittest.TestCase):
    def test_check_gpu_hardware_identity(self) -> None:
        from radeon5300m_uv import sensors

        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            self.assertTrue(sensors.check_gpu_hardware_identity(p)[0])  # absent id -> allowed for mocks
            (p / "vendor").write_text("0x1002\n")
            (p / "device").write_text("0x7340\n")
            (p / "subsystem_vendor").write_text("0x106b\n")
            (p / "subsystem_device").write_text("0x0210\n")
            ok, msg = sensors.check_gpu_hardware_identity(p)
            self.assertTrue(ok)
            self.assertIn("5300M", msg)

            (p / "subsystem_device").write_text("0x0211\n")  # e.g. 5500M/5600M
            ok2, msg2 = sensors.check_gpu_hardware_identity(p)
            self.assertFalse(ok2)
            self.assertIn("0x0211", msg2)

            (p / "device").write_text("0x731f\n")
            ok3, _ = sensors.check_gpu_hardware_identity(p)
            self.assertFalse(ok3)

    def test_ensure_user_stock_backup_and_root_stock_table(self) -> None:
        from radeon5300m_uv import pptable, preset_install

        stock = pptable.load_stock_bytes()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "data_home"
            boot_bin = root / "etc" / "mbp16-gpu-uv.bin"
            saved = pptable.ensure_user_stock_backup(stock, data_dir=data_dir, boot_bin_path=boot_bin)
            self.assertEqual(saved, data_dir / "stock_pp_table.bin")
            self.assertEqual((data_dir / "stock_pp_table.bin").read_bytes(), stock)
            # Subsequent call does not overwrite existing backup
            self.assertIsNone(pptable.ensure_user_stock_backup(stock, data_dir=data_dir, boot_bin_path=boot_bin))

            pci = root / "pci"
            pci.mkdir()
            (pci / "vendor").write_text("0x1002\n")
            (pci / "device").write_text("0x7340\n")
            (pci / "subsystem_vendor").write_text("0x106b\n")
            (pci / "subsystem_device").write_text("0x0210\n")
            root_stock = root / "etc" / "mbp16-gpu-stock.bin"
            ok = preset_install.ensure_root_stock_table(
                Path(preset_install.__file__).resolve().parent,
                root_stock_path=root_stock,
                boot_bin_path=boot_bin,
                pci_dir=pci,
                read_live_fn=lambda: stock,
            )
            self.assertTrue(ok)
            self.assertEqual(root_stock.read_bytes(), stock)

    def test_wrong_gpu_hardware_is_skipped(self) -> None:
        from radeon5300m_uv import pptable

        stock = pptable.load_stock_bytes()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pci = root / "pci"
            pci.mkdir()
            (pci / "vendor").write_text("0x1002\n")
            (pci / "device").write_text("0x7340\n")
            (pci / "subsystem_vendor").write_text("0x106b\n")
            (pci / "subsystem_device").write_text("0x0211\n")  # e.g. non-5300M
            pp = pci / "pp_table"
            pp.write_bytes(stock)
            res = preset_apply.apply_gpu_preset(
                "gaming",
                stock,
                pci_dir=pci,
                lock_path=root / "lock",
                dev_dir=root / "dev",
            )
            self.assertEqual(res["gpu"], "skipped")
            self.assertIn("0x0211", str(res["reason"]))
            self.assertEqual(pp.read_bytes(), stock)

if __name__ == "__main__":
    unittest.main()
