## Changed

- `annotate vep --add-chr` now uses a compressed temporary VCF instead of a plain-text copy, without changing the chromosome rewrite ([#1125, VEP temporary files](https://github.com/WGSExtract/wgsextract-cli/issues/1125)).
- VEP now writes its result in a private staging directory on the output volume. With a separate temporary volume, this avoids copying the completed result between volumes; final result, index and report names are unchanged. A hidden `.wgse_stage_*` directory can remain beside the destination, rather than in the configured temporary directory, if WGS Extract is force-killed. A still-running VEP can keep writing into that hidden folder.
