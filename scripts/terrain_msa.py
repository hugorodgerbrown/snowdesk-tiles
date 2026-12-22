#!/usr/bin/env python3
r"""The terrain-MSA tileset: its pixel encoding, its disc and its contract.

SNOW-1722. The slope under a point is not the slope a skier meets there. Flat
ground at the foot of a steep face, or a bench cut into one, reads as gentle
while the face it belongs to is a few metres away. Degraeuwe et al. (2024,
App. A.3) answer that with a *maximum slope angle* read over a neighbourhood:
the 85th percentile of the slope within a 40 m disc of the point. This
tileset publishes that value for Swiss ground, one byte per pixel, at z12-14
like the terrain-class tiles, for the SLABS paint to read. Implemented from
the paper's description, not from Schmudlach's code.

**Its own tileset, not a channel of the class tiles.** The class pixel's four
bytes are spoken for, and its contract and ``TERRAIN_CLASS_VERSION`` are live
in browsers for a year. A separate single-channel PNG leaves both untouched,
and costs a second request only where a client asks for it.

**The slope is ``sample_slope``'s.** Every slope the disc reads is the Horn
kernel of ``terrain_class.py`` at its 10 m window, on the 5 m cells of the
elevation grid, so each sample equals the class tiles' and ``sample_slope``'s
slope at that cell. One nodata cell anywhere in the disc voids the output, for
the reason a hole voids a kernel: a percentile of the ground we happen to know
is a guess, and a plausible one.

**Computed on a 10 m grid.** One output per 10 m cell of the 5 m grid (every
second row and column) bounds the cost; a z14 pixel (~6.6 m) carries the
nearest output. The disc is the 5 m cells whose centres lie within
``RADIUS_M`` of the output cell's centre. That centre is the corner four 5 m
cells share, so the disc is symmetric, about 200 cells.

The pixel contract, published in ``tiles.json``::

    grey   round(degrees * 2) in 0..180: the 85th-percentile slope in 0.5
           degree steps, half up
    255    no data: outside Switzerland's national border, or Swiss ground
           whose disc holds a nodata cell. Never gentle ground.

The tiles are 8-bit greyscale PNGs. A canvas reads them as R = G = B = grey
and alpha 255, so a reader takes any one colour channel.

**Only Swiss ground.** The grid is the v2 composite, whose swissALTI3D reaches
about 3 km past the border and whose Mapterhorn fill covers the rest, so the
output is cut to Switzerland's national border from swissBOUNDARIES3D
(``terrain/switzerland.geojson``). The slope and the disc still read the
heights across the border, so a Swiss slope at the edge is right; only the
output outside the outline is written as no data.

Standalone operational tooling: stdlib only, like ``terrain_class.py``. The
vectorised classification needs numpy and lives in ``classify_msa.py``; the
cutter is ``cut_terrain_msa_tiles.py``.

Usage:
    python scripts/terrain_msa.py descriptor --origin https://host --version v1
    python scripts/terrain_msa.py window --outline terrain/switzerland.geojson
    python scripts/terrain_msa.py mercator-extent --outline o.geojson --zoom 14
    python scripts/terrain_msa.py expect 7.7491 46.0207 14 \
        --url https://tiles.snowdesk-data.info/terrain/v2
    curl -s .../terrain-msa/v1/14/8544/5827.png \
        | python scripts/terrain_msa.py read-pixel 171 113
    curl -s .../terrain-msa/v1/14/8544/5827.png \
        | python scripts/terrain_msa.py check-tile
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import urllib.error
import zlib
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from terrain_class import (
    WINDOW_SPACING_M,
    WINDOW_STEP_CELLS,
    MercatorExtent,
    TileFetcher,
    horn,
    http_fetcher,
    kernel_at,
    locate,
    mercator_extent,
    mercator_strips,
    pixel_lonlat,
    read_png,
    to_metres,
)
from terrain_grid import (
    ATTRIBUTION,
    CELL_SIZE_M,
    GRID_ID,
    NODATA,
    lonlat_to_grid,
)

# --- The contract -----------------------------------------------------------
#
# Every value below is published in tiles.json and read by the browser.
# Changing any of them changes what a published pixel means: bump
# TERRAIN_MSA_VERSION in config.sh in the same commit.

TILESET_ID = "snowdesk-terrain-msa"

#: The class tiles' range, for the same reasons (see terrain_class.py). The
#: Worker answers 204 outside it — keep worker/src/tilesets.js in step.
MIN_ZOOM = 12
MAX_ZOOM = 14

TILE_PIXELS = 256

#: The disc's radius, and the percentile of the slopes inside it.
RADIUS_M = 40
PERCENTILE = 85

#: One grey step is half a degree: the byte is round(degrees * SCALE).
SCALE = 2
STEP_DEG = 1 / SCALE
#: The largest code: a vertical wall, which atan never quite reaches.
MAX_CODE = 90 * SCALE
NO_DATA = 255

#: The output is computed on every second cell of the 5 m grid.
OUTPUT_STEP_CELLS = 2
OUTPUT_SPACING_M = OUTPUT_STEP_CELLS * CELL_SIZE_M

#: The disc, as (row, col) offsets of 5 m cells from the north-west one of the
#: four cells an output covers. The output's centre is the corner those four
#: share, half a cell south-east of the north-west cell's centre, so a cell at
#: offset (row, col) lies ((col - 0.5), (row - 0.5)) cells from it. "Within"
#: is inclusive: a centre exactly 40 m away is in the disc.
DISC_OFFSETS = tuple(
    (row, col)
    for row in range(-RADIUS_M // CELL_SIZE_M, RADIUS_M // CELL_SIZE_M + 2)
    for col in range(-RADIUS_M // CELL_SIZE_M, RADIUS_M // CELL_SIZE_M + 2)
    if ((row - 0.5) ** 2 + (col - 0.5) ** 2) * CELL_SIZE_M**2 <= RADIUS_M**2
)
DISC_CELLS = len(DISC_OFFSETS)

#: How far a disc reaches from its north-west cell, in cells, in any
#: direction; plus the slope kernel's own reach, the halo of heights a strip
#: of outputs needs on every side.
DISC_REACH_CELLS = max(max(abs(row), abs(col)) for row, col in DISC_OFFSETS)
HALO_CELLS = DISC_REACH_CELLS + WINDOW_STEP_CELLS

if MAX_CODE >= NO_DATA:
    raise AssertionError("a real slope would collide with NO_DATA")


# --- The percentile -----------------------------------------------------------


class PercentilePosition(NamedTuple):
    """Where the percentile falls in a sorted sample: index and fraction."""

    low: int
    gamma: float


def percentile_position(
    count: int, percentile: float = PERCENTILE
) -> PercentilePosition:
    """Return the sorted index and fraction numpy's linear percentile uses.

    The expressions are ``numpy.percentile``'s own for ``method="linear"``
    (``(n - 1) * q``, then the floor and the remainder), so the classifier and
    this stdlib reference land on the same two order statistics with the same
    weight, to the last bit.
    """
    quantile = percentile / 100
    virtual = (count - 1) * quantile
    low = math.floor(virtual)
    return PercentilePosition(min(low, count - 1), virtual - low)


def lerp(low: float, high: float, gamma: float) -> float:
    """Interpolate between two order statistics as numpy's ``_lerp`` does.

    From the far end when the fraction is a half or more, which is how numpy
    keeps the result monotonic; copied so the scalar answer is numpy's.
    """
    diff = high - low
    if gamma >= 0.5:
        return high - diff * (1 - gamma)
    return low + diff * gamma


def percentile(values: Sequence[float]) -> float:
    """Return the ``PERCENTILE``th percentile of the values, numpy-linear."""
    ordered = sorted(values)
    low, gamma = percentile_position(len(ordered))
    high = ordered[min(low + 1, len(ordered) - 1)]
    return lerp(ordered[low], high, gamma)


# --- Encoding -----------------------------------------------------------------


def encode(degrees: float) -> int:
    """Return the grey byte for a slope: half-degree steps, rounded half up.

    ``floor(x + 0.5)`` rather than Python's ``round``, which rounds half to
    even, so the contract can say what a byte means without a footnote.
    """
    if degrees < 0:
        raise ValueError(f"slope angle {degrees} is negative")
    return min(math.floor(degrees * SCALE + 0.5), MAX_CODE)


def decode(code: int) -> float | None:
    """Return the slope a grey byte stands for, or None for no data.

    Raises on a byte no encoder writes (181-254): that is a tile resampled or
    composited on its way out, and a plausible slope would hide it.
    """
    if code == NO_DATA:
        return None
    if not 0 <= code <= MAX_CODE:
        raise ValueError(f"grey byte {code} is not a slope code")
    return code / SCALE


def describe(code: int) -> str:
    """Return a one-line reading of a byte, for the CLI and verify.sh."""
    degrees = decode(code)
    return "nodata" if degrees is None else f"{degrees:.1f} degrees"


# --- The outline ------------------------------------------------------------


def outline_rings(doc: dict[str, Any]) -> Iterator[list[list[float]]]:
    """Yield every ring of every polygon in a GeoJSON document."""
    features = doc.get("features", [doc])
    for feature in features:
        geometry = feature.get("geometry") or feature
        kind = geometry.get("type")
        if kind == "Polygon":
            polygons = [geometry["coordinates"]]
        elif kind == "MultiPolygon":
            polygons = geometry["coordinates"]
        else:
            raise ValueError(f"outline geometry is {kind}, not a (Multi)Polygon")
        for polygon in polygons:
            yield from polygon


def read_outline(path: Path) -> dict[str, Any]:
    """Read the outline GeoJSON."""
    doc: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return doc


def lonlat_bbox(doc: dict[str, Any]) -> tuple[float, float, float, float]:
    """Return the WGS84 box round every vertex: west, south, east, north."""
    lons: list[float] = []
    lats: list[float] = []
    for ring in outline_rings(doc):
        lons.extend(point[0] for point in ring)
        lats.extend(point[1] for point in ring)
    if not lons:
        raise ValueError("the outline has no vertices")
    return min(lons), min(lats), max(lons), max(lats)


class Window(NamedTuple):
    """The EPSG:3035 rectangle classified, on the output grid."""

    west: int
    south: int
    east: int
    north: int

    @property
    def cols(self) -> int:
        """Output cells across."""
        return (self.east - self.west) // OUTPUT_SPACING_M

    @property
    def rows(self) -> int:
        """Output cells down."""
        return (self.north - self.south) // OUTPUT_SPACING_M


def grid_window(doc: dict[str, Any]) -> Window:
    """Return the outline's EPSG:3035 box, snapped outward to the output grid.

    Every vertex is projected, so the box holds the whole outline; straight
    edges between vertices bow a little in the projection, by far less than a
    cell at swissBOUNDARIES3D's vertex spacing. Snapped to multiples of the
    output spacing, so the output cells are the same 10 m cells wherever the
    window starts — and the elevation grid's own origin (a 1,280 m tile
    boundary) is one of them.
    """
    eastings: list[float] = []
    northings: list[float] = []
    for ring in outline_rings(doc):
        for lon, lat, *_ in ring:
            easting, northing = lonlat_to_grid(lon, lat)
            eastings.append(easting)
            northings.append(northing)
    if not eastings:
        raise ValueError("the outline has no vertices")
    step = OUTPUT_SPACING_M
    return Window(
        west=math.floor(min(eastings) / step) * step,
        south=math.floor(min(northings) / step) * step,
        east=math.ceil(max(eastings) / step) * step,
        north=math.ceil(max(northings) / step) * step,
    )


def outline_extent(doc: dict[str, Any], zoom: int) -> MercatorExtent:
    """Return the XYZ-aligned extent the tiles of one zoom are cut over."""
    return mercator_extent(*lonlat_bbox(doc), zoom)


# --- The published descriptor -------------------------------------------------


def descriptor(
    origin: str = "",
    version: str = "",
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the tileset descriptor published as ``tiles.json``.

    TileJSON 3.0.0 with the pixel contract under ``encoding``, as the class
    tiles publish theirs: the reader is in another repository.
    """
    doc: dict[str, Any] = {
        "tilejson": "3.0.0",
        "name": TILESET_ID,
        "scheme": "xyz",
        "minzoom": MIN_ZOOM,
        "maxzoom": MAX_ZOOM,
        "tile_size": TILE_PIXELS,
        "format": "png",
        "attribution": ATTRIBUTION,
        "encoding": {
            "value": (
                f"Grey (8-bit greyscale; a canvas reads it as R = G = B): the "
                f"{PERCENTILE}th-percentile slope within {RADIUS_M} m, as "
                f"floor(degrees * {SCALE} + 0.5), 0..{MAX_CODE}"
            ),
            "step_deg": STEP_DEG,
            "scale": SCALE,
            "max": MAX_CODE,
            "nodata": NO_DATA,
            "nodata_meaning": (
                "outside Switzerland's national border, or a disc holding a "
                "nodata cell. Never gentle ground."
            ),
            "radius_m": RADIUS_M,
            "percentile": PERCENTILE,
            "percentile_method": (
                "linear interpolation between order statistics (numpy's default)"
            ),
            "disc": (
                f"the {DISC_CELLS} cells of the {CELL_SIZE_M} m grid whose centres "
                f"lie within {RADIUS_M} m of the output cell's centre; one nodata "
                "cell voids the output"
            ),
            "slope": (
                f"Horn 3x3 over cells {WINDOW_STEP_CELLS} apart on the "
                f"{CELL_SIZE_M} m grid, equal to sample_slope at its default "
                "window and to the terrain-class tiles"
            ),
            "output_spacing_m": OUTPUT_SPACING_M,
            "source_grid": GRID_ID,
            "outline": (
                "Switzerland's national border, swissBOUNDARIES3D (© swisstopo). "
                "The disc reads heights on both sides; only the output outside "
                "is no data."
            ),
            "resampling": "nearest, from 10 m EPSG:3035 cells to Web Mercator pixels",
        },
        "absent_tile": (
            "204 No Content means no Swiss ground in this tile has a value. It "
            "is not an error and must never be read as gentle terrain."
        ),
    }
    if version:
        doc["version"] = version
    if origin and version:
        doc["tiles"] = [
            f"{origin.rstrip('/')}/terrain-msa/{version}/{{z}}/{{x}}/{{y}}.png"
        ]
    if coverage:
        doc.update(coverage)
    return doc


