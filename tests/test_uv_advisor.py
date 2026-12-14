"""Tests for the GPU undervolt voltage-starvation & hardware-error advisor."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from radeon5300m_uv import pptable, sensors, uv_advisor  # noqa: E402


class TestUvAdvisor(unittest.TestCase):
    def test_suggest_voltage_increase_order_and_bounds(self) -> None:
        cfg = pptable.TuningConfig(max_voltage_gfx_mv=830.0, static_voltage_offset_gfx_mv=-40.0)
        n1, msg1 = uv_advisor.suggest_voltage_increase(cfg, step_mv=25.0)
        self.assertEqual(n1.static_voltage_offset_gfx_mv, -15.0)
        self.assertEqual(n1.max_voltage_gfx_mv, 830.0)
        self.assertIn("-40", msg1)
        self.assertEqual(pptable.validate_config(n1), [])

        # Next step exhausts offset (-15 -> 0) and spills remaining +10 mV into MaxVoltageGfx
        n2, _ = uv_advisor.suggest_voltage_increase(n1, step_mv=25.0)
        self.assertEqual(n2.static_voltage_offset_gfx_mv, 0.0)
        self.assertEqual(n2.max_voltage_gfx_mv, 840.0)

        # With SsCurve in force the ceiling has to follow the softer curve
        ss = pptable.TuningConfig(
            max_voltage_gfx_mv=830.0, static_voltage_offset_gfx_mv=-40.0, voltage_mode=2
        )
        n4, _ = uv_advisor.suggest_voltage_increase(ss, step_mv=25.0)
        self.assertEqual(n4.static_voltage_offset_gfx_mv, -15.0)
        self.assertEqual(n4.max_voltage_gfx_mv, 852.0)
        self.assertEqual(pptable.validate_config(n4), [])

        # Already stock must never exceed 950 mV / 0 mV
        stock = pptable.PRESETS["stock"].config
        n3, msg3 = uv_advisor.suggest_voltage_increase(stock, step_mv=25.0)
        self.assertEqual(n3, stock)
        self.assertIn("950", msg3)

    def test_static_config_warning(self) -> None:
        self.assertIsNone(uv_advisor.check_static_config_warning(pptable.PRESETS["stock"].config))
        self.assertIsNone(uv_advisor.check_static_config_warning(pptable.PRESETS["balanced"].config))
        extreme = pptable.TuningConfig(
            max_voltage_gfx_mv=740.0,
            static_voltage_offset_gfx_mv=-80.0,
            max_gfx_clock_mhz=1250,
        )
        adv = uv_advisor.check_static_config_warning(extreme)
        self.assertIsNotNone(adv)
        assert adv is not None
        self.assertEqual(adv.reason_code, "static_curve_low")
        self.assertGreater(adv.recommend_raise_mv, 0)

    def test_live_advisor_distinguishes_causes(self) -> None:
        uv_cfg = pptable.PRESETS["balanced"].config  # max_gfx_clock=1250, cap=850mV, -40mV

        # 1. Voltage starved: low clock with thermal & PPT headroom
        adv = uv_advisor.LiveClockAdvisor()
        for _ in range(6):
            res = adv.evaluate(
                uv_cfg,
                sensors.GpuTelemetry(
                    is_sleeping=False,
                    gpu_busy_percent=99,
                    gfx_mhz=1060,
                    power_w=27.0,
                    power_cap_w=50.0,
                    temp_edge_c=68.0,
                    temp_junction_c=74.0,
                    vddgfx_mv=760.0,
                ),
            )
        self.assertEqual(res.reason_code, "voltage_starved")
        self.assertEqual(res.recommend_raise_mv, 25)
        self.assertIsNotNone(res.suggested_cfg)

        # 2. Thermal limit: clock low because Edge >= 88°C -> should NOT suggest raising voltage
        adv.reset()
        for _ in range(6):
            res_therm = adv.evaluate(
                uv_cfg,
                sensors.GpuTelemetry(
                    is_sleeping=False,
                    gpu_busy_percent=99,
                    gfx_mhz=1060,
                    power_w=35.0,
                    power_cap_w=50.0,
                    temp_edge_c=90.0,
                    temp_junction_c=97.0,
                ),
            )
        self.assertEqual(res_therm.reason_code, "thermal")
        self.assertEqual(res_therm.recommend_raise_mv, 0)

        # 3. PPT power cap: power == power_cap - 1W -> should NOT suggest raising voltage
        adv.reset()
        for _ in range(6):
            res_ppt = adv.evaluate(
                pptable.PRESETS["quiet"].config,  # 35W cap
                sensors.GpuTelemetry(
                    is_sleeping=False,
                    gpu_busy_percent=99,
                    gfx_mhz=1050,
                    power_w=34.2,
                    power_cap_w=35.0,
                    temp_edge_c=70.0,
                    temp_junction_c=76.0,
                ),
            )
        self.assertEqual(res_ppt.reason_code, "ppt_cap")
        self.assertEqual(res_ppt.recommend_raise_mv, 0)

        # 4. Hardware error on undervolt -> critical, raise +25 mV
        res_err = adv.evaluate(uv_cfg, sensors.GpuTelemetry(is_sleeping=False), hardware_errors=3)
        self.assertEqual(res_err.reason_code, "hardware_error")
        self.assertEqual(res_err.level, "critical")
        self.assertEqual(res_err.recommend_raise_mv, 25)


if __name__ == "__main__":
    unittest.main()
