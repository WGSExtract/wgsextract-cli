## Fixes

- Google's DeepVariant image and Parabricks now use the PacBio model when
  every read group says its reads are HiFi (`READTYPE=CCS`). DeepVariant
  stops if any read group is PacBio CLR subreads, even with `--pacbio`, because
  it has no model for them. If read groups name no type, it asks for `--pacbio`.
  `tools ready` reports the same model or refusal.
- `reads align` and `reads realign` now record `READTYPE=SUBREAD` for
  `--platform clr` and `READTYPE=CCS` for `--platform hifi` in the read group.
  Alignments of CLR FASTQs made by earlier versions don't have it: don't use
  `--pacbio` with them.
