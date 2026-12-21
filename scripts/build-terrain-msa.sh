#!/usr/bin/env bash
# Build the terrain-MSA tileset from the elevation grid (SNOW-1722).
#
# Switzerland's border -> a mask on the 10 m output grid; grid.raw -> the 85th
# percentile of the slope within 40 m of every 10 m cell, in EPSG:3035, 255
# outside the border -> warp to Web Mercator at z12, z13, z14 -> cut greyscale
# PNG tiles into dist/terrain-msa/. Then ./scripts/upload.sh.
#
#     ./scripts/build-terrain-msa.sh
#
# Runs after build-terrain.sh and reads what it left in TERRAIN_WORK_DIR:
# grid.raw, the flat Int16 grid the published .s16 tiles were cut from, and
# manifest.json, which says where it is. The slope is the class tiles' (the
# same kernel on the same heights), so the order is compute-then-warp, as for
# them. See scripts/terrain_msa.py and scripts/classify_msa.py.
#
# The border is terrain/switzerland.geojson (TERRAIN_MSA_OUTLINE). Only the
# output is cut to it: the disc reads the heights on both sides.
#
# Requires GDAL (ogr2ogr, gdal_rasterize, gdalwarp), Python 3.12+ and numpy.
#
#     Debian/Ubuntu:  sudo apt-get install -y gdal-bin python3 python3-numpy
#     macOS:          brew install gdal && pip install numpy
#
# Sizing, estimated rather than measured: the outline's window is ~35,000 x
# 22,000 output cells, so ~0.8 GB each for the mask and the plane; the Mercator
# rasters are two bytes a pixel, ~5 GB across the three zooms (z14 ~3.7 GB);
# the PNGs a few hundred MB. Budget ~10 GB free on top of work/terrain. The
# percentile is the slow part: about 4.4 s per million Swiss outputs on one
# core of a 2026 laptop, so ~30 minutes for the ~410 million in Switzerland
# (classify_msa.py --benchmark measures the box it runs on). The cutter
# prints the real tile count and bytes per tile when it finishes.
#
# Every stage is skipped if its output is already there and newer than its
# inputs, so an interrupted run resumes and a changed input is redone;
# FORCE_TERRAIN_MSA=1 redoes them all.

set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/config.sh
source scripts/config.sh
# shellcheck source=scripts/failure.sh
source scripts/failure.sh

# PYTHON must be a path to an interpreter, not a command line — it is invoked
# quoted, so "uv run python" would be looked up as a single executable name.
python=${PYTHON:-python3}

if ! "$python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
    log "error: ${python} is not a usable Python 3.12+ interpreter" >&2
    exit 1
fi
if ! "$python" -c 'import numpy' 2>/dev/null; then
    cat >&2 <<EOF
error: ${python} cannot import numpy, which the classifier needs

    sudo apt-get install -y python3-numpy     # Debian/Ubuntu
    pip install '.[build]'                    # anywhere else
EOF
    exit 1
fi
for tool in ogr2ogr gdal_rasterize gdalwarp; do
    command -v "$tool" >/dev/null 2>&1 || {
        log "error: ${tool} not found — install GDAL (apt install gdal-bin, brew install gdal)" >&2
        exit 1
    }
done

raw="${TERRAIN_WORK_DIR}/grid.raw"
manifest="${TERRAIN_WORK_DIR}/manifest.json"
outline=$TERRAIN_MSA_OUTLINE
work=$TERRAIN_MSA_WORK_DIR
mask="${work}/mask.raw"
vrt="${work}/msa.vrt"
plane="${work}/msa.raw"
out="${DIST_DIR}/${TERRAIN_MSA_DIR}"
force=${FORCE_TERRAIN_MSA:-0}

# One build at a time per work directory, as for the class tiles: two builds
# together each rewrite the other's half-written raster.
mkdir -p "$work"
if command -v flock >/dev/null 2>&1; then
    exec 9>"${work}/.build.lock"
    flock -n 9 || {
        log "error: another terrain-MSA build holds ${work}/.build.lock — wait for it, or stop it" >&2
        exit 1
    }
fi

if [ ! -s "$raw" ] || [ ! -s "$manifest" ]; then
    cat >&2 <<EOF
error: ${raw} or ${manifest} is missing

The MSA tileset is derived from the elevation grid. Build that first:

    ./scripts/build-terrain.sh
EOF
    exit 1
fi
if [ ! -s "$outline" ]; then
    log "error: ${outline} is missing — it is committed; check out the repository whole" >&2
    exit 1
fi

mkdir -p "$out"

