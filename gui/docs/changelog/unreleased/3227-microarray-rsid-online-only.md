## Fixed

- Microarray rsID searches no longer download online-only reference tables, and no
  longer report an rsID as not found when the table can't be read.
- Microarray rsID matches now report an unavailable search instead of coordinates
  when a gzip checksum or truncation error has already been detected. Searches
  still stop at the first match and do not validate unread table data.
