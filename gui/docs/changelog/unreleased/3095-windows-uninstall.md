## Fixed

- On Windows, uninstalling after Setup could leave installed tools behind because
  the app was still using them. Uninstall now stops the tools first and removes
  the files Setup created. After an upgrade from an older version, it leaves
  shared Pixi folders and their PATH entries alone.
- Windows Setup now stops rather than installing tools in a shared folder
  when it cannot create a private one.
