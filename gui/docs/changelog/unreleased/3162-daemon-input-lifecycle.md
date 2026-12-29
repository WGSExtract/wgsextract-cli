## Fixed

- Asset requests no longer hang on named pipes, and requests for directories or other non-file assets return not found.
- macOS library scans keep filesystem recall policy changes on a dedicated thread and retire that thread if its previous policy cannot be restored.
- Network-cost detection no longer reuses an already completed probe when a new request arrives.
- FASTQ inspection rejects empty read identifiers, and VCF inspection reads exact contig keys without confusing quoted descriptions for metadata fields.
- Problem report previews show an alert above the report when a batch file is unavailable or exceeds 16 MB, so its sample names could not be collected for redaction. Check these reports before sharing them.
