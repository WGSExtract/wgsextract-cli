## New

- Added local loopback endpoints `DELETE /v1/job-history/{id}` and
  `POST /v1/job-history/remove` to remove finished job-history records and
  logs without deleting saved output files on disk, while refusing queued or
  running jobs ([#2203, job history deletion](https://github.com/WGSExtract/wgsextract-cli/issues/2203)).
