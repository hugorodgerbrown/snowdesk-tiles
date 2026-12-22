"""Tests for the terrain-MSA contract (SNOW-1722).

What is pinned: the published constants (zooms, radius, percentile, encoding),
the byte encoding's round trip and its refusal of codes no encoder writes, the
disc's shape, the stdlib percentile against numpy's, the descriptor, the
outline helpers against the committed border, and the scalar reference that
verify.sh compares the live tiles with.
"""

from __future__ import annotations

import io
import json
import math
import random
import struct
import sys
import zlib
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import terrain_class  # noqa: E402
from terrain_grid import (  # noqa: E402
    NODATA,
    STORED_CELLS,
    TILE_BYTES,
    cell_for,
    lonlat_to_grid,
)
from terrain_msa import (  # noqa: E402
    DISC_CELLS,
    DISC_OFFSETS,
    HALO_CELLS,
    MAX_CODE,
    MAX_ZOOM,
    MIN_ZOOM,
    NO_DATA,
    OUTPUT_SPACING_M,
    PERCENTILE,
    RADIUS_M,
    SCALE,
    check_tile,
    decode,
    describe,
    descriptor,
    disc_value,
    encode,
    expected_value,
    grid_window,
    lerp,
    lonlat_bbox,
    main,
    outline_extent,
    outline_rings,
    output_centre,
    percentile,
    percentile_position,
    read_outline,
    read_pixel,
    scalar_slope,
)

OUTLINE = ROOT / "terrain" / "switzerland.geojson"


# --- The contract -------------------------------------------------------------


def test_the_published_constants() -> None:
    assert (MIN_ZOOM, MAX_ZOOM) == (12, 14)
    assert (RADIUS_M, PERCENTILE) == (40, 85)
    assert (SCALE, MAX_CODE, NO_DATA) == (2, 180, 255)
    assert OUTPUT_SPACING_M == 10


def test_the_zooms_are_the_class_tiles() -> None:
    # "As the slope tiles": the same range, so one source config fits both.
    assert (MIN_ZOOM, MAX_ZOOM) == (terrain_class.MIN_ZOOM, terrain_class.MAX_ZOOM)


def test_the_disc_is_every_centre_within_40_m() -> None:
    # Offsets are from the north-west of the four cells an output covers; the
    # output's centre is half a cell south-east of that cell's centre.
    for row, col in DISC_OFFSETS:
        assert math.hypot((row - 0.5) * 5, (col - 0.5) * 5) <= RADIUS_M
    inside = {
        (row, col)
        for row in range(-20, 21)
        for col in range(-20, 21)
        if math.hypot((row - 0.5) * 5, (col - 0.5) * 5) <= RADIUS_M
    }
    assert set(DISC_OFFSETS) == inside
    assert DISC_CELLS == 208


def test_the_disc_is_symmetric_about_the_output_centre() -> None:
    mirrored = {(1 - row, 1 - col) for row, col in DISC_OFFSETS}

    assert mirrored == set(DISC_OFFSETS)


def test_the_halo_covers_the_disc_and_the_kernel() -> None:
    reach = max(max(abs(row), abs(col)) for row, col in DISC_OFFSETS)

    assert reach + terrain_class.WINDOW_STEP_CELLS == HALO_CELLS


# --- Encoding -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("degrees", "code"),
    [
        (0.0, 0),
        (0.2499, 0),
        (0.25, 1),  # half up, not half to even
        (32.4, 65),
        (32.75, 66),
        (89.9, 180),
        (90.0, 180),
    ],
)
def test_encode(degrees: float, code: int) -> None:
    assert encode(degrees) == code


def test_encode_refuses_a_negative_slope() -> None:
    with pytest.raises(ValueError, match="negative"):
        encode(-0.1)


@pytest.mark.parametrize("code", range(MAX_CODE + 1))
def test_every_code_round_trips(code: int) -> None:
    degrees = decode(code)

    assert degrees is not None
    assert encode(degrees) == code


def test_no_data_decodes_to_none_never_zero() -> None:
    assert decode(NO_DATA) is None
    assert describe(NO_DATA) == "nodata"
    assert describe(0) == "0.0 degrees"
    assert describe(65) == "32.5 degrees"


@pytest.mark.parametrize("code", [181, 200, 254, -1, 256])
def test_a_byte_no_encoder_writes_is_refused(code: int) -> None:
    with pytest.raises(ValueError, match="not a slope code"):
        decode(code)


# --- The percentile -------------------------------------------------------------


def test_the_percentile_is_numpys_linear_one() -> None:
    generator = random.Random(1722)  # noqa: S311 - test data, not secrets
    for count in (DISC_CELLS, 2, 7, 100):
        for _ in range(200):
            values = [generator.uniform(0, 70) for _ in range(count)]

            assert percentile(values) == float(np.percentile(values, PERCENTILE))


def test_the_percentile_position_for_the_disc() -> None:
    low, gamma = percentile_position(DISC_CELLS)

    assert low == 175
    assert gamma == pytest.approx(0.95)


