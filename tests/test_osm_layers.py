"""Tests for scripts/osm_layers.py and build-osm-backup.sh.

What is pinned: every layer's expressions are valid osmium tags-filter syntax
with an object-type prefix, and the combined list is every layer's in order;
the MD5 check reads Geofabrik's md5sum format; the manifest records the source,
the OSM timestamp, the attribution, a SHA-256 per file and a feature count per
layer. With osmium installed, the script is run end to end against a tiny
extract served over file://: it keeps the hut, the peak, the village and the
lift, drops the bakery and the gate on a car park's outline, and a second run
keeps the download it already has after Geofabrik's checksum has moved on.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import osm_layers  # noqa: E402

EXPRESSION = re.compile(r"^(n|w|r|nw|nr|wr|nwr)/[a-z_:]+(=[a-z_,]+)?$")


def test_every_expression_names_its_object_types() -> None:
    for name, expressions in osm_layers.LAYERS.items():
        assert expressions, name
        for expression in expressions:
            assert EXPRESSION.match(expression), (name, expression)


def test_combined_expressions_are_every_layers_in_order() -> None:
    combined = osm_layers.expressions()
    assert combined == [e for exprs in osm_layers.LAYERS.values() for e in exprs]
    assert osm_layers.expressions("huts") == list(osm_layers.LAYERS["huts"])


def test_unknown_layer_is_refused() -> None:
    with pytest.raises(KeyError):
        osm_layers.expressions("restaurants")


def test_verify_md5_reads_md5sum_output(tmp_path: Path) -> None:
    data = tmp_path / "alps-latest.osm.pbf"
    data.write_bytes(b"not really a pbf")
    md5 = tmp_path / "alps-latest.osm.pbf.md5"
    digest = hashlib.md5(b"not really a pbf").hexdigest()  # noqa: S324
    md5.write_text(f"{digest.upper()}  alps-latest.osm.pbf\n")
    assert osm_layers.verify_md5(data, md5)
    md5.write_text(f"{'0' * 32}  alps-latest.osm.pbf\n")
    assert not osm_layers.verify_md5(data, md5)


def test_manifest_records_files_layers_and_attribution(tmp_path: Path) -> None:
    (tmp_path / "layers").mkdir()
    (tmp_path / "alps-latest.osm.pbf").write_bytes(b"raw")
    (tmp_path / "alps-latest.osm.pbf.part").write_bytes(b"half")
    (tmp_path / "manifest.json").write_text("{}")
    huts = {"type": "FeatureCollection", "features": [{}, {}]}
    (tmp_path / "layers" / "huts.geojson").write_text(json.dumps(huts))

    data = osm_layers.manifest(tmp_path, "https://example.test/x.pbf", "2026-12-01")

    assert data["source"] == "https://example.test/x.pbf"
    assert data["osm_timestamp"] == "2026-12-01"
    assert "ODbL" in data["attribution"]
    assert data["layers"]["huts"]["features"] == 2
    assert data["layers"]["places"]["features"] is None
    paths = {entry["path"]: entry for entry in data["files"]}
    assert set(paths) == {"alps-latest.osm.pbf", "layers/huts.geojson"}
    assert paths["alps-latest.osm.pbf"]["sha256"] == hashlib.sha256(b"raw").hexdigest()


def test_main_verify_md5_exits_non_zero_on_mismatch(tmp_path: Path) -> None:
    data = tmp_path / "x.pbf"
    data.write_bytes(b"x")
    md5 = tmp_path / "x.pbf.md5"
    md5.write_text("0" * 32 + "  x.pbf\n")
    assert osm_layers.main(["verify-md5", str(data), str(md5)]) == 1


FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="test">
 <node id="1" version="1" lat="46.0" lon="7.0">
  <tag k="place" v="village"/><tag k="name" v="Verbier"/></node>
 <node id="2" version="1" lat="46.01" lon="7.01">
  <tag k="natural" v="peak"/><tag k="name" v="Mont Fort"/></node>
 <node id="3" version="1" lat="46.02" lon="7.02"><tag k="aerialway" v="station"/></node>
 <node id="4" version="1" lat="46.03" lon="7.03"><tag k="aerialway" v="station"/></node>
 <node id="5" version="1" lat="46.04" lon="7.04">
  <tag k="tourism" v="alpine_hut"/><tag k="name" v="Cabane du Mont Fort"/></node>
 <node id="6" version="1" lat="46.05" lon="7.05"><tag k="shop" v="bakery"/></node>
 <node id="7" version="1" lat="46.06" lon="7.06"><tag k="barrier" v="gate"/></node>
 <node id="8" version="1" lat="46.06" lon="7.07"/>
 <node id="9" version="1" lat="46.07" lon="7.07"/>
 <way id="11" version="1"><nd ref="7"/><nd ref="8"/><nd ref="9"/><nd ref="7"/>
  <tag k="amenity" v="parking"/></way>
 <way id="10" version="1"><nd ref="3"/><nd ref="4"/>
  <tag k="aerialway" v="gondola"/></way>
</osm>
"""


