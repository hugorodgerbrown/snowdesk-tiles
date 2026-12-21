#!/usr/bin/env bash
# Acceptance checks against the published origin (SNOW-485).
#
# Exits non-zero on the first failure so it can gate a release.
#
#     ./scripts/verify.sh

set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/config.sh
source scripts/config.sh
# shellcheck source=scripts/failure.sh
source scripts/failure.sh

# The helper scripts need the repo's Python (3.12+, as pyproject.toml says):
# macOS ships 3.9 as python3, which gets halfway through the terrain checks
# before a traceback. Check up front, as build.sh does. PYTHON must be a path
# to an interpreter, not a command line — it is invoked quoted.
python=${PYTHON:-python3}

if ! "$python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
    found=$("$python" -c 'import sys; print("Python %d.%d" % sys.version_info[:2])' 2>/dev/null || echo "not found")
    cat >&2 <<EOT
error: ${python} is not a usable Python 3.12+ interpreter (${found})

Point PYTHON at a newer one. With uv:

    PYTHON=\$(uv python find 3.12) ./scripts/verify.sh
EOT
    exit 1
fi

stage "verifying the published tiles" \
    "A check failed, or could not run (the network, or a file it reads such as verify-gap.json is missing). The line just above says which. The tiles stay published either way." \
    "Send Claude the box and the 30 lines above it."

: "${SITE_ORIGIN:=https://snowdesk.info}"

failures=0
check() {
    local label=$1 expected=$2 actual=$3
    if [ "$actual" = "$expected" ]; then
        logf '  ok    %s' "$label"
    else
        logf '  FAIL  %s (expected %s, got %s)' "$label" "$expected" "$actual"
        failures=$((failures + 1))
    fi
}

status() { curl -so /dev/null -w '%{http_code}' "$@"; }
# -I so this stays a HEAD request. Without it, checking the content type of the
# archive downloads 1.5 GB to read one response header.
content_type() { curl -sI -o /dev/null -w '%{content_type}' "$@"; }
# `|| true` is load-bearing: grep exits 1 when the header is absent, and under
# `set -o pipefail` that kills the whole script — silently, before the summary,
# so a clean run reports failure.
header() { curl -sI "$1" | tr -d '\r' | grep -i "^$2:" | cut -d' ' -f2- | tail -1 || true; }

log "==> ${TILES_ORIGIN}"

check "style responds" 200 "$(status "${TILES_ORIGIN}/styles/liberty")"

residual=$(curl -s "${TILES_ORIGIN}/styles/liberty" | grep -c "$UPSTREAM_ORIGIN" || true)
check "no residual upstream references in style" 0 "$residual"

# The hard requirement for the client-side PMTiles reader: a byte range must
# come back as 206, not a 200 with the whole multi-GB file.
check "pmtiles serves ranges" 206 \
    "$(status -r 0-1000 "${TILES_ORIGIN}/${PMTILES_NAME}")"