def test_the_percentile_is_not_the_maximum() -> None:
    values = [10.0] * 200 + [80.0] * 8

    assert percentile(values) == 10.0


def test_lerp_from_either_end() -> None:
    assert lerp(10.0, 20.0, 0.25) == 12.5
    assert lerp(10.0, 20.0, 0.75) == 17.5
    assert lerp(10.0, 20.0, 1.0) == 20.0


def test_a_single_value_is_its_own_percentile() -> None:
    assert percentile([12.5]) == 12.5


# --- The outline --------------------------------------------------------------


@pytest.fixture(scope="module")
def outline() -> dict[str, object]:
    return read_outline(OUTLINE)


def test_the_border_is_swisstopos_with_its_provenance(
    outline: dict[str, object],
) -> None:
    features = outline["features"]
    assert isinstance(features, list)
    (feature,) = features
    properties = feature["properties"]

    assert feature["geometry"]["type"] == "MultiPolygon"
    assert properties["attribution"] == "© swisstopo"
    assert "swissboundaries3d-land-flaeche" in properties["source_url"]
    assert properties["read"] == "2026-12-21"
    # One outer ring and the two holes, Büsingen and Campione.
    assert [len(ring) > 3 for ring in outline_rings(outline)] == [True] * 3


def test_the_border_box(outline: dict[str, object]) -> None:
    west, south, east, north = lonlat_bbox(outline)

    assert west == pytest.approx(5.956, abs=0.01)
    assert east == pytest.approx(10.492, abs=0.07)
    assert south == pytest.approx(45.818, abs=0.01)
    assert north == pytest.approx(47.808, abs=0.04)


def test_the_window_is_on_the_output_grid(outline: dict[str, object]) -> None:
    window = grid_window(outline)

    for edge in window:
        assert edge % OUTPUT_SPACING_M == 0
    assert window.cols * OUTPUT_SPACING_M == window.east - window.west
    assert window.rows * OUTPUT_SPACING_M == window.north - window.south
    # Every vertex is inside it.
    for ring in outline_rings(outline):
        for lon, lat in ring[:: max(1, len(ring) // 500)]:
            easting, northing = lonlat_to_grid(lon, lat)
            assert window.west <= easting <= window.east
            assert window.south <= northing <= window.north


def test_a_polygon_outline_and_a_bad_one() -> None:
    square = {
        "type": "Polygon",
        "coordinates": [[[7.0, 46.0], [7.1, 46.0], [7.1, 46.1], [7.0, 46.0]]],
    }

    assert lonlat_bbox({"features": [{"geometry": square}]}) == (7.0, 46.0, 7.1, 46.1)
    with pytest.raises(ValueError, match="Point"):
        lonlat_bbox({"type": "Point", "coordinates": [7.0, 46.0]})
    with pytest.raises(ValueError, match="no vertices"):
        lonlat_bbox({"features": []})


def test_the_extent_covers_the_border(outline: dict[str, object]) -> None:
    extent = outline_extent(outline, 12)
    _, tile_x, tile_y, _, _ = terrain_class.locate(7.7491, 46.0207, 12)

    assert extent.tile_x < tile_x < extent.tile_x + extent.tiles_x
    assert extent.tile_y < tile_y < extent.tile_y + extent.tiles_y


# --- The descriptor -------------------------------------------------------------


def test_descriptor_states_the_contract() -> None:
    doc = descriptor("https://tiles.example/", "v1")
    encoding = doc["encoding"]

    assert doc["name"] == "snowdesk-terrain-msa"
    assert (doc["minzoom"], doc["maxzoom"], doc["format"]) == (12, 14, "png")
    assert doc["tiles"] == ["https://tiles.example/terrain-msa/v1/{z}/{x}/{y}.png"]
    assert encoding["nodata"] == 255
    assert encoding["scale"] == 2
    assert encoding["max"] == 180
    assert encoding["radius_m"] == 40
    assert encoding["percentile"] == 85
    assert "Never gentle" in encoding["nodata_meaning"]
    assert "204" in doc["absent_tile"]


def test_descriptor_without_an_origin_has_no_urls() -> None:
    assert "tiles" not in descriptor()
    assert descriptor(coverage={"tile_count": 3})["tile_count"] == 3


def test_descriptor_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["descriptor", "--origin", "https://o", "--version", "v1"]) == 0

    assert json.loads(capsys.readouterr().out)["version"] == "v1"


def test_window_and_extent_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["window", "--outline", str(OUTLINE)]) == 0
    west, south, east, north, cols, rows = map(int, capsys.readouterr().out.split())
    assert (east - west) // 10 == cols
    assert (north - south) // 10 == rows

    assert main(["mercator-extent", "--outline", str(OUTLINE), "--zoom", "12"]) == 0
    assert len(capsys.readouterr().out.split()) == 10

    args = ["mercator-strips", "--outline", str(OUTLINE), "--zoom", "12"]
    assert main([*args, "--strip-tiles", "8"]) == 0
    strips = capsys.readouterr().out.splitlines()
    assert sum(int(line.split()[2]) for line in strips) == (
        outline_extent(read_outline(OUTLINE), 12).height
    )


