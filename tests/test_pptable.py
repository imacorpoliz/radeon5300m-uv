"""Tests for PowerPlay table parsing, validation, profiles, and safe auto-revert."""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import io
import json
import re
import os
import signal
import stat
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import cairo

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from radeon5300m_uv import apply_helper, dgpu_lock, gui, pptable, sensors  # noqa: E402


class TestPowerPlayTable(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stock_bytes = pptable.load_stock_bytes()

    def test_stock_size_and_roundtrip_bit_exact(self) -> None:
        self.assertEqual(len(self.stock_bytes), pptable.PP_TABLE_TOTAL_SIZE)
        cfg = pptable.parse_pp_table(self.stock_bytes)
        self.assertEqual(cfg, pptable.PRESETS["stock"].config)
        self.assertEqual(cfg.max_voltage_gfx_mv, 950.0)
        self.assertEqual(cfg.max_voltage_soc_mv, 1050.0)
        self.assertEqual(cfg.min_voltage_gfx_mv, 700.0)
        self.assertEqual(cfg.max_gfx_clock_mhz, 1250)
        self.assertEqual(cfg.mem_dpm3_clock_mhz, 750)
        self.assertEqual(cfg.power_limit_w, 50)
        self.assertEqual(cfg.tdc_limit_gfx_a, 60)
        self.assertFalse(cfg.unlock_overdrive_caps)

        rebuilt = pptable.apply_config_to_bytes(self.stock_bytes, cfg)
        self.assertEqual(rebuilt, self.stock_bytes)
        pptable.validate_binary_against_stock(self.stock_bytes, rebuilt)

    def test_all_fields_roundtrip_and_header_sync(self) -> None:
        custom = pptable.TuningConfig(
            max_voltage_gfx_mv=845.0,
            min_voltage_gfx_mv=690.0,
            max_voltage_soc_mv=980.0,
            static_voltage_offset_gfx_mv=-45.0,
            max_gfx_clock_mhz=1325,
            mem_dpm3_clock_mhz=736,
            power_limit_w=42,
            tdc_limit_gfx_a=55,
            voltage_mode=1,
            ss_curve_a=0.195,
            ss_curve_b=-0.075,
            ss_curve_c=0.635,
            override_avfs_gb=True,
            avfs_gb_a=0.15,
            avfs_gb_b=-0.05,
            avfs_gb_c=0.62,
            unlock_overdrive_caps=True,
        )
        self.assertEqual(pptable.validate_config(custom), [])
        new_bytes = pptable.apply_config_to_bytes(self.stock_bytes, custom)
        pptable.validate_binary_against_stock(self.stock_bytes, new_bytes)

        # Verify header sync and overdrive_table.cap[0..8] flags
        hdr_gfx = struct.unpack_from("<I", new_bytes, pptable.HDR_MAX_GFX_CLK_OFF)[0]
        hdr_uclk = struct.unpack_from("<I", new_bytes, pptable.HDR_MAX_UCLK_OFF)[0]
        self.assertEqual(hdr_gfx, 1325)
        self.assertEqual(hdr_uclk, 736)
        self.assertEqual(
            list(new_bytes[pptable.HDR_OD_CAP_OFF : pptable.HDR_OD_CAP_OFF + 9]),
            [1] * 9,
        )

        parsed = pptable.parse_pp_table(new_bytes)
        self.assertEqual(parsed.max_voltage_gfx_mv, 845.0)
        self.assertEqual(parsed.min_voltage_gfx_mv, 690.0)
        self.assertEqual(parsed.max_voltage_soc_mv, 980.0)
        self.assertAlmostEqual(parsed.static_voltage_offset_gfx_mv, -45.0, places=2)
        self.assertEqual(parsed.max_gfx_clock_mhz, 1325)
        self.assertEqual(parsed.mem_dpm3_clock_mhz, 736)
        self.assertEqual(parsed.power_limit_w, 42)
        self.assertEqual(parsed.tdc_limit_gfx_a, 55)
        self.assertEqual(parsed.voltage_mode, 1)
        self.assertAlmostEqual(parsed.ss_curve_a, 0.195, places=5)
        self.assertAlmostEqual(parsed.ss_curve_b, -0.075, places=5)
        self.assertAlmostEqual(parsed.ss_curve_c, 0.635, places=5)
        self.assertTrue(parsed.override_avfs_gb)
        self.assertAlmostEqual(parsed.avfs_gb_a, 0.15, places=5)
        self.assertAlmostEqual(parsed.avfs_gb_b, -0.05, places=5)
        self.assertAlmostEqual(parsed.avfs_gb_c, 0.62, places=5)
        self.assertTrue(parsed.unlock_overdrive_caps)

        diffs = pptable.diff_configs(pptable.PRESETS["stock"].config, parsed)
        self.assertEqual(len(diffs), 17)

    def test_safety_bounds_rejection(self) -> None:
        bad_cases = [
            pptable.TuningConfig(max_voltage_gfx_mv=975.0),
            pptable.TuningConfig(max_voltage_gfx_mv=680.0),
            pptable.TuningConfig(max_voltage_soc_mv=1060.0),
            pptable.TuningConfig(static_voltage_offset_gfx_mv=15.0),
            pptable.TuningConfig(static_voltage_offset_gfx_mv=-250.0),
            pptable.TuningConfig(power_limit_w=55),
            pptable.TuningConfig(power_limit_w=15),
            pptable.TuningConfig(tdc_limit_gfx_a=65),
            pptable.TuningConfig(max_gfx_clock_mhz=1500),
            pptable.TuningConfig(mem_dpm3_clock_mhz=800),
            pptable.TuningConfig(min_voltage_gfx_mv=820.0, max_voltage_gfx_mv=800.0),
            pptable.TuningConfig(voltage_mode=3),
            pptable.TuningConfig(ss_curve_c=float("nan")),
        ]
        for cfg in bad_cases:
            errs = pptable.validate_config(cfg)
            self.assertTrue(len(errs) > 0, f"Expected validation error for {cfg}")
            with self.assertRaises(ValueError):
                pptable.apply_config_to_bytes(self.stock_bytes, cfg)

    def test_max_voltage_must_cover_curve_at_max_clock(self) -> None:
        # Only a curve the SMU really follows can be checked: SsCurve in VoltageMode 2.
        starved = pptable.TuningConfig(
            max_voltage_gfx_mv=825.0,
            static_voltage_offset_gfx_mv=-15.0,
            mem_dpm3_clock_mhz=736,
            power_limit_w=40,
            voltage_mode=2,
        )
        errs = pptable.validate_config(starved)
        self.assertTrue(any("852" in e for e in errs), errs)
        with self.assertRaises(ValueError):
            pptable.apply_config_to_bytes(self.stock_bytes, starved)

        # In VoltageMode 0 the fused AVFS curve decides; 1218 MHz measured at 762-781 mV.
        avfs = pptable.TuningConfig(
            max_voltage_gfx_mv=820.0,
            static_voltage_offset_gfx_mv=-40.0,
            mem_dpm3_clock_mhz=736,
            power_limit_w=45,
        )
        self.assertEqual(pptable.validate_config(avfs), [])

        for preset in pptable.PRESETS.values():
            self.assertEqual(pptable.validate_config(preset.config), [], preset.key)

    def test_final_preset_sets(self) -> None:
        from radeon5300m_uv import cpu_control, system_control

        self.assertEqual(set(pptable.PRESETS), {"stock", "quiet", "balanced", "gaming"})
        self.assertEqual(set(cpu_control.CPU_PRESETS), {"quiet", "balanced", "gaming", "battery"})
        self.assertEqual(
            set(system_control.FAN_PRESETS), {"silent", "balanced", "gaming", "factory"}
        )
        self.assertFalse(pptable.PRESETS["gaming"].config.override_avfs_gb)
        for preset in pptable.PRESETS.values():
            self.assertTrue(preset.title.isascii(), preset.title)
            self.assertTrue(preset.description.isascii(), preset.description)
        for table in (cpu_control.CPU_PRESETS, system_control.FAN_PRESETS):
            for title, desc, _cfg in table.values():
                self.assertIsNone(re.search("[\u0400-\u04ff]", title + desc), title)

    def test_balanced_keeps_existing_boot_table(self) -> None:
        raw = pptable.apply_config_to_bytes(
            pptable.load_stock_bytes(), pptable.PRESETS["balanced"].config
        )
        self.assertEqual(pptable.sha256_hex(raw)[:16], "742ee9ccd6e1d696")

    def test_gaming_preset_values(self) -> None:
        cfg = pptable.PRESETS["gaming"].config
        self.assertEqual(cfg.max_voltage_gfx_mv, 840.0)
        self.assertEqual(cfg.static_voltage_offset_gfx_mv, -50.0)
        self.assertEqual(cfg.max_gfx_clock_mhz, 1350)
        self.assertEqual(cfg.mem_dpm3_clock_mhz, 750)
        self.assertEqual(cfg.power_limit_w, 50)
        self.assertFalse(cfg.override_avfs_gb)
        self.assertEqual((cfg.avfs_gb_a, cfg.avfs_gb_b, cfg.avfs_gb_c), (0.0, 0.0, 0.0))
        # Without the AVFS override the model-predicted voltage at 1250 MHz may exceed
        # the 820 mV cap; the cap clamps it, so no required_voltage <= cap assertion here.
        raw = pptable.apply_config_to_bytes(self.stock_bytes, cfg)
        pptable.validate_binary_against_stock(self.stock_bytes, raw)
        self.assertTrue(pptable.configs_equal(pptable.parse_pp_table(raw), cfg))

    def test_protected_byte_tamper_rejected(self) -> None:
        # Tamper FeaturesToRun (byte immediately after Version, i.e. HEADER_SIZE + 4)
        tampered = bytearray(self.stock_bytes)
        tampered[pptable.HEADER_SIZE + 4] ^= 0x01
        with self.assertRaises(ValueError):
            pptable.validate_binary_against_stock(self.stock_bytes, bytes(tampered))

        # Tamper TedgeLimit thermal limit
        tampered2 = bytearray(self.stock_bytes)
        off = pptable.HEADER_SIZE + pptable.PPTable_t.TedgeLimit.offset
        tampered2[off] ^= 0x02
        with self.assertRaises(ValueError):
            pptable.validate_binary_against_stock(self.stock_bytes, bytes(tampered2))

    def test_profile_json_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prof_dir = Path(tmp)
            cfg = pptable.PRESETS["balanced"].config
            saved = pptable.save_profile_json("My Test!", cfg, directory=prof_dir)
            self.assertTrue(saved.exists())
            items = pptable.list_profiles(directory=prof_dir)
            self.assertEqual(len(items), 1)
            name, loaded = pptable.load_profile_json(saved)
            self.assertEqual(name, "My Test")
            self.assertEqual(loaded, cfg)
            pptable.delete_profile(saved)
            self.assertEqual(pptable.list_profiles(directory=prof_dir), [])

    def test_negative_zero_normalization_and_display_helpers(self) -> None:
        cfg_neg = pptable.TuningConfig(
            static_voltage_offset_gfx_mv=-0.0,
            avfs_gb_a=-0.0,
            avfs_gb_b=-0.0,
            avfs_gb_c=-0.0,
        )
        rebuilt = pptable.apply_config_to_bytes(self.stock_bytes, cfg_neg)
        self.assertEqual(
            pptable.sha256_hex(rebuilt),
            pptable.sha256_hex(self.stock_bytes),
        )

        self.assertEqual(pptable.format_config_value(cfg_neg, "max_voltage_gfx_mv"), "950")
        self.assertEqual(pptable.format_config_value(cfg_neg, "static_voltage_offset_gfx_mv"), "0")
        self.assertEqual(pptable.format_config_value(cfg_neg, "override_avfs_gb"), "Off")

        stock_cfg = pptable.PRESETS["stock"].config
        gentle_cfg = pptable.PRESETS["balanced"].config
        rows = pptable.full_config_rows(stock_cfg, stock_cfg, gentle_cfg)
        self.assertEqual(len(rows), 17)
        changed = [r for r in rows if r[4]]
        self.assertEqual(len(changed), 3)
        self.assertEqual(changed[0][1], "950")
        self.assertEqual(changed[0][2], "950")
        self.assertEqual(changed[0][3], "850")

    def test_identify_gpu_preset_builtin_user_and_custom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prof_dir = Path(tmp)
            k, lbl = pptable.identify_gpu_preset(pptable.PRESETS["balanced"].config, profiles_dir=prof_dir)
            self.assertEqual(k, "balanced")
            self.assertIn("Balanced", lbl)

            custom = pptable.TuningConfig(max_voltage_gfx_mv=835.0, static_voltage_offset_gfx_mv=-35.0)
            k2, lbl2 = pptable.identify_gpu_preset(custom, profiles_dir=prof_dir)
            self.assertIsNone(k2)
            self.assertEqual(lbl2, "Custom UV")

            pptable.save_profile_json("my_835", custom, directory=prof_dir)
            k3, lbl3 = pptable.identify_gpu_preset(custom, profiles_dir=prof_dir)
            self.assertEqual(k3, "user:my_835.json")
            self.assertIn("my_835", lbl3)

    def test_crash_coefficients_rejected(self) -> None:
        cfg = pptable.TuningConfig(
            max_voltage_gfx_mv=820.0,
            static_voltage_offset_gfx_mv=-40.0,
            override_avfs_gb=True,
            avfs_gb_a=-0.208094,
            avfs_gb_b=0.348070,
            avfs_gb_c=-0.203012,
        )
        self.assertTrue(pptable.avfs_override_errors(cfg))
        self.assertTrue(pptable.validate_config(cfg))

    def test_offset_limit_is_100_mv(self) -> None:
        self.assertEqual(pptable.BOUNDS["static_voltage_offset_gfx_mv"], (-100.0, 0.0))
        self.assertTrue(
            pptable.validate_config(pptable.TuningConfig(static_voltage_offset_gfx_mv=-105.0))
        )

    def test_saved_profile_with_crash_curve_is_rejected(self) -> None:
        cfg = pptable.TuningConfig(
            max_voltage_gfx_mv=820.0,
            static_voltage_offset_gfx_mv=-40.0,
            override_avfs_gb=True,
            avfs_gb_a=-0.208094,
            avfs_gb_b=0.348070,
            avfs_gb_c=-0.203012,
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "crash.json"
            # Bypass save_profile_json validation: write the raw payload directly.
            payload = {"name": "crash", "config": pptable.asdict(cfg)}
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(ValueError):
                pptable.load_profile_json(path)


class TestApplyHelperMockFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stock_bytes = pptable.load_stock_bytes()
        cls.new_bytes = pptable.apply_config_to_bytes(
            cls.stock_bytes, pptable.PRESETS["balanced"].config
        )

    def test_immediate_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pp = d / "pp_table"
            cap = d / "power1_cap"
            pp.write_bytes(self.stock_bytes)
            cap.write_text("50000000\n", encoding="utf-8")

            rc = apply_helper.apply_and_maybe_revert(
                target_pp_path=pp,
                stock_bytes=self.stock_bytes,
                new_bytes=self.new_bytes,
                prev_bytes=self.stock_bytes,
                power_cap_path=cap,
                power_cap_w=40,
                prev_power_cap_w=50,
                confirm_timeout=0.0,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(pp.read_bytes(), self.new_bytes)
            self.assertEqual(cap.read_text(encoding="utf-8").strip(), "40000000")

    def test_safe_test_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pp = d / "pp_table"
            confirm = d / "confirm"
            pp.write_bytes(self.stock_bytes)

            def trigger_confirm() -> None:
                time.sleep(0.15)
                confirm.write_text("1", encoding="utf-8")

            t = threading.Thread(target=trigger_confirm, daemon=True)
            t.start()
            rc = apply_helper.apply_and_maybe_revert(
                target_pp_path=pp,
                stock_bytes=self.stock_bytes,
                new_bytes=self.new_bytes,
                prev_bytes=self.stock_bytes,
                confirm_timeout=3.0,
                confirm_file=confirm,
                poll_interval=0.05,
            )
            t.join(timeout=1.0)
            self.assertEqual(rc, 0)
            self.assertEqual(pp.read_bytes(), self.new_bytes)

    def test_safe_test_timeout_auto_revert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pp = d / "pp_table"
            cap = d / "power1_cap"
            pp.write_bytes(self.stock_bytes)
            cap.write_text("50000000\n", encoding="utf-8")

            rc = apply_helper.apply_and_maybe_revert(
                target_pp_path=pp,
                stock_bytes=self.stock_bytes,
                new_bytes=self.new_bytes,
                prev_bytes=self.stock_bytes,
                power_cap_path=cap,
                power_cap_w=35,
                prev_power_cap_w=50,
                confirm_timeout=0.25,
                confirm_file=d / "confirm_missing",
                poll_interval=0.05,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(cap.read_text(encoding="utf-8").strip(), "50000000")

    def test_safe_test_explicit_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pp = d / "pp_table"
            abort = d / "abort"
            pp.write_bytes(self.stock_bytes)

            def trigger_abort() -> None:
                time.sleep(0.1)
                abort.write_text("1", encoding="utf-8")

            t = threading.Thread(target=trigger_abort, daemon=True)
            t.start()
            rc = apply_helper.apply_and_maybe_revert(
                target_pp_path=pp,
                stock_bytes=self.stock_bytes,
                new_bytes=self.new_bytes,
                prev_bytes=self.stock_bytes,
                confirm_timeout=3.0,
                abort_file=abort,
                poll_interval=0.05,
            )
            t.join(timeout=1.0)
            self.assertEqual(rc, 2)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)

    def test_reset_allowed_when_prev_has_external_change_and_power_cap_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pp = d / "pp_table"
            # A directory path as power_cap_path reliably raises OSError (IsADirectoryError)
            bad_cap_path = d / "cap_dir"
            bad_cap_path.mkdir()
            pp.write_bytes(self.stock_bytes)

            external_prev = bytearray(self.stock_bytes)
            external_prev[pptable.HEADER_SIZE + 4] ^= 0x01  # protected byte changed externally

            rc = apply_helper.apply_and_maybe_revert(
                target_pp_path=pp,
                stock_bytes=self.stock_bytes,
                new_bytes=self.stock_bytes,
                prev_bytes=bytes(external_prev),
                power_cap_path=bad_cap_path,
                power_cap_w=50,
                prev_power_cap_w=50,
                confirm_timeout=0.0,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)

            # With confirm_timeout > 0 and power_cap_path error, auto-revert must still complete
            rc_rev = apply_helper.apply_and_maybe_revert(
                target_pp_path=pp,
                stock_bytes=self.stock_bytes,
                new_bytes=self.new_bytes,
                prev_bytes=bytes(external_prev),
                power_cap_path=bad_cap_path,
                power_cap_w=45,
                prev_power_cap_w=50,
                confirm_timeout=0.15,
                confirm_file=d / "missing_confirm",
                poll_interval=0.05,
            )
            self.assertEqual(rc_rev, 2)
            self.assertEqual(pp.read_bytes(), bytes(external_prev))

    def test_boot_persistence_install_and_clear_mock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            bin_p = d / "uv.bin"
            stock_p = d / "stock.bin"
            meta_p = d / "uv.meta.json"
            apply_p = d / "apply-script"
            unit_p = d / "uv.service"

            apply_helper.install_boot_persistence(
                stock_bytes=self.stock_bytes,
                new_bytes=self.new_bytes,
                preset_label="Gentle Undervolt",
                sync_power_cap=True,
                bin_path=bin_p,
                stock_path=stock_p,
                meta_path=meta_p,
                apply_bin_path=apply_p,
                unit_path=unit_p,
                run_systemctl=False,
            )
            self.assertTrue(bin_p.exists())
            self.assertEqual(bin_p.read_bytes(), self.new_bytes)
            self.assertTrue(stock_p.exists())
            self.assertTrue(meta_p.exists())
            self.assertTrue(apply_p.exists())
            self.assertTrue(unit_p.exists())
            self.assertIn("Gentle Undervolt", meta_p.read_text(encoding="utf-8"))

            apply_helper.clear_boot_persistence(
                bin_path=bin_p,
                stock_path=stock_p,
                meta_path=meta_p,
                apply_bin_path=apply_p,
                unit_path=unit_p,
                run_systemctl=False,
            )
            for p in (bin_p, stock_p, meta_p, apply_p, unit_p):
                self.assertFalse(p.exists())

    # --- serve_session: one privileged session for a series of applies ---

    def _table(self, watts: int) -> bytes:
        cfg = dataclasses.replace(pptable.PRESETS["balanced"].config, power_limit_w=watts)
        return pptable.apply_config_to_bytes(self.stock_bytes, cfg)

    def _cap_text(self, table: bytes) -> str:
        return str(pptable.parse_pp_table(table).power_limit_w * 1_000_000)

    def _session_env(self, tmp: str) -> tuple[Path, Path, Path]:
        d = Path(tmp)
        session = d / "session"
        session.mkdir(mode=0o700)
        pp = d / "pp_table"
        pp.write_bytes(self.stock_bytes)
        cap = d / "power1_cap"
        cap.write_text(self._cap_text(self.stock_bytes) + "\n", encoding="utf-8")
        return session, pp, cap

    def _serve_bg(self, session: Path, pp: Path, cap: Path | None = None, **kwargs):
        """Run serve_session on a thread; the returned callable joins and yields its rc."""
        result: dict[str, object] = {}
        original = kwargs.pop("original", self.stock_bytes)

        def run() -> None:
            try:
                result["rc"] = apply_helper.serve_session(
                    session,
                    pp,
                    self.stock_bytes,
                    original,
                    os.getuid(),
                    power_cap_path=cap,
                    poll_interval=0.01,
                    **kwargs,
                )
            except BaseException as exc:  # noqa: BLE001 - re-raised in join()
                result["exc"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def join() -> int:
            thread.join(timeout=15.0)
            self.assertFalse(thread.is_alive(), "serve_session did not exit")
            if "exc" in result:
                raise result["exc"]  # type: ignore[misc]
            return int(result["rc"])  # type: ignore[arg-type]

        return join

    @staticmethod
    def _put_request(session: Path, n: int, payload: bytes) -> None:
        tmp = session / f".incoming-{n}"
        tmp.write_bytes(payload)
        tmp.rename(session / f"request-{n}.bin")

    def _wait_file(self, path: Path, timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while not os.path.lexists(path):
            self.assertLess(time.monotonic(), deadline, f"timed out waiting for {path.name}")
            time.sleep(0.005)

    def test_session_restores_original_when_controller_disappears(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            table = self._table(40)
            join = self._serve_bg(session, pp, cap, idle_timeout=0.3, step_timeout=5.0)
            self._put_request(session, 1, table)
            self._wait_file(session / "applied-1")
            self.assertEqual(pp.read_bytes(), table)
            self.assertEqual(cap.read_text(encoding="utf-8").strip(), "40000000")
            (session / "confirm-1").write_text("1", encoding="utf-8")
            # The controller goes silent after a confirmed step.
            self.assertEqual(join(), 2)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(
                cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes)
            )

    def test_session_idle_without_requests_never_writes_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            with mock.patch.object(apply_helper, "_write_binary_single") as write:
                rc = apply_helper.serve_session(
                    session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                    idle_timeout=0.05, poll_interval=0.01,
                )
            self.assertEqual(rc, 2)
            write.assert_not_called()

    def test_session_reverts_unconfirmed_step(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            join = self._serve_bg(session, pp, cap, idle_timeout=5.0, step_timeout=0.15)
            self._put_request(session, 1, self._table(40))
            self._wait_file(session / "applied-1")
            self._wait_file(session / "reverted-1")
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(
                cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes)
            )
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)

    def test_session_abort_reverts_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            join = self._serve_bg(session, pp, idle_timeout=5.0, step_timeout=30.0)
            self._put_request(session, 1, self._table(40))
            self._wait_file(session / "applied-1")
            (session / "abort-1").write_text("1", encoding="utf-8")
            self._wait_file(session / "reverted-1")
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)

    def test_session_unconfirmed_timeout_restores_last_confirmed_not_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            first, second = self._table(40), self._table(30)
            join = self._serve_bg(session, pp, cap, idle_timeout=5.0, step_timeout=0.4)
            self._put_request(session, 1, first)
            self._wait_file(session / "applied-1")
            (session / "confirm-1").write_text("1", encoding="utf-8")
            self._put_request(session, 2, second)
            self._wait_file(session / "applied-2")
            self.assertEqual(pp.read_bytes(), second)
            self._wait_file(session / "reverted-2")
            self.assertEqual(pp.read_bytes(), first)
            self.assertEqual(cap.read_text(encoding="utf-8").strip(), "40000000")
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)
            self.assertEqual(pp.read_bytes(), first)

    def test_session_finish_keeps_confirmed_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            table = self._table(40)
            join = self._serve_bg(session, pp, cap, idle_timeout=5.0, step_timeout=5.0)
            self._put_request(session, 1, table)
            self._wait_file(session / "applied-1")
            (session / "confirm-1").write_text("1", encoding="utf-8")
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)
            self.assertEqual(pp.read_bytes(), table)
            self.assertEqual(cap.read_text(encoding="utf-8").strip(), "40000000")

    def test_session_finish_during_unconfirmed_step_reverts_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            join = self._serve_bg(session, pp, idle_timeout=5.0, step_timeout=30.0)
            self._put_request(session, 1, self._table(40))
            self._wait_file(session / "applied-1")
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertTrue((session / "reverted-1").exists())

    def test_session_rejects_symlink_and_foreign_owner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            uid = os.getuid()
            link = Path(tmp) / "session-link"
            link.symlink_to(session)
            loose = Path(tmp) / "loose"
            loose.mkdir()
            os.chmod(loose, 0o770)
            plain = Path(tmp) / "plain-file"
            plain.write_bytes(b"x")

            with mock.patch.object(apply_helper, "_write_binary_single") as write:
                for bad_dir, owner in (
                    (link, uid),
                    (session, uid + 1),
                    (loose, uid),
                    (plain, uid),
                    (Path(tmp) / "missing", uid),
                ):
                    with self.subTest(bad_dir=bad_dir.name, owner=owner):
                        with self.assertRaises(apply_helper.SessionRefused):
                            apply_helper.serve_session(
                                bad_dir, pp, self.stock_bytes, self.stock_bytes, owner,
                                idle_timeout=0.05, poll_interval=0.01,
                            )
                write.assert_not_called()

            # A symlinked request is rejected even though its target is a valid table.
            real = Path(tmp) / "real.bin"
            real.write_bytes(self._table(40))
            (session / "request-1.bin").symlink_to(real)
            join = self._serve_bg(session, pp, idle_timeout=5.0, step_timeout=5.0)
            self._wait_file(session / "rejected-1")
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertFalse((session / "applied-1").exists())
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)

            # A request owned by someone else is refused through the opened descriptor.
            other = Path(tmp) / "other"
            other.mkdir(mode=0o700)
            (other / "request-1.bin").write_bytes(self._table(40))
            fd = os.open(other, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with self.assertRaisesRegex(ValueError, "owned"):
                    apply_helper._read_session_request(
                        fd, "request-1.bin", uid + 1, len(self.stock_bytes) + 1
                    )
                (other / "foreign").write_text("1", encoding="utf-8")
                self.assertFalse(apply_helper._session_control_present(fd, "foreign", uid + 1))
                self.assertTrue(apply_helper._session_control_present(fd, "foreign", uid))
            finally:
                os.close(fd)

    def test_session_rejects_fifo_request_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            os.mkfifo(session / "request-1.bin")
            join = self._serve_bg(session, pp, idle_timeout=5.0, step_timeout=5.0)
            self._wait_file(session / "rejected-1")
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)

    def test_session_rejects_invalid_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            good = self._table(40)
            protected = bytearray(good)
            protected[pptable.HEADER_SIZE + 4] ^= 0x01

            real_write = apply_helper._write_binary_single
            with mock.patch.object(
                apply_helper, "_write_binary_single", side_effect=real_write
            ) as write:
                join = self._serve_bg(session, pp, idle_timeout=5.0, step_timeout=5.0)
                for n, payload in (
                    (1, bytes(protected)),
                    (2, good + b"\x00"),
                    (3, good[:-1]),
                    (4, b""),
                ):
                    self._put_request(session, n, payload)
                    self._wait_file(session / f"rejected-{n}")
                    self.assertFalse((session / f"applied-{n}").exists())
                write.assert_not_called()
                self.assertEqual(pp.read_bytes(), self.stock_bytes)

                # The session moves on to the next number after a rejection.
                self._put_request(session, 5, good)
                self._wait_file(session / "applied-5")
                (session / "confirm-5").write_text("1", encoding="utf-8")
                (session / "finish").write_text("1", encoding="utf-8")
                self.assertEqual(join(), 0)
            self.assertEqual(pp.read_bytes(), good)
            self._wait_file(session / "rejected-1")
            self.assertIn("protected", (session / "rejected-1").read_text(encoding="utf-8"))

    def test_session_symlinked_confirm_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            real = Path(tmp) / "real-confirm"
            real.write_text("1", encoding="utf-8")
            join = self._serve_bg(session, pp, idle_timeout=5.0, step_timeout=0.3)
            self._put_request(session, 1, self._table(40))
            self._wait_file(session / "applied-1")
            (session / "confirm-1").symlink_to(real)
            self._wait_file(session / "reverted-1")
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)

    def test_session_symlinked_finish_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            real = Path(tmp) / "real-finish"
            real.write_text("1", encoding="utf-8")
            (session / "finish").symlink_to(real)
            rc = apply_helper.serve_session(
                session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                idle_timeout=0.1, poll_interval=0.01,
            )
            self.assertEqual(rc, 2)

    def test_session_stale_confirm_does_not_approve_a_new_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            (session / "confirm-1").write_text("1", encoding="utf-8")
            self._put_request(session, 1, self._table(40))
            join = self._serve_bg(session, pp, idle_timeout=5.0, step_timeout=5.0)
            self._wait_file(session / "rejected-1")
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertFalse((session / "applied-1").exists())
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)

    def test_session_planted_status_symlink_is_not_followed(self) -> None:
        for status, payload_is_valid in (("applied-1", True), ("rejected-1", False)):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                session, pp, _cap = self._session_env(tmp)
                victim = Path(tmp) / "victim"
                victim.write_text("untouched", encoding="utf-8")
                (session / status).symlink_to(victim)
                self._put_request(
                    session, 1, self._table(40) if payload_is_valid else b"garbage"
                )
                rc = apply_helper.serve_session(
                    session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                    idle_timeout=0.2, step_timeout=0.1, poll_interval=0.01,
                )
                self.assertEqual(rc, 2)
                self.assertEqual(victim.read_text(encoding="utf-8"), "untouched")
                self.assertTrue((session / status).is_symlink())
                self.assertEqual(pp.read_bytes(), self.stock_bytes)

    def test_session_status_files_are_world_readable_under_strict_umask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            self._put_request(session, 1, b"garbage")
            previous = os.umask(0o077)
            try:
                rc = apply_helper.serve_session(
                    session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                    idle_timeout=0.05, poll_interval=0.01,
                )
            finally:
                os.umask(previous)
            self.assertEqual(rc, 2)
            mode = stat.S_IMODE(os.lstat(session / "rejected-1").st_mode)
            self.assertEqual(mode, 0o644)

    def test_session_exception_after_write_restores_last_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            first, second = self._table(40), self._table(30)
            real_status = apply_helper._write_session_status

            def failing_status(dir_fd: int, name: str, text: str) -> None:
                if name == "applied-2":
                    raise RuntimeError("status write failed")
                real_status(dir_fd, name, text)

            with mock.patch.object(
                apply_helper, "_write_session_status", side_effect=failing_status
            ):
                join = self._serve_bg(session, pp, cap, idle_timeout=5.0, step_timeout=5.0)
                self._put_request(session, 1, first)
                self._wait_file(session / "applied-1")
                (session / "confirm-1").write_text("1", encoding="utf-8")
                self._put_request(session, 2, second)
                with self.assertRaisesRegex(RuntimeError, "status write failed"):
                    join()
            self.assertEqual(pp.read_bytes(), first)
            self.assertEqual(cap.read_text(encoding="utf-8").strip(), "40000000")

    def test_session_failed_table_write_restores_last_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            bad = self._table(30)
            real_write = apply_helper._write_binary_single

            def partial_then_fail(path: Path, payload: bytes) -> None:
                if payload == bad:
                    path.write_bytes(payload[:100])
                    raise OSError("short sysfs write")
                real_write(path, payload)

            self._put_request(session, 1, bad)
            with mock.patch.object(
                apply_helper, "_write_binary_single", side_effect=partial_then_fail
            ):
                with self.assertRaisesRegex(OSError, "short sysfs write"):
                    apply_helper.serve_session(
                        session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                        idle_timeout=1.0, step_timeout=1.0, poll_interval=0.01,
                    )
            self.assertEqual(pp.read_bytes(), self.stock_bytes)

    def test_session_refuses_malformed_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            with mock.patch.object(apply_helper, "_write_binary_single") as write:
                with self.assertRaises(apply_helper.SessionRefused):
                    apply_helper.serve_session(
                        session, pp, self.stock_bytes, self.stock_bytes[:-1], os.getuid(),
                        idle_timeout=0.05, poll_interval=0.01,
                    )
            write.assert_not_called()

    def test_session_stop_signal_restores_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            first, second = self._table(40), self._table(30)
            self.addCleanup(setattr, apply_helper, "_session_stop_signum", None)
            join = self._serve_bg(session, pp, cap, idle_timeout=5.0, step_timeout=30.0)
            self._put_request(session, 1, first)
            self._wait_file(session / "applied-1")
            (session / "confirm-1").write_text("1", encoding="utf-8")
            self._put_request(session, 2, second)
            self._wait_file(session / "applied-2")
            apply_helper._session_stop_signum = signal.SIGTERM
            self.assertEqual(join(), 2)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(
                cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes)
            )

    def test_session_cancel_during_step_restores_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            join = self._serve_bg(session, pp, cap, idle_timeout=5.0, step_timeout=1.0)
            self._put_request(session, 1, self._table(40))
            self._wait_file(session / "applied-1")
            (session / "confirm-1").write_text("1", encoding="utf-8")
            self._put_request(session, 2, self._table(30))
            self._wait_file(session / "applied-2")
            (session / "cancel").write_text("1", encoding="utf-8")
            self._wait_file(session / "reverted-2")
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(
                cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes)
            )
            self.assertEqual(join(), 2)

    def test_session_cancel_while_idle_restores_original_promptly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            join = self._serve_bg(session, pp, cap, idle_timeout=8.0, step_timeout=5.0)
            self._put_request(session, 1, self._table(40))
            self._wait_file(session / "applied-1")
            (session / "confirm-1").write_text("1", encoding="utf-8")
            time.sleep(0.05)  # let the step close as confirmed
            started = time.monotonic()
            (session / "cancel").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 2)
            self.assertLess(time.monotonic() - started, 4.0)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(
                cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes)
            )

    def test_session_cancel_wins_over_finish_and_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            real_status = apply_helper._write_session_status

            def plant_all(dir_fd: int, name: str, text: str) -> None:
                real_status(dir_fd, name, text)
                if name == "applied-1":
                    for control in ("confirm-1", "finish", "cancel"):
                        (session / control).write_text("1", encoding="utf-8")

            self._put_request(session, 1, self._table(40))
            with mock.patch.object(
                apply_helper, "_write_session_status", side_effect=plant_all
            ):
                rc = apply_helper.serve_session(
                    session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                    idle_timeout=2.0, step_timeout=2.0,
                    power_cap_path=cap, poll_interval=0.01,
                )
            self.assertEqual(rc, 2)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(
                cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes)
            )

    def test_session_cancel_wins_over_finish_between_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            (session / "finish").write_text("1", encoding="utf-8")
            (session / "cancel").write_text("1", encoding="utf-8")
            rc = apply_helper.serve_session(
                session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                idle_timeout=2.0, poll_interval=0.01,
            )
            self.assertEqual(rc, 2)

    def _assert_stop_during_finish_revert_restores_original(self, trigger: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            self.addCleanup(setattr, apply_helper, "_session_stop_signum", None)
            first, second = self._table(40), self._table(30)
            real_status = apply_helper._write_session_status
            real_write = apply_helper._write_binary_single
            finish_sent = threading.Event()
            fired: list[str] = []

            def scripted_status(dir_fd: int, name: str, text: str) -> None:
                real_status(dir_fd, name, text)
                if name == "applied-1":
                    (session / "confirm-1").write_text("1", encoding="utf-8")
                elif name == "applied-2":
                    (session / "finish").write_text("1", encoding="utf-8")
                    finish_sent.set()

            def write_then_stop(path: Path, payload: bytes) -> None:
                real_write(path, payload)
                if finish_sent.is_set() and payload == first and not fired:
                    fired.append(trigger)
                    if trigger == "signal":
                        apply_helper._session_stop_signum = signal.SIGTERM
                    else:
                        (session / "cancel").write_text("1", encoding="utf-8")

            self._put_request(session, 1, first)
            self._put_request(session, 2, second)
            with (
                mock.patch.object(
                    apply_helper, "_write_session_status", side_effect=scripted_status
                ),
                mock.patch.object(
                    apply_helper, "_write_binary_single", side_effect=write_then_stop
                ),
            ):
                rc = apply_helper.serve_session(
                    session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                    idle_timeout=2.0, step_timeout=2.0,
                    power_cap_path=cap, poll_interval=0.01,
                )
            self.assertEqual(fired, [trigger])
            self.assertEqual(rc, 2)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(
                cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes)
            )
            self.assertEqual(
                (session / "reverted-2").read_text(encoding="utf-8").strip(), "stopped"
            )

    def test_session_cancel_during_finish_revert_restores_original(self) -> None:
        self._assert_stop_during_finish_revert_restores_original("cancel")

    def test_session_stop_signal_during_finish_revert_restores_original(self) -> None:
        self._assert_stop_during_finish_revert_restores_original("signal")

    def test_session_symlinked_cancel_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            real = Path(tmp) / "real-cancel"
            real.write_text("1", encoding="utf-8")
            (session / "cancel").symlink_to(real)
            (session / "finish").write_text("1", encoding="utf-8")
            rc = apply_helper.serve_session(
                session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                idle_timeout=2.0, poll_interval=0.01,
            )
            self.assertEqual(rc, 0)

    def test_session_pending_stop_or_cancel_never_writes_new_table(self) -> None:
        for trigger in ("signal", "cancel"):
            with self.subTest(trigger=trigger), tempfile.TemporaryDirectory() as tmp:
                session, pp, _cap = self._session_env(tmp)
                self.addCleanup(setattr, apply_helper, "_session_stop_signum", None)
                self._put_request(session, 1, self._table(40))
                real_validate = pptable.validate_binary_against_stock

                def validate_then_stop(stock: bytes, candidate: bytes) -> None:
                    real_validate(stock, candidate)
                    if trigger == "signal":
                        apply_helper._session_stop_signum = signal.SIGTERM
                    else:
                        (session / "cancel").write_text("1", encoding="utf-8")

                with (
                    mock.patch.object(
                        apply_helper.pptable,
                        "validate_binary_against_stock",
                        side_effect=validate_then_stop,
                    ),
                    mock.patch.object(apply_helper, "_write_binary_single") as write,
                ):
                    rc = apply_helper.serve_session(
                        session, pp, self.stock_bytes, self.stock_bytes, os.getuid(),
                        idle_timeout=0.3, step_timeout=0.3, poll_interval=0.01,
                    )
                apply_helper._session_stop_signum = None
                self.assertEqual(rc, 2)
                write.assert_not_called()
                self.assertFalse((session / "applied-1").exists())

    def test_session_exception_with_pending_stop_restores_original(self) -> None:
        for trigger in ("signal", "cancel"):
            with self.subTest(trigger=trigger), tempfile.TemporaryDirectory() as tmp:
                session, pp, cap = self._session_env(tmp)
                self.addCleanup(setattr, apply_helper, "_session_stop_signum", None)
                first, second = self._table(40), self._table(30)
                real_status = apply_helper._write_session_status

                def failing_status(dir_fd: int, name: str, text: str) -> None:
                    if name == "applied-2":
                        if trigger == "signal":
                            apply_helper._session_stop_signum = signal.SIGTERM
                        else:
                            (session / "cancel").write_text("1", encoding="utf-8")
                        raise OSError(28, "No space left")
                    real_status(dir_fd, name, text)

                with mock.patch.object(
                    apply_helper, "_write_session_status", side_effect=failing_status
                ):
                    join = self._serve_bg(session, pp, cap, idle_timeout=5.0, step_timeout=5.0)
                    self._put_request(session, 1, first)
                    self._wait_file(session / "applied-1")
                    (session / "confirm-1").write_text("1", encoding="utf-8")
                    self._put_request(session, 2, second)
                    with self.assertRaisesRegex(OSError, "No space left"):
                        join()
                apply_helper._session_stop_signum = None
                self.assertEqual(pp.read_bytes(), self.stock_bytes)
                self.assertEqual(
                    cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes)
                )

    def _override_table(self, watts: int = 40) -> bytes:
        cfg = dataclasses.replace(
            pptable.PRESETS["balanced"].config,
            power_limit_w=watts,
            override_avfs_gb=True,
            avfs_gb_a=0.095238,
            avfs_gb_b=-0.039048,
            avfs_gb_c=0.758,
        )
        return pptable.apply_config_to_bytes(self.stock_bytes, cfg)

    def test_session_rejects_override_avfs_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            override = self._override_table()
            pptable.validate_binary_against_stock(self.stock_bytes, override)
            self._put_request(session, 1, override)
            with mock.patch.object(apply_helper, "_write_binary_single") as write:
                join = self._serve_bg(session, pp, idle_timeout=5.0, step_timeout=0.2)
                self._wait_file(session / "rejected-1")
                (session / "finish").write_text("1", encoding="utf-8")
                self.assertEqual(join(), 0)
            write.assert_not_called()
            self.assertFalse((session / "applied-1").exists())
            self.assertIn("OverrideAvfsGb", (session / "rejected-1").read_text(encoding="utf-8"))

    def test_session_restores_original_that_has_override_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            original = self._override_table(45)
            pp.write_bytes(original)
            join = self._serve_bg(
                session, pp, original=original, idle_timeout=0.3, step_timeout=5.0
            )
            self._put_request(session, 1, self._table(40))
            self._wait_file(session / "applied-1")
            self.assertEqual(pp.read_bytes(), self._table(40))
            (session / "confirm-1").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 2)
            self.assertEqual(pp.read_bytes(), original)

    def _fake_gpu(self, tmp: str) -> tuple[Path, Path, Path, Path, Path]:
        d = Path(tmp)
        # Never let a CLI test reach the real lock path under /run.
        lock_patch = mock.patch.object(
            apply_helper, "SESSION_LOCK_PATH", d / "session.lock"
        )
        lock_patch.start()
        self.addCleanup(lock_patch.stop)
        gpu = d / "gpu"
        hwmon = gpu / "hwmon" / "hwmon0"
        hwmon.mkdir(parents=True)
        (hwmon / "name").write_text("amdgpu\n", encoding="utf-8")
        cap = hwmon / "power1_cap"
        cap.write_text(self._cap_text(self.stock_bytes) + "\n", encoding="utf-8")
        pp = gpu / "pp_table"
        pp.write_bytes(self.stock_bytes)
        stock = d / "stock.bin"
        stock.write_bytes(self.stock_bytes)
        session = d / "session"
        session.mkdir(mode=0o700)
        return gpu, pp, cap, stock, session

    def test_session_cli_requires_stock_and_invoking_uid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gpu, pp, _cap, stock, session = self._fake_gpu(tmp)
            clean = {k: v for k, v in os.environ.items() if k not in ("PKEXEC_UID", "SUDO_UID")}
            with (
                mock.patch.object(apply_helper, "SYSFS_GPU_DIR", gpu),
                mock.patch.object(apply_helper, "SYSFS_PP_TABLE", pp),
                mock.patch.object(apply_helper, "serve_session") as serve,
                mock.patch("sys.stderr"),
            ):
                with mock.patch.dict(os.environ, clean, clear=True):
                    self.assertEqual(
                        apply_helper.main(["--session-dir", str(session)]), 1
                    )
                    self.assertEqual(
                        apply_helper.main(
                            ["--session-dir", str(session), "--stock-bin", str(stock)]
                        ),
                        1,
                    )
                for bad_uid in ("", "abc", "-1", "1_000", " 1000"):
                    env = dict(clean, PKEXEC_UID=bad_uid, SUDO_UID=str(os.getuid()))
                    with self.subTest(bad_uid=bad_uid), mock.patch.dict(os.environ, env, clear=True):
                        self.assertEqual(
                            apply_helper.main(
                                ["--session-dir", str(session), "--stock-bin", str(stock)]
                            ),
                            1,
                        )
                env = dict(clean, PKEXEC_UID=str(os.getuid()))
                with mock.patch.dict(os.environ, env, clear=True):
                    self.assertEqual(
                        apply_helper.main(
                            [
                                "--session-dir", str(session),
                                "--stock-bin", str(stock),
                                "--persist-boot",
                            ]
                        ),
                        1,
                    )
                serve.assert_not_called()

    def test_session_cli_refuses_non_regular_stock_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gpu, pp, _cap, _stock, session = self._fake_gpu(tmp)
            fifo = Path(tmp) / "stock-fifo"
            os.mkfifo(fifo)
            env = dict(os.environ, PKEXEC_UID=str(os.getuid()))
            with (
                mock.patch.object(apply_helper, "SYSFS_GPU_DIR", gpu),
                mock.patch.object(apply_helper, "SYSFS_PP_TABLE", pp),
                mock.patch.object(apply_helper, "serve_session") as serve,
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stderr"),
            ):
                rc = apply_helper.main(["--session-dir", str(session), "--stock-bin", str(fifo)])
            self.assertEqual(rc, 1)
            serve.assert_not_called()

    def test_session_cli_refuses_second_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gpu, pp, _cap, stock, session = self._fake_gpu(tmp)
            lock = Path(tmp) / "session.lock"
            holder = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
            self.addCleanup(os.close, holder)
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            env = dict(os.environ, PKEXEC_UID=str(os.getuid()))
            with (
                mock.patch.object(apply_helper, "SYSFS_GPU_DIR", gpu),
                mock.patch.object(apply_helper, "SYSFS_PP_TABLE", pp),
                mock.patch.object(apply_helper, "serve_session") as serve,
                mock.patch.object(apply_helper, "_read_pp_table_with_retry") as read_live,
                mock.patch.object(apply_helper, "_hold_gpu_awake") as hold,
                mock.patch.object(apply_helper, "_write_binary_single") as write,
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stderr"),
            ):
                rc = apply_helper.main(["--session-dir", str(session), "--stock-bin", str(stock)])
            self.assertNotEqual(rc, 0)
            serve.assert_not_called()
            read_live.assert_not_called()
            hold.assert_not_called()
            write.assert_not_called()

    def test_session_cli_holds_lock_from_before_original_read_to_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gpu, pp, _cap, stock, session = self._fake_gpu(tmp)
            lock = Path(tmp) / "session.lock"
            real_read = apply_helper._read_pp_table_with_retry
            checks: list[str] = []

            def assert_locked(label: str) -> None:
                with self.assertRaises(apply_helper.SessionRefused):
                    apply_helper._acquire_session_lock(lock)
                checks.append(label)

            def read_live(path: Path) -> bytes:
                assert_locked("read")
                return real_read(path)

            def serve(*_args, **_kwargs) -> int:
                assert_locked("serve")
                return 0

            env = dict(os.environ, PKEXEC_UID=str(os.getuid()))
            with (
                mock.patch.object(apply_helper, "SYSFS_GPU_DIR", gpu),
                mock.patch.object(apply_helper, "SYSFS_PP_TABLE", pp),
                mock.patch.object(apply_helper, "serve_session", side_effect=serve),
                mock.patch.object(
                    apply_helper, "_read_pp_table_with_retry", side_effect=read_live
                ),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                rc = apply_helper.main(["--session-dir", str(session), "--stock-bin", str(stock)])
            self.assertEqual(rc, 0)
            self.assertEqual(checks, ["read", "serve"])
            os.close(apply_helper._acquire_session_lock(lock))  # released on exit

    def test_session_lock_refuses_unsafe_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            victim = d / "victim"
            victim.write_text("untouched", encoding="utf-8")
            link = d / "lock-link"
            link.symlink_to(victim)
            loose = d / "lock-loose"
            loose.write_text("", encoding="utf-8")
            os.chmod(loose, 0o666)
            fifo = d / "lock-fifo"
            os.mkfifo(fifo)
            for path in (link, loose, fifo, d):
                with self.subTest(path=path.name):
                    with self.assertRaises(apply_helper.SessionRefused):
                        apply_helper._acquire_session_lock(path)
            self.assertEqual(victim.read_text(encoding="utf-8"), "untouched")

    def test_session_cli_sigterm_restores_original(self) -> None:
        self._assert_cli_signal_restores_original(signal.SIGTERM)

    def test_session_cli_sighup_restores_original(self) -> None:
        self._assert_cli_signal_restores_original(signal.SIGHUP)

    def test_session_cli_sigint_restores_original(self) -> None:
        self._assert_cli_signal_restores_original(signal.SIGINT)

    def _assert_cli_signal_restores_original(self, signum: signal.Signals) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gpu, pp, cap, stock, session = self._fake_gpu(tmp)
            table = self._table(40)
            before_term = signal.getsignal(signal.SIGTERM)
            before_hup = signal.getsignal(signal.SIGHUP)
            before_int = signal.getsignal(signal.SIGINT)
            seen: dict[str, object] = {}

            def controller() -> None:
                self._put_request(session, 1, table)
                self._wait_file(session / "applied-1")
                seen["applied"] = pp.read_bytes()
                seen["cap"] = cap.read_text(encoding="utf-8").strip()
                (session / "confirm-1").write_text("1", encoding="utf-8")
                self._put_request(session, 2, self._table(30))
                self._wait_file(session / "applied-2")
                os.kill(os.getpid(), signum)

            thread = threading.Thread(target=controller, daemon=True)
            env = dict(os.environ, PKEXEC_UID=str(os.getuid()))
            env.pop("SUDO_UID", None)
            with (
                mock.patch.object(apply_helper, "SYSFS_GPU_DIR", gpu),
                mock.patch.object(apply_helper, "SYSFS_PP_TABLE", pp),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                thread.start()
                try:
                    rc = apply_helper.main(
                        [
                            "--session-dir", str(session),
                            "--stock-bin", str(stock),
                            "--sync-power-cap",
                        ]
                    )
                except KeyboardInterrupt:
                    self.fail("SIGINT escaped the session stop handler")
            thread.join(timeout=5.0)
            self.assertEqual(rc, 2)
            self.assertEqual(seen["applied"], table)
            self.assertEqual(seen["cap"], "40000000")
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(
                cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes)
            )
            self.assertEqual(signal.getsignal(signal.SIGTERM), before_term)
            self.assertEqual(signal.getsignal(signal.SIGHUP), before_hup)
            self.assertEqual(signal.getsignal(signal.SIGINT), before_int)

    def test_single_apply_cli_refuses_while_session_lock_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gpu, pp, _cap, stock, _session = self._fake_gpu(tmp)
            new_bin = Path(tmp) / "new.bin"
            new_bin.write_bytes(self.new_bytes)
            lock = Path(tmp) / "session.lock"
            holder = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
            self.addCleanup(os.close, holder)
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (
                mock.patch.object(apply_helper, "SYSFS_GPU_DIR", gpu),
                mock.patch.object(apply_helper, "SYSFS_PP_TABLE", pp),
                mock.patch.object(apply_helper, "_hold_gpu_awake") as hold,
                mock.patch("sys.stderr"),
            ):
                rc = apply_helper.main(["--stock-bin", str(stock), "--new-bin", str(new_bin)])
            self.assertEqual(rc, 1)
            hold.assert_not_called()
            self.assertEqual(pp.read_bytes(), self.stock_bytes)

    def test_session_cli_validates_dir_before_waking_gpu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gpu, pp, _cap, stock, _session = self._fake_gpu(tmp)
            missing_dir = Path(tmp) / "does-not-exist"
            env = dict(os.environ, PKEXEC_UID=str(os.getuid()))
            with (
                mock.patch.object(apply_helper, "SYSFS_GPU_DIR", gpu),
                mock.patch.object(apply_helper, "SYSFS_PP_TABLE", pp),
                mock.patch.object(apply_helper, "_hold_gpu_awake") as hold,
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch("sys.stderr"),
            ):
                rc = apply_helper.main(["--session-dir", str(missing_dir), "--stock-bin", str(stock)])
            self.assertEqual(rc, 1)
            hold.assert_not_called()

    def test_session_silent_controller_death_unconfirmed_reverts_to_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            t1 = self._table(40)
            t2 = self._table(35)
            join = self._serve_bg(session, pp, cap=cap, idle_timeout=0.35, step_timeout=0.25)

            self._put_request(session, 1, t1)
            self._wait_file(session / "applied-1")
            (session / "confirm-1").write_text("1", encoding="utf-8")

            self._put_request(session, 2, t2)
            self._wait_file(session / "applied-2")
            # Controller dies silently without writing confirm-2 or abort-2
            self._wait_file(session / "reverted-2")
            self.assertEqual(pp.read_bytes(), t1)

            rc = join()
            self.assertEqual(rc, 2)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(cap.read_text(encoding="utf-8").strip(), self._cap_text(self.stock_bytes))

    def test_session_reverted_status_notes_power_cap_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            bad_cap = Path(tmp) / "cap_dir"
            bad_cap.mkdir()
            t1 = self._table(40)
            join = self._serve_bg(session, pp, cap=bad_cap, idle_timeout=2.0, step_timeout=2.0)

            self._put_request(session, 1, t1)
            self._wait_file(session / "applied-1")
            (session / "abort-1").write_text("1", encoding="utf-8")
            self._wait_file(session / "reverted-1")
            status = (session / "reverted-1").read_text(encoding="utf-8").strip()
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)
            self.assertIn("power1_cap_failed", status)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)

    def test_session_cancel_latches_even_if_file_removed_before_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            t1 = self._table(40)
            t2 = self._table(35)
            with mock.patch.object(
                apply_helper, "_await_step_verdict", wraps=apply_helper._await_step_verdict
            ) as await_wrap:
                def latched_then_crash(dir_fd, n, owner_uid, step_to, poll_int, stop_latch):
                    if n == 2:
                        (session / "cancel").write_text("1", encoding="utf-8")
                        self.assertTrue(stop_latch.check())
                        (session / "cancel").unlink()
                        raise RuntimeError("boom after cancel")
                    return apply_helper._await_step_verdict(
                        dir_fd, n, owner_uid, step_to, poll_int, stop_latch
                    )

                await_wrap.side_effect = latched_then_crash
                join_err: list[BaseException] = []

                def run() -> None:
                    try:
                        apply_helper.serve_session(
                            session,
                            pp,
                            self.stock_bytes,
                            self.stock_bytes,
                            os.getuid(),
                            idle_timeout=5.0,
                            step_timeout=5.0,
                            power_cap_path=cap,
                            poll_interval=0.01,
                        )
                    except BaseException as exc:  # noqa: BLE001
                        join_err.append(exc)

                th = threading.Thread(target=run, daemon=True)
                th.start()
                self._put_request(session, 1, t1)
                self._wait_file(session / "applied-1")
                (session / "confirm-1").write_text("1", encoding="utf-8")
                self._put_request(session, 2, t2)
                th.join(timeout=5.0)
                self.assertEqual(len(join_err), 1)
                self.assertEqual(pp.read_bytes(), self.stock_bytes)

    def test_session_rejects_confirm_created_right_before_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            t1 = self._table(40)
            orig_validate = pptable.validate_binary_against_stock

            def inject_confirm(stock: bytes, cand: bytes) -> None:
                orig_validate(stock, cand)
                (session / "confirm-1").write_text("1", encoding="utf-8")

            join = self._serve_bg(session, pp, cap=cap, idle_timeout=5.0, step_timeout=5.0)
            with mock.patch.object(pptable, "validate_binary_against_stock", side_effect=inject_confirm):
                self._put_request(session, 1, t1)
                self._wait_file(session / "rejected-1")
            (session / "finish").write_text("1", encoding="utf-8")
            self.assertEqual(join(), 0)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)

    def test_session_keepalive_extends_idle_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, cap = self._session_env(tmp)
            t1 = self._table(40)
            join = self._serve_bg(session, pp, cap=cap, idle_timeout=0.25, step_timeout=2.0)

            self._put_request(session, 1, t1)
            self._wait_file(session / "applied-1")
            (session / "confirm-1").write_text("1", encoding="utf-8")

            # Ping keepalive past the initial 0.25s idle timeout so T1 stays active.
            for idx in range(4):
                time.sleep(0.1)
                (session / "keepalive").unlink(missing_ok=True)
                (session / "keepalive").write_text(f"{idx}\n", encoding="utf-8")
            self.assertEqual(pp.read_bytes(), t1)

            # A symlinked keepalive must not extend the timeout once real pings stop.
            (session / "keepalive").unlink(missing_ok=True)
            decoy = Path(tmp) / "decoy"
            decoy.write_text("1\n", encoding="utf-8")
            (session / "keepalive").symlink_to(decoy)

            self.assertEqual(join(), 2)
            self.assertEqual(pp.read_bytes(), self.stock_bytes)

    # --- review fixes: no GPU power-profile-mode writes ---

    def test_single_apply_and_revert_never_touch_power_profile_mode(self) -> None:
        gaming = pptable.apply_config_to_bytes(self.stock_bytes, pptable.PRESETS["gaming"].config)
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pp = d / "pp_table"
            pp.write_bytes(self.stock_bytes)
            dpm = d / "power_dpm_force_performance_level"
            mode = d / "pp_power_profile_mode"
            dpm.write_text("auto\n", encoding="utf-8")
            mode.write_text("0\n", encoding="utf-8")
            rc = apply_helper.apply_and_maybe_revert(
                target_pp_path=pp,
                stock_bytes=self.stock_bytes,
                new_bytes=gaming,
                prev_bytes=self.stock_bytes,
                confirm_timeout=0.1,
                confirm_file=d / "missing_confirm",
                poll_interval=0.02,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(dpm.read_text(encoding="utf-8"), "auto\n")
            self.assertEqual(mode.read_text(encoding="utf-8"), "0\n")
        self.assertFalse(hasattr(apply_helper, "desired_power_profile_mode"))
        self.assertFalse(hasattr(apply_helper, "apply_gpu_power_profile_mode"))

    def test_boot_persistence_has_no_power_profile_mode(self) -> None:
        gaming = pptable.apply_config_to_bytes(self.stock_bytes, pptable.PRESETS["gaming"].config)
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            meta_p = d / "uv.meta.json"
            apply_p = d / "apply-script"
            apply_helper.install_boot_persistence(
                stock_bytes=self.stock_bytes,
                new_bytes=gaming,
                bin_path=d / "uv.bin",
                stock_path=d / "stock.bin",
                meta_path=meta_p,
                apply_bin_path=apply_p,
                unit_path=d / "uv.service",
                run_systemctl=False,
            )
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            self.assertNotIn("power_profile_mode", meta)
            script = apply_p.read_text(encoding="utf-8")
        for needle in ("pp_power_profile_mode", "power_dpm_force_performance_level", "d3cold-guard"):
            self.assertNotIn(needle, script)
            self.assertNotIn(needle, apply_helper._BOOT_APPLY_SCRIPT)
        compile(apply_helper._BOOT_APPLY_SCRIPT, "boot-apply", "exec")

    # --- review fixes: override marker, stop during exception recovery ---

    def test_single_apply_of_override_table_writes_root_marker(self) -> None:
        override = self._override_table()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pp = d / "pp_table"
            pp.write_bytes(self.stock_bytes)
            marker = d / "override-applied"
            with mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker):
                self.assertFalse(apply_helper.override_marker_present())
                rc = apply_helper.apply_and_maybe_revert(
                    target_pp_path=pp,
                    stock_bytes=self.stock_bytes,
                    new_bytes=override,
                    prev_bytes=self.stock_bytes,
                )
                self.assertEqual(rc, 0)
                self.assertTrue(apply_helper.override_marker_present())
            st = os.lstat(marker)
            self.assertTrue(stat.S_ISREG(st.st_mode))
            self.assertEqual(stat.S_IMODE(st.st_mode), 0o644)
            self.assertEqual(st.st_uid, os.geteuid())
            self.assertEqual(pp.read_bytes(), override)

    def test_single_apply_without_override_writes_no_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pp = d / "pp_table"
            pp.write_bytes(self.stock_bytes)
            marker = d / "override-applied"
            with mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker):
                rc = apply_helper.apply_and_maybe_revert(
                    target_pp_path=pp,
                    stock_bytes=self.stock_bytes,
                    new_bytes=self.new_bytes,
                    prev_bytes=self.stock_bytes,
                )
                self.assertEqual(rc, 0)
                self.assertFalse(apply_helper.override_marker_present())
            self.assertFalse(os.path.lexists(marker))

    def test_override_apply_refused_when_marker_is_a_symlink(self) -> None:
        override = self._override_table()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pp = d / "pp_table"
            pp.write_bytes(self.stock_bytes)
            decoy = d / "decoy"
            decoy.write_text("keep\n", encoding="utf-8")
            marker = d / "override-applied"
            marker.symlink_to(decoy)
            with mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker):
                # A symlink still counts as "an override may have been applied".
                self.assertTrue(apply_helper.override_marker_present())
                with self.assertRaises(OSError):
                    apply_helper.apply_and_maybe_revert(
                        target_pp_path=pp,
                        stock_bytes=self.stock_bytes,
                        new_bytes=override,
                        prev_bytes=self.stock_bytes,
                    )
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(decoy.read_text(encoding="utf-8"), "keep\n")

    def test_boot_persistence_refuses_override_table(self) -> None:
        override = self._override_table()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            paths = dict(
                bin_path=d / "uv.bin",
                stock_path=d / "stock.bin",
                meta_path=d / "uv.meta.json",
                apply_bin_path=d / "apply-script",
                unit_path=d / "uv.service",
            )
            with self.assertRaises(ValueError) as ctx:
                apply_helper.install_boot_persistence(
                    stock_bytes=self.stock_bytes,
                    new_bytes=override,
                    run_systemctl=False,
                    **paths,
                )
            self.assertIn("OverrideAvfsGb", str(ctx.exception))
            self.assertIn("boot", str(ctx.exception))
            for p in paths.values():
                self.assertFalse(p.exists(), p)

    def test_main_persist_boot_refuses_override_before_applying(self) -> None:
        override = self._override_table()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            gpu_dir = d / "gpu"
            gpu_dir.mkdir()
            pp = gpu_dir / "pp_table"
            pp.write_bytes(self.stock_bytes)
            stock_bin = d / "stock.bin"
            stock_bin.write_bytes(self.stock_bytes)
            new_bin = d / "new.bin"
            new_bin.write_bytes(override)
            marker = d / "override-applied"
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(apply_helper, "SYSFS_GPU_DIR", gpu_dir),
                mock.patch.object(apply_helper, "SYSFS_PP_TABLE", pp),
                mock.patch.object(apply_helper, "SESSION_LOCK_PATH", d / "session.lock"),
                mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker),
                mock.patch.object(apply_helper, "install_boot_persistence") as install,
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                rc = apply_helper.main(
                    ["--stock-bin", str(stock_bin), "--new-bin", str(new_bin), "--persist-boot"]
                )
            self.assertEqual(rc, 1)
            self.assertIn("Error:", err.getvalue())
            self.assertIn("OverrideAvfsGb", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())
            self.assertNotIn("APPLIED", out.getvalue())
            install.assert_not_called()
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertFalse(os.path.lexists(marker))

    def test_main_reports_unwritable_override_marker_without_traceback(self) -> None:
        override = self._override_table()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            gpu_dir = d / "gpu"
            gpu_dir.mkdir()
            pp = gpu_dir / "pp_table"
            pp.write_bytes(self.stock_bytes)
            stock_bin = d / "stock.bin"
            stock_bin.write_bytes(self.stock_bytes)
            new_bin = d / "new.bin"
            new_bin.write_bytes(override)
            decoy = d / "decoy"
            decoy.write_text("keep\n", encoding="utf-8")
            marker = d / "override-applied"
            marker.symlink_to(decoy)
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(apply_helper, "SYSFS_GPU_DIR", gpu_dir),
                mock.patch.object(apply_helper, "SYSFS_PP_TABLE", pp),
                mock.patch.object(apply_helper, "SESSION_LOCK_PATH", d / "session.lock"),
                mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                rc = apply_helper.main(
                    ["--stock-bin", str(stock_bin), "--new-bin", str(new_bin)]
                )
            self.assertEqual(rc, 1)
            self.assertIn("Error:", err.getvalue())
            self.assertIn("override marker", err.getvalue())
            self.assertNotIn("Traceback", err.getvalue())
            self.assertNotIn("APPLIED", out.getvalue())
            self.assertEqual(pp.read_bytes(), self.stock_bytes)
            self.assertEqual(decoy.read_text(encoding="utf-8"), "keep\n")

    def test_session_stop_during_exception_recovery_restores_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session, pp, _cap = self._session_env(tmp)
            original = self._table(45)
            confirmed = self._table(40)
            candidate = self._table(35)
            pp.write_bytes(original)

            def crash_after_confirm(dir_fd, table, *_args, **_kwargs):
                table.apply(confirmed)
                table.confirmed = confirmed
                table.apply(candidate)
                raise RuntimeError("helper fault")

            real_restore = apply_helper._SessionTable.restore
            restores: list[bytes] = []

            def restore_then_cancel(table_self, payload: bytes) -> bool:
                ok = real_restore(table_self, payload)
                restores.append(payload)
                # The controller's cancel lands while recovery is writing.
                (session / "cancel").write_text("1", encoding="utf-8")
                return ok

            with (
                mock.patch.object(apply_helper, "_run_session", side_effect=crash_after_confirm),
                mock.patch.object(apply_helper._SessionTable, "restore", restore_then_cancel),
            ):
                with self.assertRaises(RuntimeError):
                    apply_helper.serve_session(
                        session,
                        pp,
                        self.stock_bytes,
                        original,
                        os.getuid(),
                        poll_interval=0.01,
                    )
            self.assertEqual(restores[0], confirmed)
            self.assertEqual(pp.read_bytes(), original)


