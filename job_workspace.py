from __future__ import annotations

import math
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from help_workspace import ViewshedWorkspace as _ViewshedWorkspace
from operator_tools_workspace import KM_PER_MI, M_PER_FT
from viewshed_core import (
    OUTPUT_ONLY_KEYS, JobConfig, Region, _propagation_profile, _same_saved_value,
    load_station_records, portable_data_root, prepare_job,
)


class ViewshedWorkspace(_ViewshedWorkspace):
    """Save editable jobs and link reruns to their original inputs."""

    def __init__(self, master, app) -> None:
        self._opened_job: Path | None = None
        self._area_records_region: Region | None = None
        super().__init__(master, app)
        self._install_job_controls()

    def _install_job_controls(self) -> None:
        controls = ttk.Frame(self.area_tab)
        controls.pack(side="bottom", fill="x", pady=(5, 0))
        ttk.Button(controls, text="Save Job…", command=self.save_job).pack(side="left")
        ttk.Button(controls, text="Open Job…", command=self.open_job).pack(side="left", padx=6)
        self.rerun_area_btn = ttk.Button(
            controls, text="Rerun area propagation", command=self.rerun_area, state="disabled"
        )
        self.rerun_area_btn.pack(side="left", padx=6)

        output_tab = self.notebook.nametowidget(self.notebook.tabs()[-1])
        for tab_id in self.notebook.tabs():
            if self.notebook.tab(tab_id, "text") == "Output":
                output_tab = self.notebook.nametowidget(tab_id)
                break
        ttk.Button(output_tab, text="Open saved job…", command=self.open_job).pack(anchor="w", pady=(4, 0))
        ttk.Button(output_tab, text="Rerun saved area with these output settings", command=self.rerun_area).pack(anchor="w", pady=(4, 0))

        original_start = self.app.start_job

        def start_with_snapshot(job_file, label):
            if self.app._job_running:
                return original_start(job_file, label)
            path = Path(job_file)
            cfg = JobConfig.from_json(path)
            cfg.source_job = str(self._raster_source()) if self._opened_job else ""
            cfg.ui_state = self._capture_ui_state()
            cfg.to_json(path)
            if self._opened_job and not self._confirm_rerun(cfg):
                return
            result = original_start(job_file, label)
            if self.app._job_running:
                self._opened_job = path
                self.rerun_area_btn.configure(state="normal")
            return result

        self.app.start_job = start_with_snapshot

    def _raster_source(self) -> Path:
        candidate = self._opened_job
        seen = set()
        while candidate and candidate not in seen:
            seen.add(candidate)
            job = JobConfig.from_json(candidate)
            if list((Path(job.job_dir) / "output" / "work").glob("viewshed_*.tif")):
                return candidate
            candidate = Path(job.source_job) if job.source_job else None
        return self._opened_job

    def _confirm_rerun(self, new: JobConfig) -> bool:
        old = JobConfig.from_json(self._opened_job)
        previous = load_station_records(Path(old.filtered_stations))
        current = load_station_records(Path(new.filtered_stations))
        changes = []
        for label, before, after in (
            ("Center latitude", old.region.center_lat, new.region.center_lat),
            ("Center longitude", old.region.center_lon, new.region.center_lon),
            ("Area radius (km)", old.region.radius_km, new.region.radius_km),
        ):
            if not _same_saved_value(before, after):
                changes.append(f"{label}: {before:g} → {after:g}")
        if not _same_saved_value(old.propagation_radius_km, new.propagation_radius_km):
            changes.append(
                f"Station coverage radius (km): {old.propagation_radius_km:g} → {new.propagation_radius_km:g}"
            )
        if old.mode != new.mode or previous != current:
            changes.append(f"Station snapshot: {len(previous)} → {len(current)}; selection or values changed")
        planned = {
            "dem_merge_max_dimension", "analysis_dem_max_dimension", "cpu_workers",
            "terrain_detail_mode", "terrain_detail_actual_m", "terrain_resource_plan",
            "worker_dem_max_px",
        }
        profile = lambda job: {k: v for k, v in _propagation_profile(job.radio_settings).items() if k not in planned}
        old_profile, new_profile = profile(old), profile(new)
        for key in sorted(old_profile.keys() | new_profile.keys()):
            if not _same_saved_value(old_profile.get(key), new_profile.get(key)):
                changes.append(f"{key}: {old_profile.get(key)} → {new_profile.get(key)}")
        if any(old.ui_state.get(k) != new.ui_state.get(k) for k in ("terrain_detail_mode", "memory_limit_gb")):
            changes.append("Resources: terrain detail or memory limit changed")
        for key in sorted(OUTPUT_ONLY_KEYS):
            if old.radio_settings.get(key) != new.radio_settings.get(key):
                changes.append(f"Output {key}: {old.radio_settings.get(key)} → {new.radio_settings.get(key)}")
        if not changes:
            changes.append("No input changes")
        output_only = all(change.startswith("Output ") or change == "No input changes" for change in changes)
        work = ("Saved station rasters may be reused if the run manifest and resource plan match; "
                "coverage products will be rebuilt." if output_only else
                "A fresh propagation run will be made. The DEM tile cache can still be reused.")
        return messagebox.askokcancel(
            "Review rerun",
            "Changes from the opened job:\n• " + "\n• ".join(changes[:14]) +
            (f"\n• …and {len(changes) - 14} more" if len(changes) > 14 else "") +
            "\n\n" + work + "\n\nThe original job will be kept.",
            parent=self,
        )

    def _capture_ui_state(self) -> dict:
        names = (
            "area_lat", "area_lon", "area_radius", "area_prop",
            "area_digi", "area_igate", "station_call", "station_radius",
            "custom_lat", "custom_lon", "custom_radius", "custom_height",
            "custom_power_w", "custom_gain", "custom_freq",
            "output_preset", "advanced_power_watts", "unit_mode",
            "terrain_detail_mode", "memory_limit_gb",
        )
        state = {}
        for name in names:
            var = getattr(self, name, None)
            if isinstance(var, tk.Variable):
                state[name] = var.get()
        return state

    @staticmethod
    def _display_measurement(metric_value: float, factor: float, minimum: float, maximum: float) -> str:
        metric_value = float(metric_value)
        shown = f"{metric_value / factor:.12g}"
        # An endpoint must not round just beyond its validation limit when converted back.
        if minimum <= metric_value <= maximum and not minimum <= float(shown) * factor <= maximum:
            shown = repr(metric_value / factor)
        return shown

    def _display_distance(self, km: float, maximum: float = 500.0) -> str:
        return (self._display_measurement(km, KM_PER_MI, 1.0, maximum)
                if self._imperial else str(km))

    def _display_height(self, meters: float, maximum: float = 500.0) -> str:
        return (self._display_measurement(meters, M_PER_FT, 0.1, maximum)
                if self._imperial else str(meters))

    @staticmethod
    def _same_region(first: Region | None, second: Region) -> bool:
        return first is not None and (
            math.isclose(first.center_lat, second.center_lat, abs_tol=1e-9)
            and math.isclose(first.center_lon, second.center_lon, abs_tol=1e-9)
            and math.isclose(first.radius_km, second.radius_km, abs_tol=1e-6)
        )

    def _area_acquired(self, records: list[dict]) -> None:
        super()._area_acquired(records)
        try:
            self._area_records_region = self._area_values()[0]
        except (ValueError, tk.TclError):
            self._area_records_region = None

    def save_job(self) -> None:
        if self.app._job_running or self._area_busy:
            messagebox.showwarning("Job busy", "Wait for the current operation to finish.", parent=self)
            return
        try:
            region, prop, types = self._area_values()
            if self._area_records and not self._same_region(self._area_records_region, region):
                raise ValueError("The area changed. Find stations for the new center/radius before saving.")
            radio = self._advanced_settings(persist=False)
            _, path = prepare_job(
                region, Path(self.app.source_var.get()), types, prop,
                mode="area", selected_records=self._area_records,
                radio_settings=radio, frozen_stations=True,
                source_job=str(self._opened_job) if self._opened_job else "",
                ui_state=self._capture_ui_state(),
            )
            self._opened_job = path
            self.rerun_area_btn.configure(state="normal" if self._area_records else "disabled")
            messagebox.showinfo("Job saved", f"Saved editable job:\n{path}", parent=self)
        except Exception as exc:
            messagebox.showerror("Cannot save job", str(exc), parent=self)

    def open_job(self) -> None:
        if self.app._job_running or self._area_busy:
            messagebox.showwarning("Job busy", "Wait for the current operation to finish.", parent=self)
            return
        path = filedialog.askopenfilename(
            title="Open Signal Peak job.json",
            initialdir=str(Path(self.app._last_output).parent if self.app._last_output else portable_data_root() / "jobs"),
            filetypes=[("Signal Peak job", "job.json"), ("JSON files", "*.json")],
        )
        if not path:
            return
        try:
            job_file = Path(path).resolve()
            job = JobConfig.from_json(job_file)
            job.region.validate()
            records = load_station_records(Path(job.filtered_stations))
            state = job.ui_state
            self.app.source_var.set(job.station_source)
            saved_units = state.get("unit_mode")
            if saved_units in {"metric", "imperial"} and saved_units != self.unit_mode.get():
                self.unit_mode.set(saved_units)
                self._apply_unit_mode()
            self.area_lat.set(str(job.region.center_lat))
            self.area_lon.set(str(job.region.center_lon))
            self.area_radius.set(self._display_distance(job.region.radius_km, maximum=1000.0))
            self.area_prop.set(self._display_distance(job.propagation_radius_km))
            self.area_digi.set("digi" in job.include_types)
            self.area_igate.set("igate" in job.include_types)
            if getattr(self, "_advanced_power_is_watts_current", False):
                self._convert_advanced_power_display(False)
            for name, value in job.radio_settings.items():
                var = self._advanced_vars.get(name)
                if var is not None:
                    var.set(self._display_height(value, maximum=100.0 if name == "observer_height_m" else 500.0) if name in {
                        "antenna_height_digi_m", "antenna_height_igate_m", "observer_height_m"
                    } else str(value))
            # Power entry can be displayed in watts; convert after restoring dBm.
            self.advanced_power_watts.set(bool(state.get("advanced_power_watts", False)))
            if self.advanced_power_watts.get():
                self._convert_advanced_power_display(True)
                dbm = job.radio_settings.get("tx_power_dbm")
                if dbm is not None:
                    self._advanced_vars["tx_power_dbm"].set(f"{10 ** ((float(dbm) - 30) / 10):.12g}")
            for name, value in state.items():
                if name in {"advanced_power_watts", "area_lat", "area_lon", "area_radius", "area_prop", "area_digi", "area_igate", "unit_mode", "station_radius",
                            "custom_radius", "custom_height"}:
                    continue
                var = getattr(self, name, None)
                if isinstance(var, tk.Variable):
                    var.set(value)
            output = job.radio_settings
            for name in ("output_stations", "output_network_heatmap", "output_positive",
                         "output_gaps", "output_redundancy", "output_per_station_heatmaps",
                         "positive_color", "gap_color", "network_heatmap_band_db"):
                var_name = "heatmap_band_db" if name == "network_heatmap_band_db" else name
                var = getattr(self, var_name, None)
                if isinstance(var, tk.Variable) and name in output:
                    var.set(output[name])
            if "overlay_alpha" in output:
                self.overlay_opacity_pct.set(str(round(100 * output["overlay_alpha"] / 255, 2)))
            for field, key in (("heatmap_color_vars", "heatmap_colors"), ("redundancy_color_vars", "redundancy_colors")):
                for var, color in zip(getattr(self, field), output.get(key, [])):
                    var.set(color)
            self._area_records = records
            self._area_records_region = job.region
            self._station_records = {
                str(record.get("callsign", "")).upper(): record
                for record in records if record.get("callsign")
            }
            self.station_combo["values"] = sorted(self._station_records)
            if self._station_records:
                self.station_call.set(next(iter(sorted(self._station_records))))
                self._station_selected()
            self._draw_area_boundary()
            self.area_map.set_position(job.region.center_lat, job.region.center_lon)
            self.area_review_btn.configure(state="normal" if records and job.mode == "area" else "disabled")
            self.run_area_btn.configure(state="normal" if records and job.mode == "area" else "disabled")
            self.rerun_area_btn.configure(state="normal" if records and job.mode == "area" else "disabled")
            self.area_status.set(f"Opened {len(records)} saved stations. Review edits, then rerun.")
            self._refresh_correction_catalog(records)
            self._refresh_station_grid()
            if job.mode == "station" and records:
                rec = records[0]
                call = str(rec.get("callsign", "")).upper()
                self._station_records[call] = rec
                self.station_combo["values"] = sorted(self._station_records)
                self.station_call.set(call)
                self.station_radius.set(self._display_distance(job.propagation_radius_km))
                self._station_selected()
            if job.mode == "custom":
                self.custom_lat.set(str(state.get("custom_lat", job.region.center_lat)))
                self.custom_lon.set(str(state.get("custom_lon", job.region.center_lon)))
                self.custom_radius.set(self._display_distance(job.propagation_radius_km))
                self.custom_height.set(self._display_height(output.get("antenna_height_digi_m", 20)))
                self.custom_power_w.set(str(state.get(
                    "custom_power_w", round(10 ** ((float(output.get("tx_power_dbm", 47)) - 30) / 10), 3)
                )))
                self.custom_gain.set(str(state.get("custom_gain", output.get("tx_antenna_gain_dbd", 0))))
                self.custom_freq.set(str(state.get("custom_freq", output.get("freq_mhz", 144.39))))
                self._draw_custom()
            self._opened_job = job_file
            output_dir = Path(job.job_dir) / "output"
            if output_dir.exists():
                self.app._last_output = output_dir
                self.app._refresh_output_buttons()
            self.notebook.select(
                self.area_tab if job.mode == "area"
                else self.custom_tab if job.mode == "custom"
                else self.station_tab
            )
        except Exception as exc:
            messagebox.showerror("Cannot open job", str(exc), parent=self)

    def run_area(self) -> None:
        try:
            region = self._area_values()[0]
            if self._area_records and self._area_records_region != region:
                messagebox.showwarning(
                    "Find stations for changed area",
                    "The center or radius changed. Click Find stations to refresh the station list before running.",
                    parent=self,
                )
                return
        except (ValueError, tk.TclError):
            pass
        return super().run_area()

    def rerun_area(self) -> None:
        if not self._opened_job:
            messagebox.showinfo("Open a job", "Open a saved job first.", parent=self)
            return
        if JobConfig.from_json(self._opened_job).mode != "area":
            messagebox.showinfo("Area job required", "Open an Area job to use this button.", parent=self)
            return
        self.run_area()

