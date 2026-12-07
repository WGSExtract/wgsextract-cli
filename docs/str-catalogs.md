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
Conversion preserves the interval, motif and ID in a temporary native
catalog; it never edits your file. Caller-specific features such as compound
graphs, off-target regions and multiple BED motifs remain usable in their
native caller but cannot be converted.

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
