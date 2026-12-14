"""Unit tests for GPU voltage offset Auto-Tune, journal crash safety, and session hooks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest import mock

from radeon5300m_uv import apply_helper, autotune, pptable, sensors, stress_test


_PASS = autotune.GateResult(passed=True, reason="OK", fps=100.0, avg_gpu_mhz=1210.0)
_LONG_PASS = autotune.GateResult(passed=True, reason="soak ok", fps=50.0, avg_gpu_mhz=1150.0)


class _FakeHooks:
    def __init__(
        self,
        outcomes: dict[float, autotune.GateResult],
        *,
        long_outcome: autotune.GateResult = _LONG_PASS,
        apply_raises: dict[float, BaseException] | None = None,
        gate_raises: dict[float, BaseException] | None = None,
        on_gate: dict[float, object] | None = None,
    ) -> None:
        self.outcomes = outcomes
        self.long_outcome = long_outcome
        self.apply_raises = apply_raises or {}
        self.gate_raises = gate_raises or {}
        self.on_gate = on_gate or {}
        self.applied: list[float] = []
        self.confirmed: list[float] = []
        self.reverted: list[float] = []
        self.long_gated: list[float] = []
        self.events: list[str] = []
        self._current: float | None = None
        self._live: float | None = None

    def apply(self, offset_mv: float) -> None:
        self.events.append(f"apply {offset_mv}")
        self._current = offset_mv
        self.applied.append(offset_mv)
        if offset_mv in self.apply_raises:
            raise self.apply_raises[offset_mv]

    def confirm(self) -> None:
        self.events.append("confirm")
        if self._current is not None:
            self.confirmed.append(self._current)
            self._live = self._current
            self._current = None

    def revert(self) -> None:
        self.events.append("revert")
        if self._current is not None:
            self.reverted.append(self._current)
            self._current = None

    def gate(self) -> autotune.GateResult:
        assert self._current is not None
        self.events.append("gate")
        cb = self.on_gate.get(self._current)
        if callable(cb):
            cb()
        if self._current in self.gate_raises:
            raise self.gate_raises[self._current]
        return self.outcomes.get(self._current, _PASS)

    def long_gate(self) -> autotune.GateResult:
        assert self._live is not None and self._current is None, "long gate must run confirmed"
        self.events.append("long_gate")
        self.long_gated.append(self._live)
        cb = self.on_gate.get("long")
        if callable(cb):
            cb()
        return self.long_outcome


class TestAutoTuneSearch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.journal_path = self.tmp_dir / "autotune_journal.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_stops_at_first_failure_and_adds_guard(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        hooks = _FakeHooks(
            {
                -40.0: autotune.GateResult(True, "ok", fps=100.0, avg_gpu_mhz=1220.0),
                -45.0: autotune.GateResult(True, "ok", fps=100.0, avg_gpu_mhz=1220.0),
                -50.0: autotune.GateResult(True, "ok", fps=99.5, avg_gpu_mhz=1215.0),
                -55.0: autotune.GateResult(False, "Shader artifact detected", fps=99.0, errors=4),
            }
        )
        journal = autotune.TuneJournal.load(self.journal_path)
        result = autotune.run_offset_search(base, hooks, journal)

        self.assertEqual(hooks.applied, [-40.0, -45.0, -50.0, -55.0, -35.0])
        self.assertEqual(hooks.confirmed, [-40.0, -45.0, -50.0, -35.0])
        self.assertEqual(hooks.reverted, [-55.0])
        self.assertEqual(hooks.long_gated, [-35.0])
        self.assertEqual(result.floor_offset_mv, -50.0)
        self.assertEqual(result.best_offset_mv, -35.0)
        self.assertTrue(result.long_gate_passed)
        assert result.config is not None
        self.assertEqual(result.config.static_voltage_offset_gfx_mv, -35.0)
        self.assertFalse(result.config.override_avfs_gb)

    def test_never_goes_below_limit(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-70.0)
        hooks = _FakeHooks({})
        journal = autotune.TuneJournal.load(self.journal_path)
        result = autotune.run_offset_search(base, hooks, journal)

        self.assertEqual(hooks.applied, [-70.0, -75.0, -80.0, -85.0, -70.0])
        self.assertGreaterEqual(min(hooks.applied), -85.0)
        self.assertEqual(result.floor_offset_mv, -85.0)
        self.assertEqual(result.best_offset_mv, -70.0)

    def test_unfinished_journal_step_counts_as_failed(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        j1 = autotune.TuneJournal.load(self.journal_path)
        j1.use_scope(autotune.journal_scope(base))
        j1.mark_result(-40.0, True, "PASS")
        j1.mark_result(-45.0, True, "PASS")
        # Simulate sudden power loss while -50.0 mV was in flight
        j1.mark_started(-50.0)

        j2 = autotune.TuneJournal.load(self.journal_path)
        j2.use_scope(autotune.journal_scope(base))
        self.assertTrue(j2.is_failed(-50.0))

        hooks = _FakeHooks({})
        result = autotune.run_offset_search(base, hooks, j2)

        self.assertEqual(hooks.applied, [-40.0, -45.0, -30.0])
        self.assertNotIn(-50.0, hooks.applied)
        self.assertEqual(result.floor_offset_mv, -45.0)
        self.assertEqual(result.best_offset_mv, -30.0)

    def test_performance_drop_counts_as_failure(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        hooks = _FakeHooks(
            {
                -40.0: autotune.GateResult(True, "ok", fps=100.0, avg_gpu_mhz=1220.0),
                -45.0: autotune.GateResult(True, "no artifact", fps=97.5, avg_gpu_mhz=1210.0),
            }
        )
        journal = autotune.TuneJournal.load(self.journal_path)
        result = autotune.run_offset_search(base, hooks, journal)

        self.assertEqual(result.floor_offset_mv, -40.0)
        self.assertEqual(result.best_offset_mv, -25.0)
        self.assertEqual(hooks.reverted, [-45.0])
        self.assertFalse(result.steps[-1].passed)
        self.assertIn("2%", result.steps[-1].reason)

    def test_clock_drop_below_1100_counts_as_failure(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        hooks = _FakeHooks(
            {
                -40.0: autotune.GateResult(True, "ok", fps=100.0, avg_gpu_mhz=1200.0),
                -45.0: autotune.GateResult(True, "ok", fps=100.0, avg_gpu_mhz=1080.0),
            }
        )
        journal = autotune.TuneJournal.load(self.journal_path)
        result = autotune.run_offset_search(base, hooks, journal)
        self.assertEqual(result.floor_offset_mv, -40.0)
        self.assertFalse(result.steps[-1].passed)

    def _preflight_ok(self, **overrides):
        probes = dict(
            running_games=[],
            ac_online=True,
            zonepowerd_active=True,
            hotspot_c=52.0,
            udmabuf_busy=False,
            override_avfs_active=False,
            override_marker=False,
        )
        probes.update(overrides)
        synced: list[bool] = []
        issues = autotune.preflight(sync_fn=lambda: synced.append(True), **probes)
        return issues, synced

    def test_preflight_blocks_game_battery_and_stopped_zonepowerd(self) -> None:
        issues, synced = self._preflight_ok(
            running_games=["RyGT"],
            ac_online=False,
            zonepowerd_active=False,
            hotspot_c=74.0,
            udmabuf_busy=True,
            override_avfs_active=True,
            override_marker=True,
        )
        self.assertEqual(
            issues,
            [
                "Close active game/3D processes first: RyGT.",
                "Connect AC power before running Auto-Tune (battery mode blocked).",
                "t2-zonepowerd.service is not active; start it before Auto-Tune.",
                "GPU hotspot is 74 C (>= 70 C); let it cool first.",
                "/dev/udmabuf is currently held open by another process (close RyGT).",
                autotune.OVERRIDE_BOOT_MESSAGE,
                "OverrideAvfsGb is currently active on the GPU; reboot cleanly before running Auto-Tune.",
            ],
        )
        self.assertEqual(synced, [])

        ok_issues, synced = self._preflight_ok()
        self.assertEqual(ok_issues, [])
        self.assertEqual(synced, [True])

    def test_preflight_each_probe_blocks_alone(self) -> None:
        cases = {
            "running_games": (["wineserver"], "Close active game/3D processes first: wineserver."),
            "ac_online": (None, "Connect AC power"),
            "zonepowerd_active": (None, "t2-zonepowerd.service is not active"),
            "hotspot_c": (70.0, "GPU hotspot is 70 C"),
            "udmabuf_busy": (True, "/dev/udmabuf is currently held open"),
            "override_avfs_active": (True, "OverrideAvfsGb is currently active"),
            "override_marker": (True, "full reboot"),
        }
        for probe, (value, needle) in cases.items():
            with self.subTest(probe=probe):
                issues, synced = self._preflight_ok(**{probe: (lambda v=value: v)})
                self.assertEqual(len(issues), 1, issues)
                self.assertIn(needle, issues[0])
                self.assertEqual(synced, [])

    def test_preflight_refuses_while_override_marker_exists(self) -> None:
        marker = self.tmp_dir / "override-applied"
        probes = dict(
            running_games=[],
            ac_online=True,
            zonepowerd_active=True,
            hotspot_c=50.0,
            udmabuf_busy=False,
            override_avfs_active=False,
        )
        with mock.patch.object(apply_helper, "OVERRIDE_MARKER_PATH", marker):
            self.assertEqual(autotune.preflight(sync_fn=lambda: None, **probes), [])
            marker.write_text("1\n", encoding="utf-8")
            issues = autotune.preflight(sync_fn=lambda: None, **probes)
        self.assertEqual(issues, [autotune.OVERRIDE_BOOT_MESSAGE])
        self.assertIn("full reboot", autotune.OVERRIDE_BOOT_MESSAGE)

    def test_preflight_live_override_probe_still_checked(self) -> None:
        issues, _ = self._preflight_ok(override_avfs_active=True, override_marker=False)
        self.assertEqual(
            issues,
            ["OverrideAvfsGb is currently active on the GPU; reboot cleanly before running Auto-Tune."],
        )

    def test_preflight_fails_closed_on_missing_hotspot_while_awake(self) -> None:
        issues, synced = self._preflight_ok(hotspot_c=lambda: None)
        self.assertEqual(len(issues), 1)
        self.assertIn("hotspot temperature is unreadable", issues[0])
        self.assertEqual(synced, [])
        asleep, synced = self._preflight_ok(hotspot_c=lambda: autotune.GPU_ASLEEP)
        self.assertEqual(asleep, [])
        self.assertEqual(synced, [True])

    def test_default_hotspot_probe_distinguishes_sleep_from_missing(self) -> None:
        with mock.patch.object(
            autotune.sensors, "read_telemetry", return_value=sensors.GpuTelemetry(is_sleeping=True)
        ):
            self.assertIs(autotune._read_gpu_hotspot_c(), autotune.GPU_ASLEEP)
        with mock.patch.object(
            autotune.sensors,
            "read_telemetry",
            return_value=sensors.GpuTelemetry(is_sleeping=False, temp_junction_c=None),
        ):
            self.assertIsNone(autotune._read_gpu_hotspot_c())

    def test_clock_floor_fails_closed_when_clock_missing(self) -> None:
        ok, reason = autotune.evaluate_gate(
            autotune.GateResult(True, "ok", fps=100.0, avg_gpu_mhz=None), None
        )
        self.assertFalse(ok)
        self.assertIn("clock", reason.lower())

    def test_override_is_never_enabled(self) -> None:
        stock_bytes = pptable.load_stock_bytes()
        dirty_base = pptable.TuningConfig(
            max_voltage_gfx_mv=820.0,
            static_voltage_offset_gfx_mv=-40.0,
            max_gfx_clock_mhz=1350,
            override_avfs_gb=True,
            avfs_gb_a=0.1,
            avfs_gb_b=-0.04,
            avfs_gb_c=0.75,
        )

        # Verify search clears override_avfs_gb and clamps max_gfx_clock_mhz <= 1250
        journal = autotune.TuneJournal.load(self.journal_path)
        hooks = _FakeHooks({-45.0: autotune.GateResult(False, "fail")})
        res = autotune.run_offset_search(dirty_base, hooks, journal)
        assert res.config is not None
        self.assertFalse(res.config.override_avfs_gb)
        self.assertLessEqual(res.config.max_gfx_clock_mhz, 1250)

        # Verify SessionTuneHooks builds tables with override_avfs_gb=False
        captured: list[bytes] = []

        class _MockClient:
            def apply_table(self, raw: bytes) -> str:
                captured.append(raw)
                return pptable.sha256_hex(raw)

            def confirm_step(self) -> None:
                pass

            def abort_step(self) -> None:
                pass

        session_hooks = autotune.SessionTuneHooks(
            _MockClient(),  # type: ignore[arg-type]
            stock_bytes,
            dirty_base,
        )
        session_hooks.apply(-45.0)
        parsed = pptable.parse_pp_table(captured[0])
        self.assertFalse(parsed.override_avfs_gb)
        self.assertEqual(parsed.static_voltage_offset_gfx_mv, -45.0)
        self.assertEqual(parsed.max_gfx_clock_mhz, 1250)

    # --- mandatory long gate ---

    def test_long_gate_failure_gives_no_config(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        hooks = _FakeHooks(
            {-50.0: autotune.GateResult(False, "artifact", errors=1)},
            long_outcome=autotune.GateResult(False, "combined FAIL", fps=40.0, avg_gpu_mhz=1150.0, errors=2),
        )
        journal = autotune.TuneJournal.load(self.journal_path)
        result = autotune.run_offset_search(base, hooks, journal)
        self.assertEqual(result.floor_offset_mv, -45.0)
        self.assertEqual(result.best_offset_mv, -30.0)
        self.assertEqual(hooks.long_gated, [-30.0])
        self.assertIsNone(result.config)
        self.assertIs(result.long_gate_passed, False)
        self.assertIn("combined FAIL", result.long_gate_reason)
        self.assertEqual(journal.status_of(-30.0, phase="long"), "failed")

    def test_long_gate_judges_stability_only(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-80.0)
        failing = (
            (autotune.GateResult(True, "ok", fps=50.0, avg_gpu_mhz=1200.0, errors=1), "error"),
            (autotune.GateResult(False, "Thermal Emergency Auto-Stop: GPU Hotspot", fps=50.0), "hotspot"),
            (autotune.GateResult(False, "Combined soak ended FAIL", fps=50.0), "fail"),
        )
        for idx, (long_res, needle) in enumerate(failing):
            with self.subTest(long_res=long_res):
                hooks = _FakeHooks({}, long_outcome=long_res)
                result = autotune.run_offset_search(
                    base, hooks, autotune.TuneJournal.load(self.tmp_dir / f"jf-{idx}.json")
                )
                self.assertIsNone(result.config)
                self.assertIs(result.long_gate_passed, False)
                self.assertIn(needle, result.long_gate_reason.lower())

    def test_long_gate_has_no_clock_floor(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-80.0)
        for idx, mhz in enumerate((1000.0, 1002.0, None)):
            with self.subTest(mhz=mhz):
                long_res = autotune.GateResult(True, "soak ok", fps=45.0, avg_gpu_mhz=mhz, errors=0)
                hooks = _FakeHooks({}, long_outcome=long_res)
                result = autotune.run_offset_search(
                    base, hooks, autotune.TuneJournal.load(self.tmp_dir / f"jc-{idx}.json")
                )
                self.assertIs(result.long_gate_passed, True)
                assert result.config is not None
                self.assertEqual(result.config.static_voltage_offset_gfx_mv, -70.0)

    def test_step_gate_keeps_clock_floor(self) -> None:
        ok, reason = autotune.evaluate_gate(
            autotune.GateResult(True, "ok", fps=100.0, avg_gpu_mhz=1000.0), None
        )
        self.assertFalse(ok)
        self.assertIn("1100", reason)

    def test_soak_check_fails_on_runner_state_and_kernel_errors(self) -> None:
        class _Runner:
            def __init__(self, cfg, *, final_state="PASS", kernel=(), clk=1000.0) -> None:
                self.snap = stress_test.StressSnapshot(state="RUNNING", mode=cfg.mode)
                self._final = final_state
                self._kernel = list(kernel)
                self._clk = clk
                self.n = 0

            def start(self):
                return self.snap

            def poll(self, **_kw):
                self.n += 1
                s = self.snap
                s.elapsed_s = self.n * 0.5
                s.gpu_frames = self.n * 25
                s.live_gpu_clk_mhz = int(self._clk)
                s.avg_gpu_clk_mhz = self._clk
                if self.n >= 4:
                    s.state = self._final
                    s.kernel_errors = list(self._kernel)
                    if self._final == "THERMAL_STOP":
                        s.stop_reason = "Thermal Emergency Auto-Stop: GPU Hotspot reached 103.0°C"
                return s

            def stop(self, reason=""):
                self.snap.state = "ABORTED"
                return self.snap

        def run(**kw):
            return autotune.run_soak_check(
                2, runner_factory=lambda cfg: _Runner(cfg, **kw), sleep=lambda _s: None
            )

        ok = run()
        self.assertTrue(ok.passed, ok.reason)
        self.assertEqual(ok.errors, 0)
        thermal = run(final_state="THERMAL_STOP")
        self.assertFalse(thermal.passed)
        self.assertIn("Hotspot", thermal.reason)
        kernel = run(kernel=["amdgpu: ring gfx timeout"])
        self.assertFalse(kernel.passed)
        self.assertGreater(kernel.errors, 0)
        self.assertFalse(autotune.evaluate_long_gate(kernel)[0])
        self.assertFalse(autotune.evaluate_long_gate(thermal)[0])
        self.assertTrue(autotune.evaluate_long_gate(ok)[0])

    def test_long_gate_runs_on_confirmed_guarded_table(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-80.0)
        hooks = _FakeHooks({})
        long_events: list[str] = []
        hooks.on_gate["long"] = lambda: long_events.append(str(hooks._live))
        result = autotune.run_offset_search(base, hooks, autotune.TuneJournal.load(self.journal_path))
        self.assertEqual(hooks.events[-3:], ["apply -70.0", "confirm", "long_gate"])
        self.assertEqual(long_events, ["-70.0"])
        assert result.config is not None
        self.assertEqual(result.config.static_voltage_offset_gfx_mv, -70.0)

    def test_previous_long_gate_failure_blocks_rerun(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-80.0)
        for idx, (offset, record) in enumerate(((-70.0, "started"), (-55.0, "failed"))):
            with self.subTest(record=record):
                path = self.tmp_dir / f"jl-{idx}.json"
                j1 = autotune.TuneJournal.load(path)
                j1.use_scope(autotune.journal_scope(base))
                if record == "started":
                    j1.mark_started(offset, phase="long")  # power lost during the long gate
                else:
                    j1.mark_result(offset, False, "combined FAIL", phase="long")
                hooks = _FakeHooks({})
                result = autotune.run_offset_search(base, hooks, autotune.TuneJournal.load(path))
                # Refused before the ~10 minutes of step gates, not after them.
                self.assertEqual(hooks.applied, [])
                self.assertEqual(hooks.long_gated, [])
                self.assertEqual(result.steps, [])
                self.assertIsNone(result.config)
                self.assertIs(result.long_gate_passed, False)
                self.assertIn("Reset Auto-Tune history", result.long_gate_reason)
                self.assertIn(f"{offset:+.0f} mV", result.long_gate_reason)
                self.assertEqual(
                    autotune.long_gate_block_reason(autotune.TuneJournal.load(path), base),
                    result.long_gate_reason,
                )

    def test_passed_long_gate_record_does_not_block(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-80.0)
        j1 = autotune.TuneJournal.load(self.journal_path)
        j1.use_scope(autotune.journal_scope(base))
        j1.mark_result(-70.0, True, "PASS", phase="long")
        self.assertIsNone(autotune.long_gate_block_reason(j1, base))
        hooks = _FakeHooks({})
        result = autotune.run_offset_search(base, hooks, autotune.TuneJournal.load(self.journal_path))
        self.assertIsNotNone(result.config)
        # A record for another base does not block this one.
        other = replace(pptable.PRESETS["balanced"].config, static_voltage_offset_gfx_mv=-80.0)
        j2 = autotune.TuneJournal.load(self.journal_path)
        j2.use_scope(autotune.journal_scope(other))
        j2.mark_started(-70.0, phase="long")
        self.assertIsNone(autotune.long_gate_block_reason(autotune.TuneJournal.load(self.journal_path), base))

    def test_no_passing_step_returns_no_config(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        hooks = _FakeHooks({-40.0: autotune.GateResult(False, "artifact", errors=3)})
        result = autotune.run_offset_search(base, hooks, autotune.TuneJournal.load(self.journal_path))
        self.assertIsNone(result.floor_offset_mv)
        self.assertIsNone(result.best_offset_mv)
        self.assertIsNone(result.config)
        self.assertEqual(hooks.applied, [-40.0])
        self.assertEqual(hooks.long_gated, [])

    def test_stop_during_long_gate_gives_no_config(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-80.0)
        stop = threading.Event()
        hooks = _FakeHooks({}, long_outcome=autotune.GateResult(False, "Soak aborted by user"))
        hooks.on_gate["long"] = stop.set
        journal = autotune.TuneJournal.load(self.journal_path)
        result = autotune.run_offset_search(base, hooks, journal, stop_event=stop)
        self.assertTrue(result.aborted)
        self.assertIsNone(result.config)
        self.assertIsNone(journal.status_of(-70.0, phase="long"))

    # --- journal: scope, infrastructure errors, stops, reset ---

    def test_journal_is_scoped_to_base_config(self) -> None:
        gaming = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        balanced = replace(pptable.PRESETS["balanced"].config, static_voltage_offset_gfx_mv=-40.0)
        self.assertNotEqual(autotune.journal_scope(gaming), autotune.journal_scope(balanced))
        # The start offset is not part of the scope: crash records must survive a new start.
        self.assertEqual(
            autotune.journal_scope(gaming),
            autotune.journal_scope(replace(gaming, static_voltage_offset_gfx_mv=-30.0)),
        )
        j = autotune.TuneJournal.load(self.journal_path)
        j.use_scope(autotune.journal_scope(gaming))
        j.mark_result(-45.0, False, "artifact")

        hooks = _FakeHooks({})
        res = autotune.run_offset_search(balanced, hooks, autotune.TuneJournal.load(self.journal_path))
        self.assertIn(-45.0, hooks.applied)
        self.assertIsNotNone(res.config)

        hooks2 = _FakeHooks({})
        res2 = autotune.run_offset_search(gaming, hooks2, autotune.TuneJournal.load(self.journal_path))
        self.assertEqual(hooks2.applied, [-40.0, -25.0])
        self.assertEqual(res2.floor_offset_mv, -40.0)

    def _assert_infra_error_clears_step(self, *, where: str, exc: BaseException) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        path = self.tmp_dir / f"j-{where}-{type(exc).__name__}.json"
        kwargs = {"apply_raises" if where == "apply" else "gate_raises": {-45.0: exc}}
        hooks = _FakeHooks({}, **kwargs)
        journal = autotune.TuneJournal.load(path)
        with self.assertRaises(type(exc)):
            autotune.run_offset_search(base, hooks, journal)
        self.assertEqual(hooks.reverted, [-45.0])
        self.assertEqual(hooks.long_gated, [])
        reloaded = autotune.TuneJournal.load(path)
        reloaded.use_scope(autotune.journal_scope(base))
        self.assertEqual(reloaded.status_of(-40.0), "passed")
        self.assertIsNone(reloaded.status_of(-45.0))
        self.assertFalse(reloaded.is_failed(-45.0))

        # The next run tests -45 mV again instead of stopping on a poisoned entry.
        hooks2 = _FakeHooks({})
        result = autotune.run_offset_search(base, hooks2, autotune.TuneJournal.load(path))
        self.assertIn(-45.0, hooks2.applied)
        self.assertIsNotNone(result.config)

    def test_infrastructure_errors_remove_step_entry(self) -> None:
        errors: list[BaseException] = [
            RuntimeError("pkexec authentication canceled"),
            RuntimeError("Helper session exited early (code 1)"),
            TimeoutError("Timed out waiting for applied-2"),
            apply_helper.SessionRefused("Another GPU tuning session is already running."),
            ValueError("Request rejected: table failed validation"),
        ]
        for exc in errors:
            for where in ("apply", "gate"):
                with self.subTest(exc=repr(exc), where=where):
                    self._assert_infra_error_clears_step(where=where, exc=exc)

    def test_user_stop_removes_step_entry(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        stop = threading.Event()
        hooks = _FakeHooks(
            {-45.0: autotune.GateResult(False, "Aborted by user")},
            on_gate={-45.0: stop.set},
        )
        journal = autotune.TuneJournal.load(self.journal_path)
        result = autotune.run_offset_search(base, hooks, journal, stop_event=stop)
        self.assertTrue(result.aborted)
        self.assertIsNone(result.config)
        self.assertEqual(hooks.reverted, [-45.0])
        reloaded = autotune.TuneJournal.load(self.journal_path)
        reloaded.use_scope(autotune.journal_scope(base))
        self.assertIsNone(reloaded.status_of(-45.0))
        self.assertEqual(result.steps[-1].reason, "Aborted by user")

    def test_gate_verdict_failure_is_kept(self) -> None:
        base = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-40.0)
        hooks = _FakeHooks({-45.0: autotune.GateResult(False, "VRAM error", errors=2)})
        autotune.run_offset_search(base, hooks, autotune.TuneJournal.load(self.journal_path))
        reloaded = autotune.TuneJournal.load(self.journal_path)
        reloaded.use_scope(autotune.journal_scope(base))
        self.assertEqual(reloaded.status_of(-45.0), "failed")

    def test_journal_clear_resets_history(self) -> None:
        j = autotune.TuneJournal.load(self.journal_path)
        j.use_scope("a")
        j.mark_result(-45.0, False, "artifact")
        j.use_scope("b")
        j.mark_started(-50.0)
        self.assertTrue(self.journal_path.exists())
        j.clear()
        self.assertFalse(self.journal_path.exists())
        fresh = autotune.TuneJournal.load(self.journal_path)
        for scope in ("a", "b"):
            fresh.use_scope(scope)
            self.assertFalse(fresh.is_failed(-45.0))
            self.assertFalse(fresh.is_failed(-50.0))
        j.clear()  # clearing twice is fine

    def test_missing_journal_loads_empty(self) -> None:
        j = autotune.TuneJournal.load(self.tmp_dir / "absent.json")
        self.assertEqual(j.scopes, {})

    def test_corrupt_or_unreadable_journal_refuses_to_load(self) -> None:
        cases = {
            "not-json": "{not json",
            "list": "[]",
            "scopes-not-dict": json.dumps({"version": 2, "scopes": []}),
            "scope-not-dict": json.dumps({"version": 2, "scopes": {"a": 3}}),
            "entry-not-dict": json.dumps({"version": 2, "scopes": {"a": {"-40.0": "failed"}}}),
            "unknown-version": json.dumps({"version": 9, "scopes": {}}),
            "v1-entries-not-dict": json.dumps({"version": 1, "entries": []}),
            "binary": b"\xff\xfe\x00garbage",
        }
        for name, content in cases.items():
            with self.subTest(case=name):
                path = self.tmp_dir / f"{name}.json"
                if isinstance(content, bytes):
                    path.write_bytes(content)
                else:
                    path.write_text(content, encoding="utf-8")
                with self.assertRaises(autotune.JournalError) as ctx:
                    autotune.TuneJournal.load(path)
                self.assertIn("Reset Auto-Tune history", str(ctx.exception))
                self.assertEqual(path.exists(), True)  # never silently replaced
        unreadable = self.tmp_dir / "dir-journal.json"
        unreadable.mkdir()
        with self.assertRaises(autotune.JournalError) as ctx:
            autotune.TuneJournal.load(unreadable)
        self.assertIn("Reset Auto-Tune history", str(ctx.exception))

    def test_reset_journal_clears_a_corrupt_file(self) -> None:
        self.journal_path.write_text("{not json", encoding="utf-8")
        autotune.reset_journal(self.journal_path)
        self.assertFalse(self.journal_path.exists())
        self.assertEqual(autotune.TuneJournal.load(self.journal_path).scopes, {})
        autotune.reset_journal(self.journal_path)  # missing file is fine

    def test_legacy_unscoped_journal_keeps_only_crash_leftovers(self) -> None:
        self.journal_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "entries": {
                        "-40.0": {"offset_mv": -40.0, "status": "failed", "reason": "pkexec authentication canceled"},
                        "-60.0": {"offset_mv": -60.0, "status": "started", "reason": "step in progress"},
                    },
                }
            ),
            encoding="utf-8",
        )
        j = autotune.TuneJournal.load(self.journal_path)
        j.use_scope(autotune.journal_scope(pptable.PRESETS["balanced"].config))
        self.assertFalse(j.is_failed(-40.0))
        self.assertTrue(j.is_failed(-60.0))

    def test_session_client_roundtrip_and_cancel_restores_original(self) -> None:
        stock_bytes = pptable.load_stock_bytes()
        original_bytes = pptable.apply_config_to_bytes(stock_bytes, pptable.PRESETS["balanced"].config)
        target_pp = self.tmp_dir / "pp_table"
        target_pp.write_bytes(original_bytes)

        session_dir = self.tmp_dir / "session"
        session_dir.mkdir(mode=0o700)
        errors: list[BaseException] = []
        rc_box: list[int] = []

        def run_server() -> None:
            try:
                rc = apply_helper.serve_session(
                    session_dir,
                    target_pp,
                    stock_bytes,
                    original_bytes,
                    os.getuid(),
                    idle_timeout=10.0,
                    step_timeout=10.0,
                    poll_interval=0.01,
                )
                rc_box.append(rc)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=run_server, daemon=True)
        thread.start()

        client = autotune.PrivilegedSessionClient(
            session_dir,
            poll_interval_s=0.01,
            timeout_s=5.0,
            cleanup_dir=False,
        )
        hooks = autotune.SessionTuneHooks(
            client,
            stock_bytes,
            pptable.PRESETS["gaming"].config,
        )
        hooks.apply(-40.0)
        self.assertEqual(pptable.parse_pp_table(target_pp.read_bytes()).static_voltage_offset_gfx_mv, -40.0)
        hooks.confirm()

        hooks.apply(-45.0)
        self.assertEqual(pptable.parse_pp_table(target_pp.read_bytes()).static_voltage_offset_gfx_mv, -45.0)
        hooks.revert()
        # Reverted to confirmed -40 mV table
        self.assertEqual(pptable.parse_pp_table(target_pp.read_bytes()).static_voltage_offset_gfx_mv, -40.0)

        # Canceling restores original_bytes (Balanced) and returns exit code 2
        rc = client.cancel()
        thread.join(timeout=3.0)
        self.assertEqual(errors, [])
        self.assertEqual(rc_box, [2])
        self.assertEqual(rc, 2)
        self.assertEqual(target_pp.read_bytes(), original_bytes)

    def test_save_autotuned_profile_writes_user_profile(self) -> None:
        cfg = replace(pptable.PRESETS["gaming"].config, static_voltage_offset_gfx_mv=-35.0)
        prof_dir = self.tmp_dir / "profiles"
        saved = autotune.save_autotuned_profile(cfg, day=date(2026, 11, 24), directory=prof_dir)
        self.assertEqual(saved.name, "Auto-Tuned 2026-11-24.json")
        name, loaded = pptable.load_profile_json(saved)
        self.assertEqual(name, "Auto-Tuned 2026-11-24")
        self.assertEqual(loaded.static_voltage_offset_gfx_mv, -35.0)
        data = json.loads(saved.read_text(encoding="utf-8"))
        self.assertFalse(data["config"]["override_avfs_gb"])



class TestPrivilegedSessionClient(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.session_dir = self.tmp_dir / "session"
        self.session_dir.mkdir(mode=0o700)
        self.table = pptable.apply_config_to_bytes(
            pptable.load_stock_bytes(), pptable.PRESETS["gaming"].config
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _client(self, **kwargs) -> autotune.PrivilegedSessionClient:
        kwargs.setdefault("poll_interval_s", 0.01)
        kwargs.setdefault("timeout_s", 2.0)
        kwargs.setdefault("cleanup_dir", False)
        return autotune.PrivilegedSessionClient(self.session_dir, **kwargs)

    def _fake_helper(self, name: str, writes: list[tuple[float, bytes]], wait_for: str = "request-1.bin"):
        """Write `name` in chunks after `wait_for` appears, like a slow helper would."""

        def run() -> None:
            deadline = time.monotonic() + 5.0
            while not (self.session_dir / wait_for).exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            fd = os.open(str(self.session_dir / name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                for delay, chunk in writes:
                    time.sleep(delay)
                    os.write(fd, chunk)
            finally:
                os.close(fd)

        th = threading.Thread(target=run, daemon=True)
        th.start()
        return th

    def test_apply_table_returns_matching_sha_after_status_fills(self) -> None:
        sha = pptable.sha256_hex(self.table)
        th = self._fake_helper("applied-1", [(0.0, b""), (0.15, sha[:10].encode()), (0.1, (sha[10:] + "\n").encode())])
        client = self._client()
        self.assertEqual(client.apply_table(self.table), sha)
        th.join(timeout=2.0)

    def test_apply_table_rejects_sha_mismatch(self) -> None:
        wrong = "0" * 64
        th = self._fake_helper("applied-1", [(0.0, (wrong + "\n").encode())])
        client = self._client()
        with self.assertRaisesRegex(RuntimeError, "SHA"):
            client.apply_table(self.table)
        th.join(timeout=2.0)
        # The mismatching step stays active so revert() can still ask for an abort.
        self.assertEqual(client._active_step, 1)

    def test_apply_table_times_out_on_empty_status(self) -> None:
        th = self._fake_helper("applied-1", [(0.0, b"")])
        client = self._client(timeout_s=0.3)
        with self.assertRaises(TimeoutError):
            client.apply_table(self.table)
        th.join(timeout=2.0)

    def _applied_client(self) -> autotune.PrivilegedSessionClient:
        sha = pptable.sha256_hex(self.table)
        th = self._fake_helper("applied-1", [(0.0, (sha + "\n").encode())])
        client = self._client(abort_timeout_s=0.5)
        client.apply_table(self.table)
        th.join(timeout=2.0)
        return client

    def test_abort_step_accepts_revert_status(self) -> None:
        client = self._applied_client()
        th = self._fake_helper("reverted-1", [(0.05, b"revert\n")], wait_for="abort-1")
        client.abort_step()
        th.join(timeout=2.0)
        self.assertIsNone(client._active_step)

    def test_abort_step_raises_on_power_cap_failure(self) -> None:
        client = self._applied_client()
        th = self._fake_helper("reverted-1", [(0.0, b"revert (power1_cap_failed)\n")], wait_for="abort-1")
        with self.assertRaisesRegex(RuntimeError, "power1_cap"):
            client.abort_step()
        th.join(timeout=2.0)

    def test_abort_step_raises_on_unexpected_status(self) -> None:
        client = self._applied_client()
        th = self._fake_helper("reverted-1", [(0.0, b"finish\n")], wait_for="abort-1")
        with self.assertRaises(RuntimeError):
            client.abort_step()
        th.join(timeout=2.0)

    def test_abort_step_honors_its_timeout(self) -> None:
        client = self._applied_client()
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            client.abort_step()
        self.assertLess(time.monotonic() - start, 1.5)

    def test_controls_after_cancel_do_not_recreate_session_dir(self) -> None:
        client = self._applied_client()
        client.cleanup_dir = True
        self.assertEqual(client.cancel(), 2)
        self.assertFalse(self.session_dir.exists())
        with self.assertRaises(RuntimeError):
            client.confirm_step()
        client.abort_step()  # cancel already restored the original table
        client.ping()
        self.assertFalse(self.session_dir.exists())

    def test_late_control_write_after_dir_removal_does_not_recreate_it(self) -> None:
        client = self._applied_client()
        shutil.rmtree(self.session_dir)
        with self.assertRaises(OSError):
            client.confirm_step()
        self.assertFalse(self.session_dir.exists())

    def test_helper_output_is_drained_while_it_runs(self) -> None:
        script = (
            "import sys\n"
            "sys.stdout.write('o' * 300000); sys.stdout.flush()\n"
            "sys.stderr.write('e' * 300000 + 'TAIL-MARK'); sys.stderr.flush()\n"
            "sys.exit(3)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        try:
            client = self._client(proc=proc)
            self.assertEqual(proc.wait(timeout=10.0), 3)
            with self.assertRaisesRegex(RuntimeError, "TAIL-MARK"):
                client._check_proc_alive()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_session_hooks_long_gate_pings_session(self) -> None:
        pings: list[int] = []

        class _Client:
            def ping(self) -> None:
                pings.append(1)

        stop = threading.Event()
        seen: dict[str, object] = {}

        def fake_long(*, stop_event, on_heartbeat):
            seen["stop"] = stop_event
            on_heartbeat()
            on_heartbeat()
            return autotune.GateResult(True, "ok", fps=50.0, avg_gpu_mhz=1150.0)

        hooks = autotune.SessionTuneHooks(
            _Client(),  # type: ignore[arg-type]
            pptable.load_stock_bytes(),
            pptable.PRESETS["gaming"].config,
            stop_event=stop,
            long_gate_fn=fake_long,
        )
        res = hooks.long_gate()
        self.assertTrue(res.passed)
        self.assertEqual(pings, [1, 1])
        self.assertIs(seen["stop"], stop)


if __name__ == "__main__":
    unittest.main()
