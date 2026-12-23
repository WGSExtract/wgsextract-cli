## Changed

- On ARM64, streamed alignment writes BAMs faster during sorting and
  duplicate marking. The records are unchanged. In tests on public HG002
  reads, the files were 2.4–3.0% larger.