free_gb=$(df -Pk "$work" | awk 'NR==2 {print int($4 / 1048576)}')
if [ "${free_gb:-0}" -lt 10 ]; then
    log "warning: ${free_gb} GB free; the MSA build needs ~10 GB of mask, plane," >&2
    log "         Mercator rasters and tiles" >&2
fi

# The grid's extent and shape, from the same call build-terrain.sh made, so the
# window is read from exactly the cells grid.raw holds.
read -r te_w te_s te_e te_n _ _ _ _ \
    < <("$python" scripts/terrain_grid.py extent --manifest "$manifest")
cell=$("$python" scripts/terrain_grid.py gdal-args cell-size)
cols=$(( (te_e - te_w) / cell ))
rows=$(( (te_n - te_s) / cell ))

# The outline's box in EPSG:3035 on the 10 m output grid: the extent the mask
# is rasterised over and the plane is computed over.
read -r w_w w_s w_e w_n w_cols w_rows \
    < <("$python" scripts/terrain_msa.py window --outline "$outline")
spacing=$(( (w_e - w_w) / w_cols ))

# --- 1. The border, on the output grid ------------------------------------------
stage "rasterising Switzerland's border" \
    "ogr2ogr or gdal_rasterize stopped: usually the disk (df -h /). Nothing has been uploaded." \
    "Run the same command again: finished stages are skipped."

# Reused only when newer than the outline it was burned from, so an edited
# border is never masked with the old one.
if [ -s "$mask" ] && [ "$mask" -nt "$outline" ] && [ "$force" != "1" ]; then
    log "==> ${mask} is newer than ${outline} — skipping the border; FORCE_TERRAIN_MSA=1 to redo"
else
    log "==> rasterising ${outline} onto ${w_cols}x${w_rows} cells of ${spacing} m"
    # Reprojected first: gdal_rasterize burns vertices as it finds them and
    # does not reproject on its way in. With a vertex every few metres, the
    # straight edges between them stay within a fraction of a cell of the
    # true border in EPSG:3035.
    projected="${work}/outline-3035.geojson"
    rm -f "$projected"
    ogr2ogr -f GeoJSON -t_srs EPSG:3035 -nln border "$projected" "$outline"

    # Burned 1 inside, 0 outside, on the output grid itself. The default rule
    # — a cell is inside when its centre is — so Büsingen and Campione, holes
    # in the outline, are outside like anything across the border.
    tmp="${work}/.mask.raw"
    rm -f "$tmp" "${tmp%.raw}.hdr" "${tmp}.hdr"
    gdal_rasterize -q \
        -l border \
        -burn 1 -init 0 -ot Byte \
        -a_srs EPSG:3035 \
        -te "$w_w" "$w_s" "$w_e" "$w_n" \
        -tr "$spacing" "$spacing" \
        -of ENVI \
        "$projected" "$tmp"
    expected=$((w_cols * w_rows))
    actual=$(wc -c <"$tmp" | tr -d ' ')
    if [ "$actual" != "$expected" ]; then
        log "error: the border mask is ${actual} bytes, expected ${expected}" >&2
        exit 1
    fi
    rm -f "${tmp%.raw}.hdr" "${tmp}.hdr"
    mv "$tmp" "$mask"
fi

# --- 2. The 85th-percentile slope, in EPSG:3035 ---------------------------------
stage "computing the 85th-percentile slope" \
    "The classifier stopped: usually memory or the disk (free -g and df -h / show them). Nothing has been uploaded." \
    "Run the same command again: finished stages are skipped. If it stops here twice, send Claude the box and the 20 lines above it."

# Reused only when the plane and its VRT are newer than both inputs: a rebuilt
# grid.raw or a redone mask makes them stale.
if [ -s "$vrt" ] && [ -s "$plane" ] \
    && [ "$vrt" -nt "$raw" ] && [ "$vrt" -nt "$mask" ] \
    && [ "$plane" -nt "$raw" ] && [ "$plane" -nt "$mask" ] \
    && [ "$force" != "1" ]; then
    log "==> ${vrt} is newer than grid.raw and the mask — skipping the percentile; FORCE_TERRAIN_MSA=1 to redo"
else
    "$python" scripts/classify_msa.py --benchmark --window "$w_w" "$w_s" "$w_e" "$w_n"
    "$python" scripts/classify_msa.py \
        --raster "$raw" \
        --west "$te_w" --north "$te_n" \
        --cols "$cols" --rows "$rows" \
        --window "$w_w" "$w_s" "$w_e" "$w_n" \
        --mask "$mask" \
        --out "$work"
fi

