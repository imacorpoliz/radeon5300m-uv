"""Unit tests for the read-only SMC power-zone reader, using a fake hwmon directory."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from radeon5300m_uv import smc_zone


def _make_hwmon(root: Path, sensors: dict[str, int], plimit: str | None, name: str = "t2smc") -> Path:
    hw = root / "hwmon3"
    hw.mkdir()
    (hw / "name").write_text(name + "\n")
    for i, (label, uw) in enumerate(sensors.items(), start=1):
        (hw / f"power{i}_label").write_text(label + "\n")
        (hw / f"power{i}_input").write_text(f"{uw}\n")
    if plimit is not None:
        (hw / "smc_plimit_raw").write_text(plimit + "\n")
    return hw


class SmcZoneTests(unittest.TestCase):
    def test_reads_all_values(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            hw = _make_hwmon(
                Path(d),
                {"PDTR": 60_000_000, "PCPT": 30_000_000, "PG0R": 20_000_000,
                 "PZ0G": 41_000_000, "PZ0F": 42_500_000, "PZ0E": 40_300_000,
                 "PZ0T": 98_900_000},
                "3c001023 0f",
            )
            s = smc_zone.read_zone(hw)
        assert s is not None
        self.assertEqual(s.adapter_w, 60.0)
        self.assertEqual(s.cpu_w, 30.0)
        self.assertEqual(s.gpu_w, 20.0)
        self.assertEqual(s.zone_now_w, 41.0)
        self.assertEqual(s.zone_avg_w, 42.5)
        self.assertEqual(s.zone_limit_w, 40.3)
        self.assertAlmostEqual(s.zone_accum, 98.9)
        self.assertTrue(s.plimit_active)

    def test_plimit_inactive(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            hw = _make_hwmon(Path(d), {"PZ0F": 1_000_000}, "00000000 00")
            s = smc_zone.read_zone(hw)
        assert s is not None
        self.assertFalse(s.plimit_active)

    def test_missing_pieces_are_none(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            hw = _make_hwmon(Path(d), {"PZ0F": 42_500_000}, None)
            s = smc_zone.read_zone(hw)
        assert s is not None
        self.assertEqual(s.zone_avg_w, 42.5)
        self.assertIsNone(s.adapter_w)
        self.assertIsNone(s.zone_limit_w)
        self.assertIsNone(s.zone_accum)
        self.assertFalse(s.plimit_active)

    def test_no_t2smc_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            _make_hwmon(Path(d), {"PZ0F": 1_000_000}, "00000000 00", name="coretemp")
            with mock.patch.object(smc_zone, "HWMON_ROOT", Path(d)):
                self.assertIsNone(smc_zone.read_zone())
            with mock.patch.object(smc_zone, "HWMON_ROOT", Path(d) / "missing"):
                self.assertIsNone(smc_zone.read_zone())

    def test_autodiscovery_uses_hwmon_root(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            _make_hwmon(Path(d), {"PZ0E": 40_300_000}, "00000000 00")
            with mock.patch.object(smc_zone, "HWMON_ROOT", Path(d)):
                s = smc_zone.read_zone()
        assert s is not None
        self.assertEqual(s.zone_limit_w, 40.3)


if __name__ == "__main__":
    unittest.main()
