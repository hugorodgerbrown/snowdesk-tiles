"""The layers the offline OpenStreetMap backup keeps, and its manifest.

build-osm-backup.sh downloads Geofabrik's Alps extract whole, as the backup
proper, then cuts the layers below out of it with ``osmium tags-filter`` and
writes each one as GeoJSON. This module is the one place the layers are
defined, so the shell script, the manifest and the README cannot disagree on
what a snapshot holds.

Stdlib only, like the rest of the build tooling::

    python3 scripts/osm_layers.py names
    python3 scripts/osm_layers.py expressions [LAYER]
    python3 scripts/osm_layers.py export-config
    python3 scripts/osm_layers.py verify-md5 FILE MD5_FILE
    python3 scripts/osm_layers.py manifest SNAPSHOT_DIR SOURCE_URL TIMESTAMP

``expressions`` prints one osmium filter expression per line: every layer's
with no argument (for the combined filtered copy), or one layer's.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ATTRIBUTION = (
    "© OpenStreetMap contributors. Data available under the Open Database "
    "Licence (ODbL) 1.0, https://www.openstreetmap.org/copyright"
)

# Layer name -> osmium tags-filter expressions. The object-type prefix (n, w,
# r) matters: a type left out is never kept, and nwr on a point-only tag only
# adds noise. Areas need w and r, because a big ski area or glacier is a
# multipolygon relation.
LAYERS: dict[str, tuple[str, ...]] = {
    # What the village import (SNOW-1609) reads, and the smaller settlements it
    # does not yet.
    "places": ("n/place=city,town,village,hamlet,locality,isolated_dwelling",),
    # Every aerialway, lines and stations, whatever the kind: the routes code
    # chooses which kinds a skier rides.
    "lifts": ("nwr/aerialway",),
    "ski-areas": ("wr/landuse=winter_sports", "r/site=piste"),
    # Pistes, including piste:type=skitour, and the route relations that group
    # them.
    "pistes": ("nwr/piste:type", "r/route=ski,piste"),
    "summits": ("n/natural=peak,saddle,volcano", "n/mountain_pass=yes"),
    "glaciers": ("wr/natural=glacier",),
    "ridges": ("w/natural=ridge,arete",),
    "huts": (
        "nwr/tourism=alpine_hut,wilderness_hut",
        "nwr/amenity=shelter",
    ),
    "getting-there": (
        "n/railway=station,halt",
        "nwr/public_transport=station",
        "nwr/amenity=bus_station",
        "nwr/amenity=parking",
    ),
}


# osmium export's config. With none, every closed way is written twice, as a
# line and as a polygon. These say which closed ways are which: a car park, a
# hut or a glacier is an area; a lift, a ridge or a piste is a line, unless it
# carries area=yes. A closed way neither list names is not exported as either,
# so every layer's area tags must be named here.
EXPORT_CONFIG: dict[str, Any] = {
    "area_tags": [
        "area=yes",
        "amenity",
        "landuse",
        "natural=glacier",
        "place",
        "public_transport",
        "railway",
        "site",
        "tourism",
    ],
    "linear_tags": [
        "aerialway",
        "natural=ridge",
        "natural=arete",
        "piste:type",
        "route",
    ],
}


def expressions(layer: str | None = None) -> list[str]:
    """Return one layer's filter expressions, or every layer's, in order.

    Raises:
        KeyError: if the layer is not one of LAYERS.

    """
    if layer is not None:
        return list(LAYERS[layer])
    return [expression for exprs in LAYERS.values() for expression in exprs]


def file_digest(path: Path, algorithm: str) -> str:
    """Return a file's hex digest, read in 1 MiB chunks."""
    digest = hashlib.new(algorithm)
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def verify_md5(path: Path, md5_file: Path) -> bool:
    """Return whether a file matches the checksum Geofabrik publishes beside it.

    The .md5 file is ``md5sum`` output: the digest, whitespace, the file name.
    """
    expected = md5_file.read_text().split()[0].lower()
    return file_digest(path, "md5") == expected


def count_features(path: Path) -> int:
    """Return the number of features in a GeoJSON FeatureCollection file."""
    return len(json.loads(path.read_text())["features"])


def manifest(snapshot: Path, source_url: str, timestamp: str) -> dict[str, Any]:
    """Describe a finished snapshot: its source, its files and its layers.

    Args:
        snapshot: The snapshot directory, holding the raw extract, the filtered
            copy and layers/<name>.geojson.
        source_url: The URL the raw extract was downloaded from.
        timestamp: The extract's replication timestamp, as osmium fileinfo
            reports it: how fresh the OSM data is, not when it was downloaded.

    """
    files = sorted(
        path
        for path in snapshot.rglob("*")
        if path.is_file()
        and path.name not in {"manifest.json"}
        and not path.name.endswith(".part")
    )
    layers = {}
    for name in LAYERS:
        layer_file = snapshot / "layers" / f"{name}.geojson"
        layers[name] = {
            "expressions": list(LAYERS[name]),
            "features": count_features(layer_file) if layer_file.exists() else None,
        }
    return {
        "source": source_url,
        "osm_timestamp": timestamp,
        "created": datetime.now(UTC).isoformat(timespec="seconds"),
        "attribution": ATTRIBUTION,
        "layers": layers,
        "files": [
            {
                "path": str(path.relative_to(snapshot)),
                "bytes": path.stat().st_size,
                "sha256": file_digest(path, "sha256"),
            }
            for path in files
        ],
    }


def main(argv: list[str] | None = None) -> int:
    """Run the command-line interface; return the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("names", help="print the layer names, one per line")
    commands.add_parser("export-config", help="print osmium export's config")
    exprs = commands.add_parser("expressions", help="print filter expressions")
    exprs.add_argument("layer", nargs="?", choices=list(LAYERS))
    md5 = commands.add_parser("verify-md5", help="check a download's checksum")
    md5.add_argument("file", type=Path)
    md5.add_argument("md5_file", type=Path)
    man = commands.add_parser("manifest", help="write SNAPSHOT/manifest.json")
    man.add_argument("snapshot", type=Path)
    man.add_argument("source_url")
    man.add_argument("timestamp")
    args = parser.parse_args(argv)

    if args.command == "names":
        print("\n".join(LAYERS))
    elif args.command == "expressions":
        print("\n".join(expressions(args.layer)))
    elif args.command == "export-config":
        print(json.dumps(EXPORT_CONFIG, indent=2))
    elif args.command == "verify-md5":
        if not verify_md5(args.file, args.md5_file):
            print(f"error: {args.file} does not match {args.md5_file}", file=sys.stderr)
            return 1
    else:
        data = manifest(args.snapshot, args.source_url, args.timestamp)
        target = args.snapshot / "manifest.json"
        target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
