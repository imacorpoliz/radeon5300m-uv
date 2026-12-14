"""Unit tests for benchmark scoring, comparison and run orchestration (fakes only)."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from radeon5300m_uv import benchmark, stress_test
from radeon5300m_uv.benchmark import BenchResult, BenchSample
from radeon5300m_uv.smc_zone import ZoneSample


def _result(**kw) -> BenchResult:
    base = dict(
        preset="P", mode="gpu", gpu_fps=100.0, fps_1pct_low=80.0, cpu_ops_s=0.0,
        score=100.0, gpu_fps_per_w=2.0, score_per_total_w=1.0, sustained_ratio=1.0,
        avg_gpu_mhz=1300.0, avg_cpu_mhz=2500.0, avg_gpu_mv=800.0, peak_gpu_hot_c=80.0,
        peak_cpu_c=85.0, avg_fan_rpm=3000.0, cpu_800mhz_pct=0.0, plimit_pct=0.0,
        over_budget_pct=0.0, start_zone_limit_w=60.0, errors=0,
    )
    base.update(kw)
    return BenchResult(**base)


def _zone(limit=60.0, avg=50.0, plimit=False) -> ZoneSample:
    return ZoneSample(60.0, 30.0, 20.0, 50.0, avg, limit, 0.0, plimit)


def _sample(t, frames, passes=0, gpu_mhz=1300.0, gpu_mv=800.0, cpu_mhz=2500.0, zone=None, **kw):
    d = dict(
        elapsed_s=t, frames=frames, cpu_passes=passes, gpu_w=20.0, cpu_w=30.0, total_w=60.0,
        gpu_mhz=gpu_mhz, cpu_mhz=cpu_mhz, gpu_mv=gpu_mv, gpu_hot_c=70.0, cpu_c=80.0,
        fan_rpm=3000.0, zone=zone,
    )
    d.update(kw)
    return BenchSample(**d)


def _snap(**kw) -> stress_test.StressSnapshot:
    s = stress_test.StressSnapshot(mode="shader", elapsed_s=20.0, gpu_frames=2000,
                                   frame_ms_p50=10.0, frame_ms_p99=12.5)
    for k, v in kw.items():
        setattr(s, k, v)
    return s


class CompareTests(unittest.TestCase):
    def test_errors_cannot_win(self) -> None:
        c = benchmark.compare_results(_result(gpu_fps=200, score=200, errors=1), _result())
        self.assertEqual(c.winner, "b")
        c = benchmark.compare_results(_result(errors=2), _result(errors=1))
        self.assertIsNone(c.winner)

    def test_under_3_percent_has_no_winner(self) -> None:
        c = benchmark.compare_results(_result(score=100), _result(score=102))
        self.assertIsNone(c.winner)
        self.assertTrue(c.comparable)
        c = benchmark.compare_results(_result(score=100), _result(score=110))
        self.assertEqual(c.winner, "b")

    def test_tiebreakers(self) -> None:
        c = benchmark.compare_results(_result(fps_1pct_low=90), _result(fps_1pct_low=80))
        self.assertEqual(c.winner, "a")
        c = benchmark.compare_results(
            _result(mode="combined", cpu_800mhz_pct=5), _result(mode="combined", cpu_800mhz_pct=1)
        )
        self.assertEqual(c.winner, "b")
        c = benchmark.compare_results(
            _result(mode="combined", cpu_800mhz_pct=1.0), _result(mode="combined", cpu_800mhz_pct=1.5)
        )
        self.assertIsNone(c.winner)

    def test_cold_and_hot_runs_are_not_comparable(self) -> None:
        c = benchmark.compare_results(
            _result(start_zone_limit_w=60.0), _result(score=200, start_zone_limit_w=50.0)
        )
        self.assertFalse(c.comparable)
        self.assertIsNone(c.winner)
        self.assertTrue(c.reasons)


class ScoreTests(unittest.TestCase):
    def test_basic_scoring(self) -> None:
        samples = [_sample(float(t), t * 100) for t in range(0, 21)]
        r = benchmark.score_run(samples, _snap(), "X / Y")
        self.assertAlmostEqual(r.gpu_fps, 100.0)
        self.assertAlmostEqual(r.fps_1pct_low, 80.0)
        self.assertEqual(r.score, r.gpu_fps)
        self.assertAlmostEqual(r.gpu_fps_per_w, 5.0)
        self.assertAlmostEqual(r.score_per_total_w, 100.0 / 60.0)
        self.assertAlmostEqual(r.sustained_ratio, 1.0)
        self.assertEqual(r.preset, "X / Y")

    def test_sustained_ratio_detects_power_drop(self) -> None:
        samples = []
        frames = 0
        for t in range(0, 21):
            samples.append(_sample(float(t), frames))
            frames += 100 if t < 10 else 50
        r = benchmark.score_run(samples, _snap(), "P")
        self.assertAlmostEqual(r.sustained_ratio, 0.5)

    def test_power_gated_samples_ignored_and_zone_stats(self) -> None:
        samples = [
            _sample(0.0, 0, gpu_mhz=0, gpu_mv=0),
            _sample(1.0, 100, zone=_zone(limit=55, avg=50)),
            _sample(2.0, 200, zone=_zone(limit=55, avg=60, plimit=True), cpu_mhz=800),
        ]
        r = benchmark.score_run(samples, _snap(mode="combined", cpu_passes=10), "P")
        self.assertEqual(r.avg_gpu_mhz, 1300.0)
        self.assertEqual(r.avg_gpu_mv, 800.0)
        self.assertEqual(r.plimit_pct, 50.0)
        self.assertEqual(r.over_budget_pct, 50.0)
        self.assertEqual(r.start_zone_limit_w, 55)
        self.assertAlmostEqual(r.cpu_800mhz_pct, 100 / 3)

    def test_gpu_only_run_ignores_idle_cpu_samples(self) -> None:
        samples = [_sample(float(t), t * 100, cpu_mhz=800) for t in range(0, 21)]
        r = benchmark.score_run(samples, _snap(), "P")
        self.assertEqual(r.cpu_800mhz_pct, 0.0)
        c = benchmark.compare_results(r, benchmark.score_run(samples, _snap(), "Q"))
        self.assertIsNone(c.winner)

    def test_gpu_only_within_band_no_false_cpu_winner(self) -> None:
        a = _result(score=100, cpu_800mhz_pct=0.0)
        b = _result(score=101, cpu_800mhz_pct=71.0)
        self.assertIsNone(benchmark.compare_results(a, b).winner)

    def test_combined_still_reports_low_cpu_samples(self) -> None:
        samples = [_sample(float(t), t * 100, passes=t, cpu_mhz=800) for t in range(0, 21)]
        r = benchmark.score_run(samples, _snap(mode="combined", cpu_passes=20), "P")
        self.assertEqual(r.cpu_800mhz_pct, 100.0)

    def test_combined_geometric_mean_and_errors(self) -> None:
        samples = [_sample(float(t), t * 100, passes=t * 4) for t in range(0, 21)]
        snap = _snap(mode="combined", cpu_passes=80, cpu_errors=1, kernel_errors=["x"])
        r = benchmark.score_run(samples, snap, "P")
        self.assertAlmostEqual(r.cpu_ops_s, 4.0)
        self.assertAlmostEqual(r.score, 20.0)
        self.assertEqual(r.errors, 2)

    def test_missing_data(self) -> None:
        r = benchmark.score_run([], _snap(frame_ms_p99=0.0), "P")
        self.assertEqual(r.fps_1pct_low, 0)
        self.assertEqual(r.gpu_fps_per_w, 0)
        self.assertEqual(r.sustained_ratio, 1.0)
        self.assertIsNone(r.start_zone_limit_w)


class HistoryTests(unittest.TestCase):
    def test_old_history_without_perf_still_loads(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "h.json"
            p.write_text('[{"timestamp": "01:02:03", "mode": "cpu_all", "errors": 0}]')
            self.assertEqual(stress_test.load_stress_history(p)[0]["mode"], "cpu_all")
            entries = stress_test.append_stress_history(_snap(), "P", path=p)
            self.assertNotIn("perf", entries[0])
            self.assertNotIn("perf", entries[1])
            entries = stress_test.append_stress_history(_snap(), "P", path=p, perf={"a": 1})
            self.assertEqual(entries[0]["perf"], {"a": 1})

    def test_compare_latest_two_from_history(self) -> None:
        ra, rb = _result(preset="A"), _result(preset="B", score=150)
        hist = [
            {"perf": dataclasses.asdict(rb)},
            {"mode": "x"},
            {"perf": dataclasses.asdict(_result(mode="cpu"))},
            {"perf": dataclasses.asdict(ra)},
        ]
        pair = benchmark.latest_pair(hist)
        self.assertEqual([r.preset for r in pair], ["A", "B"])  # older first


class FakeRunner:
    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.n = 0
        self.snap = stress_test.StressSnapshot(state="RUNNING", mode=cfg.mode)
        FakeRunner.last = self

    def start(self):
        return self.snap

    def poll(self, **_kw):
        self.n += 1
        s = self.snap
        s.elapsed_s = self.n * 0.5
        s.gpu_frames = self.n * 50
        s.frame_ms_p99 = 20.0
        s.live_gpu_clk_mhz, s.live_gpu_vdd_mv, s.live_gpu_w = 1300, 800.0, 20.0
        if self.n >= 6:
            s.state = "PASS"
        return s

    def stop(self, reason=""):
        self.snap.state = "ABORTED"
        return self.snap


class RunTests(unittest.TestCase):
    def test_run_benchmark_with_fakes(self) -> None:
        sleeps: list[float] = []
        r = benchmark.run_benchmark(
            "gpu", 3, "P", runner_factory=FakeRunner, sampler=lambda: _zone(),
            sleep=sleeps.append,
        )
        cfg = FakeRunner.last.cfg
        self.assertEqual((cfg.mode, cfg.bench, cfg.intensity, cfg.duration_s), ("shader", True, "high", 3))
        self.assertEqual(sleeps, [0.5] * 6)
        self.assertAlmostEqual(r.gpu_fps, 100.0)
        self.assertEqual(r.start_zone_limit_w, 60.0)
        self.assertEqual(r.mode, "gpu")

    def test_sampler_exception_stops_runner_and_propagates(self) -> None:
        def boom():
            raise RuntimeError("sampler failed")

        with self.assertRaises(RuntimeError):
            benchmark.run_benchmark("gpu", 3, "P", runner_factory=FakeRunner,
                                    sampler=boom, sleep=lambda s: None)
        self.assertEqual(FakeRunner.last.snap.state, "ABORTED")

    def test_keyboard_interrupt_stops_runner(self) -> None:
        def intr():
            raise KeyboardInterrupt

        benchmark.run_benchmark("gpu", 3, "P", runner_factory=FakeRunner,
                                sampler=intr, sleep=lambda s: None)
        self.assertEqual(FakeRunner.last.snap.state, "ABORTED")

    def test_fake_runner_without_telemetry_never_reads_sysfs(self) -> None:
        with mock.patch.object(benchmark, "_default_telemetry",
                               side_effect=AssertionError("real telemetry")) as m:
            benchmark.run_benchmark("gpu", 3, "P", runner_factory=FakeRunner,
                                    sampler=lambda: None, sleep=lambda s: None)
        m.assert_not_called()

    def test_mode_mapping(self) -> None:
        for mode, (m, b) in {"cpu": ("cpu_all", False), "combined": ("combined", True)}.items():
            benchmark.run_benchmark(mode, 1, "P", runner_factory=FakeRunner,
                                    sampler=lambda: None, sleep=lambda s: None)
            self.assertEqual((FakeRunner.last.cfg.mode, FakeRunner.last.cfg.bench), (m, b))
        with self.assertRaises(ValueError):
            benchmark.run_benchmark("bogus", 1, "P", runner_factory=FakeRunner)



class OverrideBootRefusalTests(unittest.TestCase):
    def test_cli_benchmark_refuses_while_override_marker_exists(self) -> None:
        from radeon5300m_uv import apply_helper, cli  # noqa: PLC0415

        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "override-applied"
            marker.write_text("1\n", encoding="utf-8")
            err = io.StringIO()
            with (
                mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker),
                mock.patch.object(cli, "_preset_label", side_effect=AssertionError("probed GPU")),
                mock.patch.object(
                    benchmark, "run_benchmark_with_snapshot", side_effect=AssertionError("ran")
                ),
                contextlib.redirect_stderr(err),
            ):
                rc = cli.cmd_benchmark("gpu", 10)
        self.assertEqual(rc, 1)
        self.assertIn("full reboot", err.getvalue())
        self.assertIn("benchmark", err.getvalue())


    def test_cli_measure_vf_refuses_while_override_marker_exists(self) -> None:
        from radeon5300m_uv import apply_helper, cli, vf_probe  # noqa: PLC0415

        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "override-applied"
            marker.write_text("1\n", encoding="utf-8")
            err = io.StringIO()
            with (
                mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker),
                mock.patch.object(vf_probe, "measure_curve", side_effect=AssertionError("ran")),
                contextlib.redirect_stderr(err),
            ):
                rc = cli.cmd_measure_vf(40)
        self.assertEqual(rc, 1)
        self.assertIn(apply_helper.OVERRIDE_REBOOT_HINT, err.getvalue())
        self.assertIn("full reboot", err.getvalue())

if __name__ == "__main__":
    unittest.main()