# --- Reading a tile -------------------------------------------------------------


def grey_png(rows: list[bytes], filter_type: int = 0) -> bytes:
    """Return a minimal greyscale PNG, every row with one filter type."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, 0, 0, 0, 0)
    raw = b"".join(bytes([filter_type]) + row for row in rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def test_read_pixel() -> None:
    body = grey_png([bytes([255, 65]), bytes([0, 180])])

    assert read_pixel(body, 1, 0) == 65
    assert read_pixel(body, 0, 0) == NO_DATA
    with pytest.raises(ValueError, match="outside"):
        read_pixel(body, 2, 0)


def test_read_pixel_undoes_the_sub_filter() -> None:
    # "Sub" stores each byte's difference from the one before it: one byte
    # back in greyscale, not four as in RGBA.
    body = grey_png([bytes([60, 5, 10])], filter_type=1)

    assert read_pixel(body, 2, 0) == 75


def test_read_pixel_refuses_rgba() -> None:
    body = terrain_class.read_png_rgba  # the class tiles' reader, for contrast
    rgba = grey_png([bytes(4)]).replace(
        struct.pack(">IIBBBBB", 4, 1, 8, 0, 0, 0, 0),
        struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0),
    )

    assert body(rgba)[0] == 1
    with pytest.raises(ValueError, match="greyscale"):
        read_pixel(rgba, 0, 0)


def test_check_tile_counts_slope_pixels() -> None:
    rows = [bytes([65]) * 256] + [bytes([NO_DATA]) * 256] * 255

    assert check_tile(grey_png(rows)) == 256


def test_check_tile_refuses_a_byte_no_encoder_writes() -> None:
    rows = [bytes([200]) + bytes(255)] + [bytes(256)] * 255

    with pytest.raises(ValueError, match="not a slope code"):
        check_tile(grey_png(rows))


def test_check_tile_wants_a_whole_tile() -> None:
    with pytest.raises(ValueError, match="square"):
        check_tile(grey_png([bytes(4)]))


@pytest.mark.parametrize(
    ("command", "body", "expected", "code"),
    [
        (["read-pixel", "0", "0"], grey_png([bytes([65])]), "32.5 degrees", 0),
        (["read-pixel", "0", "0"], b"not a png", "broken:", 1),
        (["check-tile"], grey_png([bytes([1]) * 256] * 256), "ok 65536", 0),
        (["check-tile"], b"not a png", "broken:", 1),
    ],
)
def test_tile_clis(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: list[str],
    body: bytes,
    expected: str,
    code: int,
) -> None:
    class Stdin:
        buffer = io.BytesIO(body)

    monkeypatch.setattr(sys, "stdin", Stdin)

    assert main(command) == code
    assert capsys.readouterr().out.startswith(expected)


# --- The expected answer ------------------------------------------------------


def test_scalar_slope_is_horns() -> None:
    # 10 m apart, so 10 m (40 quarter-metres) a column is 45 degrees.
    kernel = [4000 + 40 * col for _ in range(3) for col in range(3)]

    assert scalar_slope(kernel) == pytest.approx(45.0)
    assert scalar_slope([*kernel[:8], NODATA]) is None


def test_output_centre_is_on_the_10_m_grid() -> None:
    assert output_centre(4100003.0, 2600019.9) == (4100005.0, 2600015.0)
    assert output_centre(4100010.0, 2600010.0) == (4100015.0, 2600015.0)


def constant_tiles(value: int) -> dict[tuple[int, int], bytes]:
    """Return elevation tiles around Zermatt holding one constant value."""
    body = struct.pack("<h", value) * (STORED_CELLS * STORED_CELLS)
    assert len(body) == TILE_BYTES
    cell = cell_for(*lonlat_to_grid(7.7491, 46.0207))
    return {
        (cell.tile_x + dx, cell.tile_y + dy): body
        for dx in (-1, 0, 1)
        for dy in (-1, 0, 1)
    }


def test_expected_value_on_flat_ground() -> None:
    tiles = constant_tiles(6000)

    got = expected_value(7.7491, 46.0207, 14, lambda x, y: tiles.get((x, y)))

    assert got == "0.0 degrees"


def test_expected_value_outside_coverage_is_nodata() -> None:
    assert expected_value(7.7491, 46.0207, 14, lambda x, y: None) == "nodata"


def test_disc_value_fetches_each_tile_once() -> None:
    tiles = constant_tiles(6000)
    calls: list[tuple[int, int]] = []

    def fetch(x: int, y: int) -> bytes | None:
        calls.append((x, y))
        return tiles.get((x, y))

    disc_value(*lonlat_to_grid(7.7491, 46.0207), fetch)

    assert len(calls) == len(set(calls))


def test_expect_cli_reports_a_bad_url(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["expect", "7.7", "46.0", "14", "--url", "ftp://nope"]) == 1
    assert capsys.readouterr().out.startswith("broken:")
