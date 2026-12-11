# Saved jobs and reruns

Every propagation job lives under `ViewshedData/jobs/<timestamp>/` and records `job.json` and `stations.json`. Finished jobs also contain `run_manifest.json` and their output rasters. Keep the job folder and its `output/work` files if you want to rerun without ITM.

In the Area tab, **Save Job…** saves the current Area center, radius, station coverage radius, reviewed station snapshot, Advanced and Output settings, and resource preferences. It works before or after a propagation run. **Open Job…** loads a `job.json` from this or an earlier version and restores editable controls. The Output tab also has **Open saved job…**.

After opening an Area job, edit its settings and click **Rerun area propagation** (or **Run area propagation**). The review dialog summarizes changes. Each run gets its own timestamped folder; the source stays intact. If you move the center or change the Area radius, click **Find stations** before running to update the station set.

For an output-only change, Signal Peak checks the finished source manifest, saved station snapshot, propagation settings, and raster files. If they all match, it skips DEM preparation and ITM and rebuilds the merged coverage and output products. This still writes new GeoTIFF/PNG/KMZ files and requires disk space. Color, layer, opacity, and heat-map band changes are output-only. **Maximum displayed margin** and **margin display floor** affect the station rasters, so they require propagation again. Other Advanced, station, terrain/detail, Area, or coverage-radius changes also run propagation again; the shared downloaded DEM tile cache may still help.

Jobs created before the manifest feature can be opened and edited, but their old rasters are not trusted for the fast output path. The first rerun computes a new manifested job. If any saved input or raster fails validation, Signal Peak computes a fresh run instead of using stale propagation.

