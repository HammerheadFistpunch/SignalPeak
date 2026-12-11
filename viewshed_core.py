from __future__ import annotations

import json
import math
import os
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable

from analysis_dem import prepare_analysis_dem
from dem_sources import prepare_dem as prepare_usgs_dem
from location_quality import assess_and_correct_locations, summarize_location_quality
from osm_crossref import cross_reference_osm
from rendering import install_rendering_fix
from station_sources import acquire_station_cache

APP_VERSION = "2.2.2"
USER_OVERRIDE_ENV = "VIEWSHED_LOCATION_OVERRIDE_PATH"
PIPELINE_REVISION = "saved-rerun-v1"


@dataclass(frozen=True)
class Region:
    center_lat: float
    center_lon: float
    radius_km: float

    def validate(self) -> None:
        if not -90.0 <= self.center_lat <= 90.0:
            raise ValueError("Latitude must be between -90 and 90 degrees.")
        if not -180.0 <= self.center_lon <= 180.0:
            raise ValueError("Longitude must be between -180 and 180 degrees.")
        if not 1.0 <= self.radius_km <= 1000.0:
            raise ValueError("Radius must be between 1 and 1000 km.")


@dataclass
class JobConfig:
    region: Region
    station_source: str
    include_types: list[str]
    propagation_radius_km: float
    job_dir: str
    filtered_stations: str
    mode: str = "area"
    frozen_stations: bool = False
    radio_settings: dict = field(default_factory=dict)
    source_job: str = ""
    ui_state: dict = field(default_factory=dict)
    pipeline_revision: str = ""

    def to_json(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def from_json(cls, path: Path) -> "JobConfig":
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["region"] = Region(**raw["region"])
        raw.setdefault("mode", "area")
        raw.setdefault("frozen_stations", False)
        raw.setdefault("radio_settings", {})
        raw.setdefault("source_job", "")
        raw.setdefault("ui_state", {})
        raw.setdefault("pipeline_revision", "")
        return cls(**raw)


def resource_path(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / name


def portable_data_root() -> Path:
    if getattr(sys, "frozen", False):
        preferred = Path(sys.executable).resolve().parent / "ViewshedData"
    else:
        preferred = Path(__file__).resolve().parent / "ViewshedData"
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return preferred
    except OSError:
        fallback = Path.home() / "ViewshedData"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def user_override_path() -> Path:
    env = os.environ.get(USER_OVERRIDE_ENV, "").strip()
    return Path(env) if env else portable_data_root() / "station_location_overrides.json"


def _read_registry(path: Path) -> dict:
    if not path.exists():
        return {"version": 1, "overrides": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "overrides": {}}
    if not isinstance(raw, dict):
        raw = {}
    entries = raw.get("overrides")
    if not isinstance(entries, dict):
        entries = {}
    return {"version": 1, "overrides": entries}


def combined_location_registry_path() -> Path:
    packaged = _read_registry(resource_path("station_location_overrides.json"))
    user = _read_registry(user_override_path())
    merged = {"version": 1, "overrides": dict(packaged["overrides"])}
    merged["overrides"].update(user["overrides"])
    path = portable_data_root() / "cache" / "effective_station_location_overrides.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, indent=2), encoding="utf-8")
    return path


def assess_station_locations(records: Iterable[dict]) -> list[dict]:
    return assess_and_correct_locations(records, combined_location_registry_path())


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def load_station_records(path: Path) -> list[dict]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        for key in ("stations", "results", "data"):
            if isinstance(raw.get(key), list):
                raw = raw[key]
                break
    if not isinstance(raw, list):
        raise ValueError("Station source must contain a JSON list of station records.")
    return [item for item in raw if isinstance(item, dict)]


def filter_stations(stations: Iterable[dict], region: Region, include_types: set[str], propagation_radius_km: float) -> list[dict]:
    acquisition_radius = region.radius_km + propagation_radius_km
    selected: list[dict] = []
    for station in stations:
        if station.get("type") not in include_types:
            continue
        try:
            lat = float(station["lat"])
            lon = float(station["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if haversine_km(region.center_lat, region.center_lon, lat, lon) <= acquisition_radius:
            selected.append(station)
    return selected


def _attach_osm_matches(records: list[dict], matches: dict[str, dict]) -> list[dict]:
    attached: list[dict] = []
    for original in records:
        record = dict(original)
        call = str(record.get("callsign") or "").strip().upper()
        if call in matches:
            record["_osm_crossref"] = dict(matches[call])
        attached.append(record)
    return attached


def acquire_area_stations(
    region: Region,
    station_source: Path,
    include_types: set[str],
    propagation_radius_km: float,
    refresh: bool = True,
) -> list[dict]:
    """Acquire, OSM-correlate, and quality-score stations without RF math."""
    region.validate()
    acquisition_radius = region.radius_km + propagation_radius_km
    refresh_seconds = int(os.environ.get("VIEWSHED_LIVE_REFRESH_SECONDS", "45"))
    refresh_seconds = max(0, min(refresh_seconds, 300))
    cache_path = acquire_station_cache(
        seed_path=station_source,
        data_root=portable_data_root(),
        center_lat=region.center_lat,
        center_lon=region.center_lon,
        acquisition_radius_km=acquisition_radius,
        refresh=refresh,
        refresh_seconds=refresh_seconds,
        callsign=os.environ.get("VIEWSHED_APRS_CALLSIGN", ""),
        aprs_fi_api_key=os.environ.get("VIEWSHED_APRSFI_API_KEY", ""),
    )
    records = assess_station_locations(load_station_records(cache_path))
    selected = filter_stations(records, region, include_types, propagation_radius_km)

    if selected:
        try:
            print(f"Cross-checking {len(selected)} selected station(s) against OpenStreetMap communications sites...")
            matches = cross_reference_osm(selected, match_radius_km=3.0)
            selected = assess_station_locations(_attach_osm_matches(selected, matches))
            quality = summarize_location_quality(selected)
            matched = sum(1 for match in matches.values() if match.get("matched"))
            print(
                f"OSM cross-check: {matched}/{len(matches)} matched within 3 km; "
                f"{quality.get('OSM_AUTO', 0)} auto-corroborated within 150 m."
            )
        except Exception as exc:
            print(f"OSM cross-check unavailable: {exc}. Continuing without OSM corroboration.")

    return selected


def prepare_job(
    region: Region,
    station_source: Path,
    include_types: set[str],
    propagation_radius_km: float,
    *,
    mode: str = "area",
    selected_records: list[dict] | None = None,
    radio_settings: dict | None = None,
    frozen_stations: bool = False,
    source_job: str = "",
    ui_state: dict | None = None,
) -> tuple[JobConfig, Path]:
    region.validate()
    if not station_source.exists() and selected_records is None:
        raise FileNotFoundError(f"Station seed source not found: {station_source}")
    if not include_types:
        raise ValueError("Select at least one station type.")
    if not 1.0 <= propagation_radius_km <= 500.0:
        raise ValueError("Propagation radius must be between 1 and 500 km.")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    job_dir = portable_data_root() / "jobs" / stamp
    suffix = 1
    while job_dir.exists():
        job_dir = portable_data_root() / "jobs" / f"{stamp}-{suffix}"
        suffix += 1
    output_dir = job_dir / "output"
    work_dir = output_dir / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    if selected_records is None:
        seed_records = load_station_records(station_source)
        selected = filter_stations(seed_records, region, include_types, propagation_radius_km)
    else:
        selected = [dict(record) for record in selected_records]

    filtered = job_dir / "stations.json"
    filtered.write_text(json.dumps(selected, indent=2), encoding="utf-8")

    cfg = JobConfig(
        region=region,
        station_source=str(station_source),
        include_types=sorted(include_types),
        propagation_radius_km=propagation_radius_km,
        job_dir=str(job_dir),
        filtered_stations=str(filtered),
        mode=mode,
        frozen_stations=frozen_stations or selected_records is not None,
        radio_settings=dict(radio_settings or {}),
        source_job=source_job,
        ui_state=dict(ui_state or {}),
        pipeline_revision=PIPELINE_REVISION,
    )
    job_file = job_dir / "job.json"
    cfg.to_json(job_file)
    return cfg, job_file


def _job_stations(job: JobConfig) -> list[dict]:
    if job.frozen_stations:
        records = assess_station_locations(load_station_records(Path(job.filtered_stations)))
        before = len(records)
        records = filter_stations(records, job.region, set(job.include_types), job.propagation_radius_km)
        dropped = before - len(records)
        if dropped:
            print(
                f"   ⚠  Dropped {dropped} saved station(s) outside the "
                f"{job.region.radius_km + job.propagation_radius_km:.0f} km acquisition radius "
                "(likely a stale or corrupted GPS position from when the list was saved)."
            )
        Path(job.filtered_stations).write_text(json.dumps(records, indent=2), encoding="utf-8")
        return records
    records = acquire_area_stations(
        job.region,
        Path(job.station_source),
        set(job.include_types),
        job.propagation_radius_km,
        refresh=True,
    )
    Path(job.filtered_stations).write_text(json.dumps(records, indent=2), encoding="utf-8")
    return records


# Settings used only to render products from existing propagation rasters.
OUTPUT_ONLY_KEYS = frozenset({
    "network_heatmap_band_db", "overlay_alpha", "output_stations",
    "output_network_heatmap", "output_positive", "output_gaps",
    "output_redundancy", "output_per_station_heatmaps", "heatmap_colors",
    "positive_color", "gap_color", "redundancy_colors",
})


def _propagation_profile(settings: dict) -> dict:
    return {key: value for key, value in settings.items() if key not in OUTPUT_ONLY_KEYS}


def _same_saved_value(first, second) -> bool:
    """Ignore sub-millimeter unit-display round trips, not actual input changes."""
    if isinstance(first, (int, float)) and not isinstance(first, bool) and isinstance(second, (int, float)) and not isinstance(second, bool):
        return math.isclose(first, second, rel_tol=1e-10, abs_tol=1e-8)
    return first == second


def _same_region(first: Region, second: Region) -> bool:
    return (
        math.isclose(first.center_lat, second.center_lat, rel_tol=0, abs_tol=1e-9)
        and math.isclose(first.center_lon, second.center_lon, rel_tol=0, abs_tol=1e-9)
        and math.isclose(first.radius_km, second.radius_km, rel_tol=0, abs_tol=1e-6)
    )


def _same_profile(first: dict, second: dict) -> bool:
    return first.keys() == second.keys() and all(
        _same_saved_value(first[key], second[key]) for key in first
    )


def _run_signature(job: JobConfig) -> dict:
    return {
        "revision": job.pipeline_revision,
        "region": asdict(job.region),
        "mode": job.mode,
        "radius": job.propagation_radius_km,
        "radio": _propagation_profile(job.radio_settings),
        "stations": load_station_records(Path(job.filtered_stations)),
    }


def _file_stamp(path: Path) -> dict:
    stat = path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _write_run_manifest(job: JobConfig, dem: Path, results: list) -> None:
    # Written only after all products succeed, so a failed job cannot pose as a completed source.
    manifest = {
        "signature": _run_signature(job),
        "dem": str(dem),
        "dem_stamp": _file_stamp(dem),
        "rasters": {str(path): _file_stamp(Path(path)) for _, path in results},
    }
    path = Path(job.job_dir) / "run_manifest.json"
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _reuse_output_inputs(job: JobConfig, stations: list[dict], colocation_map: dict):
    """Reuse a saved run only when every propagation input and raster is present."""
    if not job.source_job:
        return None
    source_file = Path(job.source_job).resolve()
    if source_file == (Path(job.job_dir) / "job.json").resolve():
        raise ValueError("A job cannot use itself as its rerun source.")
    if not source_file.is_file():
        raise FileNotFoundError(f"Source job is missing: {source_file}")
    source = JobConfig.from_json(source_file)
    source_work = Path(source.job_dir) / "output" / "work"
    manifest_file = Path(source.job_dir) / "run_manifest.json"
    if not manifest_file.is_file():
        print("Source run has no completed input manifest; calculating a fresh run.")
        return None
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        if manifest["signature"] != _run_signature(source):
            print("Saved source job changed after computation; calculating a fresh run.")
            return None
    except (OSError, ValueError, KeyError, TypeError):
        print("Source run manifest is invalid; calculating a fresh run.")
        return None
    if (source.pipeline_revision != PIPELINE_REVISION
            or job.pipeline_revision != PIPELINE_REVISION
            or not _same_region(source.region, job.region) or source.mode != job.mode
            or not _same_saved_value(source.propagation_radius_km, job.propagation_radius_km)
            or not _same_profile(_propagation_profile(source.radio_settings), _propagation_profile(job.radio_settings))
            or load_station_records(Path(source.filtered_stations)) != load_station_records(Path(job.filtered_stations))):
        print("Propagation inputs changed; calculating a fresh run.")
        return None
    dem = source_work / "analysis_dem.tif"
    if not dem.is_file():
        dem = source_work / "utah_dem.tif"
    if not dem.is_file():
        print("Source analysis DEM is unavailable; calculating a fresh run.")
        return None
    if manifest.get("dem") != str(dem) or manifest.get("dem_stamp") != _file_stamp(dem):
        print("Source analysis DEM changed; calculating a fresh run.")
        return None
    import rasterio
    from rasterio.transform import Affine
    try:
        with rasterio.open(dem) as dataset:
            if not dataset.crs or dataset.transform == Affine.identity():
                raise ValueError("Source DEM has no usable georeferencing.")
            dataset.read(1, window=((0, 1), (0, 1)))
    except (OSError, ValueError, rasterio.errors.RasterioError):
        print("Source analysis DEM cannot be read; calculating a fresh run.")
        return None
    results = []
    for station in stations:
        call = str(station["callsign"])
        canonical = colocation_map.get(call, call)
        safe = canonical.replace("-", "_").replace("/", "_").replace(" ", "_")
        raster = source_work / f"viewshed_{safe}.tif"
        if not raster.is_file():
            print(f"Source raster missing for {call}; calculating a fresh run.")
            return None
        if manifest.get("rasters", {}).get(str(raster)) != _file_stamp(raster):
            print(f"Source raster changed for {call}; calculating a fresh run.")
            return None
        try:
            with rasterio.open(raster) as dataset:
                if not dataset.crs or dataset.transform == Affine.identity():
                    raise ValueError("Source raster has no usable georeferencing.")
                dataset.read(1, window=((0, 1), (0, 1)))
        except (OSError, ValueError, rasterio.errors.RasterioError):
            print(f"Source raster unreadable for {call}; calculating a fresh run.")
            return None
        results.append((station, raster))
    return dem, results


def run_legacy_worker(job_file: Path) -> Path:
    """Run the proven DEM + ITM pipeline for a prepared area/station/custom job."""
    job = JobConfig.from_json(job_file)
    job_dir = Path(job.job_dir)
    output_dir = job_dir / "output"
    work_dir = output_dir / "work"
    output_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    print(f"Viewshed {APP_VERSION}")
    print(f"Job: {job_dir}")
    print(f"Mode: {job.mode}")
    print(f"Area: {job.region.center_lat:.5f}, {job.region.center_lon:.5f} radius {job.region.radius_km:.1f} km")

    selected = _job_stations(job)
    if not selected:
        raise RuntimeError("No valid station positions were available for this job.")
    quality = summarize_location_quality(selected)
    print(
        "Location confidence: "
        f"HIGH {quality['HIGH']}, MEDIUM {quality['MEDIUM']}, LOW {quality['LOW']}"
        f"; reviewed corrections {quality['CORRECTED']}; review candidates {quality['REVIEW']}"
        f"; OSM auto-corroborated {quality.get('OSM_AUTO', 0)}"
    )
    print(f"Station acquisition selected {len(selected)} station(s).")

    import aprs_viewshed_utah_parallel as engine
    install_rendering_fix(engine)

    cfg = dict(engine.CONFIG)
    cfg.update({
        "stations_json": job.filtered_stations,
        "output_kmz": "viewshed.kmz",
        "include_types": job.include_types,
        "max_radius_km": float(job.propagation_radius_km),
        "work_dir": str(work_dir),
        "dem_cache_dir": str(portable_data_root() / "cache" / "dem"),
        "clear_viewshed_cache": False,
        "cpu_workers": max(1, min(8, os.cpu_count() or 4)),
        "worker_dem_max_px": 2500,
        "coordinate_overrides": {},
        "tx_power_dbm": 47.0,
        "tx_antenna_gain_dbd": 0.0,
        "rx_sensitivity_dbm": -119.0,
        "rx_antenna_gain_dbd": 2.0,
        "max_path_loss_db": 148.0,
        "margin_display_floor_db": 0.0,
        "max_margin_db": 30.0,
    })
    cfg.update(job.radio_settings)

    print(f"Frequency: {float(cfg.get('freq_mhz', 144.390)):.3f} MHz")
    print(f"TX power: {float(cfg.get('tx_power_dbm', 47.0)):.1f} dBm")
    print(f"TX antenna gain: {float(cfg.get('tx_antenna_gain_dbd', 0.0)):.1f} dBd")
    print(f"TX antenna height: {float(cfg.get('antenna_height_digi_m', 20.0)):.1f} m AGL")
    print(f"Operational path-loss budget: {float(cfg.get('max_path_loss_db', 148.0)):.1f} dB")
    print("Map metric: remaining link margin (0 dB = operational edge)")

    stations, colocation_map = engine.load_stations(job.filtered_stations, cfg)
    if not stations:
        raise RuntimeError("No valid stations remained after propagation-engine validation.")
    print(f"Using {len(stations)} station(s) in propagation engine.")

    reused = _reuse_output_inputs(job, stations, colocation_map)
    if reused is None:
        source_dem = prepare_usgs_dem(stations, cfg, work_dir)
        analysis_dem = prepare_analysis_dem(source_dem, work_dir, max_dimension=8000)
        results = engine.compute_viewsheds(stations, analysis_dem, cfg, work_dir, colocation_map=colocation_map)
    else:
        analysis_dem, results = reused
        print(f"Reusing {len(results)} saved station rasters; skipping DEM preparation and ITM.")
    if not results:
        raise RuntimeError("The propagation engine produced no station viewsheds.")

    coverage_path, station_tifs = engine.merge_viewsheds(results, analysis_dem, work_dir, cfg)
    png_path, bbox = engine.raster_to_png_overlay(coverage_path, work_dir, cfg)
    kmz_path = engine.build_kmz(stations, png_path, bbox, cfg, work_dir, station_tifs=station_tifs, prebuilt_pngs=None)

    final_tif = output_dir / "coverage_count.tif"
    shutil.copy2(coverage_path, final_tif)
    if reused is None:
        _write_run_manifest(job, analysis_dem, results)
    print(f"KMZ: {kmz_path}")
    print(f"GeoTIFF: {final_tif}")
    return output_dir


def self_test() -> str:
    source = resource_path("utah_stations_scraped.json")
    stations = assess_station_locations(load_station_records(source))
    region = Region(40.7608, -111.8910, 100.0)
    selected = filter_stations(stations, region, {"digi", "igate"}, 180.0)
    if not selected:
        raise RuntimeError("Bundled station data could not be loaded or filtered.")
    quality = summarize_location_quality(stations)
    return (
        f"Viewshed {APP_VERSION}: core OK, {len(stations)} bundled stations, "
        f"{len(selected)} selected in smoke region; location quality "
        f"H/M/L={quality['HIGH']}/{quality['MEDIUM']}/{quality['LOW']}"
    )

