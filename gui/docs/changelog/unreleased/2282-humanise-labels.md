## Changed

- Mapped every operation, schema field and enum value in the New UI through the
  localized string catalog (including established sequencing platform and build
  names) and failed closed to generic labels instead of showing raw identifiers
  or CLI help text (#2282).
- Labelled fields that several tools share by what they do in each tool, for
  example the Y-DNA option that bypasses the female-sample safeguard, and kept
  the safety warnings, such as the haplogroup bias of assuming reference bases,
  in localized help (#2282).
- Kept the restrictions and caveats from each tool's command-line help in the
  New UI field help, for example that treating missing pharmacogene positions as
  reference is only for whole-genome variant files and can't be combined with a
  matching alignment (#2282).
