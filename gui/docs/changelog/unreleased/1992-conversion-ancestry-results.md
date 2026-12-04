## Added

- Next checks conversion and ancestry settings offline before a run and shows
  the output size, temporary disk space and time estimates the CLI can provide.
- Person, Convert and Ancestry pages find saved results for the current source
  file. A DNA-test kit can show ancestry estimates, not haplogroups. A verified
  recovery move keeps the original on the same disk; it is not Trash.
- Results for samples in a shared VCF stay in Jobs rather than being attributed
  to a person from the file alone. Older VCF and BCF jobs without recorded
  single-sample evidence also stay in Jobs, as do ancestry and lineage results
  from BAM or CRAM whose single-sample read groups cannot be verified.
