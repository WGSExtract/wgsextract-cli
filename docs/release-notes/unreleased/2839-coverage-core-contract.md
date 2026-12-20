## Changed

- Coverage summaries, chromosome rows and library sex evidence now reject unknown
  properties in development-time contract checks and at the Python coverage-query
  bridge. Required fields and existing types are unchanged. Duplicate nested JSON
  keys at that bridge are rejected too. Native receipt and library enrichment
  continue without runtime schema validation; their response bytes are unchanged.
  Coverage-query summary bytes, including explicit empty and zero values, remain
  unchanged for valid producer output.
