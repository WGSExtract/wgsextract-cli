## Fixed

- Review backups and preview updates publish without sharing staging files or exposing partial pages. Failed feedback saves remove temporary files, and the hosting updater checks the deployed revision before switching to main.
- Review-note imports validate notes before saving; cancelling annotation cancels the active gesture, and exports release their download URLs.
- Desktop setup passes the selected daemon to its smoke launcher and retries ambiguous shutdown timeouts. Release-pin updates stage changes before publication.
- Windows validation forwards custom broker settings, rejects empty cycle counts, enforces uninstall stream deadlines, excludes invoking processes from cleanup, and verifies the ARM64 uninstaller exception.
