# Sex-averaged genetic map

Cumulative centimorgans along each autosome on GRCh38 (`hg38.tsv`), GRCh37
(`hg19.tsv`) and T2T-CHM13v2.0 (`t2t.tsv`), for `qc segments`. `position` is the
number of bases to the left of the point.

Source: crossover rates (`cMperMb`) in `data/maps/maps.mat.tsv` and
`maps.pat.tsv` of Pálsson et al., *Complete human recombination maps*, Nature
639, 700–707 (2025), data release v1.0.0,
<https://doi.org/10.5281/zenodo.14025565>, by deCODE genetics. The rates come
from Halldórsson et al., Science 363, eaau1043 (2019),
<https://doi.org/10.1126/science.aau1043>. Zenodo lists the data release under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The article itself
is under CC BY-NC-ND 4.0; nothing is taken from it.

Changes made by WGS Extract:

- The maternal and paternal rates of each 1 Mb GRCh38 window are averaged and
  summed to cumulative cM at the window edges. A last window that runs past the
  chromosome's end is cut there.
- GRCh37 edges are lifted with Ensembl's GRCh38 to GRCh37 chain, and CHM13 edges
  with the T2T consortium's GRCh38 to CHM13 chain (CC0). An edge in unaligned
  sequence moves to the nearest aligned base within 500 kb. Edges that would run
  backwards are dropped, so an inversion is crossed in one step.

The source has no X chromosome crossover rates. Regenerate the files with
`scripts/build_genetic_map.py`.
