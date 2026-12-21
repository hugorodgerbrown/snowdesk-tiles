#!/usr/bin/env bash
# Build one of the two big artefacts on a throwaway cloud VM and upload it
# straight to R2.
#
#     ./snowdesk-tiles/scripts/vm-build.sh            # the vector tile archive
#     ./snowdesk-tiles/scripts/vm-build.sh terrain 2026-12   # the elevation tileset
#     ./snowdesk-tiles/scripts/vm-build.sh terrain-class   # the class tiles
#     ./snowdesk-tiles/scripts/vm-build.sh terrain-msa     # the MSA tiles
#     ./snowdesk-tiles/scripts/vm-build.sh dem 2026-11     # the 3-D elevation copy
#
# Run this ON the VM, not on your laptop. The point is that the tens of GB of
# source, the working files and the finished output never touch your machine —
# only R2 ever receives the result.
#
# Either target publishes one artefact and leaves everything else in the bucket
# alone. The basemap uploads a single object: the style names the tile URL
# template rather than the archive, and the Worker resolves the archive through
# PMTILES_KEY, so nothing else changes. Terrain uploads its tiles and grid.json
# through upload.sh, which publishes only what is staged in dist/. terrain-class
# and terrain-msa are derived from the elevation grid, so on a fresh box they
# build that first — as an input only; see below.
#
#     git clone https://github.com/hugorodgerbrown/snowdesk-tiles.git
#     ./snowdesk-tiles/scripts/vm-build.sh
#
# Not `curl ... | bash`: the prompts below read from stdin, which that form has
# already given to the script itself.
#
# Credentials, in order of preference:
#
#   1. Already in the environment (CI, say): used as they are.
#   2. A 1Password service account token. It asks for one first; paste it and
#      the script installs the 1Password CLI and resolves the R2 values from
#      .env.1password itself (scripts/op-env.sh), so one secret crosses to the
#      box instead of three. A service account cannot read a Private vault, so
#      the item must sit in a vault the account is granted; point OP_ENV_FILE
#      at a references file for that vault if it is not the one in
#      .env.1password.
#   3. Press Enter at that prompt and it asks for the three R2 values instead.
#
# All prompts read with -s rather than taking values on the command line, so
# they stay out of shell history and the process table.
#
# Use an R2 token scoped to Object Read & Write, and destroy the VM when the
# build is done — the credentials are in its memory, and deleting the box is the
# cheapest rotation there is.

set -euo pipefail

target=${1:-basemap}
case $target in
    basemap | terrain-class | terrain-msa) ;;
    terrain)
        # The elevation copy (dem/<version>/) the Mapterhorn fill reads its z14
        # tiles from (SNOW-1505). Optional; config.sh's TERRAIN_DEM_VERSION
        # otherwise.
        if [ -n "${2:-}" ]; then
            export TERRAIN_DEM_VERSION=$2
        fi
        ;;
    dem)
        # The version names the copy in its URL; build-dem.sh insists on one.
        dem_version=${2:-}
        [ -n "$dem_version" ] || { echo "usage: $0 dem <version>   e.g. 2026-11" >&2; exit 2; }
        ;;
    *)
        echo "usage: $0 [basemap|terrain [<dem-version>]|terrain-class|terrain-msa|dem <version>]" >&2
        exit 2
        ;;
esac

# Overridable so a VM can build from a branch when iterating on the pipeline.
: "${REPO_URL:=https://github.com/hugorodgerbrown/snowdesk-tiles.git}"
: "${REPO_BRANCH:=main}"

# Look for config.sh beside this script, not in the working directory: the
# README runs it as ./snowdesk-tiles/scripts/vm-build.sh from $HOME, where a
# cwd-relative check missed the checkout and tried to clone over it. When the
# script is piped to bash there is no checkout beside it, and it clones.
script_dir=$(cd "$(dirname "$0")" && pwd)
if [ -f "${script_dir}/config.sh" ]; then
    cd "${script_dir}/.."
