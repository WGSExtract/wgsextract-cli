# Remote data catalog (`data-catalog.json`)

WGS Extract supports an optional, cached `data-catalog.json` manifest so data
packs and the reference genome catalog (`src/wgsextract_cli/assets/reference/seed_genomes.csv`)
can announce updates between full application releases. Tools stay locked to
`pixi.lock` per application release and are never updated through this catalog.

## Offline defaults and opt-in refresh

- Inspecting the catalog (`wgsextract ref list`, `wgsextract ref status`, and
  `get_available_genomes()`) only reads a previously validated local cache and
  never contacts the network.
- Refreshing from `DATA_CATALOG_URL`
  (`https://github.com/WGSExtract/wgsextract-cli/releases/download/data-catalog/data-catalog.json`,
  with automatic fallback to `releases/latest/download/data-catalog.json` if
  the rolling `data-catalog` release does not exist yet) requires both explicit
  opt-in (`allow_update_checks=True`) and an allowed network mode
  (`network_mode != "off"`).
- In the desktop app (Classic and Next UI), the startup update check triggers
  `POST /api/data-catalog/refresh` quietly alongside `gfc_update_check`. The
  daemon (`wgsextractd`) re-checks `NetworkActivityStartupUpdate` policy before
  running `python -m wgsextract_cli.core.data_catalog --allow-update-checks`
  and invalidates the references probe cache when an update is saved.
- Validated catalogs are written atomically to `<reference_library>/.data-catalog.json`
  when a library path is used, or to `<app_data_root>/state/data-catalog.json`
  otherwise. When both exist, the library cache takes precedence.
- Any missing, symlinked, oversized (> 4 MiB), malformed, or incompatible cache
  or remote response is ignored; the last validated cache is preserved and the
  bundled defaults continue to work.

## Schema (`schema_version = 1`)

The formal JSON Schema lives at
[`src/wgsextract_cli/assets/schemas/wgsextract.data-catalog.1.schema.json`](../src/wgsextract_cli/assets/schemas/wgsextract.data-catalog.1.schema.json).

Top-level fields:

- `schema_version` (required): integer `1`. Older app versions reject unknown
  schema versions and fall back to bundled defaults.
- `catalog_version` (optional): non-empty string identifying the publication
  (for example `2026.12.22`).
- `generated_at` (optional): ISO-8601 UTC timestamp string.
- `data_packs` (required): object keyed by pack ID (for example `bootstrap`,
  `microarray-targets`, `aadr`, `ancestry`, `yleaf`, `haplogrep`, `mitoleaf`,
  `gene-map`, `cytobands-hg38`, `dbsnp-hg38`, `clinvar-hg38`).
- `genomes` (required): array of reference genome catalog additions or
  mirror/checksum updates.

Each `data_packs` entry requires:

- `version`: version string (dotted numeric such as `1.0.4`, patch tag such as
  `v66.p2`, or ISO date `YYYY-MM-DD`).
- `min_app_version`: minimum compatible app version (`max_app_version` is
  optional). Incompatible entries are ignored by older or newer app versions.
- `url`: `https://` download URL.
- `sha256`: 64-character lowercase hex SHA-256 checksum.
- Optional: `size`, `parts` (mirror parts whose sizes must sum to `size`),
  `build`, `notes`, `redistributable`, `licence`, `licence_url`, `attribution`,
  and `reason`.

Each `genomes` entry requires:

- `code`, `source`, `label`, `url` (`https://` or `ftp://`), `sha256`
  (64-character lowercase hex), and `min_app_version` (`max_app_version` is
  optional).
- `final`: plain filename with no path separators, drive specifiers, Windows
  filename metacharacters, reserved device names, or `..`.
- Optional: `tag`, `description`, `sn_count`, `md5` (32-char lowercase hex
  sequence-dictionary signature), `size`, `y_par_masked`, `revision` (positive
  integer, default `1`, used by `sync-release` so app releases preserve newer
  out-of-band mirror/checksum updates), and `terms`.

## Merge and update rules

- **Data packs:** `wgsextract ref status`, Classic UI Reference Data, and Next
  UI Reference Data compare installed versions against the newest compatible
  version from bundled defaults and the cached catalog. Outdated installed packs
  report `Update available`. `data get bootstrap` adopts compatible newer
  same-major remote bootstrap pins directly; wiring remaining per-pack
  installers with custom versioned layouts (such as AADR and Ancestry) to
  consume remote pins is tracked as follow-up work.
- **Reference genomes:** `merge_genome_catalog()` updates an existing
  `(code, source)` row in place only when its `final` filename matches the
  bundled row, preserving catalog order and leaving locally installed genomes
  untouched. New mirrors are grouped beside their code; new assemblies are
  appended and appear immediately in `wgsextract ref list`, Classic UI, and
  Next UI Reference Genomes.

## App release integration and publishing workflow

Every app release (`vX.Y.Z` in `.github/workflows/release.yml`) resolves its
`data-catalog.json` via `scripts/data_catalog.py sync-release`:

- **Reuse existing latest:** If the existing published `data-catalog` release
  already covers every data pack and pinned reference genome in the app release
  at equal or newer compatible versions, the app release reuses that exact
  `data-catalog.json` without churning the rolling `data-catalog` tag.
- **Create new catalog:** If no published catalog exists yet, or the app
  release introduces new or updated data packs, reference genomes, or pins, a
  new `data-catalog.json` is generated and validated, preserving compatible
  unchanged entries with their existing app-version bounds and strictly newer
  out-of-band entries. It updates the rolling `data-catalog` release only if no
  existing entry or supported app-version range would be lost; otherwise the
  release log and job summary list each blocker, while the per-release assets
  are still published. A manual Release dispatch can explicitly allow removals
  before app publication; for an already published app, use the
  [catalog-only recovery procedure](releasing.md#recover-a-skipped-rolling-catalog-update).
- **Release reference assets:** Every app release attaches `data-catalog.json`,
  `data-catalog.json.sha256`, and `data-catalog-ref.json` (recording `action`,
  `catalog_version`, `sha256`, and URLs) so each release explicitly references
  its exact catalog.

For standalone out-of-band updates between app releases:

1. Upload every referenced artifact and verify its exact byte size and SHA-256.
2. Author or generate `data-catalog.json` with
   `python scripts/data_catalog.py build --output out/data-catalog.json` (or
   edit an existing catalog) with accurate `min_app_version` bounds and `terms`
   for any new genome assembly.
3. Validate with `python scripts/data_catalog.py validate out/data-catalog.json`.
4. Upload `data-catalog.json` and `data-catalog.json.sha256` to the
   `data-catalog` GitHub release tag.
