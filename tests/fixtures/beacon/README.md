# Offline Beacon validation schemas

- Beacon v2.2.0 framework and default genomic variation model, from
  [GA4GH Beacon commit `c6558bf`](https://github.com/ga4gh/beacon/tree/c6558bf2e6494df3905f7b2df66e903dfe509500)
  (CC0; see `LICENSE`).
- VRS 1.3, the dependency reached at `https://w3id.org/ga4gh/schema/vrs/1.3/vrs.json`,
  from
  [GA4GH VRS commit `01b12e9`](https://github.com/ga4gh/vrs/tree/01b12e9440edd172762dd7d540f28e0a2f836a4e)
  (Apache 2.0; see `vrs/LICENSE`).

The JSON files differ from upstream only in final newlines. Only
referenced schemas needed by the supported aggregate record and
its response envelope are present. Tests register these schemas with
a local resolver. URLs are schema identifiers, not downloads.
