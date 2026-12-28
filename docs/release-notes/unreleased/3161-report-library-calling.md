## Fixes

- My Genomes recognizes BGZF gVCFs and short microarray exports, tolerates damaged gzip headers, unsupported ZIPs and disappearing indexes, and closes directory and file handles after scans.
- Personal reports handle missing callability evidence and damaged confidence tables without crashing, and keep medication and panel evidence attached to the selected run.
- Forced VEP reruns remove obsolete warning reports. Variant calling preserves the original tool error when a pipe or record parser fails afterward, cleans up partial pipe and temporary-file setup, preserves active DeepVariant regions during dry runs, and checks required postprocessing memory before starting any calling stages, while allowing completed results to be kept. Delly accepts relative paths containing spaces.
- Reusing a depth-bin report no longer reads the same file twice.
