#!/usr/bin/env bash
# Shared configuration for the tile build/publish scripts (SNOW-485).
#
# Every value is an environment variable with a default, so nothing about the
# deployment is baked into the script bodies. Override any of them in the
# calling shell:
#
#     R2_BUCKET=snowdesk-tiles-staging ./scripts/upload.sh
#
# Sourced by the other scripts; not meant to be run directly.

# log, logf and stamp_lines: every script that sources this logs with a
# timestamp. Found beside this file, whatever the working directory.
# shellcheck source=scripts/log.sh
source "$(dirname "${BASH_SOURCE[0]}")/log.sh"

# The public origin the assets will be served from. Also the origin written
# into the rewritten style JSON.
#
# Deliberately a separate registrable domain from the site: cookies scoped to
# snowdesk.info can never ride along on the hundreds of Range requests a map
# session fires at the archive.
: "${TILES_ORIGIN:=https://tiles.snowdesk-data.info}"

# R2 bucket holding the published assets.
: "${R2_BUCKET:=snowdesk-tiles}"

# Filename of the vector-tile archive, on disk and as the R2 object key. The
# Worker reads it through its R2 binding — keep PMTILES_KEY in worker/wrangler.toml
# in step with this.
: "${PMTILES_NAME:=snowdesk.pmtiles}"

# Tile URL version. Bump this whenever the archive is rebuilt.
#
# Tiles are served immutable for a year and cached by URL, at the edge and in the
# browser. Replacing the archive under a fixed path therefore changes nothing a
# client can see: the old tiles keep being served until they expire. Putting a
# version in the path gives the new archive new URLs, so the swap takes effect
# at once and no cache purge is needed.
#
# The Worker ignores the version segment and always reads PMTILES_KEY, so a bump
# needs only the style rebuilt and re-uploaded — not a Worker deploy. Requests
# for the previous version keep working and return current data, which matters
# while the old style is still within its one-hour TTL.
: "${TILE_VERSION:=v1}"

# XYZ template the Worker serves, relative to the origin. Written into the style
# as the vector source's tiles array.
#
# Not the `: "${VAR:=default}"` form the other settings use: the value contains
# braces, and inside a parameter expansion the first unescaped `}` ends the
# expansion — `${TILE_PATH:=tiles/{z}/...}` yields "tiles/{z". Escaping the
# braces does not help either; the backslashes survive into the value and get
# published in the style. A plain single-quoted assignment is the only form that
# round-trips.
if [ -z "${TILE_PATH:-}" ]; then
    TILE_PATH="tiles/${TILE_VERSION}/{z}/{x}/{y}.mvt"
fi

# Zoom range the archive holds, written into the style's vector source.
#
# Not cosmetic. Upstream carries this in the TileJSON its `url` points at, and
# the rewrite drops `url` in favour of a `tiles` template — so if the style does
# not state the range, MapLibre assumes maxzoom 22, asks for z15+ tiles that do
# not exist, and renders nothing above z14 instead of overzooming.
#
# Keep in step with the archive: build-extract.sh takes planetiler's default
# maximum of 14. The live values are readable from the Worker's TileJSON, which
# derives them from the PMTiles header:
#
#     curl -s "${TILES_ORIGIN}/tiles/${TILE_VERSION}/tiles.json"
: "${TILE_MIN_ZOOM:=0}"
: "${TILE_MAX_ZOOM:=14}"

# Source extract planetiler downloads, and the bounding box it keeps.
#
# The box matches the live map's extent: roughly Paris to Zagreb, Luxembourg to
# central Italy. It covers all of Switzerland and Austria, northern Italy, the
# French Alps, southern Germany and Slovenia.
#
# PLANETILER_BOUNDS is the load-bearing part. A Geofabrik area is clipped to a
# *polygon*, so tiles outside it are generated but empty — under "alps", Basel
# returned a 0-byte tile and the Jura was effectively absent, while every HTTP
# check still passed. A bounds rectangle has no such holes. "europe" is the
# smallest Geofabrik source containing the box; only the box is processed.
: "${PLANETILER_AREA:=europe}"
: "${PLANETILER_BOUNDS:=1.0,42.0,18.0,50.5}"

