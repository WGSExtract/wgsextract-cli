## Fixes

- The standalone uninstallers leave shared Pixi installations and user data alone, protect shell-profile permissions, and refuse unsafe paths. The Windows uninstaller uses the recorded Pixi layout, including custom locations.
- Standalone source bootstrapping on Windows retries network requests and stages the archive before publishing it. Both installers accept `--archive-sha256` to verify an archive against a trusted digest.