# --- PNG reading --------------------------------------------------------------


def read_pixel(body: bytes, px: int, py: int) -> int:
    """Return the grey byte of one pixel of a published tile."""
    width, height, rows = read_png(body, 0)
    if not (0 <= px < width and 0 <= py < height):
        raise ValueError(f"pixel ({px}, {py}) is outside the {width}x{height} tile")
    return rows[py][px]


def check_tile(body: bytes) -> int:
    """Decode every pixel of a tile and return how many carry a slope.

    Raises on a tile that is not 256 px square greyscale, or on any byte no
    encoder writes.
    """
    width, height, rows = read_png(body, 0)
    if (width, height) != (TILE_PIXELS, TILE_PIXELS):
        raise ValueError(f"tile is {width}x{height}, not {TILE_PIXELS} square")
    data = 0
    for row in rows:
        for code in row:
            if decode(code) is not None:
                data += 1
    return data


# --- The expected answer ------------------------------------------------------


def scalar_slope(stored: Sequence[int]) -> float | None:
    """Return the slope of one 3x3 kernel of stored heights, or None if void."""
    if any(value == NODATA for value in stored):
        return None
    angle, _ = horn([to_metres(value) for value in stored], WINDOW_SPACING_M)
    return angle


def output_centre(easting: float, northing: float) -> tuple[float, float]:
    """Return the centre of the 10 m output cell holding a coordinate."""
    step = OUTPUT_SPACING_M
    return (
        math.floor(easting / step) * step + step / 2,
        math.floor(northing / step) * step + step / 2,
    )


