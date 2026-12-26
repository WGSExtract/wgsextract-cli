## Fixed

- On Windows, uninstalling after Setup could leave installed tools behind because
  the app was still using them. Uninstall now stops the tools first and removes
  the files Setup created, leaving unrelated files alone.
