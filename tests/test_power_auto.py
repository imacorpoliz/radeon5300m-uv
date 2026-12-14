"""Tests for switching to Quiet on battery and back on AC. No real sysfs or presets."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from radeon5300m_uv import power_auto


class Env:
    def __init__(self, root: Path) -> None:
        self.state = root / "state"
        self.adp = root / "ADP1"
        self.adp.mkdir()
        self.applied: list[str] = []

    def plug(self, online: bool) -> None:
        (self.adp / "online").write_text("1\n" if online else "0\n")

    def run(self):
        return power_auto.handle_power_change(
            state_dir=self.state, adapter_dir=self.adp, apply=self.applied.append
        )


class TestPowerAuto(unittest.TestCase):
    def test_unplug_applies_quiet_and_replug_restores_remembered_ac_preset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            e = Env(Path(td))
            e.plug(True)
            power_auto.remember_manual_choice("gaming", state_dir=e.state, adapter_dir=e.adp)
            e.run()  # first event only records the source
            e.plug(False)
            self.assertEqual(e.run(), "quiet")
            e.plug(True)
            self.assertEqual(e.run(), "gaming")
            self.assertEqual(e.applied, ["quiet", "gaming"])

    def test_repeated_events_for_same_source_do_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            e = Env(Path(td))
            e.plug(False)
            e.run()
            e.run()
            self.assertEqual(e.applied, ["quiet"])

    def test_default_ac_preset_is_balanced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            e = Env(Path(td))
            e.plug(False)
            e.run()
            e.plug(True)
            self.assertEqual(e.run(), "balanced")

    def test_manual_choice_on_battery_does_not_change_ac_preset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            e = Env(Path(td))
            e.plug(True)
            power_auto.remember_manual_choice("gaming", state_dir=e.state, adapter_dir=e.adp)
            e.run()
            e.plug(False)
            e.run()
            power_auto.remember_manual_choice("battery", state_dir=e.state, adapter_dir=e.adp)
            e.plug(True)
            self.assertEqual(e.run(), "gaming")

    def test_garbage_state_falls_back_to_balanced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            e = Env(Path(td))
            e.state.mkdir()
            (e.state / "ac_preset").write_text("rm -rf /\n")
            (e.state / "last_source").write_text("battery\n")
            e.plug(True)
            self.assertEqual(e.run(), "balanced")

    def test_unknown_adapter_state_does_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            e = Env(Path(td))
            self.assertIsNone(e.run())  # no "online" file
            self.assertEqual(e.applied, [])

    def test_rule_targets_adapter_and_wrapper(self) -> None:
        text = power_auto.rule_text()
        self.assertIn('KERNEL=="ADP1"', text)
        self.assertIn(str(power_auto.WRAPPER_PATH), text)
        self.assertIn("systemd-run", text)


if __name__ == "__main__":
    unittest.main()
