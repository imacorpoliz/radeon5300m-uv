"""Unit tests for the V/F curve probe (fakes only, no sysfs, no load)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from radeon5300m_uv import vf_probe
from radeon5300m_uv.vf_probe import VfBin


def _samples(mhz: int, mv: int, n: int = 5, busy: int = 100):
    return [(mhz, mv, busy)] * n


class TestBinning(unittest.TestCase):
    def test_bins_round_and_sort(self):
        data = _samples(1310, 800) + _samples(1302, 810) + _samples(1000, 700)
        bins = vf_probe.bin_vf_samples(data)
        self.assertEqual([b.mhz for b in bins], [1000, 1300])
        self.assertEqual(bins[1].samples, 10)
        self.assertEqual(bins[1].median_mv, 805)
        self.assertEqual(bins[1].max_mv, 810)

    def test_drops_gfxoff_idle_and_sparse(self):
        data = _samples(1, 6) + _samples(1300, 800, busy=10) + _samples(1300, 590) + _samples(1500, 900, n=3)
        self.assertEqual(vf_probe.bin_vf_samples(data), [])

    def test_p95(self):
        data = [(1300, 700 + i, 100) for i in range(20)]
        (b,) = vf_probe.bin_vf_samples(data)
        self.assertEqual(b.p95_mv, 700 + 18)  # index int(0.95 * 19) == 18
        self.assertEqual(b.max_mv, 719)


class TestOffsetResponse(unittest.TestCase):
    def test_exact_shift(self):
        base = [VfBin(1000, 9, 700, 710, 720), VfBin(1300, 9, 800, 810, 820)]
        test = [VfBin(1000, 9, 680, 690, 700), VfBin(1300, 9, 780, 790, 800), VfBin(1500, 9, 900, 900, 900)]
        self.assertEqual(vf_probe.offset_response_mv(base, test), -20)

    def test_no_shared(self):
        self.assertIsNone(vf_probe.offset_response_mv([VfBin(1000, 5, 700, 700, 700)], [VfBin(1100, 5, 700, 700, 700)]))


class _FakeRunner:
    instances: list = []
    fail_stage: str | None = None
    raise_in_poll = False

    def __init__(self, cfg):
        self.cfg = cfg
        self.snap = SimpleNamespace(state="READY", stop_reason="")
        self.stopped = False
        self.polls = 0
        _FakeRunner.instances.append(self)

    def start(self):
        self.snap.state = "RUNNING"
        return self.snap

    def poll(self, **_kw):
        self.polls += 1
        if _FakeRunner.raise_in_poll:
            raise OSError("boom")
        if self.polls >= 2:
            failed = f"{self.cfg.mode} {self.cfg.intensity}" == _FakeRunner.fail_stage
            self.snap.state = "FAIL" if failed else "PASS"
        return self.snap

    def stop(self, reason=""):
        self.stopped = True
        self.snap.state = "STOPPED"
        return self.snap


class TestMeasureCurve(unittest.TestCase):
    def setUp(self):
        _FakeRunner.instances = []
        _FakeRunner.fail_stage = None
        _FakeRunner.raise_in_poll = False

    def _run(self):
        return vf_probe.measure_curve(
            duration_s=40,
            runner_factory=_FakeRunner,
            read_sample=lambda: (1300, 800, 100),
            sleep=lambda s: __import__("time").sleep(0.03),
        )

    def test_stages_and_result(self):
        bins = self._run()
        cfgs = [(r.cfg.mode, r.cfg.intensity, r.cfg.duration_s) for r in _FakeRunner.instances]
        self.assertEqual(
            cfgs,
            [("shader", "medium", 8), ("shader", "high", 8), ("shader", "extreme", 14), ("transient", "high", 10)],
        )
        self.assertEqual([b.mhz for b in bins], [1300])
        self.assertGreaterEqual(bins[0].samples, 4)

    def test_failed_stage_raises(self):
        _FakeRunner.fail_stage = "shader high"
        with self.assertRaisesRegex(RuntimeError, "shader high"):
            self._run()
        self.assertEqual(len(_FakeRunner.instances), 2)

    def test_exception_stops_runner_and_reraises(self):
        _FakeRunner.raise_in_poll = True
        with self.assertRaises(OSError):
            self._run()
        self.assertTrue(_FakeRunner.instances[0].stopped)
        import threading

        self.assertEqual([t for t in threading.enumerate() if t.name == "vf-sampler"], [])


if __name__ == "__main__":
    unittest.main()
