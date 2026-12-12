## Fixed

- Open job event streams no longer hold workspace-use locks or block moving the
  Users Workspace or storage folders, and now close cleanly when a workspace
  move starts
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
- Job event watchers now use exponential backoff with bounded retries on server
  errors or stream closes, reconcile finished jobs over HTTP, and clean up
  missing watchers
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
- Native desktop Update and Uninstall menu commands now ignore overlapping
  clicks while an update or uninstall workflow is already running
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
- Tool forms no longer clear checked preflight state or flicker the Start
  button on unrelated background library refreshes, and active job result pages
  preserve the running view and live log across transient poll failures
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
- Toggling Allow removals before the job server starts no longer shows a false
  restart warning, saved-result lookups tolerate individual missing or failed
  historical jobs with per-request timeouts, native file pickers no longer time
  out after five minutes, and Remote Access now includes a Try again button on
  load errors
  ([#2648](https://github.com/WGSExtract/wgsextract-cli/issues/2648)).
