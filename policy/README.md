# WGS Extract Central Policy Group

This directory is the single source of truth for WGS Extract safety, clinical,
legal, licence, consent, network, data-protection, privacy-redaction, and
resource-limit rules across all three runtime layers:

- **Python CLI and server:** `src/wgsextract_cli/policy/` (bundled in wheels as `wgsextract_cli/assets/policy/`)
- **Go daemon:** `daemon/internal/policy/` (embedded at build time from `daemon/internal/policy/embedded/`)
- **Desktop GUI (shared TypeScript):** `gui/app/shared/policy.ts` (bundled offline via `gui/app/shared/generated/policy-bundle.ts` and Tauri `policy/` resource)

## Directory layout

```text
policy/
├── README.md                           # This guide
├── schemas/
│   └── policy.1.schema.json            # JSON Schema validating every JSON file below
├── defaults/
│   ├── clinical.json                   # Clinical disclaimers, opt-in flags, HealthGate & consent versions
│   ├── licenses.json                   # Tool licence gates, PGS Catalog rules & resource rights catalog
│   ├── network_links.json              # Network modes, docs/learn/lineage allowlists & external tools
│   ├── protection.json                 # Destructive, lab-original, Y-DNA sex-gate, online-only & cohort rules
│   ├── privacy_redaction.json          # Problem-report redaction & remote-session route/field redaction
│   └── limits.json                     # Auth, CSP, preview/photo, HTTP, viewer, query, library, job & MCP caps
├── regions/
│   ├── default.json                    # Region-neutral clinical-laboratory wording
│   ├── US.json                         # CLIA/CAP-certified clinical-laboratory example
│   ├── EU.json                         # ISO 15189-accredited clinical-laboratory example
│   └── GB.json                         # UKAS / ISO 15189-accredited clinical-laboratory example
└── locales/
    ├── en.json                         # English policy strings
    ├── de.json                         # German policy strings
    ├── fr.json                         # French policy strings
    └── pt-BR.json                      # Brazilian Portuguese policy strings
```

## Resolution cascade

All three layers resolve a `(region, locale)` snapshot using the same
deterministic cascade:

1. **Base defaults (`policy/defaults/*.json`):** canonical policy rules,
   allowlists, consent versions, and limits.
2. **Region overlay (`policy/regions/<region>.json`):** applies regional
   clinical-laboratory accreditation phrasing and any stricter regional cohort
   disclosure floors (`max(default, region_floor)`).
   - Region selection is strictly offline: an explicit `policy_region` setting
     takes precedence; otherwise the region is derived from the local OS locale
     tag (`en-US` -> `US`, `en-GB` -> `GB`, EU member-state country codes ->
     `EU`, anything else -> `default`). GeoIP is never used.
3. **Locale text (`policy/locales/<locale>.json`):** overlays localized policy
   strings onto `en.json` and interpolates regional placeholders
   (`{clinical_lab_suffix}`, `{clinical_lab_accreditation}`).

Each resolved policy carries a canonical SHA-256 `digest` computed over the
RFC 8785 / JCS compact, key-sorted UTF-8 JSON (no HTML escaping, normalized
4-key `cohort_disclosure_floor` objects with explicit `null` defaults, and
ECMAScript shortest-decimal number serialization) of the resolved snapshot so
Python, Go, and TypeScript verify byte-for-byte parity.

All three loaders validate every raw document against the bundled, offline
`policy/schemas/policy.1.schema.json` schema before constructing typed
snapshots, verify region/locale document identity at selection, validate all
policy locale text references after English fallback, and reject malformed or
path-syntax locale inputs fail-closed.

## Owner-approval gate

Per `AGENTS.md`, safety, content-filter, moderation, policy, legal, and law
rules (checks, refusals, warnings, blocks, defaults, and limits) require
explicit owner review and approval before behavior changes are made.

When editing anything under `policy/`, `src/wgsextract_cli/policy/`,
`daemon/internal/policy/`, or `gui/app/shared/policy.ts`:

1. Keep every JSON file valid against `policy/schemas/policy.1.schema.json`.
2. Bump the relevant `consent_version` in `policy/defaults/clinical.json` when
   a substantive disclaimer or consent disclosure changes.
3. Keep all three embedded/bundled copies byte-for-byte synced:
   - Canonical source: `policy/`
   - Go embed mirror: `daemon/internal/policy/embedded/`
   - GUI offline bundle: `gui/app/shared/generated/policy-bundle.ts`
     (regenerate with `node gui/app/scripts/build-policy-bundle.mjs`, verify
     with `node gui/app/scripts/build-policy-bundle.mjs --check`)
4. Expose typed helpers in all three central policy modules
   (`src/wgsextract_cli/policy/`, `daemon/internal/policy/` with **0**
   `map[string]any`, and `gui/app/shared/policy.ts`) rather than reading raw
   JSON ad hoc in feature code.
5. Run the cross-layer parity, schema, and scatter-prevention checks:
   - `pixi run -e dev pytest -q tests/test_policy_*.py`
   - `python scripts/check_policy_scatter.py`
   - `(cd daemon && CGO_ENABLED=0 go test -count=1 ./internal/policy/...)`
   - `(cd gui/app && NODE_OPTIONS=--no-experimental-webstorage npm test)`

## Scatter-prevention lint check

`scripts/check_policy_scatter.py` (enforced by `tests/test_policy_scatter.py`)
scans runtime source files under `src/`, `gui/`, and `daemon/` to catch newly
scattered policy, safety, clinical, legal, or security patterns outside the
central policy module group (`policy/`, `src/wgsextract_cli/policy/`,
`daemon/internal/policy/`, `gui/app/shared/policy.ts`):

- Regional clinical-laboratory accreditation wording (e.g. `CLIA/CAP`)
- Hardcoded `"not a diagnosis"` clinical prose outside ratcheted metadata
- Hardcoded string-literal `DISCLAIMER`, `ADVISORY`, `LICENSE_NOTE`,
  `TERMS_NOTICE`, or `DISCLOSURE` constants
- Stale `wgsextract.github.io` hosts and hardcoded external-tool URLs
  (`hirisplex.erasmusmc.nl`, `gene.iobio.io`)
- Hardcoded protection / Y-DNA sex-gate error codes (`lab_file_protected`,
  `no_y_chromosome`, `y_sex_forced`, `y_sex_unknown`)
- `Content-Security-Policy` definitions outside the central HTTP/auth header
  emitters and standalone offline HTML report templates

The script also verifies that every allowlisted file still exists and still
needs its entry so ratcheted legacy sites shrink over time and never go stale.
