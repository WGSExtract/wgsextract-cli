## Fixes

- `reads realign` reports why it skipped bwa-mem3 only for the plan it uses, even if available memory drops and it has to extract FASTQs before aligning ([#3202, realign memory note](https://github.com/WGSExtract/wgsextract-cli/issues/3202)).
