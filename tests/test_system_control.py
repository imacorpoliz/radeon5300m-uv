"""Unit tests for T2 fan curve validation/serialization, helper safety, and system telemetry."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from radeon5300m_uv import system_apply_helper, system_control


class SystemControlTests(unittest.TestCase):
    def test_presets_are_valid(self) -> None:
        self.assertIn("balanced", system_control.FAN_PRESETS)
        for key, (title, desc, cfg) in system_control.FAN_PRESETS.items():
            self.assertTrue(title)
            self.assertTrue(desc)
            errors, warnings = system_control.validate_fan_config(cfg)
            self.assertEqual(errors, [], f"Fan preset '{key}' failed validation: {errors}")
            if key == "factory":
                self.assertTrue(warnings)
            else:
                self.assertEqual(warnings, [], f"Fan preset '{key}' had unexpected warnings: {warnings}")

    def test_validation_rejects_invalid_configs_and_emits_warnings(self) -> None:
        base = system_control.FanConfig()
        invalid_cases = [
            replace(base, system_temp_target_c=29),
            replace(base, system_temp_target_c=101),
            replace(base, system_cooling_time_s=-1),
            replace(base, system_cooling_time_s=601),
            replace(base, any_sensor_temp_c=101),
            replace(base, curve_t1=60, curve_t2=60, curve_t3=90),  # t1 >= t2
            replace(base, curve_t1=50, curve_t2=80, curve_t3=75),  # t2 >= t3
            replace(base, curve_t1=50, curve_t2=50, curve_t3=51),  # t3 < t1 + 2
            replace(base, curve_s1=45, curve_s2=40, curve_s3=80),  # s1 > s2
            replace(base, curve_s1=15, curve_s2=70, curve_s3=60),  # s2 > s3
            replace(base, curve_s3=101),
        ]
        for cfg in invalid_cases:
            errors, _warnings = system_control.validate_fan_config(cfg)
            self.assertTrue(errors, f"Expected error for {cfg}")

        warn_target = replace(base, system_temp_target_c=45)
        errs, warns = system_control.validate_fan_config(warn_target)
        self.assertEqual(errs, [])
        self.assertTrue(warns)

        warn_manual = replace(base, automatic_control_enabled=False)
        errs2, warns2 = system_control.validate_fan_config(warn_manual)
        self.assertEqual(errs2, [])
        self.assertTrue(warns2)

    def test_config_text_and_dict_roundtrip(self) -> None:
        for _key, (_title, _desc, cfg) in system_control.FAN_PRESETS.items():
            txt = system_control.fan_config_to_text(cfg)
            self.assertIn("config_version=2", txt)
            parsed = system_control.fan_config_from_text(txt)
            self.assertEqual(parsed, cfg)

            as_dict = system_control.fan_config_to_dict(cfg)
            self.assertEqual(system_control.fan_config_from_dict(as_dict), cfg)

        # 4-point legacy curve normalizes cleanly like config.rs
        legacy_txt = """
        config_version=2
        automatic_control_enabled=true
        autostart_enabled=true
        system_temp_target_c=55
        system_cooling_time_s=10
        any_sensor_enabled=false
        any_sensor_temp_c=95
        curve_sensor_key=
        custom_curve=40:10,55:20,75:50,92:90
        """
        parsed_legacy = system_control.fan_config_from_text(legacy_txt)
        self.assertEqual(
            (parsed_legacy.curve_t1, parsed_legacy.curve_s1, parsed_legacy.curve_t2, parsed_legacy.curve_s2, parsed_legacy.curve_t3, parsed_legacy.curve_s3),
            (40, 10, 75, 50, 92, 90),
        )

    def test_apply_helper_validation_backup_and_restore(self) -> None:
        bad = system_control.FanConfig(curve_t1=70, curve_t2=60, curve_t3=90)
        with self.assertRaises(ValueError):
            system_apply_helper.apply_fan_config(bad, restart_service=False)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            conf = d / "config.txt"
            bak = d / "config.txt.bak"
            orig = system_control.FAN_PRESETS["factory"][2]
            conf.write_text(system_control.fan_config_to_text(orig), encoding="utf-8")

            new_cfg = system_control.FAN_PRESETS["silent"][2]
            system_apply_helper.apply_fan_config(
                new_cfg, conf_path=conf, bak_path=bak, restart_service=False
            )
            self.assertTrue(bak.exists())
            self.assertEqual(system_control.read_live_fan_config(conf), new_cfg)
            self.assertEqual(system_control.read_live_fan_config(bak), orig)

            system_apply_helper.restore_fan_backup(
                conf_path=conf, bak_path=bak, restart_service=False
            )
            self.assertEqual(system_control.read_live_fan_config(conf), orig)

    def test_live_read_only_system_telemetry_and_fan_config(self) -> None:
        fan_cfg = system_control.read_live_fan_config()
        errors, _warnings = system_control.validate_fan_config(fan_cfg)
        self.assertEqual(errors, [])

        tel = system_control.SystemTelemetryReader().read()
        self.assertIsNotNone(tel.fan1_rpm)
        self.assertIsNotNone(tel.fan2_rpm)
        self.assertIsNotNone(tel.battery_charge_end_threshold)
        self.assertTrue(tel.mangohud_configured)

    def test_identify_fan_preset(self) -> None:
        k, lbl = system_control.identify_fan_preset(system_control.FAN_PRESETS["balanced"][2])
        self.assertEqual(k, "balanced")
        self.assertIn("58°C", lbl)
        k_nat, lbl_nat = system_control.identify_fan_preset(
            system_control.FanConfig(automatic_control_enabled=False)
        )
        self.assertIsNone(k_nat)
        self.assertIn("Native", lbl_nat)
        k_cust, lbl_cust = system_control.identify_fan_preset(
            system_control.FanConfig(curve_s1=22)
        )
        self.assertIsNone(k_cust)
        self.assertEqual(lbl_cust, "Custom Curve")


if __name__ == "__main__":
    unittest.main()
