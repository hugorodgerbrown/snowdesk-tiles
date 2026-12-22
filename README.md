# snowdesk-tiles

Self-hosted OpenFreeMap basemap for Snowdesk, served at
`https://tiles.snowdesk-data.info/`. Removes the OpenFreeMap volunteer-tier
dependency ([SNOW-485](https://linear.app/hugorodgerbrown/issue/SNOW-485)).

The basemap is a set of static objects in a Cloudflare R2 bucket, fronted by a
small Worker that also serves vector tiles as XYZ out of the `.pmtiles` archive.
This repo is the build pipeline that produces those objects, the Worker, and the
runbook.

The same origin also serves a **terrain elevation grid** — Int16 heights on a
5 m grid, sampled per point by Django rather than rendered by MapLibre
([SNOW-908](https://linear.app/hugorodgerbrown/issue/SNOW-908)). It is a
separate, one-off pipeline with its own section at the bottom, and so is the
**terrain-class tileset** derived from it — height, slope step and aspect
octant per pixel, as PNG map tiles the browser reads
([SNOW-987](https://linear.app/hugorodgerbrown/issue/SNOW-987)) — and the
**terrain-MSA tileset**, the 85th-percentile slope within 40 m of each Swiss
point ([SNOW-1722](https://linear.app/hugorodgerbrown/issue/SNOW-1722)).

The domain words used here (slope step, slope class, supported area…) are
defined once, for both repos, in the pipeline's
[`docs/ontology.yaml`](https://github.com/hugorodgerbrown/snowdesk-data-pipeline/blob/main/docs/ontology.yaml).
A **slope step** is a 5° bucket of slope angle (0..17); the code and
`tiles.json` still call it `band` until SNOW-1599 lands. In the
pipeline a *slope band* is something else: a run of track segments.

The Django side (the `OPENFREEMAP_STYLE_URL` env var and the CSP `connect-src`
entry) lives in `snowdesk-data-pipeline` under SNOW-242.

## Layout

| Path | Purpose |
|------|---------|
| `scripts/config.sh` | Every tunable, as an env var with a default. Sourced by the rest. |
| `scripts/log.sh`, `scripts/stamp.py` | `log`, `logf` and `stamp_lines` (shell) and `log` (Python): every progress line starts with the local date and time, e.g. `2026-11-20 12:44:31 ==> uploading to R2`. stdout lines the scripts parse stay unstamped. |
| `scripts/build-extract.sh` | planetiler → `dist/snowdesk.pmtiles`. Slow; needs ~100 GB disk. |
| `scripts/mirror_assets.py` | Mirrors sprites, glyphs and the Natural Earth raster from upstream. |
| `scripts/transcode_raster.py` | Writes a WebP twin beside each mirrored relief PNG. Needs Pillow. |
| `scripts/rewrite_style.py` | Repoints the Liberty style JSON at our origin and archive. |
| `scripts/build.sh` | Runs the three above to assemble `dist/`. |
| `scripts/upload.sh` | Publishes `dist/` to R2 with per-class Content-Type and Cache-Control. A sync R2 throttles is retried (adaptive CLI retries, then up to three passes) before `grid.json` or `tiles.json` goes up. |
| `scripts/setup-bucket.sh` | One-time bucket creation. |
| `scripts/vm-build.sh` | **The one way to build and publish a tileset**: runs a target's build on a throwaway VM and uploads it to R2. See [Run a build on a VM](#run-a-build-on-a-vm). `terrain` compares Swiss heights with the live grid before it uploads. |
| `scripts/terrain_grid.py` | The terrain grid's geometry and encoding. The contract with SNOW-917. |
| `scripts/fetch_swissalti3d.py` | Lists the swissALTI3D squares over a box, from swisstopo's STAC API. |
| `scripts/cut_terrain_tiles.py` | Cuts the warped raster into skirted Int16 tiles, and writes `grid.json`. |
| `scripts/terrarium.py` | Lists the z14 tiles of the supported area, decodes their Terrarium heights and mosaics them as an EPSG:3857 VRT. Needs numpy and Pillow. |
| `scripts/mapterhorn_sources.py` | Picks the national models Mapterhorn holds (never GLO-30), writes the clip polygons and the credits, widens the manifest, and writes `verify-gap.json`. `probe` lists what Mapterhorn publishes. |
| `scripts/datum_check.py` | Stops the terrain build if heights step by over 3 m where swissALTI3D meets the national models, near the crossings in `scripts/datum_points.json`. |
| `scripts/composite-terrain.sh` | Composites the warped Mapterhorn fill under the unchanged swissALTI3D warp. |
| `scripts/blend_seam.py` | Ramps the last 250 m of swissALTI3D into the Mapterhorn fill, so a survey-date step at its edge becomes a gentle slope. |
| `scripts/compare_grids.py` | Fails if a rebuilt grid moved the reference grid's heights beyond tolerance (over 1% by more than 2 m, heights lost, a mean shift); `sample` fetches the reference from the live grid. |
| `scripts/build-terrain.sh` | Runs the above plus GDAL → `dist/terrain/`: swissALTI3D, and the Alps beyond from the elevation copy. One-off; needs ~400 GB. |
| `scripts/terrain_class.py` | The terrain-class pixel contract and kernel (a copy of `sample_slope`'s). |
| `scripts/classify_terrain.py` | Classifies `grid.raw` into three EPSG:3035 class planes. The one numpy script. |
| `scripts/cut_terrain_class_tiles.py` | Cuts the warped class rasters into PNG tiles, and writes `tiles.json`. |
| `scripts/build-terrain-class.sh` | Runs the two above plus `gdalwarp` → `dist/terrain-class/`. After `build-terrain.sh`. |
| `scripts/terrain_msa.py` | The terrain-MSA contract: the 40 m disc, the 85th percentile, the grey encoding, and the scalar reference `verify.sh` uses. |
| `scripts/classify_msa.py` | Computes the MSA plane from `grid.raw` on a 10 m grid, 255 outside the border. numpy. |
| `scripts/cut_terrain_msa_tiles.py` | Cuts the warped MSA rasters into greyscale PNG tiles, and writes `tiles.json`. |
| `scripts/build-terrain-msa.sh` | Rasterises the border, runs the two above plus `gdalwarp` → `dist/terrain-msa/`. After `build-terrain.sh`. |
| `terrain/switzerland.geojson` | Switzerland's national border, from swisstopo's swissBOUNDARIES3D. What the MSA tiles are cut to. |
| `dem/supported-area.geojson` | Snowdesk's supported area, from the pipeline's `export_supported_area`. What the elevation copy is clipped to. |
| `scripts/dem_archives.py` | Picks the Mapterhorn archives the area touches, writes the copy's `manifest.json`, and turns a point into a tile. |
| `scripts/build-dem.sh` | `pmtiles extract --region` from Mapterhorn → `dist/dem/<version>/`. On a VM; ~80 GB free. |
| `scripts/build-osm-backup.sh` | Takes a dated offline snapshot of Geofabrik's Alps extract, plus the Snowdesk layers cut from it, on a local disk. Not published. |
| `scripts/osm_layers.py` | The layers the OSM backup keeps (osmium filter expressions), its MD5 check and its manifest. |
| `scripts/verify.sh` | Acceptance checks against the live origin. |
| `scripts/verify_points.json` | The summits, seam profiles and absent ground `verify.sh` checks the terrain grid against outside Switzerland. |
| `worker/` | Worker serving XYZ tiles, and the CORS allowlist (`ALLOWED_ORIGINS`). `npm test` runs its routing tests. |

## Why R2 and not an origin server

An earlier revision of this repo served the same assets from Caddy on a Render
web service with a persistent disk. R2 is better on every axis that matters
here: assets are on Cloudflare's edge rather than in one region, there is no
instance to keep alive, no disk to resize, no cold-start sync of a multi-GB
archive, and no single-instance/no-zero-downtime constraint that a Render disk
forces. It is also about 20× cheaper. The Caddy version is in git history at
`c0cfc9e` if it is ever needed.

### Why a separate domain

The tiles are served from `snowdesk-data.info`, not a subdomain of the site.
Two reasons:

1. **Cookies.** A cookie scoped to `.snowdesk.info` would be attached to every
   one of the hundreds of Range requests a single map session fires at the
   archive. A separate registrable domain makes that structurally impossible,
   whatever `SESSION_COOKIE_DOMAIN` is set to later.
2. **DNS blast radius.** R2 custom domains require the zone to be on Cloudflare
   nameservers — there is no CNAME-in from an external provider below the
   Business plan. Using `snowdesk-data.info` keeps production DNS for
   `snowdesk.info` where it is.

This costs nothing in integration: `tiles.snowdesk.info` would have been a
distinct origin from `snowdesk.info` under the same-origin policy anyway, so
the CORS policy and the CSP `connect-src` entry are identical either way.

### Prerequisite

**`snowdesk-data.info` must be added as a zone in the same Cloudflare account
as the bucket**, on Cloudflare nameservers (full setup). Do that before running
`setup-bucket.sh`. The `*.r2.dev` fallback subdomain is rate-limited and not
supported for production traffic.

## Serving model

The Worker (`worker/`) owns the hostname and answers everything:

- `/tiles/<version>/{z}/{x}/{y}.mvt` — vector tiles, read as byte windows out of
  the `.pmtiles` archive through an R2 binding. The archive is never fetched
  whole. The Worker ignores the version segment; it exists so a rebuilt archive
  gets fresh URLs (see below).
- `/terrain/<version>/{x}/{y}.s16` — elevation tiles, read straight out of the
  bucket. `v1` reads the unversioned keys it was published under
  (`terrain/{x}/{y}.s16`); every later version reads its own prefix
  (`terrain/v2/{x}/{y}.s16`), so a new build sits beside the live one until the
  app points at it (SNOW-1505). Absent tiles answer `204`, not
  `404`: most of the Alps has no source yet, so "nothing covers this ground" is
  an ordinary, cacheable answer rather than an error. `/terrain/<version>/grid.json`
  is the grid definition.
- `/terrain-class/<version>/{z}/{x}/{y}.png` — class tiles, the same way:
  `v1` and `v2` read the unversioned keys, later versions their own prefix;
  `image/png`, an absent tile or a zoom outside 12–14
  answering `204`. `/terrain-class/<version>/tiles.json` is the descriptor and
  the pixel contract.
- `/terrain-msa/<version>/{z}/{x}/{y}.png` — MSA tiles, the same way again,
  except that every version, `v1` included, reads its own prefix
  (`terrain-msa/v1/…`); ground with no Swiss value, or a zoom outside 12–14,
  answers `204`. All three bucket-backed tilesets are one table in
  `worker/src/tilesets.js`.
- `/dem/<version>/{z}/{x}/{y}.webp` — the 3-D map's elevation tiles, our copy
  of Mapterhorn's. Unlike the three above, **the version is real**: each copy
  is its own set of archives under `dem/<version>/`, so going back to the last
  one is an env change in the pipeline. z0–12 read `planet.pmtiles`, z13–15
  the archive of the tile's z6 ancestor. Outside the copy, or past z15, the
  answer is `204`. See [the elevation copy](#the-3-d-elevation-copy) below.
- Everything else — style, sprites, glyphs, the Natural Earth raster — passed
  through to the bucket, returning each object's stored `Content-Type` and
  `Cache-Control` (the values `upload.sh` set; R2 infers neither).

CORS is the Worker's too, from `ALLOWED_ORIGINS`. The bucket has no custom
domain and is reached only through the binding, so its own CORS policy would
never apply.

The style therefore carries an ordinary XYZ `tiles` array, not a `pmtiles://`
URL, and **the frontend needs no change** — `OPENFREEMAP_STYLE_URL` is the only
thing that moves.

That is the reason for the Worker. Client-side PMTiles was the original design,
but it needs `maplibregl.addProtocol` *and* it hands the frontend a source with
no tile URLs. Snowdesk's map cannot work with that: SNOW-521 resolves each
basemap's vector-tile URL template and SNOW-484's service worker pins basemap
URLs for offline use, and neither can express range reads into a single
multi-GB object.

It also fixes the caching problem. The archive is over Cloudflare's 512 MB
per-file limit and so is never edge-cached — every range read reaches R2.
Individual tiles are a few kB, cache normally, and are served from the edge on
repeat reads.

Both halves must sit on the same hostname. The Django CSP derives a single
`connect-src` origin from `OPENFREEMAP_STYLE_URL`, so tiles served from a
second hostname would need a Django change and reintroduce exactly the drift
that derivation exists to prevent.

## Run a build on a VM

**This is the one way to build and publish any of the big tilesets.** Every
target (the basemap, the elevation grid, the terrain-class tiles, the
terrain-MSA tiles and the 3-D elevation copy) runs the same way: on a throwaway
Hetzner server, with `vm-build.sh` and the target's name. The sections further
down explain what each target builds. They do not describe another way to run it.

| Target | Server type (Ubuntu 24.04) | Disk it asks for | Expect |
|---|---|---|---|
| `basemap` | CX43 (8 vCPU, 16 GB, 160 GB) | 100 GB | 1–2 h |
| `terrain` | CPX62 (16 vCPU, 32 GB, 640 GB) | 400 GB | ~10 h: ~7 h to build the grid, ~2.5 h to upload it |
| `terrain-class` | CPX62 | 525 GB | ~10 h: the grid (~7 h, not uploaded), then ~3 h |
| `terrain-msa` | CPX62 | 410 GB | ~8 h: the grid (~7 h, not uploaded), then ~1 h (estimate) |
| `dem <version>` | Any small plan plus a 100 GB Volume, run from the Volume | 80 GB | 1–2 h |

The timings come from the run of 19–22 November 2026 on a CPX62. `terrain-class`
and `terrain-msa` rebuild the elevation grid first, because a fresh server has
none. The grid is input only and is not uploaded again. Hetzner bills by the
hour, so a CPX62 for ten hours costs about €2.

### Before you start: on your laptop

1. **If the target is new to the Worker, deploy the Worker.** That means the
   first `terrain-msa` build, or any change under `worker/`:

   ```bash
   cd snowdesk-tiles && git pull
   (cd worker && npx wrangler deploy)
   ```

   Until the tiles are uploaded, the new route answers 204, which is harmless.

2. **Have the three R2 values ready.** Open the 1Password app and find the item
   **CloudFlare R2 - Snowdesk**. You will paste three of its fields:

   | Prompt on the VM | Field in 1Password |
   |---|---|
   | `Cloudflare account ID` | **Account ID**, in the *R2* section |
   | `R2 access key ID` | **Access Key ID**, in the *R2 API - Account Token* section |
   | `R2 secret access key` | **Secret Access Key**, in the *R2 API - Account Token* section |

   Copy them from the app. Nothing has to be installed on the laptop or on the
   server for this step.

### On the server

3. **Create the server.** console.hetzner.cloud → your project → Add Server.
   Choose an EU location (Falkenstein, Nuremberg or Helsinki), the image
   **Ubuntu 24.04**, the type from the table, and your SSH key. Leave the rest
   as default.

4. **Start the build inside tmux**, so it keeps running if your connection drops:

   ```bash
   ssh root@<server-ip>
   tmux
   git clone https://github.com/hugorodgerbrown/snowdesk-tiles.git
   ./snowdesk-tiles/scripts/vm-build.sh <target>      # e.g. terrain-msa, or dem 2026-11
   ```

5. **Paste the three values** at the three prompts, in the order of the table
   above. Nothing is echoed, and nothing reaches shell history. The script then
   installs what it needs, checks the disk, builds and uploads to R2. To detach,
   press `Ctrl-b` then `d`. To come back, run `tmux attach`.

   If it stops, its last lines say which stage failed and what to do. Run the
   same command again: it asks for the three values again and skips the stages
   that already finished. If it fails twice at the same stage, keep the error
   and the 20 lines above it.

6. **Note the summary at the end**: tile counts and bytes per tile. A later
   ticket may need them.

7. **Delete the server**: Hetzner console → Server → Delete. The R2 credentials
   are in its memory, and deleting the server is the cheapest way to rotate them.

### Afterwards: on your laptop

8. **Verify** against the live origin:

   ```bash
   cd snowdesk-tiles && git pull && ./scripts/verify.sh
   ```

## Step 1 — Build the vector tile archive

Run [`vm-build.sh basemap`](#run-a-build-on-a-vm) (or no target: `basemap` is
the default).

### Build it on a cloud VM, not your laptop

The build needs **~100 GB of free disk** — a ~28 GB `europe` source, planetiler's
working files, and the output. Renting a machine for two hours is cheaper than
clearing that much space locally, and the multi-GB intermediates never touch your
disk.

Not on Cloudflare, despite everything else living there. Containers cap at 20 GB
disk and 12 GiB memory, Workers at 128 MB with a CPU-time limit, and there is no
VM product. Cloudflare holds the storage and does the serving; the build happens
elsewhere and uploads in. OpenFreeMap publishes only `planet` and `monaco`, so
there is no smaller prebuilt file to convert as a way round it — and their planet
is 101 GB of MBTiles, needing the same class of machine to convert anyway.

**What the machine needs:** ~160 GB disk, 16 GB RAM, 8 vCPU. Disk is the binding
constraint — the source, planetiler's working files and the output have to
coexist.

**Recommended: a Hetzner Cloud shared-vCPU server with at least that** — at
the time of writing the **CX43** (8 vCPU, 16 GB RAM, 160 GB), or the AMD
**CPX** plan of the same size where the CX line cannot be ordered. Hetzner
renames and retires plans (the CX42 this section first named is no longer
sold), so pick by the specs rather than the name. Falkenstein or Nuremberg,
because Geofabrik is hosted in Germany and the 28 GB source then downloads at
line speed. A plan twice that size is worth it if you want the build finished
sooner.

The table in [Run a build on a VM](#run-a-build-on-a-vm) gives the server
type for every target.

Note the **hourly** rate. Hetzner advertises monthly prices (about €16 for the
8 vCPU plan in 2026) but bills by the hour, so a two-hour build costs a few
cents, not a month. Destroy the server when it finishes and that is all you
pay.

Other providers work; they cost several times more for the same disk. Anything
with 160 GB and 16 GB RAM will do.

Follow [Run a build on a VM](#run-a-build-on-a-vm) with the target `basemap`.
On a CX43 the basemap takes one to two hours.

Only the archive is built and uploaded. The style, sprites, glyphs and raster are
already published and unaffected — the style names the tile URL template rather
than the archive, and the Worker resolves the archive through `PMTILES_KEY`. So
this replaces one object and changes nothing else.

### The bounding box matches the live map

`PLANETILER_BOUNDS` defaults to `1.0,42.0,18.0,50.5` — the extent the map is
actually used at, roughly Paris to Zagreb and Luxembourg to central Italy. It
covers all of Switzerland and Austria, northern Italy, the French Alps, southern
Germany and Slovenia.

The region reference data also lists Pyrenees (FR-64…FR-74) and Corsica
(FR-40/41) regions, which are **not** served on the map and are deliberately
outside this box. If that ever changes, the box has to change with it — neither
is anywhere near it.

### Use bounds, never a Geofabrik area alone

A Geofabrik area is clipped to a **polygon**. Tiles outside it are still
generated and served — they are simply empty — so every HTTP check passes while
the map renders blank. Under `--area=alps`, Basel returned a 0-byte tile and the
Jura was effectively absent, alongside the whole Pyrenees and Corsica.
`--bounds` keeps a true rectangle, which has no such holes.

The Liberty style expects the **OpenMapTiles** schema, which planetiler emits;
the ready-made extracts at `protomaps.com/extracts` are Protomaps-schema and
will not render with Liberty.

### Bump TILE_VERSION on every rebuild

Tiles are served `immutable` for a year and cached by URL — at the edge and in
the browser. Replacing the archive under a fixed path therefore changes nothing
a client can see: the old tiles keep being served until they expire, and
`verify.sh` reports the old coverage, which reads as a failed build.

`TILE_VERSION` in `config.sh` is the path segment that fixes this. Bump it, run
`build.sh`, upload — the new archive gets new URLs and takes effect at once, with
no cache purge.

The Worker ignores the segment and always reads `PMTILES_KEY`, so a bump needs
no Worker deploy, and requests still arriving for the previous version return
current data — which matters while the old style is inside its one-hour TTL.

## Step 2 — Mirror the remaining assets and rewrite the style

```bash
./scripts/build.sh
```

This mirrors four things from upstream into `dist/`, keyed on the URL path so
that the only thing the style rewrite has to change is the hostname:

- **Sprites** — `ofm.json` / `ofm.png` and their `@2x` variants.
- **Glyphs** — the Noto Sans PBF ranges for each fontstack the style uses.
  Ranges upstream does not publish 404 and are skipped; that is expected.
- **Natural Earth raster** — Liberty layers a shaded-relief raster under the
  vector data at low zoom (`ne2_shaded`, maxzoom 6). That is 5,461 tiles and
  ~310 MB, and it is the slow part of the mirror by request count. Skip it with
  `python scripts/mirror_assets.py --skip-raster` while iterating, but ship it:
  without it the basemap 404s when zoomed out.
  `transcode_raster.py` then writes a lossy WebP (quality 80) beside every
  PNG, and the style names the WebP. Upstream's tiles are 512 px RGB PNGs of
  190-325 KB each over the Alps, and the Snowdesk map's first view loads
  three: about 700 KB, 40% of the mobile page. As WebP they are 20-25 KB each.
  The PNGs are still uploaded, because the style has a one-hour TTL and
  offline areas pinned before the switch hold PNG URLs.
  `rewrite_style.py --raster-ext png` reverts the style to them.
- **The style itself**, rewritten by `rewrite_style.py` to point every sprite,
  glyph, raster and vector URL at `TILES_ORIGIN`, with the vector source given
  an XYZ `tiles` array pointing at `$TILES_ORIGIN/$TILE_PATH` and the archive's
  zoom range (`TILE_MIN_ZOOM` / `TILE_MAX_ZOOM`). The script exits non-zero if
  any upstream reference survives.

  The zoom range has to be stated because the rewrite drops the upstream `url`,
  and that TileJSON is where it used to come from. A vector source with no
  `maxzoom` defaults to 22 in MapLibre, so the client requests z15+ tiles the
  archive does not hold — the Worker answers 204 — instead of overzooming z14,
  and every basemap layer disappears above z14. It also breaks Snowdesk's
  offline area downloads, which pin z10-14 and rely on overzoom below that.
  Keep the two values in step with the archive; `verify.sh` checks the published
  style against the Worker's TileJSON, which reads the PMTiles header.

  The **attribution** is stated for the same reason and was lost the same way:
  it lived in that dropped TileJSON too. Snowdesk's map legend builds its "Map
  data" section by reading `attribution` off each runtime source, so a style
  carrying none on any source renders the section as a bare heading — with the
  OpenStreetMap and OpenMapTiles credits we are obliged to show missing
  entirely ([SNOW-640](https://linear.app/hugorodgerbrown/issue/SNOW-640)). The
  rewrite writes the same string the Worker publishes in its TileJSON, and
  `verify.sh` compares the two live so a style that was not rebuilt shows up.
  The Natural Earth raster source gets its own credit. Upstream's OpenFreeMap
  credit is deliberately dropped: they no longer serve any of this data.

Resulting tree, which is also the object layout of the bucket:

```
dist/
├── styles/liberty
├── sprites/ofm_f384/ofm{,@2x}.{json,png}
├── fonts/{fontstack}/{range}.pbf
├── natural_earth/ne2sr/{z}/{x}/{y}.{png,webp}
└── snowdesk.pmtiles
```

## Step 3 — Provision the bucket (once)

```bash
./scripts/setup-bucket.sh
```

Creates the bucket and prints the one remaining manual step — adding a Cache
Rule — because Cloudflare does not cache JSON or unknown extensions by default.

It no longer sets a bucket CORS policy. A bucket CORS policy applies only to
requests made directly to the bucket over HTTP, and nothing does that: the
Worker owns the hostname and reads objects through its R2 binding. The allowlist
lives in `ALLOWED_ORIGINS` in `worker/wrangler.toml`, and only there — the
staging origin went missing because it was duplicated across two files and only
one of them was live.

Needs `CLOUDFLARE_API_TOKEN`, not `wrangler login`: wrangler's OAuth flow
requires a TTY and refuses to run without one, so anything depending on it
breaks outside an interactive shell. It also needs `CLOUDFLARE_ACCOUNT_ID` —
without one wrangler resolves the account through `/memberships`, a
user-scoped endpoint an account-scoped R2 token cannot read. `CLOUDFLARE_ZONE_ID` is optional — leave
it unset while the nameserver transfer is pending and the script will create
the bucket and CORS policy, then tell you how to attach the domain later.

Attaching the custom domain needs zone edit permission on the token. If yours
is R2-only, the bucket and CORS steps still succeed and the domain can be
attached from the R2 dashboard instead.

## Step 3b — Deploy the tile Worker

```bash
cd worker && npm install && npx wrangler deploy
```

**Remove the R2 custom domain first** (R2 → `snowdesk-tiles` → Settings →
Custom Domains). Otherwise it keeps answering and the Worker is never invoked —
see below. Deploying recreates the DNS record pointing at the Worker.

Needs a token with Workers edit permission; the R2 object token used for uploads
is not enough. `PMTILES_KEY` in `worker/wrangler.toml` must match `PMTILES_NAME`
in `scripts/config.sh`, and the tile route must match `TILE_PATH`.

### Why the Worker serves the bucket objects too

The obvious arrangement — keep the R2 custom domain, route only `/tiles/*` to
the Worker — does not work. Cloudflare documents that routes "take precedence if
configured on the same hostname", but that does not hold against an *R2* custom
domain: `/tiles/0/0/0.mvt` was answered by R2's own 404 page and never reached
the Worker.

So the Worker owns the hostname and passes non-tile paths through to the bucket
binding, returning each object's stored `Content-Type` and `Cache-Control`. Those
still come from what `upload.sh` set — R2 infers neither, and the Worker does not
override them.

Splitting across two hostnames would avoid this, and is the one option ruled out:
the CSP derives a single origin from `OPENFREEMAP_STYLE_URL`.

## Step 4 — Publish

```bash
./scripts/upload.sh
```

Credentials come from an R2 API token, kept in 1Password. `.env.1password`
holds 1Password *references*, not values. When a credential is missing from the
environment and the [1Password CLI](https://developer.1password.com/docs/cli/)
(`op`) is installed, `upload.sh` and `setup-bucket.sh` re-run themselves under
`op run --env-file=.env.1password` (`scripts/op-env.sh`). op resolves the
references at launch and hands the values to that one process, so nothing is
written to disk and no secret lands in shell history. On a laptop the desktop
app's CLI integration unlocks it — a Touch ID prompt, no `op signin`. Adjust the
vault and item names in that file to match your setup.

`OP_ENV_FILE=<path>` names another references file, and `USE_1PASSWORD=0`
turns the lookup off. Values already in the environment always win, so any
other mechanism works too:

```bash
CLOUDFLARE_ACCOUNT_ID=... AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... \
    ./scripts/upload.sh
```

Uses the AWS CLI against R2's S3-compatible endpoint, not wrangler:
`wrangler r2 object put` caps at 315 MB and the archive is several GB, so
multipart upload is required.

Content-Type is set explicitly per asset class — R2 does not infer it, and a
`.pmtiles` or `.pbf` served as the wrong type breaks the client reader.
Cache-Control is object metadata fixed at upload time: everything gets
`immutable` for a year except the style, which is the mutable pointer naming
the current archive and gets an hour.

The style is uploaded **last**, so a client fetching the new style never sees it
before the tiles it references exist.

If the upload fails with a header error naming a checksum — `Header
'x-amz-checksum-crc32' not implemented`, `CRC64NVME not implemented`, or an
`XAmzContentChecksumMismatch` — that is the AWS CLI adding checksum headers R2
has not always accepted, not a problem with the assets or credentials. Retry
with checksums off:

```bash
AWS_REQUEST_CHECKSUM_CALCULATION=when_required \
    ./scripts/upload.sh
```

`sync` skips what already transferred, so a retry resumes rather than restarts.

## Step 5 — Verify

```bash
./scripts/verify.sh
```

Checks the style resolves with no residual upstream references, that the archive
answers a Range request with `206`, that sprites and glyphs are reachable, and
that CORS headers come back for the site origin. Exits non-zero on the first
failure, so it can gate a release.

## Step 6 — Production cutover (in `snowdesk-data-pipeline`, SNOW-242)

The production `connect-src` CSP currently allows only
`https://tiles.openfreemap.org` (`config/settings/base.py`). Adding
`https://tiles.snowdesk-data.info` there — plus reading `OPENFREEMAP_STYLE_URL` and
registering the PMTiles protocol in `map.js` — is SNOW-242's change and must be
live first. Then on the production service:

```
OPENFREEMAP_STYLE_URL=https://tiles.snowdesk-data.info/styles/liberty
BASEMAP=openfreemap_liberty
```

Load `/` and confirm no 403 / CORS / range errors in the network panel.

## Refreshing

OpenFreeMap publishes monthly snapshots; assets are immutable within one, hence
the year-long `Cache-Control`. Refresh cadence is manual/seasonal for v1: rerun
steps 1, 2 and 4. Automating it is a follow-up.

To swap archives without a stale-cache window, upload under a new
`PMTILES_NAME` and let the style — which has a one-hour TTL — cut over to it.

## Caching and cost

Measured sizes for the superseded `alps` build, as an order-of-magnitude guide.
The region-derived box covers a much larger area, so expect the archive to be
several times bigger:

| | Size | Objects |
|---|---|---|
| `alps.pmtiles` (superseded) | 1.5 GB | 1 |
| `natural_earth/` | 311 MB | 5,461 |
| `fonts/` | 101 MB | 768 |
| `sprites/` + `styles/` | 332 KB | 5 |

Storage is $0.015/GB/month, so even a 20 GB archive is about $0.30. R2 has no
egress fees. The running cost is per-request: R2 Class B operations at
$0.36/million, plus Cloudflare Workers.

**Workers requests are the figure to watch.** Because the R2 custom domain would
not yield to a path-scoped route, the Worker owns the hostname and every request
goes through it — not just tiles, but glyphs, sprites and the style too. The
free tier is 100k requests/day, and a single map session pulls dozens of tiles
plus glyph ranges. That is comfortable for current traffic and would not survive
a busy day at 10× it; check the Workers dashboard before assuming otherwise.
Beyond the free tier it is $0.30/million.

The edge cache absorbs most repeat reads before they reach either meter: tiles
and glyphs are immutable and cache normally. It is the cold, wide-ranging
sessions that cost.

### The archive is no longer on the hot path

Vector tiles now come from the Worker, which reads byte windows out of the
archive through the R2 binding. The archive is still served whole at
`/snowdesk.pmtiles` — `verify.sh` checks its Range behaviour, and it remains the
thing to point a `pmtiles://` client at — but no browser fetches it during
normal map use.

### The archive must be excluded from the Cache Rule

The Cache Rule that makes the style, glyphs and sprite JSON edge-cacheable must
**not** match `*.pmtiles`. Marked cache-eligible, Cloudflare intercepts the
archive, finds it over the 512 MB per-file limit on Free/Pro/Business, returns
`cf-cache-status: BYPASS` — and strips the `Range` header on the way through,
answering `200` with the entire 1.5 GB body instead of `206` with the requested
window. MapLibre then pulls the whole archive for every tile lookup.

This is the CDN behaviour SNOW-485 predicted would break PMTiles, and it is
easy to reintroduce: the rule looks correct, every asset still returns 200, and
only the status code on a Range request gives it away. `verify.sh` checks for
it. The archive is uncacheable at this size regardless, so excluding it costs
nothing — R2 egress is free, and SNOW-484's service worker absorbs repeat reads
on the client.

## The terrain elevation grid

A second tileset on the same origin, and a different kind of thing from the
basemap: **nothing renders it**. Django fetches tiles and reads Int16 heights
out of them to answer "what is the terrain height at this coordinate, and
therefore what is the slope angle" ([SNOW-908]). That question is what
[SNOW-910] (colouring a route line by the slope it crosses), [SNOW-911] (crux
marking) and [SNOW-839] (scoring a route against the bulletin) all need, and it
is what a pre-rendered slope overlay cannot answer — MapLibre paints those, but
nothing can read a value back out.

The Django half — the sampling API, the source registry and `TERRAIN_TILE_URL` —
is [SNOW-917], in `snowdesk-data-pipeline`. What lives here is the build and the
grid definition the two sides share.

[SNOW-908]: https://linear.app/hugorodgerbrown/issue/SNOW-908
[SNOW-910]: https://linear.app/hugorodgerbrown/issue/SNOW-910
[SNOW-911]: https://linear.app/hugorodgerbrown/issue/SNOW-911
[SNOW-839]: https://linear.app/hugorodgerbrown/issue/SNOW-839
[SNOW-917]: https://linear.app/hugorodgerbrown/issue/SNOW-917
[SNOW-693]: https://linear.app/hugorodgerbrown/issue/SNOW-693

### The licence, confirmed before anything was downloaded

SNOW-908 made this a stop condition, and it passes. swisstopo have published all
federal geodata under their responsibility as **Open Government Data since 1
March 2021**: the data "may be used, distributed and made accessible", "may be
enriched and processed", and may be "used commercially". geocat's metadata
record for swissALTI3D states the constraint as *"Opendata BY: Open use. Must
provide the source."* No authorisation is needed. So redistributing a derived,
resampled, requantised tileset is permitted.

The one obligation is attribution. swisstopo accept `Source: Federal Office of
Topography swisstopo` or `© swisstopo`; the short form is what
`terrain_grid.py` publishes, on the source entry in `grid.json`, so it travels
with the data rather than being remembered separately. Creative Commons
licences are deliberately *not* used — swisstopo state they are incompatible
with GeoIG/GeoIV — so this is not a CC-BY dataset even though the obligation
looks like one.

- [Terms of use for free geodata and geoservices (OGD)](https://www.swisstopo.admin.ch/en/terms-of-use-free-geodata-and-geoservices)
- [swissALTI3D](https://www.swisstopo.admin.ch/en/height-model-swissalti3d)

### What the grid is

`scripts/terrain_grid.py` is the definition, and it is the only copy. Everything
below is published in `grid.json` alongside the tiles.

| | | Why |
|---|---|---|
| Projection | EPSG:3035 (ETRS89-LAEA) | Equal-area and metric across the whole Alps. One reprojection at build time now, against rebuilding the grid the first time a source outside Switzerland is added. |
| Cell spacing | 5 m | Storage, not analysis — see below. |
| Tile | 256 × 256 cells (1280 m) | Small enough that one point sample pulls 133 kB, not half a megabyte. |
| Skirt | 1 cell on each side | So a sample in the outermost data cell can read its own neighbours. Stored size is 258 × 258. |
| Stored value | little-endian Int16, `height_m / 0.25` | See below. |
| Nodata | `-32768` | Distinct from every representable height, including 0 m. |
| Row order | north to south, west to east | A plain north-up raster, as GDAL writes one. |
| Boundary rule | half-open `[south, north)`, `[west, east)` | **Not GDAL's rule.** See below. |
| Tile indexing | east and north from the CRS origin | Both positive everywhere in Europe, so the Worker's route matches `\d+` and rejects anything else. |

Switzerland and Liechtenstein come to 27,331 populated tiles and 3.6 GB.
Every tile that exists is the same 133,128 bytes, so that total is
arithmetic rather than a measurement — see the build below.

**The stored grid and the analysis window are different numbers.** Slope is a
derivative over a neighbourhood, so it is the *window* — how far apart the two
heights you difference are — that decides which terrain features survive. A 90 m
window averages away the 40 m steep step that catches people; a 6 m window
measures boulders. Because heights are stored rather than slope, the window is a
read-time choice: a 3×3 neighbourhood here is a 15 m window, 5×5 is 25 m,
box-filter to 10 m first and you have a 30 m window, all from the same bytes.
Storing coarser would have foreclosed every window below the storage spacing
permanently, to save disk we are not paying for. The default window is 10 m,
because that is what swisstopo compute `ch.swisstopo.hangneigung-ueber_30` at and
SNOW-910's route line has to agree with the raster underneath it.

**Int16 at a 0.25 m scale, not Int16 metres.** Two bytes either way. Rounding to
whole metres puts ±0.5 m of independent noise on each cell, which differenced
across a 10 m window is ±1 m on the rise — at a true 35° that spans 31.0° to
38.7°. The thresholds this data exists to resolve are 5° apart, so metre
quantisation would be larger than the distinction being drawn. At 0.25 m the
same worst case is ±1.0°, and the step sits below swissALTI3D's own vertical
accuracy (0.3–0.5 m from LiDAR, 1–3 m from stereo correlation above 2000 m)
rather than above it.

**The boundary rule is not GDAL's, on purpose.** A coordinate landing exactly on
a cell boundary belongs to the cell *north and east* of it. GDAL resolves a
boundary northing downwards instead, but `tile_for` puts a coordinate on a
tile's south edge inside that tile — so the southernmost row has to own its own
south edge, or tiles and cells would disagree along every tile boundary in the
grid. It only bites on exact multiples of 5 m, and it moves the answer by one
cell.

### The contract with SNOW-917

The grid definition is the deliverable the Django side depends on, and the two
live in different repositories. A grid rebuilt with different geometry and a
sampler still applying the old numbers does not fail — it returns plausible,
silently wrong heights. Three things keep that from happening:

1. `grid.json` is published with the tiles and carries every number needed to
   decode them. SNOW-917 reads it rather than hardcoding anything.
2. `verify.sh` compares the published `grid.json` against
   `python3 scripts/terrain_grid.py definition` on every run, so a rebuild whose
   definition moved shows up as a failure rather than as odd slope angles.
3. `TERRAIN_VERSION` is in the tile URL. Bump it for **any** change to the grid
   definition, not just to the heights — tiles are cached immutable for a year
   by URL, so a client holding tiles cut on one geometry and reading them under
   another decodes nonsense. The Worker ignores the segment and always reads
   `terrain/{x}/{y}.s16`, so a bump needs a rebuilt `grid.json` and no deploy.

Outside coverage the Worker answers **204, never 404 and never a height**. That
distinction is load-bearing: SNOW-839 and SNOW-910 both turn on an absent answer
never rendering as gentle ground. The rule is stated in `grid.json` itself so it
travels with the data.

### Build it

```bash
./scripts/build-terrain.sh
```

One-off and slow. Terrain does not move on human timescales, so unlike the
basemap there is no schedule and no refresh cadence — the only things that would
ever trigger a re-run are swisstopo's six-yearly re-survey and a change to our
own parameters, both years apart. That is exactly why it is a committed script
rather than a sequence someone performed once: a re-run should be a diff, not an
archaeology exercise.

Needs GDAL (`apt install gdal-bin`, `brew install gdal`) and Python 3.12+. It
does five things, each skipped if its output is already there, so an interrupted
run resumes:

1. List the swissALTI3D squares over `TERRAIN_BBOX` from swisstopo's STAC API,
   taking the **2 m** GeoTIFF of the four assets on each item, one per square
   kilometre, newest survey wins.
2. Download them — 43,650 files, ~44 GB, and the long pole by a distance. The
   catalogue holds about twice that many items: the 2026-09-13 build listed
   80,485 and dropped 36,835 as superseded.
3. `gdalwarp` to EPSG:3035 at 5 m with `-r average`. Averaging is the whole
   reason for taking the 2 m source rather than a coarser one.
4. `gdal_translate` to a flat Int16 ENVI raster, quantised onto the stored scale
   in one exact linear step. The `-scale` endpoints come from `terrain_grid.py`,
   so the encoding cannot drift from the encoding SNOW-917 decodes with.
5. Cut tiles. Because the raster arrives pre-quantised and tile-aligned, this is
   pure byte slicing — no arithmetic per cell, which is what keeps numpy and
   GDAL's Python bindings out of the elevation build entirely. (The class
   tiles below do need numpy, for their one compute step.)

Budget ~100 GB of disk and about **90 minutes**. Measured on 2026-09-13 on a
An 8 vCPU box: roughly 20 minutes to page the catalogue, 20 to download at eight
parallel curls, and the warp the longest single stage; the quantise and the cut
are fast by comparison. Peak disk was 56 GB in `work/terrain` alongside 3.6 GB
of tiles. Same advice as the basemap: rent a box rather than clearing that much
space locally. It wants disk and cores, not planetiler's 16 GB of RAM.

Run it with [`vm-build.sh terrain`](#run-a-build-on-a-vm). That runs
`build-terrain.sh`, installing GDAL first, and then `upload.sh`.

That build covered Switzerland with 43,650 squares surveyed between 2019 and
2025 — swisstopo re-survey on a six-year cycle, so newest-per-square makes the
grid a deliberate patchwork of vintages rather than an accidental one. It
produced a 71,680 × 49,152 cell grid and **27,331 tiles, 3.6 GB**, out of 53,760
tile slots: the rest are empty because Switzerland is diagonal in a rectangular
grid, and an absent tile answers 204.

That 3.6 GB is exact, not rounded off a `du`: a tile is a fixed 133,128 bytes
whether it is Jungfraujoch or Lake Geneva, so the tileset is 27,331 × 133,128 =
**3,638,521,368 bytes**. Quote it in decimal GB, which is the unit R2 bills in;
`du -h` reports the same bytes as 3.4 GiB, and reading one number in one unit
against the other is how this figure came to be written down two different ways.

**Development only.** While iterating on the pipeline, build one region — a 66 km² box around Zermatt runs end to end
in 22 seconds, which makes it a cheap way to prove the whole pipeline before
committing to the full download:

```bash
TERRAIN_BBOX="7.70 45.98 7.80 46.05" ./scripts/build-terrain.sh
```

That box is a useful smoke test because the answers are checkable: Zermatt
village reads 1608.5 m against a published 1,608 m, the Gornergrat ridge 3124 m,
and the whole grid spans 1459.5–3391.5 m — which is the right range for that
valley. One number landing on the village pins the projection, the tile and cell
addressing, the row order and the height scale all at once; each of those is
individually capable of returning a plausible height for every coordinate while
being wrong.

`work/` holds the intermediates and is gitignored; delete it once the tiles are
published.

### Publish and verify

```bash
./scripts/upload.sh
./scripts/verify.sh
```

`upload.sh` syncs the tiles as `application/octet-stream`, immutable for a year,
and copies `grid.json` last with a one-hour TTL — the same ordering rule as the
style, for the same reason.

It publishes whatever is staged in `dist/` and leaves the rest alone, so the box
that ran the build can publish the tileset itself with the R2 credentials in its
environment — `build-terrain.sh` stages `dist/terrain/` and nothing else, and an
absent style or mirror means "not rebuilt", never "delete it". That matters
because the full build wants a rented machine, and the alternative is mirroring
~1 GB of unchanged assets on it purely to satisfy a precondition.

`verify.sh` checks the definition against this repo's, reads heights at named
places and asserts them against known ground (two lake surfaces, which are flat
and known to the metre, then the range of the country from Basel to the
Jungfraujoch), and confirms that a coordinate outside coverage answers 204 while
a negative tile index answers 404. A grid that is offset, flipped north-south or
built in the wrong projection still returns a plausible height for every
coordinate; comparing against known ground is the only thing that catches it.

`TERRAIN=0 ./scripts/verify.sh` skips the section. That is for shipping a
basemap-only change before the terrain build has ever been run — not a way past
a failure.

### The terrain-class tiles

The elevation grid answers one point at a time, which is the right shape for
Django scoring a route and the wrong one for a browser that wants the slope
under every pixel on screen. So [SNOW-987] precomputes it: every 5 m cell's
height, slope band and aspect octant, warped to Web Mercator and cut as ordinary
256 px PNG tiles at **z12–14**, served at `/terrain-class/<version>/{z}/{x}/{y}.png`.
The pixels are data, not colour.

[SNOW-987]: https://linear.app/hugorodgerbrown/issue/SNOW-987

| Channel | Holds |
|---|---|
| R, G | Height in whole metres, uint16 big-endian (R the high byte): `floor(stored × 0.25 + 0.5)`. |
| B | `octant << 5 \| band` — octant N=0 … NW=7, band = `floor(angle / 5)` in 0–17. |
| B = 254 | Level ground: the kernel is exactly flat, so there is no aspect. R, G still carry the height. |
| B = 255 | No data — no height, or a kernel with a hole in it. R = G = 0. Never level ground. |
| A | Always 255. A canvas premultiplies alpha, which would round data channels. |

The largest real class is `7 << 5 | 17` = 241, so 254 and 255 cannot collide.
`scripts/terrain_class.py` is the definition and `tiles.json` publishes it.

**The classes are `sample_slope`'s, exactly.** The kernel is a copy of
`_horn` in snowdesk-data-pipeline's `apps/locations/services/terrain.py`, run as
`sample_slope` runs it at its default 10 m window — Horn 3×3 over cells two
apart on the 5 m grid, one nodata cell voiding the kernel — and the octants are
a copy of `apps/core/geo.py`'s `octant_for`. A pixel that disagreed with a point
sample would put two answers on one screen. The tests pin the copy to the data
pipeline's own literal answer at Zermatt (8.111279°, facing 105.255119°).

Three decisions that are not visible in the output:

1. **The input is `grid.raw`, not `warped.tif`.** The GeoTIFF is the same ground
   in Float32 before quantisation, up to 0.125 m off the stored heights — enough
   to move an angle over a band edge. `grid.raw` is byte for byte what the
   published `.s16` tiles were cut from.
2. **Classify in EPSG:3035, then warp.** `sample_slope` differences 3035 cells;
   slope computed on Mercator pixels would be a number no point sample
   reproduces. The warp is `-r near` (averaging two class bytes makes a third
   that describes neither cell), with the exact transformer (`-et 0`), and an
   alpha band rather than a nodata value, because every byte value is a code.
3. **numpy, for the classifier only.** Three billion kernels is not a job for a
   Python loop, so numpy is an optional `build` extra (`python3-numpy` on the
   VM). numpy's `arctan`/`hypot` may differ from CPython's `math` in the last
   bit, so the rare cell within 1e-9° of a band or octant edge is recomputed
   with the scalar kernel — the planes equal the scalar answer at every cell.
   The contract module and the cutter stay stdlib; the PNGs are written with
   `zlib` and `struct`.

#### Build and publish

Run [`vm-build.sh terrain-class`](#run-a-build-on-a-vm). On the server it runs
`build-terrain.sh` (when there is no `grid.raw` yet), then
`build-terrain-class.sh`, then `upload.sh`. The elevation grid is used as input
only: its staged tiles are dropped before the upload, so a class build never
replaces the live elevation grid.

Every stage resumes; `FORCE_TERRAIN_CLASS=1` redoes them. Sizing is an
estimate until the first full build reports it: ~10.6 GB of class planes and
~10 GB of Mercator rasters in `work/terrain-class` on top of `work/terrain`, and
roughly 20,000 tiles at 0.8–1.8 GB. The cutter prints the real tile count and
byte total. Tiles with no data pixel are not written; the Worker answers 204.

`upload.sh` syncs the PNGs as `image/png`, immutable, and copies `tiles.json`
last with the one-hour TTL. `TERRAIN_CLASS_VERSION` is in the URL for the same
reason `TERRAIN_VERSION` is — bump it for any change to the contract or the
kernel, not just the heights.

`verify.sh` checks the descriptor against `terrain_class.py`, decodes every
pixel of three z14 tiles (a lake, Zermatt, the Eiger's north face) to confirm
they are opaque and valid, and compares the probed pixel with the class
computed **from the live elevation tiles** through the same kernel — so the
class tileset is checked against the grid SNOW-917 samples, not against itself.
It compares at the centre of the z14 pixel, not the probe point: a pixel
(~6.6 m) carries the one 5 m cell its centre lands in. Innsbruck and z11 must
answer 204. `TERRAIN_CLASS=0 ./scripts/verify.sh` skips the section.

### The terrain-MSA tiles

The slope under a point is not the slope a skier meets there: flat ground at
the foot of a face, or a bench cut into one, reads gentle with the face a few
metres away. [SNOW-1722] publishes a neighbourhood value instead — for Swiss
ground, the **85th percentile of the slope within a 40 m disc** of each point,
after Degraeuwe et al. (2024, App. A.3) — as 256 px greyscale PNG tiles at
**z12–14**, served at `/terrain-msa/<version>/{z}/{x}/{y}.png`, for the SLABS
paint to read. Implemented from the paper's description, not Schmudlach's code.

[SNOW-1722]: https://linear.app/hugorodgerbrown/issue/SNOW-1722

| Grey | Means |
|---|---|
| 0–180 | The 85th-percentile slope in half-degree steps: `floor(degrees × 2 + 0.5)`. 65 is 32.5°. |
| 255 | No data — outside Switzerland's national border, or a disc with a nodata cell in it. Never gentle ground. |

A canvas reads a greyscale PNG as R = G = B = grey, alpha 255; any one colour
channel is the value. `scripts/terrain_msa.py` is the definition and
`tiles.json` publishes it.

Four decisions behind it:

1. **Its own tileset, not a channel of the class tiles.** The class pixel's
   four bytes are all in use, and repacking them would change a contract
   browsers hold for a year under `TERRAIN_CLASS_VERSION`. A second
   single-channel tileset leaves the class tiles and their version untouched.
2. **The slope is the class tiles'.** Each of the disc's 208 samples is the
   Horn slope at the 10 m window on a 5 m cell of `grid.raw` — the same
   arithmetic as the class tiles and `sample_slope`. One nodata cell in the disc
   voids the output. The percentile is numpy's linear one.
3. **Computed on a 10 m grid.** One output per 10 m cell (every second 5 m
   cell) keeps the run near half an hour; the disc is the 5 m cells whose
   centres lie within 40 m of the output's centre, and a z14 pixel (~6.6 m)
   carries the nearest output.
4. **Cut at Switzerland's border, not at the grid's coverage.** `grid.raw` is
   the v2 composite: swissALTI3D reaches ~3 km past the border and the
   Mapterhorn fill covers the rest. The output is cut to the national border
   from swisstopo's swissBOUNDARIES3D (`terrain/switzerland.geojson`, read
   21 Dec 2026; Liechtenstein is not in it, Büsingen and Campione are holes).
   The slope and the disc read the heights on both sides, so a Swiss slope at
   the border is right; only the output outside is written 255. A tile with no
   Swiss value is not written, so the Worker answers 204; a tile across the
   border is written whole, 255 on the foreign side.

#### Build and publish

Run [`vm-build.sh terrain-msa`](#run-a-build-on-a-vm). Deploy the Worker first
the first time, for the `/terrain-msa/` route. On the server the script runs
`build-terrain.sh` (when there is no `grid.raw` yet), then
`build-terrain-msa.sh`, then `upload.sh`. As with the class tiles, the elevation
grid is input only, and its staged tiles are dropped before the upload.

`build-terrain-msa.sh` reprojects the border with `ogr2ogr` and rasterises it
with `gdal_rasterize` onto the 10 m output grid over the border's box (a cell
is Swiss when its centre is inside), computes the plane over that box, warps it
`-r near` with an alpha band as the class build does, and cuts the tiles; every
pixel the warp does not cover leaves as 255, never 0. Every stage resumes,
and a stage whose output is older than its inputs (the border, `grid.raw`, the
mask, the plane) is redone; `FORCE_TERRAIN_MSA=1` redoes them all. The
intermediates live in `work/terrain-msa/<version>/`, so a version bump starts
afresh. Estimated, not yet measured: ~0.8 GB each
for the mask and the plane, ~5 GB of Mercator rasters, a few hundred MB of
tiles, and about 4.4 s of percentile per million Swiss outputs on one core —
~30 minutes for Switzerland (`classify_msa.py --benchmark` times the box it
runs on, and the build prints it first). The cutter logs the tile count and
bytes per tile for each zoom.

`upload.sh` syncs the PNGs to `terrain-msa/<version>/` as `image/png`,
immutable, with `--delete` confined to that prefix, and copies `tiles.json`
last with the one-hour TTL. Bump `TERRAIN_MSA_VERSION` for any change to the
contract, the disc, the percentile or the border.

`verify.sh` checks the descriptor against `terrain_msa.py`, decodes every
pixel of three Swiss z14 tiles (Lake Neuchâtel, Zermatt, the Eiger's north
face), and compares the probed pixel with the percentile **recomputed from the
live elevation tiles** through the same kernel. It checks that a z14 tile
across the border near Chiasso reads no data 1.2 km inside Italy, and that
Chamonix, Innsbruck, Vaduz and z11 answer 204. `TERRAIN_MSA=0 ./scripts/verify.sh`
skips the section.

### Coverage, and what is honestly missing

The grid is Alps-wide by definition, and the grid itself never moves. Since
SNOW-1505 it holds two sources. swissALTI3D (2 m) fills Switzerland and
Liechtenstein. Our Mapterhorn copy fills the rest of the supported area, read
at z14 and clipped to the coverage of the national models it carries: BEV in
Austria, IGN in France, the Bolzano and Trento provinces, Bavaria, and the
others that `grid.json`'s `credits[]` lists. swissALTI3D wins every cell it
fills, except the last 250 m before its edge, which `blend_seam.py` ramps into
the national model's height: on a glacier surveyed in a different year the two
can differ by 20 m (Theodul), which the class tiles would otherwise draw as a
cliff. Before the upload, `compare_grids.py` compares 300 tiles of the live
grid with the build and stops the publish if the Swiss heights moved further
than a rebuild should move them: over 1% of cells by more than 2 m, heights
lost, or a shift on average. Quarter-metre rounding and swisstopo's newer
surveys pass (the first Alps-wide build, 19 Nov 2026, rounded 15% of Swiss
cells one step differently and moved 0.1% by more than 2 m). Then
`terrain_grid.py places` and `profile` run verify.sh's no-data and seam checks on
the local tiles, so those failures also stop before the upload; summit heights
are printed there and only warn.

A source is a registry entry in `terrain_grid.py`: coverage, quality tier,
native resolution, licence and attribution. Native resolution is recorded
separately from cell spacing because they are not the same claim.

The accepted limitation, stated plainly: **ground that only Copernicus GLO-30
covers stays absent (204)**. A 30 m model smooths out short steep pitches, so it
reads steepness too low, which is the dangerous direction. Hugo decided on
18 Nov 2026 to hatch that ground rather than fill it. The Pyrenees and Corsica
are outside the build box (SNOW-1532).

### Cost

Storage is the only ongoing cost, and it is the reason the grid can be this
fine. The Swiss-only build was 3.6 GB in R2, about five cents a month. The
Alps-wide build is estimated at 8–12 GB more for the grid and the class tiles
together, under twenty cents a month. Egress is free and the writes are one-off.
There is no dyno, no schedule and nothing to keep alive.

## The 3-D elevation copy

SNOW-1444. The pipeline's `/map/3d/` draws its relief from Terrarium-encoded
elevation tiles (512 px lossless WebP). They come from
[Mapterhorn](https://mapterhorn.com), which asks users to copy its archives
rather than hotlink `tiles.mapterhorn.com`. This is that copy, clipped to
Snowdesk's **supported area**: every z12 tile touching a region boundary, plus
a ring of one tile. That area is `dem/supported-area.geojson`, written by the
pipeline's `export_supported_area` and committed here so that a build is
reproducible from this repo alone.

Where the copy has no tile the Worker answers `204`, and the 3-D map loads that
one tile from AWS's public Terrarium set instead. So the map is never blank
outside our area; it just stops being ours.

### What is in a copy

Mapterhorn publishes z0–12 as one `planet.pmtiles` (355 GB) and z13 and deeper
as one archive per z6 tile, `6-<x>-<y>.pmtiles`, listed with their bounds in
`download_urls.json`. The copy keeps that split — the pmtiles CLI has no merge,
and one archive per region can be rebuilt on its own:

| Object | Holds |
| --- | --- |
| `dem/<version>/planet.pmtiles` | z0–12, clipped to the area. Required: without it the Worker answers `404`, uncached. |
| `dem/<version>/6-<x>-<y>.pmtiles` | z13–15 for one z6 tile. Only the seven the area overlaps are built; a missing one is ordinary and answers `204`. |
| `dem/<version>/manifest.json` | The Mapterhorn release, each archive's source md5, the area's sha256 and the build time. Uploaded last, so its presence means the copy is complete. |

`pmtiles extract --region` reads only the byte ranges inside the area, so none
of Mapterhorn's archives is downloaded whole. The copy stops at z15 because the
3-D map's `raster-dem` source does (`DEM_MAX_ZOOM` in `config.sh`, in
`worker/src/dem.js` and in the pipeline's `map_3d_core.js`; a test pins the
first two together).

### Build, publish and verify

Run [`vm-build.sh dem 2026-11`](#run-a-build-on-a-vm). It installs the
pmtiles CLI, runs `build-dem.sh` and then `upload.sh`. Verify with
`DEM_VERSION=2026-11 ./scripts/verify.sh`.

Name the version after the month it was cut. Every archive resumes: one already
in `dist/` is kept unless `FORCE_DEM=1`. `upload.sh` will not replace a version
whose `manifest.json` is already in the bucket, because production may be
reading it; `FORCE_DEM_PUBLISH=1` overrides that, for a copy nobody points at
yet.

`verify.sh` with `DEM_VERSION` checks the manifest, a real tile with relief in
it at both zoom bands in the Alps, the Pyrenees and Corsica, a `204` outside the
area and past z15, and CORS for the site.

Then, in the pipeline, set:

```
MAP_3D_DEM_TILE_URL=https://tiles.snowdesk-data.info/dem/2026-11/{z}/{x}/{y}.webp
```

### Refresh and rollback

Once a season, or when Mapterhorn improves a source we use:

1. Run `export_supported_area` in the pipeline against production data and
   commit the new `dem/supported-area.geojson` here.
2. Build and publish a **new** version, and verify it.
3. Point `MAP_3D_DEM_TILE_URL` at it.
4. Keep the previous version in the bucket until the next refresh, then delete
   it with `aws s3 rm --recursive s3://<bucket>/dem/<old-version>/`.

Rollback is step 3 with the previous version. Nothing is rebuilt, nothing is
deployed, and no cache has to expire, because the two copies never share a URL.

### Cost

The z15 copy of the area is an estimated 20–40 GB, so with two versions kept
storage is around a dollar a month. Egress is free and the writes are one-off.
The build reads Mapterhorn's archives over HTTP from the VM, a few tens of GB
per refresh.

### Attribution

Mapterhorn compiles its tiles from many open elevation sources, each with its
own terms, and lists them at <https://mapterhorn.com/attribution>. The 3-D map
already credits `© Mapterhorn` with that link; a copy changes where the bytes
come from, not whose data they are.

## The offline OpenStreetMap backup

A dated copy of the OpenStreetMap data Snowdesk reads, kept on a local disk
so that work on places, lifts, huts and summits never waits on Overpass.
Overpass resets long queries, its mirrors are slower still, and cloud
sessions cannot reach it at all. Nothing here is published to R2.

```bash
brew install osmium-tool        # once
./scripts/build-osm-backup.sh   # snapshot named after today
```

Each run writes `${OSM_BACKUP_DIR}/<date>/` (default `~/Data/snowdesk/osm/`):

| File | Holds |
|------|-------|
| `alps-latest.osm.pbf` | Geofabrik's `europe/alps` extract, whole: CH, AT, IT and FR's Alps, plus DE, SI and LI. About 2.3 GB. **This is the backup**: every tag, so a question nobody has asked yet can still be answered from it. |
| `snowdesk-filtered.osm.pbf` | Every layer below, in one small file, for re-filtering fast. |
| `layers/<name>.geojson` | One GeoJSON per layer, from `osmium export`. |
| `manifest.json` | The source URL, the OSM replication timestamp (how fresh the data is), each file's size and SHA-256, and each layer's expressions and feature count. |

The layers are defined once, in `scripts/osm_layers.py`:

| Layer | OSM tags |
|-------|----------|
| `places` | `place=city,town,village,hamlet,locality,isolated_dwelling` |
| `lifts` | every `aerialway=*`, lines and stations |
| `ski-areas` | `landuse=winter_sports`, `site=piste` relations |
| `pistes` | every `piste:type=*` (skitour included), `route=ski,piste` |
| `summits` | `natural=peak,saddle,volcano`, `mountain_pass=yes` |
| `glaciers` | `natural=glacier` |
| `ridges` | `natural=ridge,arete` |
| `huts` | `tourism=alpine_hut,wilderness_hut`, `amenity=shelter` |
| `getting-there` | `railway=station,halt`, `public_transport=station`, `amenity=bus_station`, `amenity=parking` |

A layer is cheap to add: one entry in `LAYERS`, then a rerun. The raw
extract is kept, so the run redoes only the filtering. Route relations
(`route=ski`) stay in the filtered `.pbf` but not in the GeoJSON, because
`osmium export` writes only multipolygon relations.

**Checks.** The download is compared with the MD5 file Geofabrik publishes
beside it, into a `.part` file that is renamed only once it matches. A dead
run resumes where it stopped. If Geofabrik publishes a new extract
mid-download, the checksum fails: delete the `.part` file and run again.
The run refuses to start with less than `OSM_MIN_FREE_GB` (default 8) free.

**Refreshing.** Twice a year: before the season (November) and mid-season
(February). Keep the last two snapshots and delete older ones by hand.

**Licence.** OSM data is ODbL. The attribution line is in every
`manifest.json`, and anything derived from a snapshot that is shown to users
has to credit © OpenStreetMap contributors.

## Development

```bash
tox
```

Runs formatting, lint, type-check and tests. The Python here is stdlib-only
operational tooling — no Django, no runtime dependencies — with one exception:
`classify_terrain.py` needs numpy, which is the optional `build` extra
(`pip install '.[build]'`) and is installed into the tox envs.

```bash
cd worker && npm test
```

Runs the Worker's routing tests with `node --test`. They import nothing but the
tileset table, so they need no `npm install`.

## Licence

Server config and scripts in this repo: choose a licence for the repo. The
served map assets (style, sprites, glyphs, tiles) are OpenFreeMap /
OpenMapTiles / OpenStreetMap data under their own permissive licences.

The credits the map UI has to show ride on the style's sources — see step 2.
OpenStreetMap's ODbL and the OpenMapTiles terms both require attribution, and
the client has nowhere else to read it from; the OpenFreeMap style, sprites and
glyphs are BSD-licensed and need no UI credit.

The terrain grid is derived from **swissALTI3D**, swisstopo free geodata (OGD).
Redistributing a derived tileset is permitted; indicating the source is not
optional. `© swisstopo` rides on the source entry in `grid.json`, so it travels
with the data — anything surfacing a height or a slope derived from it has to
show it. See the terrain section above for the wording swisstopo accept and why
this is not a Creative Commons licence.