class TestSensorsReadOnly(unittest.TestCase):
    def test_read_telemetry_suspended_never_reads_pp_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pci_dir = Path(tmp) / "0000:03:00.0"
            (pci_dir / "power").mkdir(parents=True)
            (pci_dir / "drm" / "card2").mkdir(parents=True)
            (pci_dir / "vendor").write_text("0x1002\n", encoding="utf-8")
            (pci_dir / "device").write_text("0x7340\n", encoding="utf-8")
            (pci_dir / "power" / "runtime_status").write_text("suspended\n", encoding="utf-8")
            (pci_dir / "pp_table").write_bytes(b"NOT_A_VALID_PP_TABLE")

            self.assertIsNone(sensors.read_live_pp_table_bytes(pci_dir))
            tel = sensors.read_telemetry(pci_dir=pci_dir)
            self.assertIsNone(tel.error)
            self.assertTrue(tel.is_sleeping)
            self.assertEqual(tel.runtime_status, "suspended")
            self.assertEqual(tel.drm_card, "card2")
            self.assertIsNone(tel.live_pp_bytes)
            self.assertIsNone(tel.vddgfx_mv)

    def test_live_gpu_telemetry_read(self) -> None:
        rnode_check = sensors.find_drm_render_node()
        if dgpu_lock.is_locked() or rnode_check is None or not os.access(rnode_check, os.R_OK | os.W_OK):
            self.skipTest("dGPU render node locked (Quiet/Battery) or inaccessible")
        stock_bytes = pptable.load_stock_bytes()
        stock_sha = pptable.sha256_hex(stock_bytes)
        tel = sensors.read_telemetry(stock_sha256=stock_sha)
        self.assertIsNone(tel.error)
        self.assertEqual(tel.pci_addr, "0000:03:00.0")

        if tel.is_sleeping:
            self.assertEqual(tel.runtime_status, "suspended")
            self.assertIsNone(tel.live_pp_bytes)
            with sensors.open_gpu_wake_handle() as rnode:
                self.assertIsNotNone(rnode)
                tel = sensors.read_telemetry(stock_sha256=stock_sha)

        self.assertFalse(tel.is_sleeping)
        self.assertIsNotNone(tel.live_pp_bytes)
        assert tel.live_pp_bytes is not None
        self.assertEqual(tel.is_stock, tel.live_pp_bytes == stock_bytes)
        pptable.validate_binary_against_stock(stock_bytes, tel.live_pp_bytes)
        self.assertIsNotNone(tel.gpu_busy_percent)
        self.assertIsNotNone(tel.vram_total_mb)
        self.assertIsNotNone(tel.power_profile_mode)