sprite=$(curl -s "${TILES_ORIGIN}/styles/liberty" | sed -n 's/.*"sprite"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)
if [ -n "$sprite" ]; then
    check "sprite atlas responds" 200 "$(status "${sprite}.png")"
    check "sprite index responds" 200 "$(status "${sprite}.json")"
else
    log "  skip  sprite (no string sprite field in style)"
fi

check "glyphs respond" 200 \
    "$(status "${TILES_ORIGIN}/fonts/Noto%20Sans%20Regular/0-255.pbf")"

# The shaded-relief raster is a separate pyramid from the PMTiles archive and is
# easy to forget: the map renders fine at the zoom levels you happen to test and
# 404s the background when zoomed out.
check "natural earth raster responds" 200 \
    "$(status "${TILES_ORIGIN}/natural_earth/ne2sr/0/0/0.png")"
check "natural earth webp responds" 200 \
    "$(status "${TILES_ORIGIN}/natural_earth/ne2sr/0/0/0.webp")"

# Vector tiles come from the Worker, not the bucket. Until it is deployed the
# style resolves and every other asset loads while the map renders empty, so
# these are the checks that tell the two states apart.
check "vector tile responds" 200 \
    "$(status "${TILES_ORIGIN}/tiles/${TILE_VERSION}/0/0/0.mvt")"
check "vector tile is protobuf" "application/x-protobuf" \
    "$(content_type "${TILES_ORIGIN}/tiles/${TILE_VERSION}/0/0/0.mvt")"
check "tilejson responds" 200 \
    "$(status "${TILES_ORIGIN}/tiles/${TILE_VERSION}/tiles.json")"

# The style must state the vector source's zoom range, and state it correctly.
# The rewrite drops the upstream `url` that used to carry it in TileJSON, and a
# vector source with no maxzoom defaults to 22 in MapLibre: the client then asks
# for z15+ tiles the archive does not hold (204, empty) instead of overzooming
# z14, and every basemap layer disappears above z14. Nothing else in this suite
# notices — the whole thing passed while the map rendered blank when zoomed in.
#
# Compared against the archive's own header via the Worker's TileJSON rather
# than against config.sh, so a rebuild that changes the range and a style that
# was not rebuilt with it cannot agree by accident.
#
# Parsed with Python rather than sed: the vector source's own tiles template
# contains `{z}/{x}/{y}`, so any attempt to slice its JSON object on braces
# stops inside the URL. Every other script here already needs an interpreter.
zoom_range() {
    "$python" -c '
import json, sys
doc = json.load(sys.stdin)
source = doc.get("sources", {}).get(sys.argv[1], doc) if sys.argv[1] else doc
print(source.get("minzoom", "<unset>"), source.get("maxzoom", "<unset>"))
' "$1" 2>/dev/null || echo "<unreadable> <unreadable>"
}

read -r want_min want_max < <(curl -s "${TILES_ORIGIN}/tiles/${TILE_VERSION}/tiles.json" | zoom_range "")
read -r got_min got_max < <(curl -s "${TILES_ORIGIN}/styles/liberty" | zoom_range openmaptiles)

check "style declares vector minzoom" "$want_min" "$got_min"
check "style declares vector maxzoom" "$want_max" "$got_max"

# The attribution goes the same way as the zoom range if it is not stated: it
# lived in the TileJSON the rewrite drops, and the Snowdesk legend builds its
# "Map data" section by reading `attribution` off each runtime source. With none
# on any source the section renders as a bare heading and the OpenStreetMap and
# OpenMapTiles credits we are obliged to show are simply absent (SNOW-640).
# Nothing else here notices — every asset loads and the map renders correctly.
#
# Compared against the Worker's TileJSON for the same reason as the zoom range:
# both surfaces publish this string, a client can reach either, and comparing
# them to each other is the only way a copy that was not rebuilt shows up.
#
# Not folded into zoom_range: the value contains spaces, so `read -r a b` would
# split it across fields.
attribution() {
    "$python" -c '
import json, sys
doc = json.load(sys.stdin)
source = doc.get("sources", {}).get(sys.argv[1], doc) if sys.argv[1] else doc
print(source.get("attribution") or "<unset>")
' "$1" 2>/dev/null || echo "<unreadable>"
}

want_attribution=$(curl -s "${TILES_ORIGIN}/tiles/${TILE_VERSION}/tiles.json" | attribution "")
got_attribution=$(curl -s "${TILES_ORIGIN}/styles/liberty" | attribution openmaptiles)

check "style declares vector attribution" "$want_attribution" "$got_attribution"

# Coverage, at named places rather than in the abstract. A regional extract is
# clipped to a polygon, not a bounding box, so tiles are served across the whole
# bbox and are simply empty outside it — every status check passes while parts
# of Switzerland render blank. Basel returned 0 bytes under the "alps" extract
# and nothing caught it.
#
# z10 tiles carrying real map data are tens of kB; a few hundred bytes means
# boundary lines and nothing else.
: "${MIN_TILE_BYTES:=20000}"
coverage() {
    local label=$1 tile=$2
    local bytes
    bytes=$(curl -s -o /dev/null -w '%{size_download}' "${TILES_ORIGIN}/tiles/${TILE_VERSION}/${tile}.mvt")
    if [ "$bytes" -ge "$MIN_TILE_BYTES" ]; then
        logf '  ok    coverage: %s (%s bytes)' "$label" "$bytes"
    else
        logf '  FAIL  coverage: %s is empty or sparse (%s bytes)' "$label" "$bytes"
        failures=$((failures + 1))
    fi
}

# Corners and edges of the served area, not a tour of the middle. Basel and
# Ajoie sit in the Swiss north-west, which is exactly what the "alps" polygon
# clipped off while every check around the Alps kept passing.
#
# The Pyrenees and Corsica appear in the region reference data but are not served
# on the map, so they are deliberately not checked here. If that changes, the
# bounding box in config.sh has to change with it — neither is anywhere near
# this box.
coverage "Basel (CH N)" 10/533/357
coverage "Ajoie (CH NW)" 10/532/358
coverage "Geneva (CH W)" 10/529/363
coverage "Zermatt (CH alpine)" 10/534/364
coverage "St Gallen (CH E)" 10/538/358
coverage "Ybbstaler (AT N)" 10/554/356
coverage "Semmering (AT E)" 10/557/357
coverage "Innsbruck (AT)" 10/544/359
coverage "Canin (IT Giulie)" 10/550/362
coverage "Bolzano (IT)" 10/544/362
coverage "Grenoble (FR Alps)" 10/528/367

# --- Terrain elevation grid (SNOW-908) --------------------------------------
#
# Nothing renders these, so none of the failures below would show up on a map.
# They surface as a wrong slope angle on a route line, which is the failure mode
# this whole layer exists to avoid — so they are checked here rather than left
# to be noticed downstream.
#
# TERRAIN=0 skips the section. That is for publishing a basemap-only change
# before the terrain build has ever been run; it is not a way past a failure.
if [ "${TERRAIN:-1}" != "1" ]; then
    echo
    log "  skip  terrain checks (TERRAIN=0)"
else
    echo
    terrain_url="${TILES_ORIGIN}/terrain/${TERRAIN_VERSION}"

    check "terrain grid definition responds" 200 "$(status "${terrain_url}/grid.json")"
    check "terrain grid definition is json" "application/json" \
        "$(content_type "${terrain_url}/grid.json")"

    # The published definition against the one this repo builds on. This is the
    # contract SNOW-917 decodes tiles with, and the two live in different
    # repositories, so a grid rebuilt with new geometry and a Django side still
    # reading the old numbers would not fail — it would return plausible,
    # silently wrong heights. Comparing the published copy to the committed one
    # is the only place that shows up.
    #
    # Only the geometry and encoding are compared. Coverage, provenance and the
    # URL template legitimately differ between a definition and a build.
    contract() {
        "$python" -c '
import json, sys
doc = json.load(sys.stdin)
keys = ["grid", "crs", "cell_size_m", "tile_cells", "skirt_cells",
        "stored_cells", "tile_bytes", "dtype", "byte_order",
        "height_scale_m", "height_offset_m", "nodata", "row_order",
        "column_order"]
print(json.dumps({k: doc.get(k) for k in keys}, sort_keys=True))
' 2>/dev/null || echo "<unreadable>"
    }

    want_grid=$("$python" scripts/terrain_grid.py definition | contract)
    got_grid=$(curl -s "${terrain_url}/grid.json" | contract)
    check "terrain grid matches scripts/terrain_grid.py" "$want_grid" "$got_grid"

    # The sources (SNOW-1505): swissALTI3D first — SNOW-917 reads the order as
    # well as the tier — and, where Mapterhorn fills the rest, one entry with
    # a credit per national model. A mosaic published without its credits is a
    # licence breach that renders perfectly.
    sources_shape() {
        "$python" -c '
import json, sys
doc = json.load(sys.stdin)
sources = doc.get("sources") or []
ids = [s.get("id") for s in sources]
first = ids[0] if ids else "<none>"
mapterhorn = [s for s in sources if s.get("id") == "mapterhorn"]
credits = "credits" if mapterhorn and mapterhorn[0].get("credits") else "no-credits"
print(first, credits)
' 2>/dev/null || echo "<unreadable> <unreadable>"
    }
    read -r first_source credits_state < <(curl -s "${terrain_url}/grid.json" | sources_shape)
    check "terrain grid lists swissALTI3D first" swissalti3d "$first_source"
    check "terrain grid credits every Mapterhorn model" credits "$credits_state"

    # A tile is a fixed-size array, and the size is the contract. A short body
    # decodes as garbage from the first row rather than failing, so the length
    # is worth asserting on its own.
    tile_bytes=$("$python" -c \
        'import sys; sys.path.insert(0, "scripts"); import terrain_grid; print(terrain_grid.TILE_BYTES)')

    # Named places again, and for the same reason as the vector coverage checks
    # — except that here a wrong answer is a *number*, not a blank screen. A
    # grid that is offset, flipped north-south, or built in the wrong projection
    # still returns a plausible height for every coordinate; only comparing
    # against ground whose elevation is known catches it.
    #
    # Ranges rather than exact values. These assert that the grid is correctly
    # georeferenced, which is this suite's job; they do not assert swissALTI3D's
    # absolute accuracy, which is swisstopo's.
    elevation() {
        local label=$1 lon=$2 lat=$3 low=$4 high=$5
        local tx ty row col body_size height

        read -r tx ty row col < <("$python" scripts/terrain_grid.py cell "$lon" "$lat")
        body_size=$(curl -s -o /dev/null -w '%{size_download}' \
            "${terrain_url}/${tx}/${ty}.s16")
        if [ "$body_size" != "$tile_bytes" ]; then
            logf '  FAIL  terrain: %s tile %s/%s is %s bytes, expected %s' \
                "$label" "$tx" "$ty" "$body_size" "$tile_bytes"
            failures=$((failures + 1))
            return
        fi

        height=$(curl -s "${terrain_url}/${tx}/${ty}.s16" \
            | "$python" scripts/terrain_grid.py read-cell "$row" "$col")
        if [ "$height" = "nodata" ] || [ "$height" = "short" ]; then
            logf '  FAIL  terrain: %s reads %s, expected %s-%s m' \
                "$label" "$height" "$low" "$high"
            failures=$((failures + 1))
        elif awk -v h="$height" -v lo="$low" -v hi="$high" \
            'BEGIN { exit !(h >= lo && h <= hi) }'; then
            logf '  ok    terrain: %s (%s m)' "$label" "$height"
        else
            logf '  FAIL  terrain: %s reads %s m, expected %s-%s m' \
                "$label" "$height" "$low" "$high"
            failures=$((failures + 1))
        fi
    }

    # Lake surfaces first: flat, unambiguous in a terrain model, and known to
    # the metre, so they catch a vertical datum or scale error that mountains
    # are too rough to show. Then the range of the country, high and low, north
    # to south — a north-south flip puts the Jungfrau's height on the Mittelland
    # and nothing else here would notice.
    elevation "Lake Geneva surface" 6.5983 46.4436 368 376
    elevation "Lake Neuchatel surface" 6.7860 46.8860 425 433
    elevation "Basel (CH N, low)" 7.5886 47.5596 230 320
    elevation "Zermatt village" 7.7481 46.0208 1550 1680
    elevation "Jungfraujoch (CH high)" 7.9806 46.5472 3350 3520
    elevation "Lugano (CH S)" 8.9511 46.0037 260 420

    # Beyond Switzerland (SNOW-1505). Innsbruck was the 204 probe while the
    # grid stopped at the border; it is national-model ground now, so it has a
    # height. The summits are each agency's published height, from 15 m below
    # (a 5 m cell averages a summit down) to 2 m above; the list, with where
    # each number comes from, is scripts/verify_points.json.
    elevation "Innsbruck (AT, valley)" 11.3933 47.2692 550 650
    # A summit is checked at its highest cell within 100 m of the listed
    # coordinate, which is a public position rather than a survey: at the
    # coordinate itself the first Alps-wide grid read up to 88 m low, while the
    # highest cell nearby was within 10 m of every published height.
    if summit_lines=$("$python" scripts/terrain_grid.py summits --url "$terrain_url" 2>&1); then
        while IFS= read -r line; do
            logf '  ok    terrain: %s' "$line"
        done <<<"$summit_lines"
    else
        while IFS= read -r line; do
            case $line in
                FAIL\ *) printf '  FAIL  terrain: %s\n' "${line#FAIL }"
                    failures=$((failures + 1)) ;;
                *) printf '        terrain: %s\n' "$line" ;;
            esac
        done <<<"$summit_lines"
        case $summit_lines in
            *FAIL\ *) ;;
            *) printf '  FAIL  terrain: the summit check could not run\n'
                failures=$((failures + 1)) ;;
        esac
    fi

    # The honest-unknown path, and the one the blocked tickets depend on most.
    # Outside every source there is no height, and the caller has to be able to
    # tell that from a valid one — 204, not a 404 and certainly not a zero.
    # SNOW-839 and SNOW-910 both turn on absent never rendering as gentle.
    while IFS=$'\t' read -r name lon lat; do
        read -r tx ty _ _ < <("$python" scripts/terrain_grid.py cell "$lon" "$lat")
        check "terrain is 204 outside coverage (${name})" 204 \
            "$(status "${terrain_url}/${tx}/${ty}.s16")"
    done < <("$python" -c '
import json
for p in json.load(open("scripts/verify_points.json"))["absent"]:
    print(p["name"], p["lon"], p["lat"], sep="\t")
')

    # What only the build knows: a point inside the supported area that no
    # national model covers (GLO-30-only ground, which the clip leaves out),
    # and where along each seam profile a model covers. build-terrain.sh writes
    # them to dist/terrain/verify-gap.json and a copy to work/terrain, which
    # survives the terrain-class build removing dist/terrain; on another
    # machine, copy it there (vm-build.sh prints it) or point TERRAIN_VERIFY_GAP
    # at it.
    gap_file=${TERRAIN_VERIFY_GAP:-${DIST_DIR}/${TERRAIN_DIR}/verify-gap.json}
    if [ -z "${TERRAIN_VERIFY_GAP:-}" ] && [ ! -s "$gap_file" ] \
        && [ -s "${TERRAIN_WORK_DIR}/verify-gap.json" ]; then
        gap_file="${TERRAIN_WORK_DIR}/verify-gap.json"
    fi
    if [ ! -s "$gap_file" ]; then
        logf '  FAIL  terrain: no %s — the gap probe and seam profiles need it' "$gap_file"
        log "        build-terrain.sh writes it, so it is there only after a local terrain"
        log "        build. On any other machine, copy it from the build box (vm-build.sh"
        log "        prints it) into ${TERRAIN_WORK_DIR}/, or point TERRAIN_VERIFY_GAP at it."
        failures=$((failures + 1))
    else
        gap=$("$python" -c '
import json, sys
gap = json.load(open(sys.argv[1])).get("gap")
print("" if gap is None else "\t".join([gap["name"], str(gap["lon"]), str(gap["lat"])]))
' "$gap_file")
        if [ -z "$gap" ]; then
            log "  skip  terrain: gap probe (every supported-area cell has a national model)"
        else
            IFS=$'\t' read -r name lon lat <<<"$gap"
            read -r tx ty _ _ < <("$python" scripts/terrain_grid.py cell "$lon" "$lat")
            check "terrain is 204 where no national model covers (${name})" 204 \
                "$(status "${terrain_url}/${tx}/${ty}.s16")"
        fi

        # A 10 km line across the border at 5 m: every covered cell has a height,
        # and the two sources agree at the seam within 3 m. If the foreign side
        # has no national model, it must read no height at all.
        while IFS= read -r name; do
            if result=$("$python" scripts/terrain_grid.py profile "$name" \
                --url "$terrain_url" --expect "$gap_file" 2>&1); then
                logf '  ok    terrain: seam %s (%s)' "$name" "${result#ok }"
            else
                logf '  FAIL  terrain: seam %s' "$name"
                printf '%s\n' "$result" | sed 's/^/          /'
                failures=$((failures + 1))
            fi
        done < <("$python" -c '
import json
for p in json.load(open("scripts/verify_points.json"))["profiles"]:
    print(p["name"])
')
    fi

    # A negative index is a caller's arithmetic bug, not missing coverage, and
    # the Worker's route says so. 204 here would let a sign error downstream
    # look exactly like ground nobody has surveyed.
    check "terrain rejects a negative tile index" 404 \
        "$(status "${terrain_url}/-1/-1.s16")"
fi

# --- Terrain-class tiles (SNOW-987) ------------------------------------------
#
# The class tiles' pixels are data, so a broken one does not look broken: a
# tile cut a row out of place, recompressed, or classified with the wrong window
# still decodes to plausible slopes. So the pixels are compared with the answer
# computed from the *elevation* tiles above through the same kernel as
# sample_slope — the class tileset is checked against the grid SNOW-917 reads,
# not against itself.
#
# TERRAIN_CLASS=0 skips the section, for publishing anything else before the
# class tiles have ever been built. It is not a way past a failure.
if [ "${TERRAIN_CLASS:-1}" != "1" ]; then
    echo
    log "  skip  terrain-class checks (TERRAIN_CLASS=0)"
else
    echo
    class_url="${TILES_ORIGIN}/terrain-class/${TERRAIN_CLASS_VERSION}"
    terrain_url="${TILES_ORIGIN}/terrain/${TERRAIN_VERSION}"

    check "terrain-class descriptor responds" 200 "$(status "${class_url}/tiles.json")"
    check "terrain-class descriptor is json" "application/json" \
        "$(content_type "${class_url}/tiles.json")"

    # The pixel contract as published against the one in this repo — the
    # browser decodes with the published one, so a drift here is a wrong colour
    # on a slope rather than an error anywhere.
    class_contract() {
        "$python" -c '
import json, sys
doc = json.load(sys.stdin)
print(json.dumps({k: doc.get(k) for k in ["minzoom", "maxzoom", "tile_size",
    "format", "encoding"]}, sort_keys=True))
' 2>/dev/null || echo "<unreadable>"
    }
    want_class=$("$python" scripts/terrain_class.py descriptor | class_contract)
    got_class=$(curl -s "${class_url}/tiles.json" | class_contract)
    check "terrain-class contract matches scripts/terrain_class.py" \
        "$want_class" "$got_class"

    # Height, band and octant at named places, each compared with what the
    # elevation grid says the pixel should hold. `expect` works at the centre of
    # the z14 pixel the point lands in, not at the point: the warp is
    # nearest-neighbour, so that is the 5 m cell the pixel was taken from.
    #
    # A lake (level ground, and a height known to the metre), a village on a
    # valley floor, and a north face steep enough to sit in the top bands —
    # between them every branch of the encoding.
    classified() {
        local label=$1 lon=$2 lat=$3
        local z x y px py want got tile

        read -r z x y px py < <("$python" scripts/terrain_class.py locate "$lon" "$lat" 14)
        tile="${class_url}/${z}/${x}/${y}.png"
        check "terrain-class: ${label} tile responds" 200 "$(status "$tile")"
        check "terrain-class: ${label} tile is png" "image/png" "$(content_type "$tile")"

        # Every pixel of the tile, not only the probe: opaque, a valid class,
        # no height on a no-data pixel. A tile resampled or re-encoded on its
        # way out fails here rather than at one unlucky pixel.
        got=$(curl -s "$tile" | "$python" scripts/terrain_class.py check-tile || true)
        case $got in
            "ok 0")
                # Published, but every pixel no data: the cutter never writes
                # such a tile, so something else put it there.
                logf '  FAIL  terrain-class: %s tile holds no data at all' "$label"
                failures=$((failures + 1))
                ;;
            ok\ *)
                logf '  ok    terrain-class: %s tile decodes, all opaque (%s data px)' \
                    "$label" "${got#ok }"
                ;;
            *)
                logf '  FAIL  terrain-class: %s tile %s' "$label" "$got"
                failures=$((failures + 1))
                ;;
        esac

        want=$("$python" scripts/terrain_class.py expect "$lon" "$lat" 14 \
            --url "$terrain_url" || true)
        got=$(curl -s "$tile" | "$python" scripts/terrain_class.py read-pixel "$px" "$py" || true)
        check "terrain-class: ${label} (${got})" "$want" "$got"
    }

    classified "Lake Geneva surface" 6.5983 46.4436
    classified "Zermatt village" 7.7491 46.0207
    classified "Eiger north face" 8.0050 46.5830
    # Beyond Switzerland since v3 (SNOW-1505); Innsbruck was the 204 probe.
    classified "Innsbruck (AT)" 11.3933 47.2692

    # Outside coverage, and outside the zoom range: both 204, the cacheable
    # "nothing here", never a 404 and never a pixel.
    read -r z x y _ _ < <("$python" scripts/terrain_class.py locate 4.835 45.764 14)
    check "terrain-class is 204 outside coverage (Lyon)" 204 \
        "$(status "${class_url}/${z}/${x}/${y}.png")"
    read -r z x y _ _ < <("$python" scripts/terrain_class.py locate 7.7491 46.0207 11)
    check "terrain-class is 204 below z12 (Zermatt z11)" 204 \
        "$(status "${class_url}/${z}/${x}/${y}.png")"
