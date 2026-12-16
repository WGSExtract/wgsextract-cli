## Changed

- Library **Review fix** now queues **Sort and index** inline as a non-overwriting sorted copy for blocked VCF, gVCF, and BCF files (such as uncompressed VCFs whose compressed copy already exists) instead of navigating away to a separate tool form, so several files can be queued in sequence from the same dialog with live queued, running, and completion status and inline online-only confirmation.
