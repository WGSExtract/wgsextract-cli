## Fixes

- HTTP downloads, metadata checks, and range reads now share the same redirect protections. Cancelling a download also interrupts DNS, TCP, and TLS setup, and HTTP downloads no longer require curl.
- Local HTSlib commands no longer fetch remote CRAM references implicitly. Explicit HTTP(S) inputs still work when network mode permits bulk reads.