# --- 3. Warp to Web Mercator, one raster per zoom -----------------------------
stage "warping the MSA plane to Web Mercator" \
    "gdalwarp stopped: usually the disk is full (df -h /). Nothing has been uploaded." \
    "Run the same command again: finished zooms are skipped."

zooms=$(seq "$TERRAIN_MSA_MIN_ZOOM" "$TERRAIN_MSA_MAX_ZOOM")
for zoom in $zooms; do
    name="mercator-z${zoom}.raw"
    # Reused only when newer than the plane's VRT, so a recomputed plane is
    # warped again.
    if [ -s "${work}/${name}" ] && [ "${work}/${name}" -nt "$vrt" ] && [ "$force" != "1" ]; then
        log "==> z${zoom}: ${name} is newer than the plane — skipping warp"
        continue
    fi

    # The pixel grid comes from terrain_msa.py, the same function the cutter
    # slices with.
    read -r m_w _ m_e _ width height _ _ tiles_x tiles_y \
        < <("$python" scripts/terrain_msa.py mercator-extent \
            --outline "$outline" --zoom "$zoom")
    log "==> z${zoom}: warping to ${width}x${height} px (${tiles_x}x${tiles_y} tiles)"

    # The class build's flags, for the class build's reasons (see
    # build-terrain-class.sh): -r near, because every byte is a code and an
    # average of two is a third; -et 0, because verify.sh compares a pixel
    # with the output cell under its centre; -dstalpha with INIT_DEST=0 and
    # no nodata, because 255 is a code — the alpha band says where the plane
    # does not reach, and the cutter turns that into 255. ENVI BIP is the
    # grey byte and its alpha, pixel by pixel. In strips, as the class build
    # learned to warp z14.
    tmp="${work}/.warp-z${zoom}"
    rm -rf "$tmp"
    mkdir -p "$tmp"
    : >"${tmp}/${name}"
    strip=0
    while read -r s_s s_n s_height; do
        strip=$((strip + 1))
        part="${tmp}/strip-${strip}.raw"
        gdalwarp -q \
            -t_srs EPSG:3857 \
            -te "$m_w" "$s_s" "$m_e" "$s_n" \
            -ts "$width" "$s_height" \
            -r near \
            -et 0 \
            -ot Byte \
            -dstalpha \
            -wo INIT_DEST=0 \
            -multi -wo NUM_THREADS=ALL_CPUS -wm 1024 \
            -of ENVI -co INTERLEAVE=BIP \
            "$vrt" "$part"

        hdr="${part%.raw}.hdr"
        [ -f "$hdr" ] || hdr="${part}.hdr"
        if [ -f "$hdr" ] && ! grep -qi '^interleave *= *bip' "$hdr"; then
            log "error: ${hdr} is not pixel-interleaved; the cutter assumes grey then alpha per pixel" >&2
            exit 1
        fi
        expected=$((width * s_height * 2))
        actual=$(wc -c <"$part" | tr -d ' ')
        if [ "$actual" != "$expected" ]; then
            log "error: z${zoom} strip ${strip} is ${actual} bytes, expected ${expected}" >&2
            exit 1
        fi
        cat "$part" >>"${tmp}/${name}"
        rm -f "$part" "$hdr"
        log "    z${zoom}: strip ${strip} (${s_height} rows) warped"
    done < <("$python" scripts/terrain_msa.py mercator-strips \
        --outline "$outline" --zoom "$zoom" \
        --strip-tiles "${TERRAIN_MSA_STRIP_TILES:-16}")

    # Moved into place only once whole, so a half-done warp is redone.
    mv "${tmp}/${name}" "${work}/${name}"
    rm -rf "$tmp"
done

# --- 4. Cut the tiles ---------------------------------------------------------
stage "cutting the MSA tiles" \
    "Cutting stopped: usually the disk is full (df -h /). Nothing has been uploaded." \
    "Run the same command again."

# shellcheck disable=SC2086 - zooms is a list of integers, deliberately split
"$python" scripts/cut_terrain_msa_tiles.py \
    --work "$work" \
    --outline "$outline" \
    --manifest "$manifest" \
    --out "$out" \
    --origin "$TILES_ORIGIN" \
    --version "$TERRAIN_MSA_VERSION" \
    --zooms $zooms

echo
log "==> ${out} ready: $(du -sh "$out" | cut -f1)"
log "    deploy the Worker first if it predates SNOW-1722: cd worker && npx wrangler deploy"
log "    publish with: ./scripts/upload.sh"
log "    then:         ./scripts/verify.sh"
echo
log "    ${work} holds ~$(du -sh "$work" 2>/dev/null | cut -f1) of intermediates"
log "    and can be deleted once the tiles are published."
