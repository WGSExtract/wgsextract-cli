## Changed

- `ancestry admixture --paint` runs chromosome painting faster by avoiding repeated small-array allocations in the forward-backward HMM and evaluating the generation grid in one pass ([#2297, faster test suite and chromosome painting](https://github.com/WGSExtract/wgsextract-cli/issues/2297)).
