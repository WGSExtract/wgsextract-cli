## Changed

- When paired reads are aligned or realigned with BWA on the CPU and
  samblaster, WGS Extract now uses smaller sort buffers with samtools 1.17
  or newer if estimated memory exceeds available RAM. Sorting may use more
  temporary files and take longer. This does not change the alignments or
  override a numeric sort budget you set. A run can still need more RAM
  than is available
  ([#2976](https://github.com/WGSExtract/wgsextract-cli/issues/2976)).
