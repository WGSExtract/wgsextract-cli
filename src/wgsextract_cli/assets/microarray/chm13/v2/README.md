# CHM13 v2 coordinate asset

Generated coordinate metadata, not sample genotypes or manufacturer probe
definitions. The installed marker-only template union and pinned AADR v66.p1
panels provide 2,991,181 GRCh37/rCRS sites: every CombinedKit v5 template
(`CHM13_V2_FORMATS`), with FTDNA_V1_Affy and 23andMe_V2 lifted from NCBI36 and
FTDNA's Y files and SelfDecode (MT excepted: rCRS on both builds) from GRCh38,
all with reference bootstrap v1's Ensembl chains (#2609). Existing template/AADR provenance
applies to those inputs; upstream reference, chain and marker checksums are
recorded in `manifest.json`.

The source-allele census covers all 1,233,013 pinned AADR marker rows: none
has non-SNV source alleles. Vendor templates are marker-only, so their probe
types are unknown; no manufacturer indel manifest is bundled. The manifest
records sparse non-SNV exclusions and counts. User-provided known I/D/non-SNV
markers are separately counted and always no-called by the SNP-only T2T path.

The supported references are CHM13v2.0 with its **original MT**: the masked-Y
analysis set (`chm13v2.0_maskedY.fa.gz`, MD5
`bd90ddb80c86af7fcfeefe7a0909b175`), whose 25 primary sequence signatures match
the public AnVIL HG00096 CRAM, and the official release (`chm13v2.0.fa.gz`),
identical except that its chrY PARs are not masked. The manifest lists both
chrY MD5s. Other reference variants are not interchangeable.

* `chm13-sites-*.bin.gz`: bounded delta/varint source-sorted coordinates,
  reciprocal status, orientation, REF diagnostics and native lookup permutation.
  Compressed SHA256:
  `2a5b4990a70888714d92c3f8f9412f13721e5d7bbff81170101b0c850f9898c9`.
  The file name's `v1` is the codec version, unchanged since the v1 asset.
* `mt-alignment-*.fa.gz`: pinned rCRS/original-CHM13 sequences and the
  origin-normalized mitochondrial alignment. Coordinates map back to the real
  native circular origin; ambiguous/N/gapped pairs are not called.
* `manifest.json` and `manifest.json.sha256`: input provenance, exact reference
  profile, PARs, codec limits and both compressed/decoded integrity records.

The independent GRCh38 reciprocal eligibility table is developer validation
output and is intentionally not packaged. Regeneration is documented in
`docs/microarray-chm13.md`; no runtime download, database or writable cache is
used. Marker-only IDs do not certify every vendor probe as an SNV.
