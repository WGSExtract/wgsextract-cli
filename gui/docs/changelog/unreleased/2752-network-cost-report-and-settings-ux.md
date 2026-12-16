## Added

- Added a **Report issue** link in the New UI left sidebar that navigates to
  Settings and expands the Problem report section automatically.

## Changed

- Embedded the About details (versions, license, repository link, update
  status, and Copy versions) and **Computer name** directly inline inside
  Settings instead of hiding them behind an Open About dialog and disclosure.
- Tightened Problem report and Settings error alerts so every failure states
  why it happened and offers direct recovery actions (such as copying the
  report text or opening the GitHub new-issue page).

## Fixed

- Fixed Linux connection cost detection in the desktop daemon so wired Ethernet
  and Wi-Fi hosts without NetworkManager (such as `systemd-networkd` / `iwd`,
  including alongside Tailscale tunnels) are detected as Full instead of
  falling back to Low data, while cellular and USB-tether uplinks remain Low
  data.
- Fixed **Open draft on GitHub** in separately authenticated desktop-bridge
  browser sessions (such as viewing a local desktop daemon over Tailscale or a
  reverse proxy where the browser origin is non-loopback while remaining a
  desktop session) to open the allowlist-validated draft URL in a new
  `noopener,noreferrer` browser tab instead of failing on host-side `xdg-open`,
  while keeping the daemon's `desktop_only` guard intact for ordinary remote
  sign-in sessions.

## Removed

- Removed the placeholder **Phone access** sidebar item and `/next/phone`
  notice page while keeping Genome viewer and remote-browser sign-in intact.