class TestGuiHelpers(unittest.TestCase):
    def test_gui_benchmark_start_refuses_while_override_marker_exists(self) -> None:
        import types  # noqa: PLC0415

        toasts: list[str] = []

        def must_not_build() -> None:
            raise AssertionError("benchmark started")

        fake = types.SimpleNamespace(
            _stress_runner=None,
            _stress_sw_bench=types.SimpleNamespace(get_active=lambda: True),
            _show_toast=toasts.append,
            _build_current_stress_cfg=must_not_build,
            _refuse_during_autotune=lambda _what: False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "override-applied"
            marker.write_text("1\n", encoding="utf-8")
            with mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker):
                gui.MainWindow._on_stress_start_clicked(fake, None)
        self.assertEqual(len(toasts), 1)
        self.assertIn("full reboot", toasts[0])

    def test_power_gated_samples_are_not_real_readings(self) -> None:
        self.assertTrue(gui.gfx_is_power_gated(6.0, 1))
        self.assertTrue(gui.gfx_is_power_gated(112.0, 300))
        self.assertTrue(gui.gfx_is_power_gated(687.0, 124))
        self.assertFalse(gui.gfx_is_power_gated(700.0, 500))
        self.assertFalse(gui.gfx_is_power_gated(781.0, 1224))
        self.assertFalse(gui.gfx_is_power_gated(None, None))

    def test_vf_curve_draw_with_trail_and_live_diff(self) -> None:
        from radeon5300m_uv import vf_probe  # noqa: PLC0415

        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 640, 240)
        cr = cairo.Context(surf)

        class DummyWidget:
            _stock_cfg = pptable.PRESETS["stock"].config
            _live_cfg = pptable.PRESETS["balanced"].config
            _edit_cfg = pptable.PRESETS["quiet"].config
            _live_mhz = 980
            _live_mv = 775.0
            _trail = [(450, 700.0), (750, 740.0), (980, 775.0)]
            _measured_bins = [
                vf_probe.VfBin(1000, 10, 784, 790, 795),
                vf_probe.VfBin(1100, 12, 787, 795, 800),
                vf_probe.VfBin(1200, 15, 800, 810, 812),
            ]

        gui.VfCurveWidget._on_draw(DummyWidget(), None, cr, 640, 240)  # type: ignore[arg-type]

    def test_compare_summary_formatting(self) -> None:
        from radeon5300m_uv import benchmark, gui_tuning  # noqa: PLC0415

        def mk(**kw: object) -> benchmark.BenchResult:
            base: dict[str, object] = dict(
                preset="Balanced / Balanced",
                mode="combined",
                gpu_fps=60.0,
                fps_1pct_low=48.0,
                cpu_ops_s=10.0,
                score=24.5,
                gpu_fps_per_w=1.5,
                score_per_total_w=0.4,
                sustained_ratio=0.98,
                avg_gpu_mhz=1210.0,
                avg_cpu_mhz=2700.0,
                avg_gpu_mv=760.0,
                peak_gpu_hot_c=82.0,
                peak_cpu_c=88.0,
                avg_fan_rpm=4800.0,
                cpu_800mhz_pct=0.0,
                plimit_pct=5.0,
                over_budget_pct=0.0,
                start_zone_limit_w=55.0,
                errors=0,
            )
            base.update(kw)
            return benchmark.BenchResult(**base)  # type: ignore[arg-type]

        head, detail, kind = gui_tuning.format_comparison_summary(
            mk(preset="Balanced", score=24.0),
            mk(preset="Gaming", score=28.0),
        )
        self.assertEqual(kind, "winner")
        self.assertIn("Gaming", head)
        self.assertIn("plimit", detail)

        head_nc, detail_nc, kind_nc = gui_tuning.format_comparison_summary(
            mk(start_zone_limit_w=60.0),
            mk(score=40.0, start_zone_limit_w=42.0),
        )
        self.assertEqual(kind_nc, "noncomparable")
        self.assertIn("Not Comparable", head_nc)
        self.assertIn("PZ0E", detail_nc)

    def test_benchmark_history_entries_skips_legacy_records(self) -> None:
        from radeon5300m_uv import gui_tuning  # noqa: PLC0415

        history = [
            {"timestamp": "12:00:00", "mode": "shader", "preset": "Legacy", "state": "PASS"},
            {
                "timestamp": "12:05:00",
                "mode": "combined",
                "preset": "Balanced",
                "perf": {
                    "preset": "Balanced",
                    "mode": "combined",
                    "gpu_fps": 60.0,
                    "fps_1pct_low": 50.0,
                    "cpu_ops_s": 10.0,
                    "score": 24.5,
                    "gpu_fps_per_w": 1.5,
                    "score_per_total_w": 0.4,
                    "sustained_ratio": 1.0,
                    "avg_gpu_mhz": 1200.0,
                    "avg_cpu_mhz": 2600.0,
                    "avg_gpu_mv": 760.0,
                    "peak_gpu_hot_c": 80.0,
                    "peak_cpu_c": 85.0,
                    "avg_fan_rpm": 4500.0,
                    "cpu_800mhz_pct": 0.0,
                    "plimit_pct": 2.0,
                    "over_budget_pct": 0.0,
                    "start_zone_limit_w": 55.0,
                    "errors": 0,
                },
            },
        ]
        parsed = gui_tuning.benchmark_history_entries(history)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][1].preset, "Balanced")

    def test_all_preset_titles_are_ascii_english(self) -> None:
        from radeon5300m_uv import cpu_control, system_control  # noqa: PLC0415

        all_titles: list[str] = []
        all_titles.extend(p.title for p in pptable.PRESETS.values())
        all_titles.extend(title for title, _desc, _cfg in cpu_control.CPU_PRESETS.values())
        all_titles.extend(title for title, _desc, _cfg in system_control.FAN_PRESETS.values())
        all_titles.extend(title for title, _desc, _g, _c, _f in gui._MASTER_MODES.values())
        for title in all_titles:
            self.assertTrue(title.replace("°", "").isascii(), title)

    def _dummy_window(self, tray: bool, autotune_running: bool, aborted: list[bool], hidden: list[bool]):
        class DummyApp(gui.UndervoltApp):
            def __init__(self) -> None:  # no GApplication registration needed
                pass

            def tray_running(self) -> bool:
                return tray

        app = DummyApp.__new__(DummyApp)

        class DummyWin:
            _stress_runner = None
            _telemetry_timer_id = None
            _apply_timer_id = None
            _apply_proc = None
            _master_state_timer_id = None
            _helper_tasks: dict[str, object] = {}
            _vkcube_proc = None
            _autotune_state = {"running": autotune_running, "vf_running": False}
            _busy_for_background = gui.MainWindow._busy_for_background
            shutdown_cleanup = gui.MainWindow.shutdown_cleanup

            @staticmethod
            def get_application():
                return app

            @staticmethod
            def _abort_autotune_on_close() -> None:
                aborted.append(True)

            def hide_to_tray(self) -> None:
                hidden.append(True)

        return DummyWin()

    def test_window_close_aborts_active_autotune(self) -> None:
        for tray in (False, True):
            aborted: list[bool] = []
            hidden: list[bool] = []
            win = self._dummy_window(tray=tray, autotune_running=True, aborted=aborted, hidden=hidden)
            self.assertFalse(gui.MainWindow._on_close_request(win, None))  # type: ignore[arg-type]
            self.assertEqual(aborted, [True])
            self.assertEqual(hidden, [])

    def test_window_close_hides_to_tray_when_idle(self) -> None:
        aborted: list[bool] = []
        hidden: list[bool] = []
        win = self._dummy_window(tray=True, autotune_running=False, aborted=aborted, hidden=hidden)
        self.assertTrue(gui.MainWindow._on_close_request(win, None))  # type: ignore[arg-type]
        self.assertEqual((aborted, hidden), ([], [True]))

        win = self._dummy_window(tray=False, autotune_running=False, aborted=aborted, hidden=hidden)
        self.assertFalse(gui.MainWindow._on_close_request(win, None))  # type: ignore[arg-type]
        self.assertEqual(hidden, [True])

    def test_stress_chart_draw(self) -> None:
        from radeon5300m_uv import stress_test  # noqa: PLC0415

        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 640, 170)
        cr = cairo.Context(surf)

        class DummyChart:
            _mode = "gpu_all"
            _series = [
                stress_test.TelemetrySample(0.5, gpu_clk_mhz=1100, gpu_temp_c=65, gpu_w=28.0),
                stress_test.TelemetrySample(1.5, gpu_clk_mhz=1240, gpu_temp_c=72, gpu_w=36.0),
                stress_test.TelemetrySample(2.5, gpu_clk_mhz=1250, gpu_temp_c=75, gpu_w=39.5),
            ]

        gui.StressChartWidget._on_draw(DummyChart(), None, cr, 640, 170)  # type: ignore[arg-type]

    def test_drain_fd_split_chunks(self) -> None:
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        try:
            buf = bytearray()
            os.write(w_fd, b"APP")
            gui._drain_fd(r_fd, buf)
            self.assertEqual(bytes(buf), b"APP")
            os.write(w_fd, b"LIED\n")
            gui._drain_fd(r_fd, buf)
            self.assertEqual(bytes(buf), b"APPLIED\n")
        finally:
            os.close(r_fd)
            os.close(w_fd)


