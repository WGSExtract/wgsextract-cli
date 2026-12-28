# Custom STR catalogs

Use the same `--catalog` file with `wgsextract health repeats` on short or long
reads. ExpansionHunter JSON is the recommended portable format. Write one
entry per locus, using a unique ID, a single interval on the input's reference
build, and a single A/C/G/T repeat motif of the form `(MOTIF)*`:

```json
[
  {
    "LocusId": "my_repeat",
    "ReferenceRegion": "chrX:147912050-147912110",
    "LocusStructure": "(CGG)*",
    "VariantType": "Repeat"
  }
]
```

Coordinates in JSON are zero-based, end-exclusive. `chrX` and `X` are
aliases; the CLI uses whichever contig is in the alignment header, preferring
an exact match. An absent contig is an error. This does not lift coordinates
between builds, and `--ref` must still match the alignment. `--loci my_repeat`
selects the same named locus with any caller. A single locus may also be
written as a JSON object without the enclosing array.

The CLI also accepts tab-separated LongTR or STRkit BED catalogs:

| Format | Columns | Same example |
| --- | --- | --- |
| LongTR | Contig, one-based start, inclusive end, motif, ID | `chrX  147912051  147912110  CGG  my_repeat` |
| STRkit | Contig, zero-based start, exclusive end, attributes | `chrX  147912050  147912110  ID=my_repeat;MOTIF=CGG` |

Use tabs in the file. A four-column BED with a bare motif is ambiguous, as
is a LongTR ID that looks like a DNA motif. STRkit and LongTR keep their own
coordinate conventions for ambiguous rows. When sharing these files across
callers, set `--catalog-format longtr` or `--catalog-format strkit`.
ExpansionHunter requires the flag for ambiguous BED rows. Unambiguous
alternatives are a named LongTR locus such as `my_repeat` or STRkit's
`MOTIF=` attribute.
Conversion preserves the interval and ID. It never edits your file.
Caller-specific features such as compound graphs, off-target regions and
multiple BED motifs remain usable in their native caller but cannot be
converted.

## When a repeat gets a disease classification

The ID selects a repeat and labels the result. It does not choose the disease
thresholds. For example, the build 38 `my_repeat` example above matches FMR1,
but naming a repeat on chromosome 1 `HTT` does not make it a test for
Huntington disease.

`health repeats` compares each call with the bundled catalog for the
alignment's build (37 or 38). The [catalog sources](../src/wgsextract_cli/commands/health/str_catalog/provenance.json)
list the versions of ExpansionHunter and STRchive used to build it.

- The chromosome must match. `chr4` and `4` are equivalent, as are supported
  RefSeq and GenBank chromosome accessions for that build.
- Both ends must match exactly after converting LongTR's one-based start to
  a zero-based start. All three callers use the same tract in the shipped
  catalogs. Partial overlap is not enough: changing the boundaries can change
  the repeat count.
- The repeat unit must have the same length and sequence, ignoring case,
  rotations and reverse complements. For example, `CAG`, `AGC` and `CTG`
  match. Every motif in a LongTR list must match a known motif for that
  repeat. Ambiguity codes match the catalog's codes, not arbitrary bases.

Before sizing a match, `health repeats` writes the motif on the reference
strand, starting at the first base of the repeat. For example, it sends
`CAG` for `AGC` at HTT and `GAA` for `TTC` at FXN. Otherwise the caller can
count the wrong number of repeats. LongTR gets each distinct motif once,
so `CAG,CTG` at HTT becomes `CAG`.

- At PHOX2B, a portable `GCG` motif becomes `GCN` for ExpansionHunter so
  it counts all four alanine codons. LongTR and STRkit keep `GCG`.
- At RFC1, the choice of motif matters. If you specify `AAGGG`, the caller
  gets `AAGGG`, not the broader `AARRG` or `MMRRG` used in the default
  catalogs. The result still reports expansion length only: the repeat
  count does not confirm which motif expanded.

If the repeat does not match or has no disease thresholds, the result shows
its measured sizes and `unclassified`. It does not count as normal or as
outside the normal range. If the caller could not size it, the status remains
`no call`. The log and personal report count unclassified repeats separately
and exclude no calls from that count.

## X chromosome copy count

By default, the sample's sex sets the copy count: male → one, female → two.
This uses `--sex` if supplied, then the sample's sex override or detected fact.
Use `--x-copies 1` for one X copy (for example 45,X), or `--x-copies 2` for two
(for example XXY). An explicit count does not require sex inference from
coverage. It does not declare a karyotype, change the sample's sex, or
support three or more X copies.

ExpansionHunter ties X and Y ploidy to the same setting. When `--x-copies`
cannot be represented by the sample's sex setting, select only non-Y loci.
STRkit can set X independently; if you also include Y loci, it still needs a
known sample sex. LongTR always treats Y loci as haploid.
