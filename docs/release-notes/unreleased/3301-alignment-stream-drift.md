## Fixes

- Human read alignments from a pipe now warn that the result cannot be reused or replaced in the same output folder, matching pet alignments.
- Same-input alignment reruns check for input changes before replacing the earlier alignment, preserving it and its indexes if an input changes during mapping.