class FakeSessionProc:
    """Popen stand-in: stays alive until wait() is called; records what the session dir held."""

    def __init__(self, session_dir: Path, exits: bool = True) -> None:
        self.session_dir = session_dir
        self.exits = exits
        self.returncode: int | None = None
        self.dir_at_wait: list[str] | None = None
        self.stdout = None
        self.stderr = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.dir_at_wait = sorted(p.name for p in self.session_dir.iterdir())
        if not self.exits:
            import subprocess as _sp

            raise _sp.TimeoutExpired("helper", timeout)
        self.returncode = 0
        return 0


class TestAutotuneAbortPath(unittest.TestCase):
    def _state(self, td: str, exits: bool = True):
        from radeon5300m_uv import autotune

        sdir = Path(td) / "sess"
        sdir.mkdir()
        proc = FakeSessionProc(sdir, exits=exits)
        sess = autotune.PrivilegedSessionClient(sdir, proc=proc)  # type: ignore[arg-type]
        ev = threading.Event()
        return sdir, proc, sess, {"stop_event": ev, "session": sess, "thread": None}

    def test_close_sends_cancel_only_and_keeps_dir_until_helper_exits(self) -> None:
        from radeon5300m_uv import gui_tuning

        with tempfile.TemporaryDirectory() as td:
            sdir, proc, sess, st = self._state(td)
            gui_tuning.abort_autotune(st)
            self.assertTrue(st["stop_event"].is_set())
            self.assertIn("cancel", proc.dir_at_wait or [])
            self.assertFalse([n for n in proc.dir_at_wait or [] if n.startswith("abort") or n == "finish"])
            self.assertIsNone(st["session"])
            self.assertFalse(sdir.exists())  # removed only after the helper exited

    def test_dir_kept_when_helper_still_alive(self) -> None:
        from radeon5300m_uv import gui_tuning

        with tempfile.TemporaryDirectory() as td:
            sdir, proc, sess, st = self._state(td, exits=False)
            gui_tuning.abort_autotune(st)
            self.assertTrue(sdir.exists())
            self.assertIn("cancel", [p.name for p in sdir.iterdir()])
            self.assertFalse([p for p in sdir.iterdir() if p.name.startswith("abort") or p.name == "finish"])


