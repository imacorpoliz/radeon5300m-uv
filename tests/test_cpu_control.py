"""Unit tests for CPU validation, env serialization, presets, and live read-only telemetry."""

from __future__ import annotations

import unittest
from dataclasses import replace

from radeon5300m_uv import cpu_apply_helper, cpu_control


class CpuControlTests(unittest.TestCase):
    def test_presets_are_valid(self) -> None:
        self.assertIn("balanced", cpu_control.CPU_PRESETS)
        self.assertNotIn("max_perf", cpu_control.CPU_PRESETS)
        gaming = cpu_control.CPU_PRESETS["gaming"][2]
        self.assertEqual((gaming.pl1_watts, gaming.pl2_watts), (35, 45))
        battery = cpu_control.CPU_PRESETS["battery"][2]
        self.assertTrue(battery.turbo_enabled)
        self.assertEqual(battery.max_perf_pct, 44)
        for key, (title, desc, cfg) in cpu_control.CPU_PRESETS.items():
            self.assertTrue(title)
            self.assertTrue(desc)
            errors, warnings = cpu_control.validate_cpu_config(cfg)
            self.assertEqual(errors, [], f"Preset '{key}' failed validation: {errors}")
            if key in ("quiet", "balanced", "gaming", "battery"):
                self.assertEqual(warnings, [], f"Preset '{key}' had unexpected warnings: {warnings}")

    def test_validation_rejects_invalid_bounds(self) -> None:
        base = cpu_control.CpuConfig()

        cases = [
            replace(base, pl1_watts=cpu_control.PL1_MIN_W - 1),
            replace(base, pl1_watts=cpu_control.PL1_MAX_W + 1),
            replace(base, pl2_watts=cpu_control.PL2_MIN_W - 1),
            replace(base, pl2_watts=cpu_control.PL2_MAX_W + 1),
            replace(base, pl1_watts=45, pl2_watts=35),  # PL2 < PL1
            replace(base, min_perf_pct=cpu_control.MIN_PERF_MIN - 1),
            replace(base, max_perf_pct=cpu_control.MAX_PERF_MAX + 1),
            replace(base, min_perf_pct=80, max_perf_pct=60),  # min > max
            replace(base, governor="schedutil"),
            replace(base, epp="invalid_epp"),
            replace(base, tuned_profile="latency-performance"),
        ]
        for cfg in cases:
            errors, _warnings = cpu_control.validate_cpu_config(cfg)
            self.assertTrue(errors, f"Expected error for {cfg}")

    def test_validation_emits_expected_warnings(self) -> None:
        cfg = cpu_control.CpuConfig(pl1_watts=55, pl2_watts=70, min_perf_pct=75)
        errors, warnings = cpu_control.validate_cpu_config(cfg)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(warnings), 3)

    def test_env_and_dict_roundtrip(self) -> None:
        for _key, (_title, _desc, cfg) in cpu_control.CPU_PRESETS.items():
            as_dict = cpu_control.cpu_config_to_dict(cfg)
            from_dict = cpu_control.cpu_config_from_dict(as_dict)
            self.assertEqual(from_dict, cfg)

            env_txt = cpu_control.cpu_config_to_env(cfg)
            from_env = cpu_control.cpu_config_from_env(env_txt)
            self.assertEqual(from_env, cfg)

        quoted_env = """
        # Comment line
        PL1_W='30'
        PL2_W="40"
        NO_TURBO=1
        HWP_DYNAMIC_BOOST=0
        MAX_PERF_PCT=90
        MIN_PERF_PCT=20
        GOVERNOR='powersave'
        EPP="balance_power"
        TUNED_PROFILE='powersave'
        """
        parsed = cpu_control.cpu_config_from_env(quoted_env)
        self.assertEqual(parsed.pl1_watts, 30)
        self.assertEqual(parsed.pl2_watts, 40)
        self.assertFalse(parsed.turbo_enabled)
        self.assertFalse(parsed.hwp_dynamic_boost)
        self.assertEqual(parsed.max_perf_pct, 90)
        self.assertEqual(parsed.min_perf_pct, 20)
        self.assertEqual(parsed.governor, "powersave")
        self.assertEqual(parsed.epp, "balance_power")
        self.assertEqual(parsed.tuned_profile, "powersave")

    def test_live_read_only_telemetry_and_config(self) -> None:
        reader = cpu_control.CpuTelemetryReader()
        tel = reader.read()
        self.assertGreater(len(tel.core_cur_mhz), 0)
        self.assertIsNotNone(tel.scaling_max_mhz)
        self.assertIsNotNone(tel.cpuinfo_max_mhz)
        self.assertIsNotNone(tel.pl1_watts)
        self.assertIsNotNone(tel.pl2_watts)
        self.assertIsNotNone(tel.vcore_mv)

        live_cfg = cpu_control.read_live_cpu_config()
        errors, _warnings = cpu_control.validate_cpu_config(live_cfg)
        self.assertEqual(errors, [])

    def test_identify_cpu_preset(self) -> None:
        k, title = cpu_control.identify_cpu_preset(cpu_control.CPU_PRESETS["balanced"][2])
        self.assertEqual(k, "balanced")
        self.assertIn("Balanced", title)
        k2, title2 = cpu_control.identify_cpu_preset(cpu_control.CpuConfig(pl1_watts=31))
        self.assertIsNone(k2)
        self.assertEqual(title2, "Custom")

    def test_apply_helper_rejects_invalid_config_before_sysfs(self) -> None:
        bad = cpu_control.CpuConfig(pl1_watts=50, pl2_watts=30)
        with self.assertRaises(ValueError):
            cpu_apply_helper.apply_cpu_config(bad)

    def test_persist_installs_boot_script_and_unit_from_scratch(self) -> None:
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pstate = root / "intel_pstate"
            pstate.mkdir()
            for name in ("no_turbo", "hwp_dynamic_boost", "max_perf_pct", "min_perf_pct"):
                (pstate / name).write_text("0\n")
            pol0 = root / "cpufreq" / "policy0"
            pol0.mkdir(parents=True)
            (pol0 / "scaling_governor").write_text("powersave\n")
            (pol0 / "energy_performance_preference").write_text("balance_performance\n")
            (pol0 / "cpuinfo_max_freq").write_text("4500000\n")
            (pol0 / "scaling_max_freq").write_text("4500000\n")
            rapl = root / "rapl"
            rapl.mkdir()
            for name in (
                "constraint_0_power_limit_uw",
                "constraint_0_time_window_us",
                "constraint_1_power_limit_uw",
                "enabled",
            ):
                (rapl / name).write_text("0\n")
            tuned = root / "active_profile"
            tuned.write_text("balanced\n")

            conf_path = root / "etc" / "mbp16-cpu-power.conf"
            script_path = root / "sbin" / "mbp16-cpu-power"
            unit_path = root / "systemd" / "mbp16-cpu-power.service"
            calls: list[list[str]] = []

            def fake_run(cmd, **_kw):
                calls.append([str(c) for c in cmd])
                return subprocess.CompletedProcess(cmd, 1)

            cfg = cpu_control.CPU_PRESETS["balanced"][2]
            with (
                mock.patch.object(cpu_control, "PSTATE_DIR", pstate),
                mock.patch.object(cpu_control, "CPUFREQ_DIR", root / "cpufreq"),
                mock.patch.object(cpu_control, "RAPL_PKG_DIR", rapl),
                mock.patch.object(cpu_control, "TUNED_ACTIVE_PROFILE_PATH", tuned),
                mock.patch.object(cpu_control, "CPU_CONF_PATH", conf_path),
                mock.patch.object(cpu_apply_helper, "CPU_BOOT_SCRIPT_PATH", script_path),
                mock.patch.object(cpu_apply_helper, "CPU_BOOT_UNIT_PATH", unit_path),
                mock.patch.object(cpu_apply_helper.subprocess, "run", side_effect=fake_run),
            ):
                res = cpu_apply_helper.apply_cpu_config(cfg, persist=True)

            self.assertTrue(res["persisted"])
            self.assertTrue(conf_path.is_file())
            self.assertTrue(script_path.is_file())
            self.assertEqual(script_path.stat().st_mode & 0o777, 0o755)
            self.assertTrue(unit_path.is_file())
            self.assertIn(["systemctl", "daemon-reload"], calls)
            self.assertIn(["systemctl", "enable", cpu_control.CPU_SERVICE_NAME], calls)


if __name__ == "__main__":
    unittest.main()
