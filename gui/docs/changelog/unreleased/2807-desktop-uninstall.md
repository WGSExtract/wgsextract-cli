## Fixed

- Uninstalling the app could leave tools behind because the uninstaller could not find the files created during setup. Setup and uninstall now use the same app data folder.
- Tool checks in the app could leave package index files in a shared cache folder that uninstall did not remove. They now use the app's own storage.