class TestGuiGuards(unittest.TestCase):
    def _win(self, running=False, vf=False, **extra):
        toasts: list[str] = []

        class W:
            _stress_runner = None
            _apply_proc = None
            _helper_tasks: dict[str, object] = {}
            _autotune_state = {"running": running, "vf_running": vf}
            _busy_for_background = gui.MainWindow._busy_for_background
            _autotune_gpu_refusal = gui.MainWindow._autotune_gpu_refusal
            _refuse_during_autotune = gui.MainWindow._refuse_during_autotune

            def _show_toast(self, msg):
                toasts.append(msg)

        w = W()
        for k, v in extra.items():
            setattr(w, k, v)
        return w, toasts

    def test_stress_benchmark_cpu_fan_gpu_refused_while_autotune_or_vf(self) -> None:
        for kw in ({"running": True}, {"vf": True}):
            w, toasts = self._win(**kw)
            w._stress_sw_bench = mock.Mock()
            w._build_current_stress_cfg = mock.Mock(side_effect=AssertionError("must not start"))
            gui.MainWindow._on_stress_start_clicked(w, None)  # type: ignore[arg-type]
            w._start_apply_guard = None
            gui.MainWindow._start_apply(w, mock.Mock(), False)  # type: ignore[arg-type]
            gui.MainWindow._start_cpu_apply(w, False)  # type: ignore[arg-type]
            gui.MainWindow._on_fan_apply_clicked(w, None)  # type: ignore[arg-type]
            gui.MainWindow._on_clear_boot_persist_clicked(w, None)  # type: ignore[arg-type]
            self.assertEqual(len(toasts), 5, toasts)
            self.assertTrue(all("Auto-Tune" in t for t in toasts))

    def test_persist_boot_refuses_override_table_in_gui(self) -> None:
        w, toasts = self._win(_stock_bytes=None)
        cfg = dataclasses.replace(pptable.PRESETS["balanced"].config, override_avfs_gb=True)
        gui.MainWindow._start_apply(w, cfg, False, persist_boot=True)  # type: ignore[arg-type]
        self.assertEqual(len(toasts), 1, toasts)
        self.assertIn("OverrideAvfsGb", toasts[0])
        self.assertIn("boot", toasts[0])

    def test_gui_vf_measure_refuses_while_override_marker_exists(self) -> None:
        from radeon5300m_uv import gui_tuning

        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "override-applied"
            with mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker):
                self.assertIsNone(gui_tuning.vf_measure_refusal())
                marker.write_text("1\n", encoding="utf-8")
                msg = gui_tuning.vf_measure_refusal()
        assert msg is not None
        self.assertIn(apply_helper.OVERRIDE_REBOOT_HINT, msg)
        self.assertIn("full reboot", msg)
        src = Path(gui_tuning.__file__).read_text(encoding="utf-8")
        start = src.index("def _on_measure_vf_clicked")
        self.assertIn("vf_measure_refusal()", src[start : src.index("at_state[\"vf_running\"] = True", start)])

    def test_idle_does_not_refuse(self) -> None:
        w, _t = self._win()
        self.assertIsNone(w._autotune_gpu_refusal())

    def test_tray_switch_refused_while_vf_measure(self) -> None:
        w, toasts = self._win(vf=True)
        w._notify = mock.Mock()
        w._publish_master_state = mock.Mock()
        gui.MainWindow.apply_master_preset(w, "gaming")  # type: ignore[arg-type]
        self.assertTrue(toasts and "not switched" in toasts[0])
        w._publish_master_state.assert_called()

    def test_tray_switch_refused_while_cpu_or_fan_task(self) -> None:
        for slot in ("cpu", "fan"):
            w, toasts = self._win(_helper_tasks={slot: {}})
            w._notify = mock.Mock()
            w._publish_master_state = mock.Mock()
            gui.MainWindow.apply_master_preset(w, "gaming")  # type: ignore[arg-type]
            self.assertTrue(toasts, slot)

    def test_same_run_selected_is_need_two_runs(self) -> None:
        from radeon5300m_uv import gui_tuning

        self.assertTrue(gui_tuning.needs_two_runs(1, 0, 0))
        self.assertTrue(gui_tuning.needs_two_runs(3, 2, 2))
        self.assertFalse(gui_tuning.needs_two_runs(3, 2, 0))

    def test_avfs_warning_text_and_expander(self) -> None:
        src = Path(gui.__file__).read_text()
        self.assertNotIn("pin voltage until reboot", src)
        self.assertNotIn("sticky until reboot", src)
        self.assertIn("pin voltage until a full reboot", src)
        self.assertIn("sticky until a full reboot", src)

        class W:
            _syncing_ui = False
            _adj_map: dict = {}
            _combo_vmode = mock.Mock()
            _sw_override_avfs = mock.Mock()
            _sw_od_caps = mock.Mock()
            _exp_avfs = mock.Mock()
            _on_config_edited = mock.Mock()

        for flag in (True, False):
            W._exp_avfs = mock.Mock()
            cfg = dataclasses.replace(pptable.TuningConfig(), override_avfs_gb=flag)
            gui.MainWindow._sync_widgets_from_config(W(), cfg)  # type: ignore[arg-type]
            if flag:
                W._exp_avfs.set_expanded.assert_called_with(True)
            else:
                W._exp_avfs.set_expanded.assert_not_called()

    def test_on_done_survives_live_read_failure(self) -> None:
        w, toasts = self._win()
        w._notify = mock.Mock()
        w._publish_master_state = mock.Mock()
        w._refresh_live_indicators = mock.Mock()
        w._on_cpu_config_edited = mock.Mock()
        w._on_fan_config_edited = mock.Mock()
        w._helper_stdout = {}
        w._launch_pkexec_helper = lambda **kw: kw["on_done"](1, "boom")
        with mock.patch.object(gui.preset_install, "install_status", return_value="current"), \
             mock.patch.object(gui.cpu_control, "read_live_cpu_config", side_effect=OSError("x")), \
             mock.patch.object(gui.system_control, "read_live_fan_config", side_effect=OSError("y")):
            gui.MainWindow.apply_master_preset(w, "gaming")  # type: ignore[arg-type]
        w._publish_master_state.assert_called()
        self.assertTrue(any("failed" in t for t in toasts))