def disc_value(easting: float, northing: float, fetch: TileFetcher) -> int:
    """Return the byte the output cell holding a coordinate should carry.

    Scalar, cell by cell, through the published elevation tiles: the reference
    the classifier is checked against live. Ignores the border, so it is only
    meaningful at a Swiss point.
    """
    tiles: dict[tuple[int, int], bytes | None] = {}

    def cached(tile_x: int, tile_y: int) -> bytes | None:
        """Return one elevation tile, fetching it only the first time."""
        key = (tile_x, tile_y)
        if key not in tiles:
            tiles[key] = fetch(tile_x, tile_y)
        return tiles[key]

    centre_e, centre_n = output_centre(easting, northing)
    slopes: list[float] = []
    for row, col in DISC_OFFSETS:
        cell_e = centre_e + (col - 0.5) * CELL_SIZE_M
        cell_n = centre_n - (row - 0.5) * CELL_SIZE_M
        slope = scalar_slope(kernel_at(cell_e, cell_n, cached))
        if slope is None:
            return NO_DATA
        slopes.append(slope)
    return encode(percentile(slopes))


def expected_value(lon: float, lat: float, zoom: int, fetch: TileFetcher) -> str:
    """Return what the MSA tile should say at the pixel holding a point.

    At the centre of the Mercator pixel, as ``terrain_class.expected_class``:
    the warp is nearest-neighbour, so the pixel carries the output cell its
    centre lands in.
    """
    _, tile_x, tile_y, px, py = locate(lon, lat, zoom)
    centre_lon, centre_lat = pixel_lonlat(
        tile_x * TILE_PIXELS + px + 0.5, tile_y * TILE_PIXELS + py + 0.5, zoom
    )
    return describe(disc_value(*lonlat_to_grid(centre_lon, centre_lat), fetch))


