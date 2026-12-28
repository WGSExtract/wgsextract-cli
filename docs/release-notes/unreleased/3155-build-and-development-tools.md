## Fixes

- Development annotations now report failed queue requests, preserve a dismissed queue and any new draft, reject malformed custom commands at startup, and stream oversized HTML without buffering the entire response.
- Release catalog generation no longer reuses entries that require a newer app. Rolling catalog updates preserve entries and app compatibility; the release workflow reports any skipped update and supports an explicit removal override. Reference N-count generation rejects unknown requested names without rewriting the table, and GIAB qualification accepts valid contig metadata in any field order.
- The synthetic FASTQ archive benchmark no longer requires 30 GiB of free space. The local fuzz harness starts after the daemon migration and rejects nonpositive failure limits.
