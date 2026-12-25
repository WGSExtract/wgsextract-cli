## Changed

- On Linux, repeated checks of a large download on a local exFAT drive can
  reuse its checksum during one run when the drive supports file leases
  and write notifications. WGS Extract checks the file again after a write,
  while another program has it open for writing, or if it cannot confirm the
  file's identity
  ([#3046, download verification](https://github.com/WGSExtract/wgsextract-cli/issues/3046)).
