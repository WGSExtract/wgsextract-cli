"""Messages for the reads commands."""

CLI_HELP = {
    "cmd_reads": "Align, realign, basecall, convert, sort, index, merge, split, subset, repair and archive reads.",
    "cmd_convert": "Convert reads between CRAM, BAM, paired FASTQ, and queryname-sorted unaligned BAM (uBAM).",
    "cmd_basecall": "Basecall Nanopore POD5 signal with ONT's Dorado (optional; install it yourself) into an unaligned BAM that keeps the MM/ML methylation tags and feeds `reads align --r1`. Picks the GPU (Apple silicon, else NVIDIA) or CPU, downloads hac/sup models into the wgsextract cache, and can re-basecall only a panel's reads with sup.",
    "cmd_archive": "Compress one or two FASTQ files into a byte-exact archive.",
    "cmd_restore": "Restore and verify plain FASTQ bytes from an archive.",
    "cmd_split": "Split a FASTQ by mate, lane or run.",
}