# Planetiler release to download, pinned so a rebuild is reproducible.
: "${PLANETILER_VERSION:=0.8.3}"

# Heap planetiler is given. Only used for a local run — vm-build.sh overrides it
# with three quarters of the box's RAM.
: "${PLANETILER_MEMORY:=8g}"

# --- Terrain elevation grid (SNOW-908) --------------------------------------
#
# The terrain tileset is a second, independent set of objects on the same
# origin: Int16 heights on a 5 m grid in EPSG:3035, sampled per point by Django
# (SNOW-917) rather than rendered by MapLibre.
#
# Nothing about the grid's *geometry* is here on purpose. Cell size, tile size,
# skirt width, projection and the height encoding live in
# scripts/terrain_grid.py and are published in grid.json, because they are a
# contract with another repository rather than a knob on this build. What is
# settable here is which ground to cover and where to do the work.

# Version segment in the terrain tile URLs. Same job as TILE_VERSION: tiles are
# served immutable for a year and cached by URL, so a rebuilt grid under a fixed
# path would be invisible to every client still holding the old one. The Worker
# ignores the segment and always reads terrain/{x}/{y}.s16, so a bump needs no
# Worker deploy — only a rebuilt grid.json naming the new prefix.
#
# Bump it for any change to the grid definition, not just to the heights: a
# client caching tiles cut on one geometry and reading them under another
# decodes silently wrong answers rather than failing.
#
# v2 (SNOW-1505): the Alps beyond Switzerland, from the national models in our
# Mapterhorn copy, with swissALTI3D's heights unchanged inside its coverage.
: "${TERRAIN_VERSION:=v2}"

# XYZ-style template the Worker serves, relative to the origin. Written into
# grid.json as tile_url_template.
#
# Assigned rather than defaulted with `${VAR:=default}` for the same reason as
# TILE_PATH: the value contains braces, and inside a parameter expansion the
# first unescaped `}` ends the expansion.
if [ -z "${TERRAIN_TILE_PATH:-}" ]; then
    TERRAIN_TILE_PATH="terrain/${TERRAIN_VERSION}/{x}/{y}.s16"
fi

# Subdirectory of DIST_DIR, and the bucket prefix. The Worker maps
# /terrain/v1/{x}/{y}.s16 onto terrain/{x}/{y}.s16 in the bucket, and any later
# version onto terrain/<version>/{x}/{y}.s16 (SNOW-1505).
: "${TERRAIN_DIR:=terrain}"

# Ground to cover, as a WGS84 bounding box: west south east north, space
# separated. The default is swissALTI3D's own published extent — Switzerland
# and Liechtenstein — so the fetch asks for everything the source has.
#
# The *grid* is Alps-wide regardless; this is only which part of it gets data.
# Narrow it to build one region while iterating:
#
#     TERRAIN_BBOX="7.5 46.0 8.0 46.4" ./scripts/build-terrain.sh
: "${TERRAIN_BBOX:=5.95 45.72 10.50 47.83}"

# Source resolution to download, in metres. swissALTI3D publishes 0.5 m and 2 m;
# 2 m still oversamples the 5 m grid enough for the box filter to have something
# to average, at a sixteenth of the download.
: "${TERRAIN_GSD:=2}"

# Where the build's intermediates live: the downloaded GeoTIFFs, the warped
# raster and the flat grid. Tens of GB, all of it disposable once the tiles are
# published. Gitignored.
: "${TERRAIN_WORK_DIR:=work/terrain}"

# Parallel downloads. The source is tens of thousands of small files, so this is
# latency-bound rather than bandwidth-bound; 8 is polite to data.geo.admin.ch
# and still saturates a normal link.
: "${TERRAIN_JOBS:=8}"

