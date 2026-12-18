"""Tests for the dGPU lock used by the Quiet and Battery presets. No real sysfs or /dev."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from radeon5300m_uv import cpu_control, dgpu_lock, preset_apply


class FakeDevs:
    def __init__(self, root: Path) -> None:
        self.pci = root / "pci"
        (self.pci / "drm" / "card2").mkdir(parents=True)
        (self.pci / "drm" / "renderD129").mkdir(parents=True)
        (self.pci / "drm" / "card2-DP-1").mkdir(parents=True)  # connector: not a node
        self.dev = root / "dev"
        self.dev.mkdir()
        for name in ("card2", "renderD129"):
            p = self.dev / name
            p.write_text("")
            os.chmod(p, 0o666)
        self.flag = root / "etc" / "mbp16-dgpu-lock"
        self.rule = root / "rules" / "72-mbp16-dgpu-lock.rules"
        self.calls: list[list[str]] = []

    def run(self, cmd, **_kw):
        self.calls.append([str(c) for c in cmd])

    def kw(self) -> dict:
        return dict(pci_dir=self.pci, dev_dir=self.dev, flag_path=self.flag, rule_path=self.rule, run=self.run)


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


class TestDgpuLock(unittest.TestCase):
    def test_nodes_are_only_card_and_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = FakeDevs(Path(td))
            names = sorted(p.name for p in dgpu_lock.dgpu_nodes(f.pci, f.dev))
            self.assertEqual(names, ["card2", "renderD129"])

    def test_lock_closes_nodes_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = FakeDevs(Path(td))
            dgpu_lock.lock(**f.kw())
            self.assertTrue(f.flag.exists())
            self.assertTrue(dgpu_lock.is_locked(f.flag))
            rule = f.rule.read_text()
            self.assertIn(f'TEST=="{f.flag}"', rule)
            self.assertIn('TAG-="uaccess"', rule)
            self.assertIn('MODE="0600"', rule)
            self.assertIn('KERNELS=="0000:03:00.0"', rule)
            for name in ("card2", "renderD129"):
                self.assertEqual(_mode(f.dev / name), 0o600)
                self.assertIn(["setfacl", "-b", str(f.dev / name)], f.calls)
            trig = next(i for i, c in enumerate(f.calls) if c[:2] == ["udevadm", "trigger"])
            acl = next(i for i, c in enumerate(f.calls) if c[0] == "setfacl")
            self.assertLess(trig, acl)

    def test_lock_keeps_render_node_for_service_users(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = FakeDevs(Path(td))
            dgpu_lock.lock(**f.kw(), user_exists=lambda _u: True)
            render, card = str(f.dev / "renderD129"), str(f.dev / "card2")
            grant = ["setfacl", "-m", "u:ollama:rw", render]
            self.assertIn(grant, f.calls)
            self.assertNotIn(["setfacl", "-m", "u:ollama:rw", card], f.calls)
            self.assertLess(f.calls.index(["setfacl", "-b", render]), f.calls.index(grant))
            rule = f.rule.read_text()
            self.assertIn('KERNEL=="renderD[0-9]*"', rule)
            self.assertIn("setfacl -m u:ollama:rw /dev/%k", rule)
            self.assertIn(["setfacl", "-m", "u:localai:rw", render], f.calls)
            self.assertIn("setfacl -m u:localai:rw /dev/%k", rule)

    def test_lock_skips_missing_service_users(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = FakeDevs(Path(td))
            dgpu_lock.lock(**f.kw(), user_exists=lambda _u: False)
            rule = f.rule.read_text()
            self.assertNotIn("ollama", rule)
            self.assertNotIn("localai", rule)
            self.assertFalse(any("ollama" in c or "localai" in c for call in f.calls for c in call))

    def test_unlock_removes_flag_and_lets_udev_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = FakeDevs(Path(td))
            dgpu_lock.lock(**f.kw())
            f.calls.clear()
            dgpu_lock.unlock(**f.kw())
            self.assertFalse(f.flag.exists())
            self.assertTrue(f.rule.exists())  # the rule stays, inert without the flag
            self.assertEqual(_mode(f.dev / "renderD129"), 0o666)
            self.assertEqual(_mode(f.dev / "card2"), 0o660)
            triggers = [c for c in f.calls if c[:2] == ["udevadm", "trigger"]]
            self.assertEqual(len(triggers), 1)
            self.assertIn("--action=change", triggers[0])
            self.assertIn(str(f.dev / "card2"), triggers[0])
            self.assertIn(str(f.dev / "renderD129"), triggers[0])

    def test_unlock_when_not_locked_is_harmless(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = FakeDevs(Path(td))
            dgpu_lock.unlock(**f.kw())
            self.assertFalse(f.flag.exists())


class TestPresetIntegration(unittest.TestCase):
    def _apply(self, name: str):
        events: list[str] = []
        summary, ok = preset_apply.apply_master_preset(
            name,
            b"stock",
            cpu_apply=lambda _c: events.append("cpu"),
            fan_apply=lambda _c: events.append("fans"),
            gpu_apply=lambda _k, _s: (events.append("gpu"), {"gpu": "applied"})[1],
            dgpu_lock_apply=lambda locked: events.append(f"lock={locked}"),
        )
        return summary, ok, events

    def test_quiet_and_battery_lock_after_gpu_table(self) -> None:
        for name in ("quiet", "battery"):
            summary, ok, events = self._apply(name)
            self.assertTrue(ok)
            self.assertEqual(events, ["cpu", "fans", "gpu", "lock=True"])
            self.assertEqual(summary["dgpu"], "locked")

    def test_balanced_and_gaming_unlock(self) -> None:
        for name in ("balanced", "gaming"):
            summary, ok, events = self._apply(name)
            self.assertTrue(ok)
            self.assertEqual(events[-1], "lock=False")
            self.assertEqual(summary["dgpu"], "unlocked")

    def test_lock_error_is_reported(self) -> None:
        def boom(_locked):
            raise OSError("no udevadm")

        summary, ok = preset_apply.apply_master_preset(
            "quiet", b"stock", cpu_apply=lambda _c: None, fan_apply=lambda _c: None,
            gpu_apply=lambda _k, _s: {"gpu": "applied"}, dgpu_lock_apply=boom,
        )
        self.assertFalse(ok)
        self.assertTrue(str(summary["dgpu"]).startswith("error"))

    def test_default_cpu_apply_persists(self) -> None:
        seen: dict[str, object] = {}

        def fake_apply(cfg, persist=False, **_kw):
            seen["persist"] = persist

        orig = preset_apply.cpu_apply_helper.apply_cpu_config
        preset_apply.cpu_apply_helper.apply_cpu_config = fake_apply
        try:
            preset_apply.apply_master_preset(
                "balanced", None, fan_apply=lambda _c: None, dgpu_lock_apply=lambda _l: None
            )
        finally:
            preset_apply.cpu_apply_helper.apply_cpu_config = orig
        self.assertTrue(seen["persist"])


class TestQuietFans(unittest.TestCase):
    def test_silent_preset_idles_at_minimum_rpm(self) -> None:
        from radeon5300m_uv import system_control

        cfg = system_control.FAN_PRESETS["silent"][2]
        self.assertEqual(system_control.validate_fan_config(cfg)[0], [])
        self.assertEqual(cfg.curve_s1, 0)
        self.assertGreaterEqual(cfg.curve_t1, 62)
        self.assertGreaterEqual(cfg.curve_s3, 65)  # still cools hard when really hot

    def test_wake_boost_ignored_while_dgpu_locked(self) -> None:
        from radeon5300m_uv import gpu_fan_boost

        def boom():
            raise AssertionError("must not touch the GPU while locked")

        status, busy, watts, probed = gpu_fan_boost.sample_gpu_for_boost(
            now=10.0, last_sysfs_probe_at=1.0, load_trigger_watts=20.0,
            read_runtime_status_fn=lambda: "active", read_smc_power_w_fn=boom,
            read_telemetry_fn=boom, is_locked_fn=lambda: True,
        )
        self.assertEqual((status, busy, watts, probed), ("suspended", None, None, 1.0))


class TestQuietCpu(unittest.TestCase):
    def test_quiet_is_capped_near_base_clock(self) -> None:
        q = cpu_control.CPU_PRESETS["quiet"][2]
        self.assertEqual((q.pl1_watts, q.pl2_watts), (15, 20))
        self.assertEqual(q.max_perf_pct, 70)  # ~3.15 GHz single/burst cap within 15W/20W envelope
        self.assertTrue(q.hwp_dynamic_boost)
        self.assertTrue(q.turbo_enabled)  # no_turbo=1 confuses t2-zonepowerd


if __name__ == "__main__":
    unittest.main()
