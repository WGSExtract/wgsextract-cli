## Fixes

- Reference-library cleanup removes interrupted annotation index downloads, and FASTA lookup skips directories with reference filenames.
- Preflight refreshes reference recommendations after catalog changes, counts CADD data and index downloads separately, and respects the PacBio flag when selecting an SV caller.
- Library scans preserve spaces in folder names. Malformed coverage receipts, scan requests and report sections return structured errors instead of internal failures. Variant TSV queries enforce their size limit in UTF-8 bytes.
