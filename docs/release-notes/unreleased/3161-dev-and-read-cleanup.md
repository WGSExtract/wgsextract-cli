## Fixes

- Development benchmarks reject incomplete mate pairs and malformed dataset manifests, no longer apply the profile's region to datasets marked unsafe for region restriction, and include a target for single-base intervals. Failure reports read only a bounded tail of large logs.
- Fake data uses canonical full-size chromosome lengths, checks only the tools and disk space it needs, and removes intermediate alignment files after FASTQ conversion failures.
- Read conversion reports empty FASTQ names as input errors, finds Y and mitochondrial contigs in unindexed consensus FASTA files, and closes child processes and pipes after interrupted reads or writes. Quality binning refuses to publish results if the input file changed during the run.
