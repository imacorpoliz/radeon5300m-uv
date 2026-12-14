"""Unit and hardware smoke tests for the artifact & stability stress test engine."""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from radeon5300m_uv import cpu_control, dgpu_lock, sensors, stress_test  # noqa: E402


class TestStressConfigAndBuild(unittest.TestCase):
    def test_config_validation(self) -> None:
        self.assertEqual(stress_test.validate_stress_config(stress_test.StressConfig()), [])
        self.assertEqual(
            stress_test.validate_stress_config(
                stress_test.StressConfig(mode="combined", duration_s=0, intensity="extreme", vram_mb=512)
            ),
            [],
        )
        bad_cases = [
            stress_test.StressConfig(mode="unknown"),
            stress_test.StressConfig(duration_s=-1),
            stress_test.StressConfig(intensity="ultra"),
            stress_test.StressConfig(vram_mb=8),
            stress_test.StressConfig(vram_mb=4096),
            stress_test.StressConfig(max_gpu_edge_c=50.0),
            stress_test.StressConfig(max_cpu_pkg_c=110.0),
        ]
        for cfg in bad_cases:
            errs = stress_test.validate_stress_config(cfg)
            self.assertTrue(len(errs) > 0, f"Expected validation error for {cfg}")

    def test_consume_json_lines_reads_frame_percentiles(self) -> None:
        runner = stress_test.StressRunner(stress_test.StressConfig())
        self.assertEqual(runner.snap.frame_ms_p50, 0.0)
        self.assertEqual(runner.snap.frame_ms_p99, 0.0)
        buf = bytearray(
            b'{"type":"progress","mode":"shader","passes":3,"frames":18,"fps":60.0,'
            b'"frame_ms_p50":12.5,"frame_ms_p99":20.0}\n'
        )
        logs: list[str] = []
        runner._consume_json_lines(buf, "GPU", logs)
        self.assertEqual(runner.snap.frame_ms_p50, 12.5)
        self.assertEqual(runner.snap.frame_ms_p99, 20.0)

    def test_bench_config_defaults_off(self) -> None:
        self.assertFalse(stress_test.StressConfig().bench)

    def test_native_binary_compiles_cleanly(self) -> None:
        bin_path = stress_test.ensure_gpu_stress_binary()
        self.assertTrue(bin_path.is_file())
        self.assertTrue(os.access(bin_path, os.X_OK))

    def test_combined_poll_handles_one_worker_exiting_early(self) -> None:
        class _FakeStream:
            def __init__(self, r_fd: int) -> None:
                self._fd = r_fd
                self.closed = False

            def fileno(self) -> int:
                if self.closed:
                    raise ValueError("I/O operation on closed file")
                return self._fd

            def close(self) -> None:
                self.closed = True
                try:
                    os.close(self._fd)
                except OSError:
                    pass

        class _FakeProc:
            def __init__(self, pid: int) -> None:
                self.pid = pid
                out_r, out_w = os.pipe()
                err_r, err_w = os.pipe()
                os.set_blocking(out_r, False)
                os.set_blocking(err_r, False)
                self._out_w = out_w
                self._err_w = err_w
                self.stdout = _FakeStream(out_r)
                self.stderr = _FakeStream(err_r)
                self._rc: int | None = None

            def poll(self) -> int | None:
                return self._rc

            def close_writers(self) -> None:
                for fd in (self._out_w, self._err_w):
                    try:
                        os.close(fd)
                    except OSError:
                        pass

        runner = stress_test.StressRunner(stress_test.StressConfig(mode="combined", duration_s=10))
        gpu_proc = _FakeProc(999991)
        cpu_proc = _FakeProc(999992)
        self.addCleanup(gpu_proc.close_writers)
        self.addCleanup(cpu_proc.close_writers)
        runner._gpu_proc = gpu_proc  # type: ignore[assignment]
        runner._cpu_proc = cpu_proc  # type: ignore[assignment]
        runner.snap.state = "RUNNING"
        runner._t_start_mono = time.monotonic()
        runner._t_last_gpu_msg = runner._t_start_mono

        cpu_proc._rc = 0
        with (
            mock.patch.object(stress_test, "_terminate_proc_group", side_effect=lambda p: (p.stdout.close(), p.stderr.close()) if p else None),
            mock.patch.object(stress_test, "check_kernel_errors_since", return_value=[]),
        ):
            # CPU worker finishes early and its streams get closed while GPU still runs.
            snap1 = runner.poll()
            self.assertEqual(snap1.state, "RUNNING")
            self.assertEqual(runner._cpu_rc, 0)
            self.assertTrue(cpu_proc.stdout.closed)

            # Subsequent polls must not crash with ValueError on the closed CPU streams.
            snap2 = runner.poll()
            self.assertEqual(snap2.state, "RUNNING")

            gpu_proc._rc = 0
            snap3 = runner.poll()
            self.assertEqual(snap3.state, "PASS")

    def test_cpu_worker_env_includes_project_root(self) -> None:
        runner = stress_test.StressRunner(stress_test.StressConfig(mode="cpu_all", duration_s=5))
        fake_proc = mock.MagicMock()
        fake_proc.poll.return_value = 0
        fake_proc.stdout.fileno.return_value = 0
        fake_proc.stderr.fileno.return_value = 0
        captured_env: list[dict[str, str] | None] = []

        def fake_popen(cmd, **kw):
            captured_env.append(kw.get("env"))
            return fake_proc

        with (
            mock.patch.object(stress_test.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(stress_test.os, "set_blocking"),
        ):
            runner.start()
        self.assertEqual(len(captured_env), 1)
        self.assertIsNotNone(captured_env[0])
        assert captured_env[0] is not None
        self.assertIn(str(PROJECT_ROOT), captured_env[0]["PYTHONPATH"])


class TestStressHardwareSmoke(unittest.TestCase):
    @staticmethod
    def _run_until_done(cfg: stress_test.StressConfig, timeout_s: float = 15.0) -> stress_test.StressSnapshot:
        runner = stress_test.StressRunner(cfg)
        cpu_reader = cpu_control.CpuTelemetryReader()
        snap = runner.start()
        deadline = time.monotonic() + timeout_s
        while snap.state == "RUNNING" and time.monotonic() < deadline:
            time.sleep(0.25)
            gpu_tel = sensors.read_telemetry() if stress_test.needs_gpu(cfg.mode) else None
            cpu_tel = cpu_reader.read()
            snap = runner.poll(gpu_tel=gpu_tel, cpu_tel=cpu_tel)
        if snap.state == "RUNNING":
            snap = runner.stop("Test timeout")
        return snap

    def test_gpu_3d_shader_artifact_smoke(self) -> None:
        rnode = sensors.find_drm_render_node()
        if dgpu_lock.is_locked() or rnode is None or not os.access(rnode, os.R_OK | os.W_OK):
            self.skipTest("dGPU render node locked (Quiet/Battery) or inaccessible")
        snap = self._run_until_done(
            stress_test.StressConfig(mode="shader", duration_s=2, intensity="medium")
        )
        self.assertEqual(snap.state, "PASS", msg=f"Logs/reason: {snap.stop_reason}")
        self.assertIsNotNone(snap.renderer)
        assert snap.renderer is not None
        self.assertNotIn("llvmpipe", snap.renderer.lower())
        self.assertGreaterEqual(snap.gpu_passes, 1)
        self.assertGreater(snap.gpu_frames, 0)
        self.assertEqual(snap.artifact_pixels, 0)
        self.assertEqual(snap.gl_errors, 0)

    def test_gpu_vram_alu_smoke(self) -> None:
        rnode = sensors.find_drm_render_node()
        if dgpu_lock.is_locked() or rnode is None or not os.access(rnode, os.R_OK | os.W_OK):
            self.skipTest("dGPU render node locked (Quiet/Battery) or inaccessible")
        snap = self._run_until_done(
            stress_test.StressConfig(mode="vram", duration_s=2, intensity="medium", vram_mb=64)
        )
        self.assertEqual(snap.state, "PASS", msg=f"Logs/reason: {snap.stop_reason}")
        self.assertGreaterEqual(snap.gpu_passes, 1)
        self.assertEqual(snap.vram_errors, 0)
        self.assertEqual(snap.alu_errors, 0)
        self.assertEqual(snap.gl_errors, 0)

    def test_cpu_math_verify_smoke(self) -> None:
        snap = self._run_until_done(
            stress_test.StressConfig(mode="cpu", duration_s=2, intensity="medium")
        )
        self.assertEqual(snap.state, "PASS", msg=f"Logs/reason: {snap.stop_reason}")
        self.assertGreaterEqual(snap.cpu_passes, 1)
        self.assertEqual(snap.cpu_errors, 0)
        self.assertIsNotNone(snap.avg_cpu_clk_mhz)
        self.assertIsNotNone(snap.avg_cpu_vcore_mv)
        self.assertTrue(len(snap.series) >= 1)

    def test_cpu_single_core_burst_and_ram_modes(self) -> None:
        s1 = self._run_until_done(
            stress_test.StressConfig(mode="cpu_single", duration_s=2, intensity="medium")
        )
        self.assertEqual(s1.state, "PASS", msg=s1.stop_reason)
        self.assertEqual(s1.cpu_workers, 1)
        self.assertEqual(s1.cpu_errors, 0)

        sb = self._run_until_done(
            stress_test.StressConfig(mode="cpu_burst", duration_s=2, intensity="medium", threads=4)
        )
        self.assertEqual(sb.state, "PASS", msg=sb.stop_reason)
        self.assertEqual(sb.cpu_workers, 4)
        self.assertEqual(sb.cpu_errors, 0)

        sr = self._run_until_done(
            stress_test.StressConfig(mode="cpu_ram", duration_s=2, intensity="medium")
        )
        self.assertEqual(sr.state, "PASS", msg=sr.stop_reason)
        self.assertEqual(sr.cpu_errors, 0)


if __name__ == "__main__":
    unittest.main()
