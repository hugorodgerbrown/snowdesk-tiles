#!/usr/bin/env bash
# Take a dated offline snapshot of the Alpine OpenStreetMap data.
#
#     ./scripts/build-osm-backup.sh             # snapshot named after today
#     ./scripts/build-osm-backup.sh 2026-12-02  # or name it
#
# Writes ${OSM_BACKUP_DIR}/<version>/:
#
#     alps-latest.osm.pbf        Geofabrik's extract, whole: the backup proper
#     snowdesk-filtered.osm.pbf  every layer below, in one small file
#     layers/<name>.geojson      one per layer in scripts/osm_layers.py
#     manifest.json              source, OSM timestamp, sizes, SHA-256, counts
#
# The download is checked against the MD5 Geofabrik publishes beside it, and
# resumes: a run that dies part-way picks up where it stopped, and a finished
# download already in the snapshot is kept, checked against the checksum saved
# with it, so rerunning a snapshot never swaps in a newer day's extract. The filtering takes minutes and is
# always redone.
#
# Nothing here touches R2 or the repo. Run it on a machine with the disk to
# keep the snapshot (about 3 GB each).
#
# Requires: osmium (brew install osmium-tool), curl, python3. Bash 3.2 is
# enough, so the macOS system bash will do.

set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/config.sh
source scripts/config.sh

version=${1:-$(date '+%Y-%m-%d')}
if ! [[ "$version" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]]; then
    echo "usage: $0 [version]   (a plain token such as 2026-12-02)" >&2
    exit 2
fi
for tool in osmium curl python3; do
    command -v "$tool" >/dev/null 2>&1 || {
        log "error: ${tool} not found (osmium: brew install osmium-tool)" >&2
        exit 1
    }
done

snapshot="${OSM_BACKUP_DIR}/${version}"
mkdir -p "${snapshot}/layers"

free_gb=$(df -Pk "$snapshot" | awk 'NR == 2 { printf "%d", $4 / 1048576 }')
if [ "$free_gb" -lt "$OSM_MIN_FREE_GB" ]; then
    log "error: ${free_gb} GB free at ${snapshot}; want ${OSM_MIN_FREE_GB} (OSM_MIN_FREE_GB)" >&2
    exit 1
fi
log "==> snapshot ${snapshot} (${free_gb} GB free)"

# Bash 3.2 has no mapfile.
read_lines() {
    lines=()
    local line
    while IFS= read -r line; do
        [ -n "$line" ] && lines+=("$line")
    done < <("$@")
}

raw_name="$(basename "$OSM_EXTRACT")-latest.osm.pbf"
raw="${snapshot}/${raw_name}"
source_url="${OSM_SOURCE_ORIGIN}/${OSM_EXTRACT}-latest.osm.pbf"

# A finished download is checked against the checksum saved with it, never
# against Geofabrik's current one: rerunning an old snapshot must not replace
# its data with a newer day's, and needs no network.
if [ -s "$raw" ] && [ -s "${raw}.md5" ] \
    && python3 scripts/osm_layers.py verify-md5 "$raw" "${raw}.md5"; then
    log "    ${raw_name}: already downloaded and matches — keeping it"
else
    log "==> checksum ${source_url}.md5"
    curl -fsSL --retry 5 "${source_url}.md5" -o "${raw}.md5"
    log "==> downloading ${raw_name}"
    # Into a .part file, resumed with -C -, and renamed only once the checksum
    # matches, so a half download is never mistaken for a finished one.
    curl -fL --retry 5 --retry-delay 10 -C - "$source_url" -o "${raw}.part"
    if ! python3 scripts/osm_layers.py verify-md5 "${raw}.part" "${raw}.md5"; then
        log "error: ${raw_name} failed its checksum. Geofabrik may have published a" >&2
        log "       newer extract mid-download: delete ${raw}.part and run again." >&2
        exit 1
    fi
    mv "${raw}.part" "$raw"
fi

timestamp=$(osmium fileinfo -g header.option.osmosis_replication_timestamp "$raw")
log "    OSM data as of ${timestamp}"

filtered="${snapshot}/snowdesk-filtered.osm.pbf"
log "==> filtered copy (every layer)"
read_lines python3 scripts/osm_layers.py expressions
osmium tags-filter --overwrite --progress "$raw" "${lines[@]}" -o "$filtered" 2>&1 \
    | stamp_lines

read_lines python3 scripts/osm_layers.py names
layer_names=("${lines[@]}")
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
python3 scripts/osm_layers.py export-config >"${work}/export.json"
for name in "${layer_names[@]}"; do
    read_lines python3 scripts/osm_layers.py expressions "$name"
    # From the filtered copy, not the raw extract: a tenth of the reading.
    # --remove-tags strips the objects kept only to complete a way or relation
    # (a gate on a car park's outline), so they export as geometry, not as
    # features of this layer.
    osmium tags-filter --overwrite --remove-tags "$filtered" "${lines[@]}" -o "${work}/${name}.osm.pbf"
    osmium export --overwrite -f geojson -c "${work}/export.json" "${work}/${name}.osm.pbf" \
        -o "${snapshot}/layers/${name}.geojson" 2>&1 | stamp_lines
    logf '    %-14s %s' "$name" "$(du -h "${snapshot}/layers/${name}.geojson" | cut -f1)"
done

log "==> manifest"
python3 scripts/osm_layers.py manifest "$snapshot" "$source_url" "$timestamp" >/dev/null

log "==> done: $(du -sh "$snapshot" | cut -f1) in ${snapshot}"
log "    snapshots kept:"
for dir in "${OSM_BACKUP_DIR}"/*/; do
    logf '      %s' "$(basename "$dir")"
done
log "    keep the last two; delete older ones by hand."