fi

# --- Terrain-MSA tiles (SNOW-1722) -------------------------------------------
#
# The class tiles' checks, for a value rather than a class: the published
# contract against terrain_msa.py, every pixel of three Swiss tiles decoded,
# and the probed pixel against the 85th percentile recomputed from the *live
# elevation tiles* — 208 slopes through the scalar kernel — so the MSA tiles
# are checked against the grid SNOW-917 samples, not against themselves.
#
# Then the border, which nothing else shows: a tile across it near Chiasso
# holds no data on its Italian side, and ground with no Swiss value at all —
# Chamonix, Innsbruck, Vaduz (Liechtenstein is not in the outline) — has no
# tile, so it answers 204, never gentle ground.
#
# TERRAIN_MSA=0 skips the section, for publishing anything else before the MSA
# tiles have ever been built. It is not a way past a failure.
if [ "${TERRAIN_MSA:-1}" != "1" ]; then
    echo
    log "  skip  terrain-MSA checks (TERRAIN_MSA=0)"
else
    echo
    msa_url="${TILES_ORIGIN}/terrain-msa/${TERRAIN_MSA_VERSION}"
    terrain_url="${TILES_ORIGIN}/terrain/${TERRAIN_VERSION}"

    check "terrain-msa descriptor responds" 200 "$(status "${msa_url}/tiles.json")"
    check "terrain-msa descriptor is json" "application/json" \
        "$(content_type "${msa_url}/tiles.json")"

    msa_contract() {
        "$python" -c '
import json, sys
doc = json.load(sys.stdin)
print(json.dumps({k: doc.get(k) for k in ["name", "minzoom", "maxzoom",
    "tile_size", "format", "encoding"]}, sort_keys=True))
' 2>/dev/null || echo "<unreadable>"
    }
    want_msa=$("$python" scripts/terrain_msa.py descriptor | msa_contract)
    got_msa=$(curl -s "${msa_url}/tiles.json" | msa_contract)
    check "terrain-msa contract matches scripts/terrain_msa.py" "$want_msa" "$got_msa"

    # Decode every pixel of the tile and count the ones with a value: a tile
    # with none should never have been written.
    msa_tile_decodes() {
        local label=$1 tile=$2 got
        got=$(curl -s "$tile" | "$python" scripts/terrain_msa.py check-tile || true)
        case $got in
            "ok 0")
                logf '  FAIL  terrain-msa: %s tile holds no value at all' "$label"
                failures=$((failures + 1))
                ;;
            ok\ *)
                logf '  ok    terrain-msa: %s tile decodes (%s px with a value)' \
                    "$label" "${got#ok }"
                ;;
            *)
                logf '  FAIL  terrain-msa: %s tile %s' "$label" "$got"
                failures=$((failures + 1))
                ;;
        esac
    }

    # A lake (0 degrees), a village on a valley floor and a north face: at the
    # centre of the z14 pixel each lands in, which is the 10 m output its
    # nearest-neighbour warp took.
    msa_value() {
        local label=$1 lon=$2 lat=$3
        local z x y px py want got tile

        read -r z x y px py < <("$python" scripts/terrain_class.py locate "$lon" "$lat" 14)
        tile="${msa_url}/${z}/${x}/${y}.png"
        check "terrain-msa: ${label} tile responds" 200 "$(status "$tile")"
        check "terrain-msa: ${label} tile is png" "image/png" "$(content_type "$tile")"
        msa_tile_decodes "$label" "$tile"

        want=$("$python" scripts/terrain_msa.py expect "$lon" "$lat" 14 \
            --url "$terrain_url" || true)
        got=$(curl -s "$tile" | "$python" scripts/terrain_msa.py read-pixel "$px" "$py" || true)
        check "terrain-msa: ${label} (${got})" "$want" "$got"
    }

    msa_value "Lake Neuchatel surface" 6.7860 46.8860
    msa_value "Zermatt village" 7.7491 46.0207
    msa_value "Eiger north face" 8.0050 46.5830

    # Across the border at Chiasso: Swiss slopes in the tile, and at a point
    # 1.2 km inside Italy, no data.
    read -r z x y px py < <("$python" scripts/terrain_class.py locate 9.0515 45.8300 14)
    tile="${msa_url}/${z}/${x}/${y}.png"
    check "terrain-msa: Chiasso border tile responds" 200 "$(status "$tile")"
    msa_tile_decodes "Chiasso border" "$tile"
    check "terrain-msa: Italian side of the Chiasso tile is no data" nodata \
        "$(curl -s "$tile" | "$python" scripts/terrain_msa.py read-pixel "$px" "$py" || true)"

    # No Swiss ground in the tile, and a zoom the tiles are not built at.
    while read -r name lon lat; do
        read -r z x y _ _ < <("$python" scripts/terrain_class.py locate "$lon" "$lat" 14)
        check "terrain-msa is 204 outside Switzerland (${name})" 204 \
            "$(status "${msa_url}/${z}/${x}/${y}.png")"
    done <<'EOT'