# --- Terrain beyond Switzerland (SNOW-1505) ----------------------------------
#
# Outside swissALTI3D's coverage the grid is filled from our own copy of
# Mapterhorn's Terrarium tiles (/dem/<version>/, SNOW-1444), clipped to the
# coverage of the national models Mapterhorn holds. Ground only Copernicus
# GLO-30 covers stays absent, and the Worker answers 204 there as before.

# The part of the supported area (DEM_AREA) the Mapterhorn fill covers, as a
# WGS84 box: west south east north, space separated. The Alps; the supported
# area's Pyrenees and Corsica fall outside it.
#
# Set it EMPTY to rebuild the swissALTI3D-only grid exactly as v1 built it:
#
#     TERRAIN_MAPTERHORN_BBOX= TERRAIN_VERSION=v1 ./scripts/build-terrain.sh
#
# Hence `=` rather than `:=` — an explicitly empty value has to survive.
: "${TERRAIN_MAPTERHORN_BBOX=5.0 43.7 16.6 48.4}"

# Which of our elevation copies (dem/<version>/ on TILES_ORIGIN) the terrain
# build reads its z14 tiles from. The copy's manifest.json must record
# max_zoom >= 14; the build stops otherwise.
: "${TERRAIN_DEM_VERSION:=2026-12}"

# Mapterhorn's per-source credits, read from beside download_urls.json.
: "${TERRAIN_MAPTERHORN_ATTRIBUTION:=${DEM_SOURCE_ORIGIN:-https://download.mapterhorn.com}/attribution.json}"

# Mapterhorn's per-source coverage polygons. `tarballs` (the default): the
# build assembles them itself from the coverage.gpkg at the head of each source
# tarball. Set it to a GeoJSON or GeoPackage path or URL to use another file.
: "${TERRAIN_MAPTERHORN_COVERAGE:=tarballs}"

# The live terrain version the pre-upload check compares Swiss heights against
# (vm-build.sh terrain), and the seed that picks its sample tiles. The seed is
# fixed so a rerun checks the same tiles.
: "${TERRAIN_REFERENCE_VERSION:=v1}"
: "${TERRAIN_COMPARE_SEED:=1505}"

# --- Terrain-class tileset (SNOW-987) ---------------------------------------
#
# A third set of objects on the origin, derived from the elevation grid above:
# every 5 m cell's height, slope band and aspect octant, warped to Web Mercator
# and cut as PNG map tiles the browser can read pixel by pixel. As with the
# grid, the encoding is not configurable here — it lives in
# scripts/terrain_class.py and is published in tiles.json, because the browser
# decodes it.

# Version segment in the class tile URLs. Same job and same rule as
# TERRAIN_VERSION: tiles are immutable for a year, so a rebuild under a fixed
# URL is invisible. v1 and v2 live at the unversioned terrain-class/{z}/{x}/{y}.png;
# from v3 each version has its own prefix, terrain-class/<version>/ (SNOW-1505),
# which upload.sh writes and the Worker reads.
#
# Bump it for any change to the pixel contract or the kernel, not only to the
# heights underneath: a pixel decoded under the wrong contract is a wrong slope
# colour, not an error.
#
# v2: the first live build published z14 tiles whose bands were out of step (the
# one-call warp this branch replaced with strips); v1 URLs stay cached for a
# year at the edge and in browsers.
#
# v3 (SNOW-1505): classified from the v2 grid, which reaches beyond Switzerland.
: "${TERRAIN_CLASS_VERSION:=v3}"

# Subdirectory of DIST_DIR, and the bucket prefix.
: "${TERRAIN_CLASS_DIR:=terrain-class}"

# The class planes and the warped Mercator rasters: ~20 GB for Switzerland on
# top of TERRAIN_WORK_DIR, all disposable once the tiles are published.
: "${TERRAIN_CLASS_WORK_DIR:=work/terrain-class}"