class TestTrayChildWatch(unittest.TestCase):
    def _app(self):
        shown: list[bool] = []

        class W:
            visible = False

            def is_visible(self):
                return self.visible

            def show_from_tray(self):
                shown.append(True)

        win = W()
        app = gui.UndervoltApp.__new__(gui.UndervoltApp)
        gui.UndervoltApp.__init__(app, app_id="local.radeon5300m.test", enable_tray=True)
        app._main_window = lambda: win  # type: ignore[method-assign]
        return app, win, shown

    def test_tray_exit_while_hidden_shows_window(self) -> None:
        app, win, shown = self._app()
        app._on_tray_exited(1234, 3 << 8)
        self.assertEqual(shown, [True])
        self.assertIsNone(app._tray_proc)

    def test_tray_exit_while_visible_does_nothing(self) -> None:
        app, win, shown = self._app()
        win.visible = True
        app._on_tray_exited(1234, 3 << 8)
        self.assertEqual(shown, [])

    def test_start_tray_registers_child_watch(self) -> None:
        app, _w, _s = self._app()
        fake = mock.Mock(pid=4321)
        with mock.patch.object(gui.subprocess, "Popen", return_value=fake), \
             mock.patch.object(gui.GLib, "child_watch_add") as cw:
            app._start_tray()
        cw.assert_called_once()
        self.assertEqual(cw.call_args[0][1], 4321)


if __name__ == "__main__":
    unittest.main()