else
    # Before config.sh, so log.sh is not loaded yet: the same stamp, inline.
    echo "$(date '+%Y-%m-%d %H:%M:%S') ==> cloning snowdesk-tiles (${REPO_BRANCH})"
    command -v git >/dev/null 2>&1 || { sudo apt-get update -qq && sudo apt-get install -y -qq git; }
    git clone --depth 1 --branch "$REPO_BRANCH" "$REPO_URL" snowdesk-tiles
    cd snowdesk-tiles
fi
# shellcheck source=scripts/config.sh
source scripts/config.sh
# shellcheck source=scripts/failure.sh
source scripts/failure.sh
stage "reading the R2 credentials" \
    "A credential is missing: CLOUDFLARE_ACCOUNT_ID, AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY must all be set. Nothing has been built or uploaded." \
    "Paste the three exports from the run sheet's step 5 into this window, then run the same command again."

# Prompt rather than take these on the command line: an inline assignment lands
# in shell history and is visible in the process table to anything else on the
# box. read -s keeps the secret off both.
prompt_secret() {
    local name=$1 prompt=$2 value
    if [ -n "${!name:-}" ]; then return; fi
    printf '%s: ' "$prompt" >&2
    read -rs value
    printf '\n' >&2
    [ -n "$value" ] || { echo "error: ${name} is required" >&2; exit 1; }
    export "$name=$value"
}

# The 1Password CLI, from 1Password's own apt repository, verified with their
# signing key — the steps in their Linux install guide.
install_op_cli() {
    if command -v op >/dev/null 2>&1; then return; fi
    command -v apt-get >/dev/null 2>&1 || {
        log "error: install the 1Password CLI (op) yourself on a non-Debian host" >&2
        exit 1
    }
    log "==> installing the 1Password CLI"
    local arch key=/usr/share/keyrings/1password-archive-keyring.gpg
    local policy=AC2D62742012EA22
    arch=$(dpkg --print-architecture)
    sudo apt-get update -qq
    sudo apt-get install -y -qq curl gpg
    curl -fsS https://downloads.1password.com/linux/keys/1password.asc \
        | sudo gpg --batch --yes --dearmor --output "$key"
    echo "deb [arch=${arch} signed-by=${key}] https://downloads.1password.com/linux/debian/${arch} stable main" \
        | sudo tee /etc/apt/sources.list.d/1password.list >/dev/null
    sudo mkdir -p "/etc/debsig/policies/${policy}" "/usr/share/debsig/keyrings/${policy}"
    curl -fsS https://downloads.1password.com/linux/debian/debsig/1password.pol \
        | sudo tee "/etc/debsig/policies/${policy}/1password.pol" >/dev/null
    curl -fsS https://downloads.1password.com/linux/keys/1password.asc \
        | sudo gpg --batch --yes --dearmor --output "/usr/share/debsig/keyrings/${policy}/debsig.gpg"
    sudo apt-get update -qq
    sudo apt-get install -y -qq 1password-cli
}

