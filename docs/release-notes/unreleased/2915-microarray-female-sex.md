## Fixes

- WGS Extract now reports Female (XX) when the X chromosome markers in a
  microarray file clearly support that result and only a small fraction of Y
  probes have calls. Previously, even one Y call could prevent a result
  ([#2915, sex detection in microarray files](https://github.com/WGSExtract/wgsextract-cli/issues/2915)).
