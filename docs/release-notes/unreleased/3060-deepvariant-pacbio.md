## Fixes

- Google's DeepVariant image and Parabricks now use the PacBio model when
  WGS Extract detects HiFi reads. DeepVariant stops on detected PacBio CLR
  subreads because it has no model for them. `tools ready` reports the same
  model or refusal.
