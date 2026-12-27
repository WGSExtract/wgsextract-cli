## Fixes

- Native DeepVariant now stops if an intermediate file loses records between
  steps, or if the hidden `.wgse-count` file that would show the loss is
  missing. An interrupted `call small --caller deepvariant` repeats a step
  whose count files are gone. If you run the steps of `wgse-deepvariant`
  yourself, copy the `.wgse-count` files with the data, and pass
  `--allow_missing_record_counts=true` only for files from an older version ([#3087, incomplete intermediate files](https://github.com/WGSExtract/wgsextract-cli/issues/3087)).