# --- CLI ----------------------------------------------------------------------


def _cmd_descriptor(args: argparse.Namespace) -> int:
    """Print tiles.json for an origin and version."""
    json.dump(descriptor(args.origin, args.version), sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def _cmd_window(args: argparse.Namespace) -> int:
    """Print the outline's box on the 10 m output grid, and its size in cells."""
    window = grid_window(read_outline(Path(args.outline)))
    print(
        window.west, window.south, window.east, window.north, window.cols, window.rows
    )
    return 0


def _cmd_mercator_extent(args: argparse.Namespace) -> int:
    """Print the outline's Web Mercator extent at one zoom, for gdalwarp."""
    extent = outline_extent(read_outline(Path(args.outline)), args.zoom)
    # Full precision: these become gdalwarp's -te.
    print(
        repr(extent.west),
        repr(extent.south),
        repr(extent.east),
        repr(extent.north),
        extent.width,
        extent.height,
        extent.tile_x,
        extent.tile_y,
        extent.tiles_x,
        extent.tiles_y,
    )
    return 0


def _cmd_mercator_strips(args: argparse.Namespace) -> int:
    """Print the strips one zoom is warped in: south, north and pixel rows."""
    extent = outline_extent(read_outline(Path(args.outline)), args.zoom)
    for south, north, height in mercator_strips(extent, args.strip_tiles):
        print(repr(south), repr(north), height)
    return 0


def _cmd_read_pixel(args: argparse.Namespace) -> int:
    """Print one pixel of the PNG on stdin; exit 1 if the tile is broken."""
    try:
        print(describe(read_pixel(sys.stdin.buffer.read(), args.px, args.py)))
    except (ValueError, zlib.error) as error:
        print(f"broken: {error}")
        return 1
    return 0


def _cmd_check_tile(args: argparse.Namespace) -> int:
    """Check the PNG on stdin is a well-formed MSA tile; exit 1 if not."""
    try:
        data = check_tile(sys.stdin.buffer.read())
    except (ValueError, zlib.error) as error:
        print(f"broken: {error}")
        return 1
    print(f"ok {data}")
    return 0


def _cmd_expect(args: argparse.Namespace) -> int:
    """Print the byte a point should carry, computed from the live grid."""
    try:
        print(expected_value(args.lon, args.lat, args.zoom, http_fetcher(args.url)))
    except (ValueError, urllib.error.URLError) as error:
        print(f"broken: {error}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point — dispatch to one of the tileset queries."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_desc = sub.add_parser("descriptor", help="emit tiles.json")
    p_desc.add_argument("--origin", default="", help="public origin serving tiles")
    p_desc.add_argument("--version", default="", help="tile URL version segment")
    p_desc.set_defaults(func=_cmd_descriptor)

    p_win = sub.add_parser(
        "window", help="the outline's EPSG:3035 box on the 10 m output grid"
    )
    p_win.add_argument("--outline", required=True, help="outline GeoJSON")
    p_win.set_defaults(func=_cmd_window)

    p_ext = sub.add_parser("mercator-extent", help="snap the outline to XYZ tiles")
    p_ext.add_argument("--outline", required=True, help="outline GeoJSON")
    p_ext.add_argument("--zoom", type=int, required=True)
    p_ext.set_defaults(func=_cmd_mercator_extent)

    p_strip = sub.add_parser(
        "mercator-strips", help="split a zoom's extent into strips of tile rows"
    )
    p_strip.add_argument("--outline", required=True, help="outline GeoJSON")
    p_strip.add_argument("--zoom", type=int, required=True)
    p_strip.add_argument("--strip-tiles", type=int, required=True)
    p_strip.set_defaults(func=_cmd_mercator_strips)

    p_read = sub.add_parser("read-pixel", help="decode one pixel of a PNG on stdin")
    p_read.add_argument("px", type=int)
    p_read.add_argument("py", type=int)
    p_read.set_defaults(func=_cmd_read_pixel)

    p_chk = sub.add_parser("check-tile", help="decode every pixel of a PNG on stdin")
    p_chk.set_defaults(func=_cmd_check_tile)

    p_exp = sub.add_parser(
        "expect", help="the value a pixel should hold, from the elevation tiles"
    )
    p_exp.add_argument("lon", type=float)
    p_exp.add_argument("lat", type=float)
    p_exp.add_argument("zoom", type=int)
    p_exp.add_argument(
        "--url", required=True, help="elevation tile base, e.g. ORIGIN/terrain/v2"
    )
    p_exp.set_defaults(func=_cmd_expect)

    args = parser.parse_args(argv)
    exit_code: int = args.func(args)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
