#!/usr/bin/env python3
r"""Cut the warped MSA rasters into greyscale PNG tiles, and write tiles.json.

SNOW-1722. ``build-terrain-msa.sh`` ends with one flat raster per zoom in Web
Mercator, snapped to whole XYZ tiles over the outline's box: the MSA plane
warped nearest-neighbour from EPSG:3035, two bytes a pixel — the grey code,
then the alpha band gdalwarp adds to say whether any output cell landed
there. This script slices each into 256 px tiles, writes them as 8-bit
greyscale PNGs, and publishes a ``tiles.json`` carrying the contract from
``terrain_msa.py``. It is ``cut_terrain_class_tiles.py`` for one channel, and
borrows its PNG writer and its gap check.

**An uncovered pixel leaves as 255, never 0.** Alpha 0 means no output cell
lies under the pixel — beyond the window classified — and whatever grey the
warper left there means nothing. Left as 0 it would read as flat ground, the
one failure this tileset must not have, so every alpha-0 pixel is rewritten
to no data and the alpha dropped.

**Ground outside the border is data, and is covered.** The classifier writes
255 for every output outside the outline, so those pixels have alpha 255
like any other. The gap check (a wholly uncovered row between covered ones
means a raster not wholly written) then sees only the window's edge, which is
straight; a concave border cannot trip it.

**A tile that is 255 everywhere is not written**, so the Worker answers 204
— Liechtenstein, Chamonix, the Swiss window's corners. A tile across the
border is written whole, 255 on its foreign side.

Standalone operational tooling: stdlib only.

Usage:
    python scripts/cut_terrain_msa_tiles.py \
        --work work/terrain-msa/v1 --outline terrain/switzerland.geojson \
        --manifest work/terrain/manifest.json --out dist/terrain-msa \
        --origin https://tiles.snowdesk-data.info --version v1
"""

from __future__ import annotations

import argparse
import json
import mmap
import shutil
from pathlib import Path
from typing import Any

from cut_terrain_class_tiles import check_no_gap_rows, png, raster_name
from stamp import log
from terrain_class import MercatorExtent
from terrain_grid import SWISS_ONLY_ATTRIBUTION
from terrain_msa import (
    MAX_ZOOM,
    MIN_ZOOM,
    NO_DATA,
    TILE_PIXELS,
    descriptor,
    lonlat_bbox,
    outline_extent,
    read_outline,
)

#: Grey, then the warp's alpha.
PIXEL_BYTES = 2
ROW_BYTES = TILE_PIXELS * PIXEL_BYTES
GREYSCALE = 0
OPAQUE = 255
OPAQUE_ROW = bytes([OPAQUE]) * TILE_PIXELS
TRANSPARENT_ROW = bytes(TILE_PIXELS)
NODATA_ROW = bytes([NO_DATA]) * TILE_PIXELS