r2_names=(CLOUDFLARE_ACCOUNT_ID AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY)
r2_missing=0
for name in "${r2_names[@]}"; do [ -n "${!name:-}" ] || r2_missing=1; done
if [ "$r2_missing" = 1 ] && [ -z "${SNOWDESK_OP_RUN:-}" ] && [ "${USE_1PASSWORD:-1}" != "0" ]; then
    if [ -z "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]; then
        printf '1Password service account token (Enter to type the R2 values instead): ' >&2
        read -rs OP_SERVICE_ACCOUNT_TOKEN
        printf '\n' >&2
    fi
    if [ -n "${OP_SERVICE_ACCOUNT_TOKEN:-}" ]; then
        export OP_SERVICE_ACCOUNT_TOKEN
        install_op_cli
        # shellcheck source=scripts/op-env.sh
        source scripts/op-env.sh
        # Re-runs this script under op run, so the build and upload.sh below
        # see the values; it does not return.
        op_reexec "${PWD}/scripts/vm-build.sh" "${r2_names[@]}" -- "$@"
    fi
fi

prompt_secret CLOUDFLARE_ACCOUNT_ID "Cloudflare account ID"
prompt_secret AWS_ACCESS_KEY_ID     "R2 access key ID"
prompt_secret AWS_SECRET_ACCESS_KEY "R2 secret access key"

# The AWS CLI does not come from apt. Ubuntu 24.04 — the image the runbook
# tells you to pick — has no `awscli` candidate at all, and the v1 that older
# releases carry is not what upload.sh is written against. So take v2 from AWS
# directly, and skip it when a real one is already on the box.
install_aws_cli() {
    if command -v aws >/dev/null 2>&1; then
        log "    aws already installed ($(aws --version 2>&1))"
        return
    fi
    local tmp
    tmp=$(mktemp -d)
    curl -fsS "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip" \
        -o "${tmp}/awscliv2.zip"
    unzip -q "${tmp}/awscliv2.zip" -d "$tmp"
    sudo "${tmp}/aws/install" --update
    rm -rf "$tmp"
}

# The pmtiles CLI, for the elevation copy (SNOW-1444). Not in apt; a single Go
# binary from protomaps' releases. PMTILES_CLI_VERSION pins one; unset, the
# latest release is used, read from the redirect GitHub gives /releases/latest.
install_pmtiles_cli() {
    if command -v pmtiles >/dev/null 2>&1; then
        log "    pmtiles already installed ($(pmtiles version 2>&1 | head -1))"
        return
    fi
    local version=${PMTILES_CLI_VERSION:-} arch tmp
    if [ -z "$version" ]; then
        version=$(curl -fsSI https://github.com/protomaps/go-pmtiles/releases/latest \
            | tr -d '\r' | sed -n 's|^location: .*/tag/v||Ip')
    fi
    [ -n "$version" ] || { echo "error: could not resolve a pmtiles release" >&2; exit 1; }
    case $(uname -m) in
        x86_64) arch=x86_64 ;;
        aarch64 | arm64) arch=arm64 ;;
        *) echo "error: no pmtiles build for $(uname -m)" >&2; exit 1 ;;
    esac
    tmp=$(mktemp -d)
    curl -fsSL "https://github.com/protomaps/go-pmtiles/releases/download/v${version}/go-pmtiles_${version}_Linux_${arch}.tar.gz" \
        -o "${tmp}/pmtiles.tar.gz"
    tar -xzf "${tmp}/pmtiles.tar.gz" -C "$tmp" pmtiles
    sudo install -m 0755 "${tmp}/pmtiles" /usr/local/bin/pmtiles
    rm -rf "$tmp"
    log "    pmtiles ${version} installed"
}

stage "installing the build tools" \
    "apt or a download of the AWS or pmtiles CLI failed: usually the network, or apt busy with an automatic update. Nothing has been built or uploaded." \
    "Wait a minute and run the same command again."
log "==> installing build dependencies for ${target}"
if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    sudo apt-get update -qq
    # planetiler is a JVM; the terrain pipeline is GDAL and stdlib Python.
    case $target in
        basemap) sudo apt-get install -y -qq openjdk-21-jre-headless curl unzip ;;
        # numpy and Pillow decode the Mapterhorn fill's Terrarium tiles.
        terrain) sudo apt-get install -y -qq gdal-bin python3 python3-numpy python3-pil curl unzip ;;
        # numpy for the classifier; Pillow for the elevation build it may run first.
        terrain-class) sudo apt-get install -y -qq gdal-bin python3 python3-numpy python3-pil curl unzip ;;
        # As terrain-class: numpy for the percentile, GDAL for the border mask.
        terrain-msa) sudo apt-get install -y -qq gdal-bin python3 python3-numpy python3-pil curl unzip ;;
        dem) sudo apt-get install -y -qq python3 curl unzip ;;
    esac
    install_aws_cli
    [ "$target" = "dem" ] && install_pmtiles_cli
else
    log "warning: not a Debian/Ubuntu host — install the dependencies yourself" >&2
    log "         basemap: Java 21 + awscli v2" >&2
    log "         terrain: GDAL + Python 3.12 with numpy and Pillow + awscli v2" >&2
    log "         terrain-class: as terrain" >&2
    log "         terrain-msa: as terrain" >&2
    log "         dem: Python 3.12 + the pmtiles CLI + awscli v2" >&2
fi

