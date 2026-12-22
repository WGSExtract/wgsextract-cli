## Added

- Add an **Ideogram** toggle button after **Snapshot** in the IGV Genome Viewer,
  render an unbanded chromosome overview bar even when cytobands are absent, and
  show cytoband hover tooltips when cytobands are installed and the ideogram is
  visible ([#2940](https://github.com/WGSExtract/wgsextract-cli/pull/2940)).
- Add a track toggle bar above the IGV canvas to show or hide individual tracks
  in place and a **+ Add track** modal to append BAM, CRAM, VCF/gVCF, cFASTA,
  BED, bedGraph, or bigWig tracks live from available local libraries
  ([#2940](https://github.com/WGSExtract/wgsextract-cli/pull/2940)).

## Changed

- Move the four resource status pills inline to the right of the IGV viewer
  status line, shorten the navigation help text, and keep the toolbar locus box
  updated continuously while panning or zooming
  ([#2940](https://github.com/WGSExtract/wgsextract-cli/pull/2940)).