Chamonix 6.8694 45.9237
Innsbruck 11.3933 47.2692
Vaduz 9.5209 47.1410
EOT
    read -r z x y _ _ < <("$python" scripts/terrain_class.py locate 7.7491 46.0207 11)
    check "terrain-msa is 204 below z12 (Zermatt z11)" 204 \
        "$(status "${msa_url}/${z}/${x}/${y}.png")"
fi

# The 3-D map's elevation copy (SNOW-1444). There is no default version — the
# one to check is the one about to go live, or the one production reads — so
# the section runs only when DEM_VERSION is set:
#
#     DEM_VERSION=2026-11 ./scripts/verify.sh
#
# Checked: the manifest marks the version as published, real tiles come back as
# WebP with the year-long immutable Cache-Control at the corners of the area
# (both zoom bands, so planet.pmtiles and the regional archives are both
# there), ground outside the area and a zoom past the copy are 204 — which the
# 3-D map reads as "take AWS's tile" — and the site origin may read them.
if [ -z "${DEM_VERSION:-}" ]; then
    echo
    log "  skip  3-D elevation checks (set DEM_VERSION to check a copy)"
else
    echo
    dem_url="${TILES_ORIGIN}/${DEM_DIR}/${DEM_VERSION}"
    # Read off the Worker, so this cannot drift from what it sends.
    tile_cache=$(sed -n 's/^export const TILE_CACHE_CONTROL = "\(.*\)";/\1/p' worker/src/tilesets.js)
    check "dem: manifest responds" 200 "$(status "${dem_url}/manifest.json")"
    check "dem: manifest is json" "application/json" \
        "$(content_type "${dem_url}/manifest.json")"

    # A 512 px Terrarium tile over mountains is tens of kB; a few hundred bytes
    # would be a tile of one flat colour, which reads as a plateau at 0 m.
    : "${MIN_DEM_TILE_BYTES:=10000}"
    elevation_tile() {
        local label=$1 lon=$2 lat=$3 zoom=$4 z x y tile bytes
        read -r z x y < <("$python" scripts/dem_archives.py locate "$lon" "$lat" "$zoom")
        tile="${dem_url}/${z}/${x}/${y}.webp"
        check "dem: ${label} z${z} responds" 200 "$(status "$tile")"
        check "dem: ${label} z${z} is webp" "image/webp" "$(content_type "$tile")"
        check "dem: ${label} z${z} is immutable" "$tile_cache" "$(header "$tile" cache-control)"
        bytes=$(curl -s -o /dev/null -w '%{size_download}' "$tile")
        if [ "$bytes" -ge "$MIN_DEM_TILE_BYTES" ]; then
            logf '  ok    dem: %s z%s holds relief (%s bytes)' "$label" "$z" "$bytes"
        else
            logf '  FAIL  dem: %s z%s is flat or empty (%s bytes)' "$label" "$z" "$bytes"
            failures=$((failures + 1))
        fi
    }
    elevation_tile "Zermatt" 7.7491 46.0207 12
    elevation_tile "Zermatt" 7.7491 46.0207 15
    elevation_tile "Grossglockner" 12.6939 47.0744 15
    elevation_tile "Pyrenees (Vignemale)" -0.1414 42.7742 15
    elevation_tile "Corsica (Monte Cinto)" 8.9456 42.3797 14

    nothing_here() {
        local label=$1 lon=$2 lat=$3 zoom=$4 z x y
        read -r z x y < <("$python" scripts/dem_archives.py locate "$lon" "$lat" "$zoom")
        check "dem: 204 ${label}" 204 "$(status "${dem_url}/${z}/${x}/${y}.webp")"
    }
    nothing_here "outside the area at z12 (Paris)" 2.3522 48.8566 12
    nothing_here "with no regional archive (mid-Atlantic z14)" -30.0 40.0 14
    nothing_here "past the copy's zoom (Zermatt z16)" 7.7491 46.0207 16

    read -r z x y < <("$python" scripts/dem_archives.py locate 7.7491 46.0207 12)
    acao=$(curl -sI -H "Origin: ${SITE_ORIGIN}" "${dem_url}/${z}/${x}/${y}.webp" \
        | tr -d '\r' | grep -i '^access-control-allow-origin:' | cut -d' ' -f2- || true)
    check "dem: CORS allows ${SITE_ORIGIN}" "$SITE_ORIGIN" "${acao:-<none>}"
