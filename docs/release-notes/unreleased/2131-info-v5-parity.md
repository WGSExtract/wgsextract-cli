## New

- `info --detailed` now shows more of WGS Extract v5's BAM statistics:
  a summary **Coverage** line (the Total breadth, once
  `info calculate-coverage` has run), a `*` on chrX and chrY depth (expect it
  lower than chromosomes 1-22's), and **Map Quality** (mean ± SD) and
  **Base Quality** (% of bases at Q30 and at Q20 or better), sampled from
  reads near chr1:20 Mb.
