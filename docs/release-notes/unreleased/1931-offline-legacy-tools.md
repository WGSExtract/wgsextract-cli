## Fixes

- Ensembl `vep run` no longer reads implicit `vep.ini` or `VEP_*` settings
  that can add online annotations. Pass intended local options explicitly
  with `--vep-args`.
- `vcf pharmcat` now refuses incomplete pipeline releases instead of letting
  PharmCAT fetch missing files itself. `--download` still fetches the verified
  public reference.
