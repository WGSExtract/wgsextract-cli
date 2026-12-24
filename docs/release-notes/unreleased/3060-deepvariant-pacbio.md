## Fixes

- Google's DeepVariant image and Parabricks now use the PacBio model when
  every read group says its reads are HiFi (`READTYPE=CCS`). DeepVariant
  stops on PacBio CLR subreads because it has no model for them. If the read
  groups mix read types or name none, it stops and asks for `--pacbio`.
  `tools ready` reports the same model or refusal.
- `reads align` and `reads realign` now record `READTYPE=SUBREAD` for
  `--platform clr` and `READTYPE=CCS` for `--platform hifi` in the read group.
  Alignments of CLR FASTQs made by earlier versions don't have it: don't use
  `--pacbio` with them.