# Zoom levels built. NOT a free choice: the Worker answers 204 outside z12-14
# and terrain_class.py publishes the same range in tiles.json, so these may
# narrow the build (to iterate on one level, say) but never widen it.
# tests/test_config.py pins the defaults to the other two.
: "${TERRAIN_CLASS_MIN_ZOOM:=12}"
: "${TERRAIN_CLASS_MAX_ZOOM:=14}"

# --- Terrain-MSA tileset (SNOW-1722) -----------------------------------------
#
# A fourth set of objects, also derived from the elevation grid: for Swiss
# ground, the 85th-percentile slope within a 40 m disc of each point, one grey
# byte per pixel, at the class tiles' zooms. As with the class tiles the
# encoding lives in scripts/terrain_msa.py and is published in tiles.json.

# Version segment in the MSA tile URLs, for the same reason as
# TERRAIN_CLASS_VERSION. This set was born versioned: every version, v1
# included, lives under terrain-msa/<version>/ in the bucket. Bump it for any
# change to the contract, the disc, the percentile or the border.
: "${TERRAIN_MSA_VERSION:=v1}"

# Subdirectory of DIST_DIR, and the bucket prefix.
: "${TERRAIN_MSA_DIR:=terrain-msa}"

# The border mask, the MSA plane and the warped Mercator rasters: a few GB on
# top of TERRAIN_WORK_DIR, disposable once the tiles are published. One per
# version, so a version bump never reuses the last version's planes.
: "${TERRAIN_MSA_WORK_DIR:=work/terrain-msa/${TERRAIN_MSA_VERSION}}"

# Zoom levels built. NOT a free choice, as for the class tiles: the Worker
# answers 204 outside z12-14 and terrain_msa.py publishes the same range.
# tests/test_config.py pins the defaults to the other two.
: "${TERRAIN_MSA_MIN_ZOOM:=12}"
: "${TERRAIN_MSA_MAX_ZOOM:=14}"

# Switzerland's national border, from swisstopo's swissBOUNDARIES3D, committed
# so a build is reproducible. The output is cut to it; the disc still reads
# the heights beyond it.
: "${TERRAIN_MSA_OUTLINE:=terrain/switzerland.geojson}"

# --- 3-D map elevation copy (SNOW-1444) -------------------------------------
#
# Our own copy of Mapterhorn's Terrarium WebP tiles, clipped to Snowdesk's
# supported area, served at /dem/<version>/{z}/{x}/{y}.webp for
# snowdesk-data-pipeline's /map/3d/ (MAP_3D_DEM_TILE_URL). Mapterhorn asks users
# to copy its archives rather than hotlink tiles.mapterhorn.com.
#
# Unlike the tilesets above, the version is part of the bucket key: each refresh
# is a new dem/<version>/ beside the last, and the Worker reads the version it is
# asked for, so a rollback is an env change on the Django side. There is no
# default version: build-dem.sh takes it as an argument, so a refresh cannot
# overwrite the copy production is reading by accident.

# Where Mapterhorn's archives and their catalogue (download_urls.json) are read
# from. pmtiles extract reads byte ranges over HTTP, so nothing is downloaded
# whole.
: "${DEM_SOURCE_ORIGIN:=https://download.mapterhorn.com}"

# The area the copy covers, written by snowdesk-data-pipeline's
# `manage.py export_supported_area` and committed here so a build is
# reproducible and its coverage reviewable in a diff.
: "${DEM_AREA:=dem/supported-area.geojson}"

# Deepest zoom extracted. The 3-D map's raster-dem source stops at z15
# (DEM_MAX_ZOOM in static/js/map_3d_core.js), and each zoom past it would
# quadruple the copy. Keep in step with DEM_MAX_ZOOM in worker/src/dem.js.
: "${DEM_MAX_ZOOM:=15}"

# Subdirectory of DIST_DIR, and the bucket prefix: dist/dem/<version>/ holds
# planet.pmtiles, one 6-<x>-<y>.pmtiles per regional archive and manifest.json.
: "${DEM_DIR:=dem}"