@pytest.mark.skipif(shutil.which("osmium") is None, reason="osmium not installed")
def test_script_end_to_end(tmp_path: Path) -> None:
    source = tmp_path / "src" / "europe"
    source.mkdir(parents=True)
    xml = tmp_path / "alps.osm"
    xml.write_text(FIXTURE)
    pbf = source / "alps-latest.osm.pbf"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "osmium",
            "cat",
            str(xml),
            "-o",
            str(pbf),
            "--output-header=osmosis_replication_timestamp=2026-12-01T21:00:00Z",
        ],
        check=True,
    )
    digest = hashlib.md5(pbf.read_bytes()).hexdigest()  # noqa: S324
    (source / "alps-latest.osm.pbf.md5").write_text(f"{digest}  {pbf.name}\n")
    env = {
        **os.environ,
        "OSM_SOURCE_ORIGIN": f"file://{tmp_path / 'src'}",
        "OSM_BACKUP_DIR": str(tmp_path / "out"),
        "OSM_MIN_FREE_GB": "0",
    }
    script = [str(SCRIPTS / "build-osm-backup.sh"), "2026-12-02"]

    subprocess.run(script, env=env, check=True, capture_output=True)  # noqa: S603

    snapshot = tmp_path / "out" / "2026-12-02"
    data = json.loads((snapshot / "manifest.json").read_text())
    assert data["osm_timestamp"] == "2026-12-01T21:00:00Z"
    counts = {name: layer["features"] for name, layer in data["layers"].items()}
    assert counts["places"] == 1
    assert counts["summits"] == 1
    assert counts["huts"] == 1
    assert counts["lifts"] == 3
    # The car park, not the gate on its outline.
    assert counts["getting-there"] == 1
    every = [
        feature["properties"]
        for name in osm_layers.LAYERS
        for feature in json.loads(
            (snapshot / "layers" / f"{name}.geojson").read_text()
        )["features"]
    ]
    assert not any(props.get("shop") == "bakery" for props in every)
    assert not any(props.get("barrier") for props in every)

    # Geofabrik moves on to the next day's extract; the snapshot keeps its own.
    (source / "alps-latest.osm.pbf.md5").write_text(f"{'0' * 32}  {pbf.name}\n")

    again = subprocess.run(  # noqa: S603
        script, env=env, check=True, capture_output=True, text=True
    )
    assert "already downloaded and matches" in again.stdout


def test_every_way_layer_is_named_in_the_export_config() -> None:
    """A closed way neither list names is silently dropped from the GeoJSON."""
    config = osm_layers.EXPORT_CONFIG
    keys = {tag.split("=")[0] for tag in config["area_tags"] + config["linear_tags"]}
    for name, expressions in osm_layers.LAYERS.items():
        for expression in expressions:
            types, tag = expression.split("/", 1)
            if "w" in types or "r" in types:
                assert tag.split("=")[0] in keys, (name, expression)
