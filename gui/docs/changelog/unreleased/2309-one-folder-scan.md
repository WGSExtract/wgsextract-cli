## Changed

- Add has one **Scan a folder**. When its quick scan stops at a folder,
  entry or file limit, **Scan deeper** scans the whole folder in the
  background, with progress and **Cancel scan**. The scan skips symbolic
  links and says how many it skipped. On Windows, online-only files are
  listed, unticked, without being downloaded
  ([#2309, one folder scan](https://github.com/WGSExtract/wgsextract-cli/issues/2309)).

## Removed

- The separate **Find genome files in a folder** action; **Scan a folder**
  covers it
  ([#2309, one folder scan](https://github.com/WGSExtract/wgsextract-cli/issues/2309)).
