## New

- The HTTP job server keeps a configurable minimum of recent jobs and prunes
  older history above a storage target. Records needed for saved outputs,
  linked reruns and resumable jobs are preserved, along with user output
  files ([#2101, job history retention](https://github.com/WGSExtract/wgsextract-cli/issues/2101)).
