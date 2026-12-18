"""Print the newest published stable CLI tag for Install Lab's upgrade source.

GitHub's latest release can be a data release, not a CLI. Reuse the release
publisher's paginated lookup and vX.Y.Z grammar, but require an ASCII tag to
match the installer and a matching release before running an upgrade.
"""

from __future__ import annotations

import argparse
import sys

from scripts.ci_release_latest import LookupFailed, published_tags, version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/repository")
    args = parser.parse_args(argv)
    try:
        releases = {
            parsed: tag
            for tag in published_tags(args.repo)
            if tag.isascii() and (parsed := version(tag)) is not None
        }
        if not releases:
            raise ValueError("No published stable vX.Y.Z CLI release found")
    except (LookupFailed, ValueError) as exc:
        print(f"::error::{exc}. Not running the CLI upgrade.", file=sys.stderr)
        return 1
    print(releases[max(releases)])
    return 0


if __name__ == "__main__":
    sys.exit(main())
