"""GUI helpers and builder groups for Auto-Tune Voltage, V/F measurement, and Preset Comparison."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango  # noqa: E402

from radeon5300m_uv import (  # noqa: E402
    apply_helper,
    autotune,
    benchmark,
    pptable,
    stress_test,
    vf_probe,
)


def benchmark_history_entries(
    history: Sequence[dict[str, Any]],
) -> list[tuple[str, benchmark.BenchResult]]:
    """Extract stored benchmark results (ignoring older stress entries without `perf`)."""
    out: list[tuple[str, benchmark.BenchResult]] = []
    for item in history:
        if not isinstance(item, dict):
            continue
        perf = item.get("perf")
        if not isinstance(perf, dict):
            continue
        res = benchmark.result_from_perf(perf)
        if res is None:
            continue
        ts = str(item.get("timestamp") or "--:--")
        label = f"{ts} | {res.mode.upper()} | {res.preset} ({res.score:.1f})"
        out.append((label, res))
    return out


def format_comparison_summary(
    a: benchmark.BenchResult,
    b: benchmark.BenchResult,
) -> tuple[str, str, str]:
    """Return (headline, detail, status_kind) comparing run A vs run B."""
    if a.mode != b.mode:
        return (
            f"Mode mismatch ({a.mode} vs {b.mode})",
            "Select two Benchmark Mode runs with the same test target to compare them.",
            "noncomparable",
        )

    cmp_res = benchmark.compare_results(a, b)
    if not cmp_res.comparable:
        headline = "Not Comparable (Different Thermal / SMC State)"
        kind = "noncomparable"
    elif cmp_res.winner == "a":
        headline = f"Winner: A — {a.preset}"
        kind = "winner"
    elif cmp_res.winner == "b":
        headline = f"Winner: B — {b.preset}"
        kind = "winner"
    else:
        headline = "Tie (No Decisive Difference)"
        kind = "tie"

    metrics_parts = [
        f"Score {a.score:.1f} vs {b.score:.1f}",
        f"1% low {a.fps_1pct_low:.1f} vs {b.fps_1pct_low:.1f} FPS",
    ]
    if a.avg_gpu_mhz is not None and b.avg_gpu_mhz is not None:
        metrics_parts.append(f"Clock {a.avg_gpu_mhz:.0f} vs {b.avg_gpu_mhz:.0f} MHz")
    metrics_parts.append(f"plimit {a.plimit_pct:.0f}% vs {b.plimit_pct:.0f}%")
    if a.start_zone_limit_w is not None and b.start_zone_limit_w is not None:
        metrics_parts.append(
            f"Start PZ0E {a.start_zone_limit_w:.1f} vs {b.start_zone_limit_w:.1f} W"
        )

    reasons_txt = "; ".join(cmp_res.reasons) if cmp_res.reasons else "Completed comparison."
    detail = f"{' | '.join(metrics_parts)}. {reasons_txt}"
    return headline, detail, kind


def format_autotune_step(
    step_idx: int,
    total_steps: int,
    offset_mv: float,
    record: autotune.StepRecord | None,
) -> str:
    if record is None:
        return f"Step {step_idx}/{total_steps}: Testing {offset_mv:+.0f} mV (shader + transient gate)..."
    state = "PASS" if record.passed else "FAIL"
    fps_txt = f", {record.fps:.1f} FPS" if record.fps > 0 else ""
    clk_txt = f", {record.avg_gpu_mhz:.0f} MHz" if record.avg_gpu_mhz is not None else ""
    return (
        f"Step {step_idx}/{total_steps}: {offset_mv:+.0f} mV -> {state}"
        f"{fps_txt}{clk_txt} ({record.reason})"
    )


def needs_two_runs(n_entries: int, idx_a: int, idx_b: int) -> bool:
    """True when there are not two distinct runs to compare (same run picked as A and B)."""
    return n_entries < 2 or idx_a == idx_b


def abort_autotune(at_state: dict[str, Any], wait_s: float = 0.0) -> None:
    """Stop Auto-Tune on window close: set the stop event, send `cancel` only.

    `cancel()` waits for the helper to restore the original table and exit, and
    removes the session directory only after that. It never sends abort-N or finish.
    """
    ev = at_state.get("stop_event")
    if isinstance(ev, threading.Event):
        ev.set()
    sess = at_state.get("session")
    if sess is not None:
        try:
            sess.cancel()
        except Exception:
            pass
        at_state["session"] = None
    th = at_state.get("thread")
    if wait_s > 0.0 and isinstance(th, threading.Thread) and th.is_alive():
        th.join(timeout=wait_s)


def vf_measure_refusal() -> str | None:
    """Refusal message while an override was applied this boot (the V/F curve is pinned)."""
    return apply_helper.override_boot_refusal("a V/F measurement")


def build_compare_group(window: Any) -> Adw.PreferencesGroup:
    """Build Preset Benchmark Comparison group on the Stress Test tab."""
    grp = Adw.PreferencesGroup(
        title="Preset Benchmark Comparison",
        description="Enable Benchmark Mode above on two runs (e.g. Balanced vs Gaming), then compare score, 1% low, and SMC state.",
    )

    btn_refresh = Gtk.Button(label="Refresh")
    btn_refresh.set_valign(Gtk.Align.CENTER)
    grp.set_header_suffix(btn_refresh)

    drop_a = Gtk.DropDown(model=Gtk.StringList.new(["No benchmark runs yet"]))
    drop_a.set_valign(Gtk.Align.CENTER)
    drop_a.set_hexpand(True)
    drop_a.set_size_request(220, -1)
    row_a = Adw.ActionRow(title="Baseline Run (A)", subtitle="Older or reference run")
    row_a.add_suffix(drop_a)
    grp.add(row_a)

    drop_b = Gtk.DropDown(model=Gtk.StringList.new(["No benchmark runs yet"]))
    drop_b.set_valign(Gtk.Align.CENTER)
    drop_b.set_hexpand(True)
    drop_b.set_size_request(220, -1)
    row_b = Adw.ActionRow(title="Candidate Run (B)", subtitle="Newer run to evaluate against A")
    row_b.add_suffix(drop_b)
    grp.add(row_b)

    pill = Gtk.Label(label="IDLE")
    pill.add_css_class("live-badge")
    pill.add_css_class("live-badge-same")
    pill.set_valign(Gtk.Align.CENTER)

    verdict_row = Adw.ActionRow(
        title="Comparison Verdict",
        subtitle="Need at least two Benchmark Mode runs of the same mode.",
    )
    verdict_row.add_suffix(pill)
    grp.add(verdict_row)

    state: dict[str, Any] = {"entries": [], "syncing": False}

    def _update_verdict() -> None:
        entries: list[tuple[str, benchmark.BenchResult]] = state["entries"]
        pill.remove_css_class("live-badge-active")
        pill.remove_css_class("live-badge-diff")
        pill.remove_css_class("live-badge-same")
        ia = min(len(entries) - 1, max(0, int(drop_a.get_selected()))) if entries else 0
        ib = min(len(entries) - 1, max(0, int(drop_b.get_selected()))) if entries else 0
        if needs_two_runs(len(entries), ia, ib):
            verdict_row.set_title("Comparison Verdict")
            verdict_row.set_subtitle(
                "Need at least two stored Benchmark Mode runs of the same mode."
            )
            pill.set_text("NEED 2 RUNS")
            pill.add_css_class("live-badge-same")
            return

        headline, detail, kind = format_comparison_summary(entries[ia][1], entries[ib][1])
        verdict_row.set_title(GLib.markup_escape_text(headline, -1))
        verdict_row.set_subtitle(GLib.markup_escape_text(detail, -1))
        if kind == "winner":
            pill.set_text("WINNER")
            pill.add_css_class("live-badge-active")
        elif kind == "noncomparable":
            pill.set_text("NOT COMPARABLE")
            pill.add_css_class("live-badge-diff")
        else:
            pill.set_text("TIE")
            pill.add_css_class("live-badge-same")

    def _refresh() -> None:
        state["syncing"] = True
        try:
            entries = benchmark_history_entries(stress_test.load_stress_history())
            state["entries"] = entries
            if not entries:
                drop_a.set_model(Gtk.StringList.new(["No benchmark runs yet"]))
                drop_b.set_model(Gtk.StringList.new(["No benchmark runs yet"]))
                drop_a.set_sensitive(False)
                drop_b.set_sensitive(False)
                return

            labels = [lbl for lbl, _res in entries]
            drop_a.set_model(Gtk.StringList.new(labels))
            drop_b.set_model(Gtk.StringList.new(labels))
            drop_a.set_sensitive(True)
            drop_b.set_sensitive(True)

            newest_mode = entries[0][1].mode
            same_indices = [i for i, (_lbl, r) in enumerate(entries) if r.mode == newest_mode]
            if len(same_indices) >= 2:
                drop_a.set_selected(same_indices[1])  # older
                drop_b.set_selected(same_indices[0])  # newer
            else:
                drop_a.set_selected(0)
                drop_b.set_selected(0)
        finally:
            state["syncing"] = False
        _update_verdict()

    def _on_drop_changed(_drop: Gtk.DropDown, _pspec: object) -> None:
        if not state["syncing"]:
            _update_verdict()

    drop_a.connect("notify::selected", _on_drop_changed)
    drop_b.connect("notify::selected", _on_drop_changed)
    btn_refresh.connect("clicked", lambda _b: _refresh())

    window._refresh_compare_group = _refresh
    _refresh()
    return grp


def build_autotune_group(window: Any) -> Adw.PreferencesGroup:
    """Build Auto-Tune Voltage and real V/F curve measurement group."""
    grp = Adw.PreferencesGroup(
        title="Auto-Tune Voltage &amp; Real V/F Measurement",
        description="Finds the lowest stable static offset (-5 mV steps down to -85 mV) without OverrideAvfsGb, backs off +15 mV, then runs a mandatory 10-minute Combined long gate. Result saves only as a user profile after the long gate passes (never written to boot persistence).",
    )

    warn_banner = Adw.Banner(
        title="Power-loss risk: Close games, stay on AC power, and save work before running Auto-Tune. Interrupted steps are marked failed in the journal.",
        revealed=True,
    )
    grp.add(warn_banner)

    prog_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    prog_box.set_margin_top(6)
    prog_box.set_margin_bottom(6)
    prog_box.set_margin_start(10)
    prog_box.set_margin_end(10)

    progress_bar = Gtk.ProgressBar(show_text=True, text="Auto-Tune idle")
    lbl_status = Gtk.Label(
        label="Uses factory AVFS curve + Static Voltage Offset (clock capped <= 1250 MHz).",
        xalign=0.0,
        wrap=True,
        wrap_mode=Pango.WrapMode.WORD_CHAR,
    )
    lbl_status.add_css_class("telemetry-sub")
    prog_box.append(progress_bar)
    prog_box.append(lbl_status)

    prog_frame = Gtk.Frame()
    prog_frame.set_child(prog_box)
    grp.add(prog_frame)

    action_row = Adw.ActionRow(
        title="Voltage Offset Search &amp; V/F Probe",
        subtitle="Measure Real V/F is read-only (40 s); Auto-Tune opens one pkexec session and reverts on Cancel or window close.",
    )

    btn_measure = Gtk.Button(label="Measure Real V/F")
    btn_measure.set_valign(Gtk.Align.CENTER)

    btn_start = Gtk.Button(label="Start Auto-Tune")
    btn_start.add_css_class("suggested-action")
    btn_start.set_valign(Gtk.Align.CENTER)

    btn_stop = Gtk.Button(label="Stop")
    btn_stop.add_css_class("destructive-action")
    btn_stop.set_valign(Gtk.Align.CENTER)
    btn_stop.set_sensitive(False)

    btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
    btn_box.set_valign(Gtk.Align.CENTER)
    btn_box.append(btn_measure)
    btn_box.append(btn_start)
    btn_box.append(btn_stop)
    action_row.add_suffix(btn_box)
    grp.add(action_row)

    btn_reset = Gtk.Button(label="Reset Auto-Tune history")
    btn_reset.set_valign(Gtk.Align.CENTER)
    history_row = Adw.ActionRow(
        title="Auto-Tune History",
        subtitle="Offsets that failed a gate or lost power are skipped on later runs with the same base settings.",
    )
    history_row.add_suffix(btn_reset)
    grp.add(history_row)

    at_state: dict[str, Any] = {
        "running": False,
        "vf_running": False,
        "stop_event": None,
        "session": None,
        "thread": None,
    }
    window._autotune_state = at_state

    def _set_busy(busy: bool, can_stop: bool) -> None:
        btn_start.set_sensitive(not busy)
        btn_measure.set_sensitive(not busy)
        btn_reset.set_sensitive(not busy)
        btn_stop.set_sensitive(can_stop)

    def _abort_autotune(wait_s: float = 0.0) -> None:
        abort_autotune(at_state, wait_s)

    window._abort_autotune_on_close = lambda: _abort_autotune(wait_s=2.0)

    def _on_stop_clicked(_btn: Gtk.Button) -> None:
        if not at_state["running"]:
            return
        btn_stop.set_sensitive(False)
        lbl_status.set_text("Stopping Auto-Tune and restoring original GPU pp_table...")
        progress_bar.set_text("Canceling & reverting...")
        ev = at_state.get("stop_event")
        if isinstance(ev, threading.Event):
            ev.set()
        # Cancel in a helper thread so UI stays responsive while apply_helper restores
        sess = at_state.get("session")
        if sess is not None:
            threading.Thread(
                target=lambda s=sess: s.cancel(),
                name="autotune-cancel",
                daemon=True,
            ).start()

    def _on_reset_history_response(_dlg: Adw.AlertDialog, response: str) -> None:
        if response != "reset" or at_state["running"]:
            return
        try:
            autotune.reset_journal()
        except OSError as exc:
            window._show_toast(f"Could not reset Auto-Tune history: {exc}")
            return
        lbl_status.set_text("Auto-Tune history cleared; earlier failed offsets will be tested again.")
        window._show_toast("Auto-Tune history reset.")

    def _on_reset_history_clicked(_btn: Gtk.Button) -> None:
        if at_state["running"]:
            return
        dlg = Adw.AlertDialog(
            heading="Reset Auto-Tune history?",
            body="Auto-Tune will test again offsets that failed a gate or lost power in earlier runs.",
        )
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("reset", "Reset History")
        dlg.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")
        dlg.connect("response", _on_reset_history_response)
        dlg.present(window)

    def _on_measure_vf_clicked(_btn: Gtk.Button) -> None:
        if at_state["running"] or at_state["vf_running"]:
            return
        if window._stress_runner is not None and window._stress_runner.snap.state == "RUNNING":
            window._show_toast("Stop the active stress test before measuring the V/F curve.")
            return
        refusal = vf_measure_refusal()
        if refusal is not None:
            window._show_toast(refusal)
            return

        at_state["vf_running"] = True
        _set_busy(True, False)
        progress_bar.set_fraction(0.15)
        progress_bar.set_text("Measuring V/F curve (40 s)...")
        lbl_status.set_text("Running stepped read-only GPU load to sample actual VDDGFX per clock bin...")

        def _vf_worker() -> None:
            err_msg: str | None = None
            bins: list[vf_probe.VfBin] = []
            try:
                bins = vf_probe.measure_curve(40)
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)

            def _done() -> bool:
                at_state["vf_running"] = False
                _set_busy(False, False)
                if err_msg:
                    progress_bar.set_fraction(0.0)
                    progress_bar.set_text("V/F probe failed")
                    lbl_status.set_text(f"V/F probe error: {err_msg}")
                    window._show_toast(f"V/F probe failed: {err_msg}")
                elif not bins:
                    progress_bar.set_fraction(0.0)
                    progress_bar.set_text("No active GPU samples")
                    lbl_status.set_text("No active V/F bins collected (GPU stayed idle or busy < 25%).")
                    window._show_toast("No active V/F samples recorded.")
                else:
                    window._vf_graph.set_measured_bins(bins)
                    summary = ", ".join(f"{b.mhz} MHz: {b.median_mv} mV" for b in bins[:4])
                    if len(bins) > 4:
                        summary += f" (+{len(bins) - 4} bins)"
                    progress_bar.set_fraction(1.0)
                    progress_bar.set_text(f"Measured {len(bins)} V/F bins")
                    lbl_status.set_text(f"Real V/F curve plotted: {summary}")
                    window._show_toast(f"Updated V/F graph with {len(bins)} measured bins.")
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_vf_worker, name="vf-probe-ui", daemon=True).start()

    def _on_start_autotune_clicked(_btn: Gtk.Button) -> None:
        if at_state["running"] or at_state["vf_running"]:
            return
        if window._apply_proc is not None:
            window._show_toast("Wait for the active GPU apply operation to finish.")
            return
        if window._stress_runner is not None and window._stress_runner.snap.state == "RUNNING":
            window._show_toast("Stop the active stress test before starting Auto-Tune.")
            return
        if window._stock_bytes is None:
            window._show_toast("Stock pp_table backup missing — Auto-Tune blocked.")
            return

        issues = autotune.preflight()
        if issues:
            msg = " | ".join(issues)
            lbl_status.set_text(f"Preflight blocked Auto-Tune: {msg}")
            progress_bar.set_fraction(0.0)
            progress_bar.set_text("Blocked by preflight")
            window._show_toast(issues[0])
            return

        base_cfg = replace(window._edit_cfg, override_avfs_gb=False)
        # Checked before pkexec: a corrupt history or a failed long gate refuses the run.
        try:
            journal = autotune.TuneJournal.load()
        except autotune.JournalError as exc:
            lbl_status.set_text(str(exc))
            progress_bar.set_fraction(0.0)
            progress_bar.set_text("Blocked by Auto-Tune history")
            window._show_toast(str(exc))
            return
        blocked = autotune.long_gate_block_reason(journal, base_cfg)
        if blocked is not None:
            lbl_status.set_text(blocked)
            progress_bar.set_fraction(0.0)
            progress_bar.set_text("Blocked by Auto-Tune history")
            window._show_toast(blocked)
            return
        try:
            session = autotune.PrivilegedSessionClient.start_pkexec(
                window._stock_bytes,
                sync_power_cap=bool(window._sw_sync_cap.get_active()),
            )
        except Exception as exc:  # noqa: BLE001
            window._show_toast(f"Failed to start privileged session: {exc}")
            return

        stop_event = threading.Event()
        at_state["running"] = True
        at_state["stop_event"] = stop_event
        at_state["session"] = session

        _set_busy(True, True)
        progress_bar.set_fraction(0.0)
        progress_bar.set_text("Waiting for pkexec authentication...")
        lbl_status.set_text("Starting privileged GPU tuning session...")

        def _on_progress(
            step_idx: int,
            total_steps: int,
            offset_mv: float,
            record: autotune.StepRecord | None,
        ) -> None:
            frac = max(0.0, min(0.85, step_idx / max(1, total_steps) * 0.85))
            text = format_autotune_step(step_idx, total_steps, offset_mv, record)

            def _ui() -> bool:
                if at_state["running"]:
                    progress_bar.set_fraction(frac)
                    progress_bar.set_text(f"Offset {offset_mv:+.0f} mV ({step_idx}/{total_steps})")
                    lbl_status.set_text(text)
                return False

            GLib.idle_add(_ui)

        def _on_long_gate(guarded_mv: float) -> None:
            def _ui() -> bool:
                if at_state["running"]:
                    progress_bar.set_fraction(0.88)
                    progress_bar.set_text(f"Long gate at guarded {guarded_mv:+.0f} mV (10 min)...")
                    lbl_status.set_text(
                        f"Offset search done; running the mandatory 10-minute combined long gate "
                        f"at guarded {guarded_mv:+.0f} mV..."
                    )
                return False

            GLib.idle_add(_ui)

        def _worker() -> None:
            result: autotune.TuneResult | None = None
            err_msg: str | None = None
            canceled = False
            try:
                hooks = autotune.SessionTuneHooks(
                    session,
                    window._stock_bytes,
                    base_cfg,
                    stop_event=stop_event,
                )
                result = autotune.run_offset_search(
                    base_cfg,
                    hooks,
                    journal,
                    stop_event=stop_event,
                    on_progress=_on_progress,
                    on_long_gate=_on_long_gate,
                )
                if result.aborted or stop_event.is_set():
                    canceled = True
                    session.cancel()
                elif result.config is None:
                    # No passing step or the long gate failed: restore the original table.
                    session.cancel()
                else:
                    # The long gate passed on the confirmed guarded table: keep it live.
                    session.finish()
                    result.profile_path = autotune.save_autotuned_profile(result.config)
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                canceled = stop_event.is_set()
                try:
                    session.cancel()
                except Exception:
                    pass

            def _finish_ui() -> bool:
                at_state["running"] = False
                at_state["stop_event"] = None
                at_state["session"] = None
                at_state["thread"] = None
                _set_busy(False, False)

                if canceled:
                    progress_bar.set_fraction(0.0)
                    progress_bar.set_text("Auto-Tune canceled (original table restored)")
                    lbl_status.set_text("Canceled by user; original GPU pp_table restored.")
                    window._show_toast("Auto-Tune stopped and original GPU table restored.")
                elif err_msg:
                    progress_bar.set_fraction(0.0)
                    progress_bar.set_text("Auto-Tune failed (original table restored)")
                    lbl_status.set_text(f"Error: {err_msg}")
                    window._show_toast(f"Auto-Tune error: {err_msg}")
                elif result is not None and result.config is None and result.long_gate_passed is False:
                    progress_bar.set_fraction(0.0)
                    progress_bar.set_text("Long gate failed (reverted)")
                    lbl_status.set_text(
                        f"Long gate failed: {result.long_gate_reason}. Original table restored; no profile saved."
                    )
                    window._show_toast(f"Auto-Tune long gate failed: {result.long_gate_reason}")
                elif result is not None and result.floor_offset_mv is None:
                    progress_bar.set_fraction(0.0)
                    progress_bar.set_text("No stable step passed (reverted)")
                    lbl_status.set_text(
                        "Initial offset failed or was skipped by Auto-Tune history. Load Stock (0 mV) and "
                        "re-run, or reset Auto-Tune history once the earlier failure is resolved."
                    )
                    window._show_toast("Auto-Tune found no passing step; original table restored.")
                elif result is not None and result.config is None:
                    progress_bar.set_fraction(0.0)
                    progress_bar.set_text("Long gate failed (reverted)")
                    lbl_status.set_text(
                        f"Long gate failed: {result.long_gate_reason}. Original table restored; no profile saved."
                    )
                    window._show_toast(f"Auto-Tune long gate failed: {result.long_gate_reason}")
                elif result is not None and result.config is not None:
                    progress_bar.set_fraction(1.0)
                    progress_bar.set_text(f"Done: {result.best_offset_mv:+.0f} mV saved")
                    prof_name = result.profile_path.name if result.profile_path else "user profile"
                    floor_s = f"{result.floor_offset_mv:+.0f} mV" if result.floor_offset_mv is not None else "none"
                    lbl_status.set_text(
                        f"Completed! Floor={floor_s}, guarded offset={result.best_offset_mv:+.0f} mV. "
                        f"Saved as {prof_name} and active for this session (not written to boot persistence)."
                    )
                    window._edit_cfg = replace(result.config)
                    window._sync_widgets_from_config(window._edit_cfg)
                    window._refresh_profiles_list()
                    window._refresh_live_indicators()
                    window._show_toast(
                        f"Auto-Tune finished: {result.best_offset_mv:+.0f} mV saved to {prof_name}"
                    )

                window._poll_telemetry()
                return False

            GLib.idle_add(_finish_ui)

        thread = threading.Thread(target=_worker, name="autotune-worker", daemon=True)
        at_state["thread"] = thread
        thread.start()

    btn_measure.connect("clicked", _on_measure_vf_clicked)
    btn_start.connect("clicked", _on_start_autotune_clicked)
    btn_stop.connect("clicked", _on_stop_clicked)
    btn_reset.connect("clicked", _on_reset_history_clicked)

    return grp
