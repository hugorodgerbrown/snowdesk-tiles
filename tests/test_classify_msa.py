"""Tests for computing the terrain-MSA plane (SNOW-1722).

Synthetic grids with a known answer: a plateau, a uniform plane, a bench cut
into a steep face, flat ground at a face's foot, a lone spike, a hole and a
border. Then the property that ties the plane to the live check: at every cell
tested, it equals the scalar ``terrain_msa.disc_value`` computed through the
published-tile addressing, which is what ``verify.sh`` runs against R2.
"""

from __future__ import annotations

import io
import math
import struct
import sys
from pathlib import Path

import numpy as np
import pytest
from numpy.typing import NDArray

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import classify_msa  # noqa: E402
from classify_msa import (  # noqa: E402
    benchmark,
    classify_block,
    classify_window,
    disc_percentiles,
    main,
    read_block,
    read_mask,
    slope_plane,
    vrt,
)
from terrain_class import KERNEL_OFFSETS, WINDOW_SPACING_M, horn  # noqa: E402
from terrain_grid import (  # noqa: E402
    NODATA,
    SKIRT_CELLS,
    STORED_CELLS,
    TILE_CELLS,
    TILE_SIZE_M,
)
from terrain_msa import (  # noqa: E402
    DISC_CELLS,
    HALO_CELLS,
    NO_DATA,
    PERCENTILE,
    disc_value,
)

#: Grid cells a side of most synthetic grids: 160 cells is 800 m, 80 outputs.
SIZE = 160


def stored(metres: NDArray[np.float64]) -> NDArray[np.int16]:
    """Quantise heights to the stored quarter-metre scale."""
    return np.round(metres / 0.25).astype(np.int16)


def columns(size: int = SIZE) -> NDArray[np.float64]:
    """Return each cell's distance east of the grid's west edge, in metres."""
    return np.tile(np.arange(size, dtype=np.float64) * 5.0, (size, 1))


