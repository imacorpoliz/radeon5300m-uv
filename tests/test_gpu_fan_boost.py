"""Tests for GPU Wake Fan Pre-Ramp state machine, curve lifting, and socket client."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from radeon5300m_uv import gpu_fan_boost, sensors  # noqa: E402


class TestGpuFanBoost(unittest.TestCase):
    def test_validation_and_boosted_curve(self) -> None:
        self.assertEqual(gpu_fan_boost.validate_boost_config(gpu_fan_boost.GpuFanBoostConfig()), [])
        bad = [
            gpu_fan_boost.GpuFanBoostConfig(wake_floor_pct=5),
            gpu_fan_boost.GpuFanBoostConfig(wake_floor_pct=50, load_floor_pct=40),
            gpu_fan_boost.GpuFanBoostConfig(load_floor_pct=95),
            gpu_fan_boost.GpuFanBoostConfig(wake_debounce_s=0),
            gpu_fan_boost.GpuFanBoostConfig(cooldown_s=1),
        ]
        for cfg in bad:
            self.assertTrue(len(gpu_fan_boost.validate_boost_config(cfg)) > 0)

        base = [(50, 15), (72, 40), (92, 80)]
        stage1 = gpu_fan_boost.compute_boosted_curve(base, 32)
        self.assertEqual(stage1, [(50, 32), (72, 40), (92, 80)])
        stage2 = gpu_fan_boost.compute_boosted_curve(base, 45)
        self.assertEqual(stage2, [(50, 45), (72, 53), (92, 80)])
        # Monotonic guarantee even for high floors
        stage3 = gpu_fan_boost.compute_boosted_curve([(50, 10), (72, 20), (92, 30)], 65)
        self.assertTrue(stage3[0][1] <= stage3[1][1] <= stage3[2][1])
        self.assertGreaterEqual(stage3[0][1], 65)

    def test_state_machine_debounce_stages_cooldown_and_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "boost.json"
            daemon = {"ok": "1", "control_active": "1", "system_temp_target_c": "58", "custom_curve": "50:15,72:40,92:80"}
            sent: list[tuple[int, list[tuple[int, int]]]] = []

            def fake_set(soak: int, pts: list[tuple[int, int]]) -> bool:
                sent.append((soak, list(pts)))
                daemon["system_temp_target_c"] = str(soak)
                daemon["custom_curve"] = gpu_fan_boost.format_curve_points(pts)
                return True

            ctrl = gpu_fan_boost.GpuFanBoostController(
                state=gpu_fan_boost.BoostPersistedState(),
                query_fn=lambda: daemon,
                set_curve_fn=fake_set,
                persist_fn=lambda st: gpu_fan_boost.save_boost_state(st, state_path),
            )

            # 1. Brief wake < debounce (3s) -> must NOT spin fans
            ctrl.step(0.0, "suspended", None, None)
            ctrl.step(1.0, "active", 5, 8.0)
            ctrl.step(2.5, "active", 5, 8.0)
            ctrl.step(3.0, "suspended", None, None)
            self.assertEqual(sent, [])

            # 2. Sustained wake >= 3s -> Stage 1 (32%)
            ctrl.step(10.0, "active", 15, 14.0)
            st = ctrl.step(13.2, "active", 15, 14.0)
            self.assertTrue(st.boost_active)
            self.assertEqual(st.phase, "PRE_RAMP")
            self.assertEqual(st.applied_floor_pct, 32)
            self.assertEqual(sent[-1], (58, [(50, 32), (72, 40), (92, 80)]))

            # 3. Heavy GPU load >= 2s -> Stage 2 (45%)
            ctrl.step(15.0, "active", 80, 30.0)
            st = ctrl.step(17.5, "active", 95, 38.0)
            self.assertEqual(st.phase, "LOAD_BOOST")
            self.assertEqual(st.applied_floor_pct, 45)
            self.assertEqual(sent[-1], (58, [(50, 45), (72, 53), (92, 80)]))

            # 4. GPU sleeps -> Cooldown (15s) -> restores base curve [50:15, 72:40, 92:80]
            st_cd = ctrl.step(20.0, "suspended", None, None)
            self.assertEqual(st_cd.phase, "COOLDOWN")
            self.assertTrue(st_cd.boost_active)
            st_done = ctrl.step(36.0, "suspended", None, None)
            self.assertEqual(st_done.phase, "IDLE")
            self.assertFalse(st_done.boost_active)
            self.assertEqual(sent[-1], (58, [(50, 15), (72, 40), (92, 80)]))

            # 5. Crash recovery: restart while saved boost_active=True & GPU suspended -> auto restores
            crashed = gpu_fan_boost.BoostPersistedState(
                boost_active=True,
                base_soak_temp_c=58,
                base_curve=[(50, 15), (72, 40), (92, 80)],
            )
            sent.clear()
            ctrl2 = gpu_fan_boost.GpuFanBoostController(
                state=crashed,
                query_fn=lambda: daemon,
                set_curve_fn=fake_set,
                persist_fn=lambda st: gpu_fan_boost.save_boost_state(st, state_path),
            )
            st_rec = ctrl2.step(100.0, "suspended", None, None)
            self.assertFalse(st_rec.boost_active)
            self.assertEqual(sent[-1], (58, [(50, 15), (72, 40), (92, 80)]))

    def test_live_fancontrol_socket_get_state(self) -> None:
        if gpu_fan_boost.T2_FANCONTROL_SOCK.exists():
            st = gpu_fan_boost.query_fancontrol_state()
            self.assertIsNotNone(st)
            assert st is not None
            self.assertEqual(st.get("ok"), "1")
            self.assertIn("custom_curve", st)

    def test_active_idle_no_sawtooth_oscillation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "boost.json"
            daemon = {
                "ok": "1",
                "control_active": "1",
                "system_temp_target_c": "58",
                "custom_curve": "50:15,72:40,92:80",
            }
            sent: list[tuple[int, list[tuple[int, int]]]] = []

            def fake_set(soak: int, pts: list[tuple[int, int]]) -> bool:
                sent.append((soak, list(pts)))
                daemon["system_temp_target_c"] = str(soak)
                daemon["custom_curve"] = gpu_fan_boost.format_curve_points(pts)
                return True

            ctrl = gpu_fan_boost.GpuFanBoostController(
                state=gpu_fan_boost.BoostPersistedState(),
                query_fn=lambda: daemon,
                set_curve_fn=fake_set,
                persist_fn=lambda st: gpu_fan_boost.save_boost_state(st, state_path),
            )

            # 1. Startup while dGPU is active but idle (0% / 3.0W) stays IDLE with no SET_CURVE
            st0 = ctrl.step(0.0, "active", 0, 3.0)
            self.assertEqual(st0.phase, "IDLE")
            self.assertFalse(st0.boost_active)
            self.assertEqual(sent, [])

            # 2. Fresh wake suspended -> active (0% / 3.0W): 3s debounce -> PRE_RAMP -> COOLDOWN -> stays IDLE
            ctrl.step(1.0, "suspended", None, None)
            st_db = ctrl.step(2.0, "active", 0, 3.0)
            self.assertEqual(st_db.phase, "DEBOUNCING")
            st_pr = ctrl.step(5.5, "active", 0, 3.0)
            self.assertEqual(st_pr.phase, "PRE_RAMP")
            self.assertEqual(st_pr.applied_floor_pct, 32)
            self.assertEqual(sent[-1], (58, [(50, 32), (72, 40), (92, 80)]))

            st_cd = ctrl.step(6.0, "active", 0, 3.0)
            self.assertEqual(st_cd.phase, "COOLDOWN")
            st_done = ctrl.step(22.0, "active", 0, 3.0)
            self.assertEqual(st_done.phase, "IDLE")
            self.assertFalse(st_done.boost_active)
            self.assertEqual(sent[-1], (58, [(50, 15), (72, 40), (92, 80)]))

            count_after_restore = len(sent)
            for t in (23.0, 26.0, 30.0, 40.0):
                st_stay = ctrl.step(t, "active", 0, 3.0)
                self.assertEqual(st_stay.phase, "IDLE")
                self.assertFalse(st_stay.boost_active)
            self.assertEqual(len(sent), count_after_restore)

            # 3. Real load while active triggers LOAD_BOOST, then cools down and stays IDLE
            ctrl.step(50.0, "active", 50, 28.0)
            st_load = ctrl.step(53.5, "active", 50, 28.0)
            self.assertEqual(st_load.phase, "LOAD_BOOST")
            self.assertEqual(st_load.applied_floor_pct, 45)
            self.assertEqual(sent[-1], (58, [(50, 45), (72, 53), (92, 80)]))

            ctrl.step(54.0, "active", 0, 3.0)
            st_after_load = ctrl.step(70.0, "active", 0, 3.0)
            self.assertEqual(st_after_load.phase, "IDLE")
            self.assertEqual(sent[-1], (58, [(50, 15), (72, 40), (92, 80)]))
            count_before_sleep = len(sent)
            self.assertEqual(ctrl.step(75.0, "active", 0, 3.0).phase, "IDLE")
            self.assertEqual(len(sent), count_before_sleep)

            # 4. Going suspended and waking again re-arms fresh-wake pre-ramp
            ctrl.step(80.0, "suspended", None, None)
            self.assertEqual(ctrl.step(81.0, "active", 0, 3.0).phase, "DEBOUNCING")
            st_rearmed = ctrl.step(84.5, "active", 0, 3.0)
            self.assertEqual(st_rearmed.phase, "PRE_RAMP")
            self.assertEqual(st_rearmed.applied_floor_pct, 32)

    def test_sample_gpu_for_boost_passive_and_fallback(self) -> None:
        calls = 0

        def fake_tel() -> sensors.GpuTelemetry:
            nonlocal calls
            calls += 1
            return sensors.GpuTelemetry(runtime_status="active", gpu_busy_percent=72, power_w=24.5)

        # 1. Suspended status skips read_telemetry
        res_susp = gpu_fan_boost.sample_gpu_for_boost(
            now=10.0,
            last_sysfs_probe_at=-8.0,
            load_trigger_watts=20.0,
            is_locked_fn=lambda: False,
            read_runtime_status_fn=lambda: "suspended",
            read_smc_power_w_fn=lambda: 0.0,
            read_telemetry_fn=fake_tel,
        )
        self.assertEqual(res_susp, ("suspended", None, None, -8.0))
        self.assertEqual(calls, 0)

        # 2. Active + low PG0R skips read_telemetry
        res_idle = gpu_fan_boost.sample_gpu_for_boost(
            now=12.0,
            last_sysfs_probe_at=-8.0,
            load_trigger_watts=20.0,
            is_locked_fn=lambda: False,
            read_runtime_status_fn=lambda: "active",
            read_smc_power_w_fn=lambda: 2.3,
            read_telemetry_fn=fake_tel,
        )
        self.assertEqual(res_idle, ("active", 0, 2.3, -8.0))
        self.assertEqual(calls, 0)

        # 3. Active + high PG0R triggers read_telemetry
        res_load = gpu_fan_boost.sample_gpu_for_boost(
            now=14.0,
            last_sysfs_probe_at=-8.0,
            load_trigger_watts=20.0,
            is_locked_fn=lambda: False,
            read_runtime_status_fn=lambda: "active",
            read_smc_power_w_fn=lambda: 22.0,
            read_telemetry_fn=fake_tel,
        )
        self.assertEqual(res_load, ("active", 72, 24.5, 14.0))
        self.assertEqual(calls, 1)

        # 4. t2smc unavailable (None) throttles sysfs probe to >= 8.0s intervals
        calls = 0
        last_probe = -8.0
        r1 = gpu_fan_boost.sample_gpu_for_boost(
            now=1.0,
            last_sysfs_probe_at=last_probe,
            load_trigger_watts=20.0,
            is_locked_fn=lambda: False,
            read_runtime_status_fn=lambda: "active",
            read_smc_power_w_fn=lambda: None,
            read_telemetry_fn=fake_tel,
        )
        self.assertEqual(r1, ("active", 72, 24.5, 1.0))
        self.assertEqual(calls, 1)
        last_probe = r1[3]

        r2 = gpu_fan_boost.sample_gpu_for_boost(
            now=5.0,
            last_sysfs_probe_at=last_probe,
            load_trigger_watts=20.0,
            is_locked_fn=lambda: False,
            read_runtime_status_fn=lambda: "active",
            read_smc_power_w_fn=lambda: None,
            read_telemetry_fn=fake_tel,
        )
        self.assertEqual(r2, ("active", 0, None, 1.0))
        self.assertEqual(calls, 1)

        r3 = gpu_fan_boost.sample_gpu_for_boost(
            now=9.0,
            last_sysfs_probe_at=r2[3],
            load_trigger_watts=20.0,
            is_locked_fn=lambda: False,
            read_runtime_status_fn=lambda: "active",
            read_smc_power_w_fn=lambda: None,
            read_telemetry_fn=fake_tel,
        )
        self.assertEqual(r3, ("active", 72, 24.5, 9.0))
        self.assertEqual(calls, 2)

    def test_read_t2smc_gpu_power_w(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hw0 = root / "hwmon0"
            hw0.mkdir()
            (hw0 / "name").write_text("coretemp\n", encoding="utf-8")

            hw1 = root / "hwmon1"
            hw1.mkdir()
            (hw1 / "name").write_text("t2smc\n", encoding="utf-8")
            (hw1 / "power14_label").write_text("PG0R\n", encoding="utf-8")
            (hw1 / "power14_input").write_text("2320507\n", encoding="utf-8")

            power_w = sensors.read_t2smc_gpu_power_w(root)
            self.assertIsNotNone(power_w)
            assert power_w is not None
            self.assertAlmostEqual(power_w, 2.320507, places=6)

            (hw1 / "power14_label").write_text("PCPU\n", encoding="utf-8")
            self.assertIsNone(sensors.read_t2smc_gpu_power_w(root))


if __name__ == "__main__":
    unittest.main()