fi

# Content-Type is fixed at upload time and R2 does not infer it. A wrong one
# fails inside MapLibre rather than at the HTTP layer, so every status check
# above can pass while the map renders nothing.
check "style is json" "application/json" \
    "$(content_type "${TILES_ORIGIN}/styles/liberty")"
check "glyphs are protobuf" "application/x-protobuf" \
    "$(content_type "${TILES_ORIGIN}/fonts/Noto%20Sans%20Regular/0-255.pbf")"
check "archive is binary" "application/octet-stream" \
    "$(content_type "${TILES_ORIGIN}/${PMTILES_NAME}")"
check "raster is png" "image/png" \
    "$(content_type "${TILES_ORIGIN}/natural_earth/ne2sr/0/0/0.png")"
check "raster twin is webp" "image/webp" \
    "$(content_type "${TILES_ORIGIN}/natural_earth/ne2sr/0/0/0.webp")"

# CORS is what actually breaks in production: a working origin the browser
# refuses to read cross-origin looks identical to an outage from the app side.
#
# Every origin in the allowlist is checked, not just one. Checking a single
# origin is what let the staging origin go missing in the move off Caddy — the
# suite passed while snowdesk-staging.onrender.com was blocked, and it surfaced
# in a browser instead.
#
# The list is read out of worker/wrangler.toml rather than restated here: it is
# the only live copy, and a second one would drift the same way.
allowed=$(sed -n 's/^ALLOWED_ORIGINS *= *"\(.*\)"/\1/p' worker/wrangler.toml)
if [ -z "$allowed" ]; then
    log "  FAIL  could not read ALLOWED_ORIGINS from worker/wrangler.toml"
    failures=$((failures + 1))
fi

for site in $allowed; do
    acao=$(curl -sI -H "Origin: ${site}" "${TILES_ORIGIN}/tiles/${TILE_VERSION}/0/0/0.mvt" \
        | tr -d '\r' | grep -i '^access-control-allow-origin:' | cut -d' ' -f2-)
    check "CORS allows ${site}" "$site" "${acao:-<none>}"
done

# Edge-cache status is no longer checked here. It used to read cf-cache-status
# to confirm the zone Cache Rule was working, back when the bucket served these
# paths over its own custom domain. The Worker now serves everything and does
# its own caching through the Cache API, and Cloudflare does not stamp
# cf-cache-status on Worker responses — the header is simply absent, so the
# check could only ever have warned.

echo
if [ "$failures" -gt 0 ]; then
    log "${failures} check(s) failed"
    exit 1
fi
log "all checks passed"