def run(
    grid: NDArray[np.int16],
    mask: NDArray[np.uint8] | None = None,
    strip_rows: int = 16,
) -> NDArray[np.uint8]:
    """Classify a whole grid as the window and return the output plane."""
    out_shape = (grid.shape[0] // 2, grid.shape[1] // 2)
    if mask is None:
        mask = np.ones(out_shape, dtype=np.uint8)
    sink = io.BytesIO()
    classify_window(grid, 0, 0, mask, sink, strip_rows)
    return np.frombuffer(sink.getvalue(), dtype=np.uint8).reshape(out_shape)


def local_slope(grid: NDArray[np.int16], out_row: int, out_col: int) -> float:
    """Return the slope under an output: its north-west cell's own kernel."""
    row, col = 2 * out_row, 2 * out_col
    kernel = [float(grid[row + r, col + c]) * 0.25 for r, c in KERNEL_OFFSETS]
    return horn(kernel, WINDOW_SPACING_M)[0]


def degrees(code: int) -> float:
    """Decode a byte to degrees, insisting it is data."""
    assert code != NO_DATA
    return code / 2


# --- Known ground -------------------------------------------------------------


def test_a_flat_plateau_is_zero_not_nodata() -> None:
    codes = run(stored(np.full((SIZE, SIZE), 1800.0)))

    middle = codes[20:60, 20:60]
    assert (middle == 0).all()


def test_a_uniform_40_degree_plane_is_40() -> None:
    metres = 3000.0 - columns() * math.tan(math.radians(40))

    codes = run(stored(metres))

    # Quarter-metre heights put a 40-degree plane a hair either side of 40.
    for code in np.unique(codes[20:60, 20:60]).tolist():
        assert degrees(code) == pytest.approx(40.0, abs=0.5)


def test_the_edge_of_the_grid_is_nodata() -> None:
    # A disc reaching past the grid has a hole in it, and a hole voids it.
    codes = run(stored(np.full((SIZE, SIZE), 1800.0)))

    assert (codes[0:5, :] == NO_DATA).all()
    assert (codes[:, -5:] == NO_DATA).all()
    assert codes[5, 40] == 0


def face_with_a_bench(bench_from: float, bench_to: float) -> NDArray[np.int16]:
    """Return a 45-degree face falling east, cut by a flat bench."""
    east = columns()
    # Height lost on the way down: 1 m per metre, except on the bench.
    on_face = np.clip(east, None, bench_from) + np.clip(east - bench_to, 0, None)
    return stored(3000.0 - on_face)


def test_a_bench_inside_a_steep_face_reads_the_face() -> None:
    # A 30 m bench: wide enough that its middle's own kernel is all bench, so
    # the slope under the point is 0, and narrow enough that most of a 40 m
    # disc is face.
    grid = face_with_a_bench(400.0, 430.0)
    out_col = 41  # 410-420 m east: the bench's middle

    codes = run(grid)

    assert local_slope(grid, 40, out_col) == 0.0
    assert degrees(int(codes[40, out_col])) == pytest.approx(45.0, abs=0.5)


def test_flat_ground_at_the_foot_of_a_face_reads_above_its_slope() -> None:
    # Flat to the west of 500 m, a 45-degree face rising to the east of it.
    east = columns()
    grid = stored(1000.0 + np.clip(east - 500.0, 0, None))
    out_col = 48  # 480-490 m: 10-20 m short of the foot

    codes = run(grid)

    assert local_slope(grid, 40, out_col) == 0.0
    assert degrees(int(codes[40, out_col])) > 30.0
    # And beyond 40 m of the face, flat ground is flat again.
    assert codes[40, 40] == 0


def test_the_percentile_is_taken_not_the_maximum() -> None:
    # One spike in flat ground steepens the eight kernels that reach it: 8 of
    # 208 disc cells is under 15%, so the 85th percentile stays at 0.
    grid = stored(np.full((SIZE, SIZE), 1500.0))
    grid[81, 81] += 400  # 100 m up, a cell west and north of an output centre

    codes = run(grid)
    plane = slope_plane(grid)

    assert np.nanmax(plane[60:100, 60:100]) > 60
    assert codes[40, 40] == 0


def test_the_scalar_fallback_gives_the_same_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every output handed to the scalar reference: the plane must not change.
    grid = rolling_grid(80)
    expected = run(grid)
    monkeypatch.setattr(classify_msa, "EDGE_TOLERANCE", 1.0)

    assert np.array_equal(run(grid), expected)


def test_disc_percentiles_are_numpys() -> None:
    generator = np.random.default_rng(1722)
    stack = generator.uniform(0, 60, size=(500, DISC_CELLS))

    got = disc_percentiles(stack)

    assert np.array_equal(got, np.percentile(stack, PERCENTILE, axis=1))


# --- Holes, borders and strips ------------------------------------------------


def test_one_nodata_cell_in_the_disc_voids_it() -> None:
    metres = 3000.0 - columns() * math.tan(math.radians(30))
    grid = stored(metres)
    grid[80, 100] = NODATA  # 35 m from output (40, 46)'s centre, 45 m from (40, 44)

    codes = run(grid)

    assert codes[40, 46] == NO_DATA
    assert codes[40, 50] == NO_DATA  # the hole's own output
    assert degrees(int(codes[40, 44])) == pytest.approx(30.0, abs=0.5)


def test_the_slope_is_terrain_class_horn() -> None:
    generator = np.random.default_rng(987)
    rows, cols = np.mgrid[0:SIZE, 0:SIZE].astype(np.float64)
    grid = stored(1500 + 80 * np.sin(rows / 9) * np.cos(cols / 7) + rows * 1.5)
    plane = slope_plane(grid)

    for row, col in generator.integers(2, SIZE - 2, size=(300, 2)).tolist():
        kernel = [float(grid[row + r, col + c]) * 0.25 for r, c in KERNEL_OFFSETS]
        # To the last bit or so: numpy's arctan and CPython's may differ there,
        # which classify_block's edge fallback covers.
        assert plane[row, col] == pytest.approx(
            horn(kernel, WINDOW_SPACING_M)[0], rel=1e-14, abs=1e-12
        )
    assert np.isnan(plane[0:2, :]).all()
    assert np.isnan(plane[:, -2:]).all()


def test_a_hole_voids_only_the_kernels_that_reach_it() -> None:
    grid = stored(np.full((20, 20), 1000.0))
    grid[10, 10] = NODATA
    plane = slope_plane(grid)

    assert np.isnan(plane[8, 10]) and np.isnan(plane[12, 12])
    # The kernel is nine cells two apart: one cell off, it misses the hole.
    assert plane[9, 10] == 0.0 and plane[11, 10] == 0.0


def test_a_nodata_centre_on_flat_ground_is_nan() -> None:
    # Horn weighs the centre by zero, so only the explicit check voids it, as
    # scalar_slope does.
    grid = stored(np.full((20, 20), 1000.0))
    grid[10, 10] = NODATA
    plane = slope_plane(grid)

    assert np.isnan(plane[10, 10])
    assert plane[9, 10] == 0.0


def rolling_grid(size: int = SIZE) -> NDArray[np.int16]:
    """Return varied ground: rolling hills, a cliff band and a hole."""
    rows, cols = np.mgrid[0:size, 0:size].astype(np.float64)
    metres = 2000 + 70 * np.sin(rows / 8) * np.cos(cols / 11) + 2.0 * rows
    metres += np.where(cols > 90, 60.0, 0.0)  # a 60 m step: a cliff band
    grid = stored(metres)
    grid[120:123, 40:44] = NODATA
    return grid


@pytest.mark.parametrize("strip_rows", [1, 3, 7, 80, 500])
def test_strips_join_without_a_seam(strip_rows: int) -> None:
    grid = rolling_grid()

    assert np.array_equal(run(grid, strip_rows=strip_rows), run(grid, strip_rows=80))


@pytest.mark.parametrize("chunk_cells", [1, 37, 10_000])
def test_chunks_do_not_change_the_answer(chunk_cells: int) -> None:
    grid = rolling_grid(60)
    mask = np.ones((20, 20), dtype=np.uint8)
    block = grid[0 : 40 + 2 * HALO_CELLS, 0 : 40 + 2 * HALO_CELLS]

    assert np.array_equal(
        classify_block(block, mask, chunk_cells), classify_block(block, mask)
    )


def test_a_cell_outside_the_mask_is_nodata() -> None:
    grid = stored(np.full((SIZE, SIZE), 1800.0))
    mask = np.ones((SIZE // 2, SIZE // 2), dtype=np.uint8)
    mask[:, :40] = 0

    codes = run(grid, mask)

    assert (codes[10:70, 10:40] == NO_DATA).all()
    assert (codes[10:70, 40:70] == 0).all()


def test_inside_the_mask_the_disc_reads_the_ground_beyond_it() -> None:
    # The foreign side is a 45-degree face falling west to the border; the
    # Swiss side is flat. The first Swiss output's disc reaches over the line.
    east = columns()
    grid = stored(1000.0 + np.clip(400.0 - east, 0, None))
    mask = np.ones((SIZE // 2, SIZE // 2), dtype=np.uint8)
    mask[:, :41] = 0  # the border at 410 m, 10 m into the flat

    codes = run(grid, mask)

    assert codes[40, 40] == NO_DATA
    assert local_slope(grid, 40, 41) == 0.0
    assert degrees(int(codes[40, 41])) > 30.0


def test_an_empty_mask_classifies_nothing() -> None:
    grid = stored(np.full((40, 40), 1800.0))

    assert (run(grid, np.zeros((20, 20), dtype=np.uint8)) == NO_DATA).all()


def test_a_block_of_the_wrong_shape_is_refused() -> None:
    with pytest.raises(ValueError, match="mask needs"):
        classify_block(np.zeros((10, 10), dtype=np.int16), np.ones((2, 2), np.uint8))


def test_a_strip_needs_a_row() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        classify_window(
            np.zeros((4, 4), np.int16), 0, 0, np.ones((2, 2), np.uint8), io.BytesIO(), 0
        )


def test_read_block_pads_with_nodata() -> None:
    grid = np.arange(16, dtype=np.int16).reshape(4, 4)

    block = read_block(grid, -1, 2, 3, 4)

    assert (block[0] == NODATA).all()
    assert block[1].tolist() == [2, 3, NODATA, NODATA]
    assert (read_block(grid, 10, 10, 2, 2) == NODATA).all()


def test_slope_plane_of_a_sliver_is_all_nan() -> None:
    assert np.isnan(slope_plane(np.zeros((4, 30), np.int16))).all()


# --- Equal to the scalar reference verify.sh uses -----------------------------


def tile_fetcher(grid: NDArray[np.int16], tile_x: int, tile_y: int) -> object:
    """Return a fetcher serving a grid as published tiles.

    The grid's north-west cell is the north-west data cell of tile
    (tile_x, tile_y); every other tile is cut from it with its skirt, as
    cut_terrain_tiles.py cuts them, and padded with nodata off the grid.
    """

    def fetch(x: int, y: int) -> bytes | None:
        top = (tile_y - y) * TILE_CELLS - SKIRT_CELLS
        left = (x - tile_x) * TILE_CELLS - SKIRT_CELLS
        body = read_block(grid, top, left, STORED_CELLS, STORED_CELLS)
        return body.astype("<i2").tobytes()

    return fetch


def test_the_plane_equals_the_scalar_disc_at_sampled_outputs() -> None:
    grid = rolling_grid()
    tile_x, tile_y = 3239, 1990
    west, north = tile_x * TILE_SIZE_M, (tile_y + 1) * TILE_SIZE_M
    fetch = tile_fetcher(grid, tile_x, tile_y)
    codes = run(grid)
    generator = np.random.default_rng(1722)
    samples = generator.integers(0, SIZE // 2, size=(60, 2)).tolist()
    samples += [[40, 44], [40, 45], [60, 21], [0, 0], [79, 79]]

    for out_row, out_col in samples:
        easting = west + 10 * out_col + 3.0
        northing = north - 10 * out_row - 7.0
        want = disc_value(easting, northing, fetch)  # type: ignore[arg-type]
        assert codes[out_row, out_col] == want, (out_row, out_col)
    # The samples cover both answers.
    got = {int(codes[r, c]) for r, c in samples}
    assert NO_DATA in got and len(got) > 5


def test_the_tile_fetcher_matches_the_grid() -> None:
    grid = rolling_grid(40)
    body = tile_fetcher(grid, 10, 10)(10, 10)  # type: ignore[operator]

    assert isinstance(body, bytes)
    (first,) = struct.unpack_from("<h", body, (SKIRT_CELLS * STORED_CELLS + 1) * 2)
    assert first == grid[0, 0]


# --- Files ----------------------------------------------------------------------


def write_inputs(
    tmp_path: Path, grid: NDArray[np.int16], mask: NDArray[np.uint8]
) -> list[str]:
    """Write grid.raw and mask.raw; return main's arguments for them."""
    raster = tmp_path / "grid.raw"
    raster.write_bytes(grid.astype("<i2").tobytes())
    (tmp_path / "mask.raw").write_bytes(mask.tobytes())
    rows, cols = grid.shape
    # The grid sits at the origin of tile (0, 1); the window is all of it but a
    # 50 m (5-output) margin.
    north = 2 * TILE_SIZE_M
    south, east = north - 5 * rows + 50, 5 * cols - 50
    return [
        "--raster", str(raster),
        "--west", "0", "--north", str(north),
        "--cols", str(cols), "--rows", str(rows),
        "--window", "50", str(south), str(east), str(north - 50),
        "--mask", str(tmp_path / "mask.raw"),
        "--out", str(tmp_path / "msa"),
    ]  # fmt: skip


def test_main_writes_the_plane_and_a_vrt(tmp_path: Path) -> None:
    grid = rolling_grid()
    mask = np.ones((70, 70), dtype=np.uint8)
    mask[:, :10] = 0

    assert main(write_inputs(tmp_path, grid, mask)) == 0

    plane = np.fromfile(tmp_path / "msa" / "msa.raw", dtype=np.uint8).reshape(70, 70)
    whole = run(grid)
    assert np.array_equal(plane[:, 10:], whole[5:75, 15:75])
    assert (plane[:, :10] == NO_DATA).all()
    assert not list((tmp_path / "msa").glob("*.part"))
    doc = (tmp_path / "msa" / "msa.vrt").read_text()
    assert "<GeoTransform>50, 10, 0, 2510, 0, -10</GeoTransform>" in doc


def test_main_fails_on_an_empty_mask(tmp_path: Path) -> None:
    args = write_inputs(tmp_path, rolling_grid(), np.zeros((70, 70), np.uint8))
    # A VRT from an earlier, finished run.
    (tmp_path / "msa").mkdir()
    (tmp_path / "msa" / "msa.vrt").write_text("<VRTDataset/>")

    assert main(args) == 1
    # The build takes a VRT to mean a finished plane, so a failed run leaves none.
    assert not (tmp_path / "msa" / "msa.vrt").exists()


def test_main_checks_the_mask_size(tmp_path: Path) -> None:
    args = write_inputs(tmp_path, rolling_grid(), np.zeros((7, 7), np.uint8))

    with pytest.raises(ValueError, match="49 bytes"):
        main(args)


@pytest.mark.parametrize(
    "window", [["55", "0", "100", "100"], ["100", "0", "50", "100"]]
)
def test_main_refuses_a_window_off_the_output_grid(
    tmp_path: Path, window: list[str]
) -> None:
    args = write_inputs(tmp_path, rolling_grid(), np.zeros((70, 70), np.uint8))
    at = args.index("--window") + 1
    args[at : at + 4] = window

    with pytest.raises(SystemExit):
        main(args)


def test_main_wants_its_inputs() -> None:
    with pytest.raises(SystemExit):
        main(["--out", "x"])


def test_read_mask_shapes_the_bytes(tmp_path: Path) -> None:
    (tmp_path / "m.raw").write_bytes(bytes([0, 1, 1, 0, 1, 1]))

    assert read_mask(tmp_path / "m.raw", 3, 2).tolist() == [[0, 1, 1], [0, 1, 1]]


def test_vrt_georeferences_one_grey_band() -> None:
    doc = vrt(4008270, 2744920, 35047, 22162)

    assert "<GeoTransform>4008270, 10, 0, 2744920, 0, -10</GeoTransform>" in doc
    assert doc.count("VRTRawRasterBand") == 1
    assert "<LineOffset>35047</LineOffset>" in doc
    assert "NoDataValue" not in doc


def test_the_benchmark_runs(capsys: pytest.CaptureFixture[str]) -> None:
    assert benchmark(out_cols=50, out_rows=2) > 0
    assert main(["--benchmark", "--window", "0", "0", "1000", "1000"]) == 0