# Downloads in flight per extract. Mapterhorn's mirror is Cloudflare R2, so
# this is about latency, not politeness to a small server.
: "${DEM_DOWNLOAD_THREADS:=8}"

# Upstream OpenFreeMap origin the assets are mirrored from.
: "${UPSTREAM_ORIGIN:=https://tiles.openfreemap.org}"
: "${UPSTREAM_STYLE_URL:=${UPSTREAM_ORIGIN}/styles/liberty}"

# Local staging tree. Mirrors the object layout of the bucket exactly.
: "${DIST_DIR:=dist}"

# Cache-Control values. Tiles, glyphs and sprites are content-addressed by
# snapshot and never change in place. The style is the mutable pointer — it
# names the current PMTiles file — so it gets a short TTL.
: "${IMMUTABLE_CACHE:=public, max-age=31536000, immutable}"
: "${STYLE_CACHE:=public, max-age=3600}"

# --- Offline OpenStreetMap backup -------------------------------------------
#
# A dated snapshot of the raw OSM data for the Alps, plus the layers Snowdesk
# reads from it (places, lifts, ski areas, pistes, summits, huts, getting
# there), kept on a local disk outside git. Nothing is published to R2. See
# "The offline OpenStreetMap backup" in the README.
#
# Geofabrik's Alps extract: the whole Alpine arc in CH, AT, IT and FR, plus DE,
# SI and LI, about 2.3 GB, updated daily, on a fast CDN with no rate limit.
# Overpass, the alternative, resets long queries and is unreachable from the
# cloud sessions.
: "${OSM_SOURCE_ORIGIN:=https://download.geofabrik.de}"
: "${OSM_EXTRACT:=europe/alps}"

# Where the snapshots live: one <date>/ directory per run. On the build
# machine's own disk, never in the repo.
: "${OSM_BACKUP_DIR:=${HOME}/Data/snowdesk/osm}"

# Free space the run insists on before it starts, in GB: the download, the
# filtered copy and the layers, with room to spare.
: "${OSM_MIN_FREE_GB:=8}"

export TILES_ORIGIN R2_BUCKET PMTILES_NAME PLANETILER_AREA PLANETILER_VERSION
export PLANETILER_MEMORY UPSTREAM_ORIGIN UPSTREAM_STYLE_URL DIST_DIR
export IMMUTABLE_CACHE STYLE_CACHE TILE_PATH TILE_VERSION PLANETILER_BOUNDS
export TILE_MIN_ZOOM TILE_MAX_ZOOM
export TERRAIN_VERSION TERRAIN_TILE_PATH TERRAIN_DIR TERRAIN_BBOX TERRAIN_GSD
export TERRAIN_WORK_DIR TERRAIN_JOBS
export TERRAIN_MAPTERHORN_BBOX TERRAIN_DEM_VERSION TERRAIN_MAPTERHORN_ATTRIBUTION
export TERRAIN_MAPTERHORN_COVERAGE TERRAIN_REFERENCE_VERSION TERRAIN_COMPARE_SEED
export TERRAIN_CLASS_VERSION TERRAIN_CLASS_DIR TERRAIN_CLASS_WORK_DIR
export TERRAIN_CLASS_MIN_ZOOM TERRAIN_CLASS_MAX_ZOOM
export TERRAIN_MSA_VERSION TERRAIN_MSA_DIR TERRAIN_MSA_WORK_DIR
export TERRAIN_MSA_MIN_ZOOM TERRAIN_MSA_MAX_ZOOM TERRAIN_MSA_OUTLINE
export DEM_SOURCE_ORIGIN DEM_AREA DEM_MAX_ZOOM DEM_DIR DEM_DOWNLOAD_THREADS
export OSM_SOURCE_ORIGIN OSM_EXTRACT OSM_BACKUP_DIR OSM_MIN_FREE_GB
