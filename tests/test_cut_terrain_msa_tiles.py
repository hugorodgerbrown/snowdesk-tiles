"""Tests for cutting the warped MSA rasters into greyscale tiles (SNOW-1722).

A synthetic two-byte (grey, alpha) raster over a small outline, read back
through ``terrain_msa``'s own PNG reader: which pixels become which XYZ tile,
an uncovered pixel leaving as no data rather than 0, a tile of nothing but no
data not being written, and a border tile written whole.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from cut_terrain_class_tiles import raster_name  # noqa: E402
from cut_terrain_msa_tiles import MsaRaster, cut, main, uncover  # noqa: E402
from terrain_class import read_png  # noqa: E402
from terrain_msa import (  # noqa: E402
    NO_DATA,
    check_tile,
    outline_extent,
    read_pixel,
)

#: A small square outline round Zermatt, as a FeatureCollection like the border.
OUTLINE = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "properties": {},
            "geometry": {
                "type": "MultiPolygon",
                "coordinates": [
                    [[[7.70, 45.98], [7.80, 45.98], [7.80, 46.05], [7.70, 45.98]]]
                ],
            },
        }
    ],
}
ZOOM = 12

# Index (0, 0) is the raster's north-west margin tile. Tile (1, 1) holds Swiss
# slopes, tile (2, 1) crosses the border — slopes in its west half, 255 in its
# east — and tile (1, 2) is covered but wholly outside the border. The rest is
# uncovered (alpha 0).
DATA_TILE = (1, 1)
BORDER_TILE = (2, 1)
FOREIGN_TILE = (1, 2)
UNCOVERED_PIXEL = (5, 7)


def grey_for(tile: tuple[int, int], px: int, py: int) -> tuple[int, int]:
    """Return the (grey, alpha) the synthetic raster holds at one pixel."""
    if tile == DATA_TILE:
        if (px, py) == UNCOVERED_PIXEL:
            return (0, 0)
        return ((px + py) % 181, 255)
    if tile == BORDER_TILE:
        return (py % 90, 255) if px < 128 else (NO_DATA, 255)
    if tile == FOREIGN_TILE:
        return (NO_DATA, 255)
    return (0, 0)


def build_raster(work: Path, zoom: int = ZOOM) -> Path:
    """Write a synthetic warped grey-and-alpha raster for the outline."""
    extent = outline_extent(OUTLINE, zoom)
    raster = bytearray(extent.width * extent.height * 2)
    for tile in (DATA_TILE, BORDER_TILE, FOREIGN_TILE):
        for py in range(256):
            for px in range(256):
                gx, gy = tile[0] * 256 + px, tile[1] * 256 + py
                offset = (gy * extent.width + gx) * 2
                raster[offset : offset + 2] = bytes(grey_for(tile, px, py))
    work.mkdir(parents=True, exist_ok=True)
    path = work / raster_name(zoom)
    path.write_bytes(bytes(raster))
    return path


@pytest.fixture
def cut_level(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    extent = outline_extent(OUTLINE, ZOOM)
    raster = MsaRaster(build_raster(tmp_path / "work"), extent)
    out = tmp_path / "out"
    try:
        level = cut(raster, out)
    finally:
        raster.close()
    return out, level


def tile_path(out: Path, index: tuple[int, int], zoom: int = ZOOM) -> Path:
    extent = outline_extent(OUTLINE, zoom)
    x, y = extent.tile_x + index[0], extent.tile_y + index[1]
    return out / str(zoom) / str(x) / f"{y}.png"


def test_tiles_are_addressed_by_their_xyz_index(
    cut_level: tuple[Path, dict[str, object]],
) -> None:
    out, level = cut_level
    extent = outline_extent(OUTLINE, ZOOM)

    assert sorted(path.relative_to(out) for path in out.rglob("*.png")) == sorted(
        tile_path(out, tile).relative_to(out) for tile in (DATA_TILE, BORDER_TILE)
    )
    assert level["tile_count"] == 2
    assert level["tile_x"] == [extent.tile_x + 1, extent.tile_x + 2]
    assert level["tile_y"] == [extent.tile_y + 1] * 2


def test_a_tile_of_nothing_but_nodata_is_not_written(
    cut_level: tuple[Path, dict[str, object]],
) -> None:
    # Covered, inside the window, but wholly beyond the border: a 204.
    assert not tile_path(cut_level[0], FOREIGN_TILE).exists()


def test_the_tile_decodes_to_what_was_warped(
    cut_level: tuple[Path, dict[str, object]],
) -> None:
    body = tile_path(cut_level[0], DATA_TILE).read_bytes()

    assert read_pixel(body, 9, 20) == 29
    assert read_pixel(body, 255, 255) == 510 % 181
    assert check_tile(body) == 256 * 256 - 1


def test_an_uncovered_pixel_is_nodata_not_zero(
    cut_level: tuple[Path, dict[str, object]],
) -> None:
    body = tile_path(cut_level[0], DATA_TILE).read_bytes()

    assert read_pixel(body, *UNCOVERED_PIXEL) == NO_DATA
    assert read_pixel(body, UNCOVERED_PIXEL[0] + 1, UNCOVERED_PIXEL[1]) == 13


def test_a_border_tile_is_written_with_nodata_outside(
    cut_level: tuple[Path, dict[str, object]],
) -> None:
    body = tile_path(cut_level[0], BORDER_TILE).read_bytes()

    assert read_pixel(body, 10, 33) == 33
    assert read_pixel(body, 200, 33) == NO_DATA
    assert check_tile(body) == 128 * 256


def test_the_png_is_8_bit_greyscale(
    cut_level: tuple[Path, dict[str, object]],
) -> None:
    width, height, rows = read_png(tile_path(cut_level[0], DATA_TILE).read_bytes(), 0)

    assert (width, height) == (256, 256)
    assert rows[0][:3] == bytes([0, 1, 2])


def test_uncover_refuses_partial_alpha() -> None:
    with pytest.raises(ValueError, match="alpha"):
        uncover(bytes([10, 20]), bytes([255, 128]), 0, 0, 0)

    assert uncover(bytes([10, 20]), bytes([255, 0]), 0, 0, 0) == bytes([10, 255])


def test_a_gap_row_between_covered_rows_is_refused(tmp_path: Path) -> None:
    extent = outline_extent(OUTLINE, ZOOM)
    path = build_raster(tmp_path)
    body = bytearray(path.read_bytes())
    row = DATA_TILE[1] * 256 + 40
    start = (row * extent.width + DATA_TILE[0] * 256) * 2
    body[start : start + 512] = bytes(512)
    path.write_bytes(bytes(body))

    raster = MsaRaster(path, extent)
    try:
        with pytest.raises(ValueError, match="wholly uncovered"):
            raster.tile(*DATA_TILE)
    finally:
        raster.close()


def test_a_raster_of_the_wrong_size_is_refused(tmp_path: Path) -> None:
    path = tmp_path / raster_name(ZOOM)
    path.write_bytes(b"\0" * 10)

    with pytest.raises(ValueError, match="grey-and-alpha"):
        MsaRaster(path, outline_extent(OUTLINE, ZOOM))


def test_an_empty_level_is_an_error(tmp_path: Path) -> None:
    extent = outline_extent(OUTLINE, ZOOM)
    path = tmp_path / raster_name(ZOOM)
    path.write_bytes(bytes(extent.width * extent.height * 2))

    raster = MsaRaster(path, extent)
    try:
        with pytest.raises(RuntimeError, match="no z12 tile"):
            cut(raster, tmp_path / "out")
    finally:
        raster.close()


# --- main and tiles.json --------------------------------------------------------


def run_main(
    tmp_path: Path, zooms: list[int], manifest: dict[str, object] | None = None
) -> Path:
    """Build rasters for the zooms, run the cutter, return the out directory."""
    outline = tmp_path / "outline.geojson"
    outline.write_text(json.dumps(OUTLINE))
    for zoom in zooms:
        build_raster(tmp_path / "work", zoom)
    out = tmp_path / "out"
    args = ["--work", str(tmp_path / "work"), "--outline", str(outline)]
    args += ["--out", str(out), "--origin", "https://tiles.example"]
    args += ["--version", "v1", "--zooms", *map(str, zooms)]
    if manifest is not None:
        (tmp_path / "manifest.json").write_text(json.dumps(manifest))
        args += ["--manifest", str(tmp_path / "manifest.json")]
    assert main(args) == 0
    return out


def test_tiles_json_is_written_for_every_level(tmp_path: Path) -> None:
    out = run_main(tmp_path, [12, 13, 14], {"sources": {"mapterhorn": {}}})

    doc = json.loads((out / "tiles.json").read_text())
    assert doc["name"] == "snowdesk-terrain-msa"
    assert doc["tiles"] == ["https://tiles.example/terrain-msa/v1/{z}/{x}/{y}.png"]
    assert [level["zoom"] for level in doc["levels"]] == [12, 13, 14]
    assert doc["tile_count"] == 6
    assert doc["levels"][0]["bytes_per_tile"] > 0
    assert doc["bounds"] == [7.70, 45.98, 7.80, 46.05]
    assert doc["attribution"] == "© swisstopo, Mapterhorn"


def test_a_swiss_only_grid_credits_swisstopo_alone(tmp_path: Path) -> None:
    out = run_main(tmp_path, [12, 13, 14], {"sources": {"swissalti3d": {}}})

    assert json.loads((out / "tiles.json").read_text())["attribution"] == "© swisstopo"


def test_a_partial_build_writes_no_tiles_json(tmp_path: Path) -> None:
    out = run_main(tmp_path, [12])

    assert tile_path(out, DATA_TILE).exists()
    assert not (out / "tiles.json").exists()


def test_a_cut_that_stops_part_way_leaves_no_tiles_json(tmp_path: Path) -> None:
    out = run_main(tmp_path, [12, 13, 14])
    assert (out / "tiles.json").exists()
    # The last zoom's raster is cut short, so the rerun stops after z12 and z13
    # and must not leave the last build's descriptor beside their tiles.
    (tmp_path / "work" / raster_name(14)).write_bytes(b"\0" * 10)
    args = ["--work", str(tmp_path / "work")]
    args += ["--outline", str(tmp_path / "outline.geojson"), "--out", str(out)]

    with pytest.raises(ValueError, match="grey-and-alpha"):
        main([*args, "--zooms", "12", "13", "14"])

    assert tile_path(out, DATA_TILE).exists()
    assert not (out / "tiles.json").exists()


def test_a_rebuild_drops_tiles_it_no_longer_writes(tmp_path: Path) -> None:
    stale = tile_path(tmp_path / "out", FOREIGN_TILE)
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old")

    run_main(tmp_path, [12])

    assert not stale.exists()


def test_a_zoom_outside_the_range_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        main(["--work", "w", "--outline", "o", "--out", "x", "--zooms", "11"])
