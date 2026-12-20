## New

- `call cnv` now supports **CNVpytor** (`--caller cnvpytor`, short-read WGS
  read depth with optional `--vcf-input` BAF/LOH and `--bin-size`) and
  **Spectre** (`--caller spectre`, long-read ONT/PacBio CNVs via `mosdepth`
  with optional `--vcf-input` SNVs for LOH), mirroring `call sv` with
  automatic long-read detection (`--ont`, `--pacbio`, `--long-read`) and
  `call all --cnv-caller`. Install the opt-in environments with
  `wgsextract tools install cnvpytor` or `wgsextract tools install spectre`.