# The basemap wants ~100 GB: 28 GB of OSM source plus planetiler's working
# files. Terrain reached ~60 GB for Switzerland alone; with the Mapterhorn fill
# over the Alps (SNOW-1505) the grid is ~184,576 x 103,936 cells, ~38 GB as
# flat Int16, and the decoded z14 blocks, the Mapterhorn and merged Float32
# rasters and the tiles peak at an estimated 300-350 GB. terrain-class adds
# ~125 GB of class planes and Mercator rasters on top of the terrain build it
# starts from (estimated: five times Switzerland's ~25 GB). terrain-msa adds
# ~10 GB (estimated): it covers Switzerland only, at one byte a 10 m cell.
stage "checking the disk" \
    "This server's disk is too small for the build. Nothing has been built or uploaded." \
    "Free space (df -h /) or rebuild on a bigger server: the run sheet names the type."
need_gb=100
[ "$target" = "terrain" ] && need_gb=400
[ "$target" = "terrain-class" ] && need_gb=525
[ "$target" = "terrain-msa" ] && need_gb=410
# The elevation copy is an estimate until the first build reports it: z13-15 is
# about 1.5% of a z18 regional archive's bytes and 6% of a z17 one's, which over
# the seven Alpine and Pyrenean archives comes to roughly 20-40 GB.
[ "$target" = "dem" ] && need_gb=80
# A rerun resumes, so the space an earlier run of the same target already
# filled counts towards the need: those files are reused or replaced, not added
# to. Without this a resumed terrain build, holding ~350 GB of finished
# rasters, is refused for having "only" the ~290 GB it still has free. Only the
# selected target's own directories are credited: another target's output, or
# another elevation-copy version, stays on disk beside the new build, so
# counting it would let a build start on a disk it will fill.
free_gb=$(df -BG --output=avail . | tail -1 | tr -dc '0-9')
case $target in
    terrain) reused=("$TERRAIN_WORK_DIR" "${DIST_DIR}/${TERRAIN_DIR}") ;;
    # The class build starts from the terrain grid, and removes the terrain
    # tiles before it cuts its own.
    terrain-class)
        if [ -s "${TERRAIN_WORK_DIR}/grid.raw" ]; then
            # The terrain grid is built and stays: only the class build's ~125
            # GB is new, so that is what free space (plus the class build's own
            # earlier output) must cover. 150 leaves a margin over the estimate.
            # Counting work/terrain here instead made the need ~525 GB against
            # ~529 GB on the CPX62 after the terrain build, too close to trust.
            need_gb=150
            reused=("$TERRAIN_CLASS_WORK_DIR" "${DIST_DIR}/${TERRAIN_CLASS_DIR}")
        else
            reused=("$TERRAIN_WORK_DIR" "${DIST_DIR}/${TERRAIN_DIR}"
                "$TERRAIN_CLASS_WORK_DIR" "${DIST_DIR}/${TERRAIN_CLASS_DIR}")
        fi
        ;;
    # As terrain-class: the grid stays, and only the MSA build's ~10 GB is new.
    terrain-msa)
        if [ -s "${TERRAIN_WORK_DIR}/grid.raw" ]; then
            need_gb=20
            reused=("$TERRAIN_MSA_WORK_DIR" "${DIST_DIR}/${TERRAIN_MSA_DIR}")
        else
            reused=("$TERRAIN_WORK_DIR" "${DIST_DIR}/${TERRAIN_DIR}"
                "$TERRAIN_MSA_WORK_DIR" "${DIST_DIR}/${TERRAIN_MSA_DIR}")
        fi
        ;;
    dem) reused=("${DIST_DIR}/${DEM_DIR}/${dem_version:-none}") ;;
    *) reused=() ;;
esac
held_dirs=()
for dir in "${reused[@]}"; do
    [ -d "$dir" ] && held_dirs+=("$dir")
done
held_gb=0
if [ "${#held_dirs[@]}" -gt 0 ]; then
    log "==> measuring what earlier ${target} runs left in ${held_dirs[*]}"
    held_gb=$(du -s -BG "${held_dirs[@]}" | awk '{s += $1} END {print s + 0}')
