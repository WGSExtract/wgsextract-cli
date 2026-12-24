## Fixed

- Uninstalling the app no longer deletes files through symbolic links or
  Windows junctions. The uninstaller reports folders it could not remove.
  On Windows, the uninstaller removes recognized Setup files and lists
  what it kept. Shared Pixi installations, personal files and MSYS2 home
  folders no longer prevent removal of the application or deletion of
  workspace data you chose to remove.
- A locked file no longer prevents a later uninstall from recognizing a
  Pixi environment. Windows removes Python bytecode from recognized
  packages. If Setup cannot record all installed files, it warns and continues.
- Uninstalling after an update runs the updated app's cleanup steps, even if
  you never opened it. It used to run the older version's copy, which could
  delete whole folders that also held your own files.