class MsaRaster:
    """A flat grey-and-alpha raster snapped to whole XYZ tiles."""

    def __init__(self, path: Path, extent: MercatorExtent):
        """Open ``path`` and check it is the size its extent says it is."""
        expected = extent.width * extent.height * PIXEL_BYTES
        actual = path.stat().st_size
        if actual != expected:
            raise ValueError(
                f"{path} is {actual} bytes; a {extent.width}x{extent.height} "
                f"grey-and-alpha raster is {expected}. Wrong -te or -ts, a "
                "missing -dstalpha, or a truncated warp."
            )
        self.extent = extent
        self._handle = path.open("rb")
        self._map = mmap.mmap(self._handle.fileno(), 0, access=mmap.ACCESS_READ)

    def close(self) -> None:
        """Release the mapping and the file handle."""
        self._map.close()
        self._handle.close()

    def _row(self, raster_row: int, index_x: int) -> bytes:
        """Return one tile row's grey-and-alpha bytes from the raster."""
        start = (raster_row * self.extent.width + index_x * TILE_PIXELS) * PIXEL_BYTES
        return self._map[start : start + ROW_BYTES]

    def _uncovered(self, raster_row: int, index_x: int) -> bool:
        """Return whether the warp left every pixel of one tile row uncovered."""
        return self._row(raster_row, index_x)[1::PIXEL_BYTES] == TRANSPARENT_ROW

    def tile(self, index_x: int, index_y: int) -> list[bytes] | None:
        """Return one tile's rows of grey bytes, or None if every pixel is 255.

        Indices are relative to the raster's own north-west tile.
        """
        rows: list[bytes] = []
        uncovered: list[bool] = []
        has_data = False
        top = index_y * TILE_PIXELS
        for row in range(TILE_PIXELS):
            raw = self._row(top + row, index_x)
            grey, alpha = raw[0::PIXEL_BYTES], raw[1::PIXEL_BYTES]
            uncovered.append(alpha == TRANSPARENT_ROW)
            if alpha != OPAQUE_ROW:
                grey = uncover(grey, alpha, index_x, index_y, row)
            if not has_data:
                has_data = grey != NODATA_ROW
            rows.append(grey)
        above: list[bool] = []
        below: list[bool] = []
        if not all(uncovered) and (uncovered[0] or uncovered[-1]):
            # An empty run at the tile's edge may continue past it, as in the
            # class cutter: look a tile's height into the neighbouring rows.
            if uncovered[0]:
                above = [
                    self._uncovered(raster_row, index_x)
                    for raster_row in range(max(0, top - TILE_PIXELS), top)
                ]
            if uncovered[-1]:
                bottom = top + TILE_PIXELS
                below = [
                    self._uncovered(raster_row, index_x)
                    for raster_row in range(
                        bottom, min(self.extent.height, bottom + TILE_PIXELS)
                    )
                ]
        check_no_gap_rows(above + uncovered + below, index_x, index_y, len(above))
        return rows if has_data else None


def uncover(grey: bytes, alpha: bytes, index_x: int, index_y: int, row: int) -> bytes:
    """Rewrite every alpha-0 pixel of one row to no data.

    Partial alpha is refused: it means something other than a nearest-
    neighbour warp made the raster, and the grey has been blended with it.
    """
    pixels = bytearray(grey)
    for index, value in enumerate(alpha):
        if value == OPAQUE:
            continue
        if value != 0:
            raise ValueError(
                f"tile ({index_x}, {index_y}) row {row} has an alpha other than "
                "0 or 255 — was the warp not -r near?"
            )
        pixels[index] = NO_DATA
    return bytes(pixels)


def cut(raster: MsaRaster, out: Path) -> dict[str, Any]:
    """Write every tile of one zoom that holds a value, and summarise them."""
    extent = raster.extent
    written = 0
    size = 0
    bounds: list[int] = []
    for index_y in range(extent.tiles_y):
        for index_x in range(extent.tiles_x):
            rows = raster.tile(index_x, index_y)
            if rows is None:
                continue
            tile_x, tile_y = extent.tile_x + index_x, extent.tile_y + index_y
            body = png(rows, GREYSCALE)
            column = out / str(extent.zoom) / str(tile_x)
            column.mkdir(parents=True, exist_ok=True)
            (column / f"{tile_y}.png").write_bytes(body)
            written += 1
            size += len(body)
            bounds = (
                [tile_x, tile_y, tile_x, tile_y]
                if not bounds
                else [
                    min(bounds[0], tile_x),
                    min(bounds[1], tile_y),
                    max(bounds[2], tile_x),
                    max(bounds[3], tile_y),
                ]
            )
            if written % 500 == 0:
                log(f"    z{extent.zoom}: {written} tiles", end="\r")

    if not written:
        raise RuntimeError(
            f"no z{extent.zoom} tile held a value — check the warp wrote the "
            "plane and an alpha band over the outline's extent"
        )
    return {
        "zoom": extent.zoom,
        "tile_count": written,
        "bytes": size,
        "bytes_per_tile": round(size / written),
        "tile_x": [bounds[0], bounds[2]],
        "tile_y": [bounds[1], bounds[3]],
    }