fi
have_gb=$(( ${free_gb:-0} + held_gb ))
log "==> disk: ${free_gb} GB free + ${held_gb} GB from earlier ${target} runs = ${have_gb} GB, need ~${need_gb} GB"
if [ "$have_gb" -lt "$need_gb" ]; then
    log "error: ${have_gb} GB available (${free_gb} GB free + ${held_gb} GB from earlier ${target} runs), need ~${need_gb} GB for the ${target} build" >&2
    exit 1
fi

# Before hours of build, not after: a mistyped key would otherwise surface
# only at the upload. Listing one key needs no more than the Object Read & Write
# scope the token has.
stage "checking the R2 credentials" \
    "R2 refused the credentials or could not be reached: a value was mistyped or pasted with a space, the token was revoked, or it lacks access to ${R2_BUCKET}. Nothing has been built or uploaded." \
    "Paste the three exports from step 5 again, carefully, then run the same command again. If it fails the same way, make a new R2 token (Object Read & Write on ${R2_BUCKET})."
log "==> checking the R2 credentials"
aws s3api list-objects-v2 --bucket "$R2_BUCKET" --max-keys 1 \
    --endpoint-url "https://${CLOUDFLARE_ACCOUNT_ID}.r2.cloudflarestorage.com" \
    --region auto >/dev/null
log "    ok    R2 accepts the credentials for ${R2_BUCKET}"

if [ "$target" = "basemap" ]; then
    stage "building the basemap" \
        "planetiler stopped; the lines above say why. Nothing has been uploaded." \
        "Send Claude the box and the 20 lines above it."
    log "==> building ${PMTILES_NAME} for ${PLANETILER_BOUNDS}"
    # Give planetiler most of the box's RAM; it is the whole reason for renting
    # one.
    total_mb=$(free -m | awk '/^Mem:/ {print $2}')
    export PLANETILER_MEMORY="$(( total_mb * 3 / 4 ))m"
    ./scripts/build-extract.sh

    stage "uploading the basemap" \
        "The copy to R2 failed part way: usually the network. The live basemap is unchanged until the copy completes." \
        "Run the same command again."
    # Not upload.sh: that skips an archive whose byte count matches the bucket,
    # and a rebuild landing on an identical size is possible. One object, one
    # unconditional copy.
    log "==> uploading to R2"
    aws s3 cp "${DIST_DIR}/${PMTILES_NAME}" "s3://${R2_BUCKET}/${PMTILES_NAME}" \
        --endpoint-url "https://${CLOUDFLARE_ACCOUNT_ID}.r2.cloudflarestorage.com" \
        --region auto \
        --content-type application/octet-stream \
        --cache-control "$IMMUTABLE_CACHE" \
        --no-progress

    artefact="${PMTILES_NAME}"
