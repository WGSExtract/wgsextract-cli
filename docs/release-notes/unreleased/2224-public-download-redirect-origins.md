## Fixes

- Scoped public downloads (`data get aadr`, `data get pharmgkb`, and GitHub release
  downloads) now include their upstream S3/CDN redirect origins so HTTP 303/302
  redirects succeed instead of being blocked. Refused requests now report the
  blocked `scheme://host[:port]` origin (without paths, query strings, or
  credentials) or the specific policy violation.
