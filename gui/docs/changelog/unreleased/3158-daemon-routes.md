## Fixed

- Keep tool and reference inventories fresh when runtime folders or configuration layers change during a check. Report current runtime capabilities without restarting the app.
- Honor Stop requests made just as an action starts, and reject file-state requests for a workspace that changed while the request was being read.
- Keep duplicate-folder settings changes consistent with saved settings, and count hard-linked files only once in storage totals.
- Report failed library scan processes and incomplete download replies as errors. Reject malformed browse queries and handle very large job-list page limits without crashing.
- Check UI availability without opening special files. Bundle pickers now ask you to extract archives before selecting the bundle folder or its manifest.
