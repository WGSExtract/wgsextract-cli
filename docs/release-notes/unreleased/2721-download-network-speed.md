## New

- Download commands (`ref download`, `ref library`, `library examples --download`,
  and other HTTP/HTTPS resource downloads) now display live network transfer
  speed alongside bytes transferred on the terminal progress line and in
  progress events (`bytes_per_second`), computed over freshly received bytes
  so resumed downloads do not inflate speed and expiring cleanly on stalls.
