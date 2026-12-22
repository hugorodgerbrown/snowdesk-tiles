#!/usr/bin/env python3
r"""Compute the terrain-MSA plane: the 85th-percentile slope within 40 m.

SNOW-1722. Reads the flat Int16 grid ``build-terrain.sh`` leaves in
``work/terrain/grid.raw``, and the border mask ``build-terrain-msa.sh``
rasterises from ``terrain/switzerland.geojson``, and writes one Byte plane on
the 10 m output grid over the outline's window, plus a VRT that georeferences
it for ``gdalwarp``. The contract — disc, percentile, encoding — is
``terrain_msa.py``'s; this is its vectorised form.

**Which slope the disc samples: the 5 m slope plane.** Every 5 m cell gets
the Horn slope at the 10 m window (``classify_terrain.horn_gradients``, the
class tiles' and ``sample_slope``'s arithmetic), and the disc reads all ~200
of them. Sampling only the 10 m output cells' slopes would be four times
cheaper and would drop three slopes in four, which on a narrow bench or a
short cliff band are the very cells that matter. The output grid is coarser
than the slope grid because a z14 pixel is; the slopes it summarises are not.

**The mask cuts the output, never the input.** The slope and the disc read
``grid.raw`` as it is, foreign heights included, so a Swiss cell at the
border reads the slope beyond it; only an output cell outside the outline is
written as no data (255). The mask is on the output grid itself, so "inside"
is one rasterisation rule — cell centre inside the outline — with no second
rule to collapse four 5 m cells into one output.

**Row strips with a halo.** Each strip of output rows is read with
``HALO_CELLS`` rows and columns of heights round it: the disc's reach plus the
slope kernel's. The strips join without a seam, and beyond the raster is
nodata, which voids any disc that reaches it.

**Equal to the scalar reference at every output.** numpy's ``arctan`` and
``hypot`` may differ from CPython's ``math`` in the last bit, and an output
whose percentile lands within a hair of a rounding edge (a quarter degree
past a half) could then encode one step apart from the scalar answer
``verify.sh`` computes. Those outputs — quarter-metre heights make them
vanishingly rare — are recomputed with ``terrain_msa``'s scalar slope and
percentile, as ``classify_terrain.py`` does for band edges.

**The percentile is numpy's linear one, without ``np.percentile``.** The two
order statistics either side of the 85th percentile come from one
``np.partition``, and are blended with ``terrain_msa.lerp``'s expression, so
the plane equals the scalar ``terrain_msa.percentile`` and ``np.percentile``
both. The discs of a strip are gathered in chunks of ``CHUNK_CELLS`` outputs,
so memory is bounded by the chunk, not by the width of the country.

Operational tooling, not runtime: needs numpy, from the ``build`` extra or
``apt install python3-numpy``.

Usage:
    python scripts/classify_msa.py \
        --raster work/terrain/grid.raw --west 3998720 --north 2880000 \
        --cols 184576 --rows 103936 \
        --window 4008270 2523300 4358740 2744920 \
        --mask work/terrain-msa/v1/mask.raw --out work/terrain-msa/v1
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import BinaryIO

import numpy as np
from classify_terrain import horn_gradients, read_grid
from numpy.typing import NDArray
from stamp import log
from terrain_class import KERNEL_OFFSETS, WINDOW_STEP_CELLS
from terrain_grid import CELL_SIZE_M, GRID_CRS, HEIGHT_SCALE_M, NODATA
from terrain_msa import (
    DISC_CELLS,
    DISC_OFFSETS,
    HALO_CELLS,
    MAX_CODE,
    NO_DATA,
    OUTPUT_SPACING_M,
    OUTPUT_STEP_CELLS,
    SCALE,
    encode,
    percentile,
    percentile_position,
    scalar_slope,
)

#: Output rows per strip. A strip is (2 * 16 + 20) rows of heights the width
#: of the window: tens of MB of float64 for Switzerland.
STRIP_ROWS = 16

#: Outputs whose discs are gathered at once: CHUNK_CELLS x DISC_CELLS doubles,
#: and as many again for the partition — about 200 MB at this size.
CHUNK_CELLS = 65536

#: How close, in code units, ``degrees * SCALE`` has to come to a rounding
#: edge before the output is handed to the scalar reference. A double near
#: 180 has a last bit of about 3e-14, so this is ample headroom for two libm
#: implementations, and still catches almost nothing.
EDGE_TOLERANCE = 1e-9

PLANE = "msa.raw"
VRT = "msa.vrt"

POSITION = percentile_position(DISC_CELLS)


def slope_plane(block: NDArray[np.int16]) -> NDArray[np.float64]:
    """Return the slope in degrees at every cell of a block of stored heights.

    NaN where the kernel holds a nodata cell, and within the kernel's reach of
    the block's edge, where it has no kernel at all. Nodata heights become NaN
    before the arithmetic, so a void propagates on its own; every other cell
    is the class tiles' arithmetic exactly.
    """
    step = WINDOW_STEP_CELLS
    plane = np.full(block.shape, np.nan)
    if block.shape[0] <= 2 * step or block.shape[1] <= 2 * step:
        return plane
    metres = block.astype(np.float64) * HEIGHT_SCALE_M
    metres[block == NODATA] = np.nan
    east_gradient, south_gradient = horn_gradients(metres)
    plane[step:-step, step:-step] = np.degrees(
        np.arctan(np.hypot(east_gradient, south_gradient))
    )
    # Horn weighs the centre by zero, so a void there would not propagate on
    # its own; scalar_slope counts it as part of the kernel, and so does this.
    plane[block == NODATA] = np.nan
    return plane


def disc_percentiles(stack: NDArray[np.float64]) -> NDArray[np.float64]:
    """Return the percentile of each row of a (outputs, disc cells) array.

    numpy's linear method, as ``terrain_msa.percentile``: one partition puts
    both order statistics in place, then ``lerp``'s expressions blend them.
    """
    low, gamma = POSITION
    high = min(low + 1, stack.shape[1] - 1)
    ordered = np.partition(stack, (low, high), axis=1)
    below, above = ordered[:, low], ordered[:, high]
    diff = above - below
    if gamma >= 0.5:
        result: NDArray[np.float64] = above - diff * (1 - gamma)
    else:
        result = below + diff * gamma
    return result


def classify_block(
    block: NDArray[np.int16],
    mask: NDArray[np.uint8],
    chunk_cells: int = CHUNK_CELLS,
) -> NDArray[np.uint8]:
    """Return the output bytes for one strip.

    ``block`` holds the heights under ``mask``'s output cells — two 5 m cells
    per output each way — with ``HALO_CELLS`` of heights on every side.
    ``mask`` is nonzero where the output cell is inside the outline.
    """
    out_rows, out_cols = mask.shape
    expected = (
        OUTPUT_STEP_CELLS * out_rows + 2 * HALO_CELLS,
        OUTPUT_STEP_CELLS * out_cols + 2 * HALO_CELLS,
    )
    if block.shape != expected:
        raise ValueError(
            f"block is {block.shape}; a {mask.shape} mask needs {expected}"
        )

    out = np.full(mask.shape, NO_DATA, dtype=np.uint8)
    rows, cols = np.nonzero(mask)
    if not rows.size:
        return out

    plane = slope_plane(block).ravel()
    width = block.shape[1]
    # Flat index of each output's north-west cell, and of each disc cell
    # relative to it: one fancy index then gathers a chunk's discs.
    corners = (HALO_CELLS + OUTPUT_STEP_CELLS * rows) * width + (
        HALO_CELLS + OUTPUT_STEP_CELLS * cols
    )
    offsets = np.array([row * width + col for row, col in DISC_OFFSETS])
    for start in range(0, rows.size, chunk_cells):
        stop = start + chunk_cells
        stack = plane[corners[start:stop, None] + offsets[None, :]]
        void = np.isnan(stack).any(axis=1)
        known = ~void
        if not known.any():
            continue
        degrees = disc_percentiles(stack[known])
        # encode() in numpy: half-degree steps, rounded half up.
        shifted = degrees * SCALE + 0.5
        codes = np.minimum(np.floor(shifted), MAX_CODE).astype(np.uint8)
        chunk_rows, chunk_cols = rows[start:stop][known], cols[start:stop][known]
        edge = np.abs(shifted - np.round(shifted)) < EDGE_TOLERANCE
        for index in np.flatnonzero(edge).tolist():
            codes[index] = scalar_output(
                block,
                HALO_CELLS + OUTPUT_STEP_CELLS * int(chunk_rows[index]),
                HALO_CELLS + OUTPUT_STEP_CELLS * int(chunk_cols[index]),
            )
        out[chunk_rows, chunk_cols] = codes
    return out


def scalar_output(block: NDArray[np.int16], row: int, col: int) -> int:
    """Return one output by the scalar reference, from its north-west cell.

    ``terrain_msa.disc_value``'s arithmetic on the block's heights rather than
    on fetched tiles: CPython's ``math`` for every slope, the stdlib
    percentile, ``encode``.
    """
    slopes: list[float] = []
    for disc_row, disc_col in DISC_OFFSETS:
        cell_row, cell_col = row + disc_row, col + disc_col
        kernel = [
            int(block[cell_row + kernel_row, cell_col + kernel_col])
            for kernel_row, kernel_col in KERNEL_OFFSETS
        ]
        slope = scalar_slope(kernel)
        if slope is None:
            return NO_DATA
        slopes.append(slope)
    return encode(percentile(slopes))


def read_block(
    grid: NDArray[np.int16], top: int, left: int, height: int, width: int
) -> NDArray[np.int16]:
    """Return a window of the grid, padded with nodata where it hangs off."""
    rows, cols = grid.shape
    block = np.full((height, width), NODATA, dtype=np.int16)
    src_top, src_left = max(top, 0), max(left, 0)
    src_bottom, src_right = min(top + height, rows), min(left + width, cols)
    if src_top < src_bottom and src_left < src_right:
        block[src_top - top : src_bottom - top, src_left - left : src_right - left] = (
            grid[src_top:src_bottom, src_left:src_right]
        )
    return block


def classify_window(
    grid: NDArray[np.int16],
    row0: int,
    col0: int,
    mask: NDArray[np.uint8],
    sink: BinaryIO,
    strip_rows: int = STRIP_ROWS,
) -> int:
    """Classify the window whose north-west 5 m cell is grid (row0, col0).

    ``mask`` is the window on the output grid. Writes the plane strip by strip
    to ``sink`` and returns how many outputs carry a slope.
    """
    if strip_rows < 1:
        raise ValueError(f"strip_rows must be at least 1, not {strip_rows}")
    out_rows, out_cols = mask.shape
    step = OUTPUT_STEP_CELLS
    classified = 0
    for start in range(0, out_rows, strip_rows):
        stop = min(start + strip_rows, out_rows)
        block = read_block(
            grid,
            row0 + step * start - HALO_CELLS,
            col0 - HALO_CELLS,
            step * (stop - start) + 2 * HALO_CELLS,
            step * out_cols + 2 * HALO_CELLS,
        )
        codes = classify_block(block, mask[start:stop])
        sink.write(codes.tobytes())
        classified += int(np.count_nonzero(codes != NO_DATA))
        log(f"    row {stop}/{out_rows}", end="\r")
    print(file=sys.stderr)
    return classified


def vrt(west: int, north: int, cols: int, rows: int) -> str:
    """Return a VRT georeferencing the plane on the 10 m output grid.

    No nodata value is declared: 255 is a code like any other, and a declared
    one would let the warp treat it as a hole to fill.
    """
    return (
        f'<VRTDataset rasterXSize="{cols}" rasterYSize="{rows}">\n'
        f"  <SRS>{GRID_CRS}</SRS>\n"
        f"  <GeoTransform>{west}, {OUTPUT_SPACING_M}, 0, {north}, 0, "
        f"-{OUTPUT_SPACING_M}</GeoTransform>\n"
        f'  <VRTRasterBand dataType="Byte" band="1" subClass="VRTRawRasterBand">\n'
        f"    <ColorInterp>Gray</ColorInterp>\n"
        f'    <SourceFilename relativetoVRT="1">{PLANE}</SourceFilename>\n'
        f"    <ImageOffset>0</ImageOffset>\n"
        f"    <PixelOffset>1</PixelOffset>\n"
        f"    <LineOffset>{cols}</LineOffset>\n"
        f"  </VRTRasterBand>\n"
        f"</VRTDataset>\n"
    )


def read_mask(path: Path, cols: int, rows: int) -> NDArray[np.uint8]:
    """Read the rasterised outline: one byte per output cell, nonzero inside."""
    expected = cols * rows
    actual = path.stat().st_size
    if actual != expected:
        raise ValueError(
            f"{path} is {actual} bytes; a {cols}x{rows} Byte mask is {expected}"
        )
    mask: NDArray[np.uint8] = np.fromfile(path, dtype=np.uint8).reshape(rows, cols)
    return mask


def benchmark(out_cols: int = 4000, out_rows: int = 16) -> float:
    """Return the seconds one synthetic strip takes per million outputs.

    Rolling ground with every cell inside the mask: the worst case per output,
    since no disc is skipped as void.
    """
    rows = OUTPUT_STEP_CELLS * out_rows + 2 * HALO_CELLS
    cols = OUTPUT_STEP_CELLS * out_cols + 2 * HALO_CELLS
    grid_rows, grid_cols = np.mgrid[0:rows, 0:cols].astype(np.float64)
    metres = 2000 + 60 * np.sin(grid_rows / 11) * np.cos(grid_cols / 13)
    block = np.round(metres / HEIGHT_SCALE_M).astype(np.int16)
    mask = np.ones((out_rows, out_cols), dtype=np.uint8)
    began = time.perf_counter()
    classify_block(block, mask)
    return (time.perf_counter() - began) / (out_rows * out_cols) * 1e6


def main(argv: list[str] | None = None) -> int:
    """CLI entry point — compute the MSA plane over the outline's window."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raster", help="flat Int16 grid to read")
    parser.add_argument("--west", type=int, help="raster west edge (m)")
    parser.add_argument("--north", type=int, help="raster north edge (m)")
    parser.add_argument("--cols", type=int)
    parser.add_argument("--rows", type=int)
    parser.add_argument(
        "--window",
        type=int,
        nargs=4,
        metavar=("W", "S", "E", "N"),
        help="EPSG:3035 window to classify, from terrain_msa.py window",
    )
    parser.add_argument("--mask", help="rasterised outline on the output grid")
    parser.add_argument("--out", help="directory for the plane and VRT")
    parser.add_argument("--strip-rows", type=int, default=STRIP_ROWS)
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="time a synthetic strip and estimate a run; reads nothing",
    )
    args = parser.parse_args(argv)

    if args.benchmark:
        per_million = benchmark()
        log(f"==> {per_million:.2f} s per million outputs on this machine")
        if args.window:
            west, south, east, north = args.window
            outputs = (east - west) * (north - south) // OUTPUT_SPACING_M**2
            log(
                f"    {outputs:,} outputs in the window: at most "
                f"{outputs / 1e6 * per_million / 60:.0f} min if all were inside"
            )
        return 0

    required = ["raster", "west", "north", "cols", "rows", "window", "mask", "out"]
    missing = [name for name in required if getattr(args, name) is None]
    if missing:
        parser.error(f"missing --{', --'.join(missing)}")

    west, south, east, north = args.window
    if any(edge % OUTPUT_SPACING_M for edge in args.window) or not (
        west < east and south < north
    ):
        parser.error(
            f"window {args.window} is not a box on the {OUTPUT_SPACING_M} m output "
            "grid — pass what terrain_msa.py window prints"
        )
    if (args.west - west) % CELL_SIZE_M or (args.north - north) % CELL_SIZE_M:
        parser.error("the raster and the window are not on the same 5 m cells")

    grid = read_grid(Path(args.raster), args.cols, args.rows)
    out_cols = (east - west) // OUTPUT_SPACING_M
    out_rows = (north - south) // OUTPUT_SPACING_M
    mask = read_mask(Path(args.mask), out_cols, out_rows)
    row0 = (args.north - north) // CELL_SIZE_M
    col0 = (west - args.west) // CELL_SIZE_M
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    log(
        f"==> {out_cols}x{out_rows} outputs ({int(np.count_nonzero(mask)):,} inside "
        f"the outline), each the {DISC_CELLS}-cell disc's percentile, into {out}"
    )
    path = out / PLANE
    # A finished run's VRT is dropped first, so a rerun that fails does not
    # leave it vouching for the new, failed plane.
    (out / VRT).unlink(missing_ok=True)
    # Under a temporary name until whole, so an interrupted run never leaves a
    # plane that looks finished to the resumable build.
    partial = path.with_suffix(".raw.part")
    with partial.open("wb") as sink:
        classified = classify_window(grid, row0, col0, mask, sink, args.strip_rows)
    partial.replace(path)

    if not classified:
        log("error: no output received a slope — is the grid or the mask empty?")
        return 1
    # Written last: the resumable build takes the VRT to mean a finished plane,
    # so a run that classified nothing must not leave one.
    (out / VRT).write_text(vrt(west, north, out_cols, out_rows), encoding="utf-8")
    log(f"==> {classified:,} outputs carry a slope")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