def tiles_json(
    levels: list[dict[str, Any]],
    bbox: list[float],
    origin: str,
    version: str,
) -> dict[str, Any]:
    """Return the published descriptor with this build's coverage in it."""
    coverage = {
        "bounds": bbox,
        "tile_count": sum(level["tile_count"] for level in levels),
        "bytes": sum(level["bytes"] for level in levels),
        "levels": levels,
    }
    return descriptor(origin, version, coverage)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point — cut every zoom and write the PNGs and tiles.json."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", required=True, help="directory of warped rasters")
    parser.add_argument("--outline", required=True, help="the border GeoJSON")
    parser.add_argument(
        "--manifest", default="", help="terrain fetch manifest, for the credits"
    )
    parser.add_argument("--out", required=True, help="directory to write tiles into")
    parser.add_argument("--origin", default="", help="public origin serving tiles")
    parser.add_argument("--version", default="", help="tile URL version segment")
    parser.add_argument(
        "--zooms",
        type=int,
        nargs="+",
        default=list(range(MIN_ZOOM, MAX_ZOOM + 1)),
        help="zoom levels to cut",
    )
    args = parser.parse_args(argv)

    outside = [zoom for zoom in args.zooms if not MIN_ZOOM <= zoom <= MAX_ZOOM]
    if outside:
        parser.error(
            f"zoom {outside} is outside {MIN_ZOOM}-{MAX_ZOOM}; the Worker "
            "answers 204 there, so the tiles would never be served"
        )

    outline = read_outline(Path(args.outline))
    bbox = list(lonlat_bbox(outline))
    out = Path(args.out)
    # Dropped before the first tile is cut and written again only at the end,
    # so a cut that stops part way leaves no descriptor, and upload.sh refuses
    # to publish the half-cut directory.
    (out / "tiles.json").unlink(missing_ok=True)
    levels = []
    for zoom in args.zooms:
        # The same function gave gdalwarp its -te and -ts, so the pixel grid
        # sliced here is the one that was warped.
        extent = outline_extent(outline, zoom)
        raster = MsaRaster(Path(args.work) / raster_name(zoom), extent)
        # A rebuild must not keep a tile this build found empty: upload.sh
        # would publish it, and the Worker would serve it instead of a 204.
        shutil.rmtree(out / str(zoom), ignore_errors=True)
        try:
            log(f"==> z{zoom}: cutting {extent.tiles_x}x{extent.tiles_y} tiles")
            level = cut(raster, out)
        finally:
            raster.close()
        log(
            f"==> z{zoom}: {level['tile_count']} tiles, {level['bytes']:,} bytes, "
            f"{level['bytes_per_tile']:,} bytes per tile"
        )
        levels.append(level)

    document = tiles_json(levels, bbox, args.origin, args.version)
    # A grid with no Mapterhorn fill credits swisstopo alone, as the class
    # tiles do; the outline is swisstopo's either way.
    if args.manifest:
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        if "mapterhorn" not in (manifest.get("sources") or {}):
            document["attribution"] = SWISS_ONLY_ATTRIBUTION
    # Only a build of every level may publish a descriptor: upload.sh syncs
    # with --delete and refuses a directory without one.
    descriptor_path = out / "tiles.json"
    if sorted(args.zooms) == list(range(MIN_ZOOM, MAX_ZOOM + 1)):
        descriptor_path.write_text(json.dumps(document, indent=2) + "\n", "utf-8")
    else:
        descriptor_path.unlink(missing_ok=True)
        log(
            f"==> partial build (z{sorted(args.zooms)}): no tiles.json written, "
            "so upload.sh will not publish it"
        )
    log(
        f"==> {document['tile_count']} tiles, {document['bytes']:,} bytes "
        f"({document['bytes'] / 1e9:.2f} GB)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
