# Static site source

The desktop app and command line share one site. From the repository root,
with Node 24 and Pixi installed, run:

```bash
npm --prefix gui/next ci --ignore-scripts
pixi run --locked -e dev python scripts/validate_site_sources.py
pixi run --locked -e dev python scripts/build_site.py --check
```

Open `site/index.html` in a browser. The build runs offline once its dependencies
are installed. Each `--check` run clears the generated `site/` directory before
rebuilding so old files cannot hide missing pages. To preview elsewhere, pass
`--output out/site`. Choose a new or empty directory for that preview. Commit
sources, not the generated files.

To check Markdown links and fragments without installing Node, run
`pixi run --locked -e ci-policy -x python scripts/validate_site_sources.py --check-links`.
Only the full site check covers links to the app's Learn pages.

<a id="hand-maintained-files-in-site"></a>

## Where to edit

- `site_src/*.html` contains the main pages' contents, with a title and description
  in front matter. `scripts/site_layout.py` supplies the shared navigation,
  breadcrumbs, page titles and footer. `site_src/static/` holds scripts, styles,
  screenshots, fonts and the files served at older asset URLs.
- `site_src/*.md` contains the longer guides and reference page metadata.
  `output` gives the path from the site root. `site_src/abbr.toml` supplies
  abbreviations and links for these guides.
- [Learn](../gui/devdocs/site_generation.md) uses the app's own Svelte components
  and English catalogue. The site adds theme colours and layout in
  `site_src/learn-tokens.css` and `site_src/learn.css`.
- `site_src/get.html` has the published version. Use the
  [release procedure](releasing.md) to update the pin and guides. Download
  URLs use this version, not the candidate in `pyproject.toml`. Keep dated
  release summaries with the release they describe.

Detailed guides live in `docs/` (CLI back-end), `gui/docs/` (desktop app user
docs), and `gui/devdocs/` (desktop app developer docs). `scripts/build_docs_html.py`
renders `README.md`, `docs/**/*.md`, `gui/README.md`, `gui/docs/**/*.md`, and
`gui/devdocs/**/*.md` into static HTML under `site/docs/` and `site/app/docs/`
(plus `site/app/devdocs/`), rewriting relative `.md` links to `.html` with
GitHub-compatible heading anchors. Both CLI and GUI error messages use
`https://wgse.bio/wgsextract-cli/...` short URLs (`src/wgsextract_cli/core/docs_links.py`
and `gui/app/shared/docs-links.ts`) pointing to these rendered pages.

For a new structured error code, update `ErrorCode` in `core/errors.py` and
add a heading with that exact code to the
[troubleshooting guide](error-codes.md). The published heading anchor is the
URL fragment; keep it stable even if the message changes. A test checks
that these URLs resolve in the locally rendered site without fetching them.

Keep links from shipped versions working. For a move, add the old path to
`REDIRECTS` in `scripts/site_links.py` and preserve section IDs. `--check`
checks the completed site, including assets, fragments and the URL inventory
in `tests/fixtures/site_urls_2871.txt`. Mockup previews are published separately
under `app/mockups/` after these checks.

The site build generates the command, Python API and configuration references,
plus the CLI landing page's command cards. Edit the command registry and help
catalog, API docstrings and parameter definitions, or the config schema and its
hand-written guide (`docs/data/configuration-guide.md`). Do not commit generated
reference pages. The configuration guide's links are relative to its own
directory; the build links to their published GitHub pages.

Run `pixi run -e dev python scripts/validate_site_sources.py --generated` to render
and validate the generated pages without writing HTML.

## The user docs screenshot

On every deployment, `pages.yml` publishes `gui/docs/readme-screenshot.png` as a
picture of the newest published complete release. It unpacks that release's
`.deb`, runs `gui/app/scripts/capture-docs-screenshot.mjs` on it, and caches the
result for that release. If the capture fails, the run shows a warning and the
site keeps the committed picture, which GitHub also shows in `gui/README.md`.

To refresh the committed copy on Linux, run from the repository root:

```bash
gh release download vX.Y.Z --pattern '*_amd64.deb' --output out/app.deb
dpkg-deb -x out/app.deb out/app
npm --prefix gui/app ci
(cd gui/app && npx playwright install chromium)
node gui/app/scripts/capture-docs-screenshot.mjs --app out/app/usr/lib/WGSExtract \
  --out gui/docs/readme-screenshot.png
```

The script photographs the Classic interface's opening page. Update it if the
app starts opening in the New UI by default.

## Deployment

`.github/workflows/pages.yml` rebuilds and publishes `site/` when site sources,
the generators, or reference inputs (including CLI source) change on `main`.
Run `pixi run site-build` for a local preview; commit only the source and
hand-maintained assets.

The deploy job waits for the build job and verifies its exact artifact is visible
before publishing. A full workflow rerun gives its new artifact a different
name; rerunning just a failed deploy uses the successful build's original artifact.