elif [ "$target" = "terrain" ]; then
    stage "building the terrain tileset" \
        "The terrain build stopped; the box above says where." \
        "Follow the box above."
    log "==> building the terrain tileset for ${TERRAIN_BBOX} (fill: ${TERRAIN_MAPTERHORN_BBOX:-none}, dem ${TERRAIN_DEM_VERSION})"
    ./scripts/build-terrain.sh

    # Swiss heights kept, or no upload (SNOW-1505). 300 tiles of the live grid
    # — 200 wholly inside swissALTI3D's coverage, 100 on its edge, picked by a
    # fixed seed from the coverage its grid.json publishes — are compared with
    # the new build. Not to the quarter-metre: the first Alps-wide build rounded
    # 15% of Swiss cells one step differently and carried swisstopo's newer
    # surveys, and Hugo accepted both (19 Nov 2026). It stops on what a broken
    # build looks like instead: over 1% of cells moved more than 2 m, heights
    # lost, or a shift on average. compare_grids.py has the numbers.
    reference="${TERRAIN_WORK_DIR}/reference-${TERRAIN_REFERENCE_VERSION}"
    stage "comparing Swiss heights with the live grid" \
        "Either the live grid could not be read for the comparison (a network failure), or the rebuild moved the Swiss heights further than a rounding or a newer survey would. Nothing has been uploaded." \
        "If the lines above start with error: and give percentages, send them to Claude. If they show a download error, run the same command again: finished build stages are skipped."
    log "==> comparing Swiss heights with live terrain/${TERRAIN_REFERENCE_VERSION}"
    python3 scripts/compare_grids.py sample \
        --url "${TILES_ORIGIN}/${TERRAIN_DIR}/${TERRAIN_REFERENCE_VERSION}" \
        --out "$reference" \
        --seed "$TERRAIN_COMPARE_SEED" \
        --interior 200 --border 100
    python3 scripts/compare_grids.py "$reference" "${DIST_DIR}/${TERRAIN_DIR}" || {
        log "error: the Swiss heights moved beyond tolerance; nothing was uploaded" >&2
        exit 1
    }

    # The checks verify.sh makes after the upload, made first on the local
    # tiles with the same code: no tile at the points no source covers, and
    # both seam profiles. A failure here costs a fix and a rerun of the cut;
    # the same failure after the upload would leave a bad version in the
    # bucket. Summit heights are printed and only warn: their coordinates are
    # ours and unsurveyed, so a miss says more about a coordinate than the tiles.
    gap_file="${DIST_DIR}/${TERRAIN_DIR}/verify-gap.json"
    stage "checking the new tiles before uploading" \
        "A seam profile or a no-data point in the new tiles is not what verify.sh will accept. Nothing has been uploaded." \
        "Send Claude the box and the lines above it that start with FAIL."
    # A swissALTI3D-only build (TERRAIN_MAPTERHORN_BBOX empty) has no fill, no
    # seams and no verify-gap.json; it checks only the no-data points.
    if [ -z "${TERRAIN_MAPTERHORN_BBOX:-}" ]; then
        log "==> checking no-data points in ${DIST_DIR}/${TERRAIN_DIR} (swissALTI3D only: no seams)"
        python3 scripts/terrain_grid.py places --url "${DIST_DIR}/${TERRAIN_DIR}" | stamp_lines
    else
        if [ ! -s "$gap_file" ]; then
            log "error: ${gap_file} is missing; build-terrain.sh writes it after the cut" >&2
            exit 1
        fi
        log "==> checking no-data points and summits in ${DIST_DIR}/${TERRAIN_DIR}"
        python3 scripts/terrain_grid.py places \
            --url "${DIST_DIR}/${TERRAIN_DIR}" --expect "$gap_file" | stamp_lines
        while IFS= read -r name; do
            log "==> checking the seam profile ${name}"
            python3 scripts/terrain_grid.py profile "$name" \
                --url "${DIST_DIR}/${TERRAIN_DIR}" --expect "$gap_file" | stamp_lines
        done < <(python3 -c '
import json
for p in json.load(open("scripts/verify_points.json"))["profiles"]:
    print(p["name"])
')
    fi

    # upload.sh here, not a bespoke copy: this is tens of thousands of small
    # objects, so `sync` is doing real work — an interrupted upload resumes and
    # transfers only what is missing — and grid.json has to land last, with its
    # own Content-Type and TTL. The script publishes only what is staged, so the
    # style and the mirror are left as they are.
    stage "uploading the terrain tiles" \
        "The upload to R2 stopped part way: usually the network. grid.json goes last, so the new version is not usable until a full upload finishes, and the live version is untouched." \
        "Run the same command again: finished build stages are skipped, and the upload sends only what is missing."
    log "==> uploading to R2"
    ./scripts/upload.sh

    artefact="${TERRAIN_DIR}/ ($(find "${DIST_DIR}/${TERRAIN_DIR}" -name '*.s16' | wc -l | tr -d ' ') tiles)"
elif [ "$target" = "dem" ]; then
    stage "building the 3-D elevation copy" \
        "The elevation copy build stopped; the lines above say why. Nothing has been uploaded." \
        "Run the same command again; if it stops here twice, send Claude the box and the 20 lines above it."
    log "==> building the 3-D elevation copy ${dem_version}"
    ./scripts/build-dem.sh "$dem_version"

    stage "uploading the 3-D elevation copy" \
        "The upload to R2 stopped part way: usually the network. A version already in the bucket is never replaced." \
        "Run the same command again."
    # upload.sh publishes only what is staged — here dist/dem/ — and never
    # replaces a version that is already in the bucket.
    log "==> uploading to R2"
    ./scripts/upload.sh

    artefact="${DEM_DIR}/${dem_version}/ ($(du -sh "${DIST_DIR}/${DEM_DIR}/${dem_version}" | cut -f1))"
else
    # The classes (and the MSA values) are computed from grid.raw, which only
    # build-terrain.sh makes. On a fresh box that means the whole elevation
    # build first — ~90 minutes, most of it the download — and then its staged
    # tiles are removed before the upload. This target publishes its own tiles
    # and nothing else: the
    # live elevation grid is what SNOW-917 samples, and replacing it with a
    # rebuild nobody asked for and nobody has verified is not a side effect a
    # class build should have. (If swisstopo have published new squares since
    # the live grid was built, the classes will describe the newer heights;
    # verify.sh compares them against the live grid and will say so.)
    stage "building the elevation grid the classes come from" \
        "The terrain build stopped; the box above says where." \
        "Follow the box above."
    if [ ! -s "${TERRAIN_WORK_DIR}/grid.raw" ]; then
        log "==> no ${TERRAIN_WORK_DIR}/grid.raw — building the elevation grid first"
        ./scripts/build-terrain.sh
    fi
    # Unconditional: an earlier `terrain` run on this same box may have left
    # its tiles staged, and upload.sh publishes whatever dist/ holds.
    rm -rf "${DIST_DIR:?}/${TERRAIN_DIR:?}"

    if [ "$target" = "terrain-msa" ]; then
        # One tileset per run: a class build left staged on this box would
        # otherwise be published beside the MSA tiles.
        rm -rf "${DIST_DIR:?}/${TERRAIN_CLASS_DIR:?}"
        stage "building the terrain-MSA tileset" \
            "The MSA build stopped; the lines above say why. Nothing has been uploaded." \
            "Run the same command again. If it stops here twice, send Claude the box and the 20 lines above it."
        log "==> building the terrain-MSA tileset"
        ./scripts/build-terrain-msa.sh
        built_dir=$TERRAIN_MSA_DIR
        label="MSA"
    else
        # And the other way round: an MSA build left staged would be published
        # beside the class tiles.
        rm -rf "${DIST_DIR:?}/${TERRAIN_MSA_DIR:?}"
        stage "building the terrain-class tileset" \
            "The class build stopped; the lines above say why. Nothing has been uploaded." \
            "Run the same command again. If it stops here twice, send Claude the box and the 20 lines above it."
        log "==> building the terrain-class tileset"
        ./scripts/build-terrain-class.sh
        built_dir=$TERRAIN_CLASS_DIR
        label="class"
    fi

    stage "uploading the ${label} tiles" \
        "The upload to R2 stopped part way: usually the network. The live ${label} tiles are untouched." \
        "Run the same command again."
    # The Worker has to know the tileset's route before these are of any use —
    # until it is deployed they answer 404 — but nothing breaks either way
    # round, so the deploy and this upload can happen in either order.
    # verify.sh needs both.
    log "==> uploading to R2"
    ./scripts/upload.sh

    artefact="${built_dir}/ ($(find "${DIST_DIR}/${built_dir}" -name '*.png' | wc -l | tr -d ' ') tiles)"
fi

cat <<EOF

==> done. ${artefact} is live in R2.

Back on your laptop:

    ./scripts/verify.sh          # DEM_VERSION=<version> for the elevation copy

Then destroy this VM — the R2 credentials are in its environment.
EOF

# verify.sh's gap probe and seam profiles read what only the build knows. Print
# it so it can be pasted on the laptop before the box is destroyed.
gap_file="${DIST_DIR}/${TERRAIN_DIR}/verify-gap.json"
[ -s "$gap_file" ] || gap_file="${TERRAIN_WORK_DIR}/verify-gap.json"
if [ "$target" = "terrain" ] && [ -s "$gap_file" ]; then
    cat <<EOF
verify.sh needs this build's ${gap_file}. Paste on the laptop:

mkdir -p ${DIST_DIR}/${TERRAIN_DIR} && cat >${gap_file} <<'JSON'
$(cat "$gap_file")
JSON
EOF
fi
