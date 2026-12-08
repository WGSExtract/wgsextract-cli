## Changed

- Approving a job's online-only files now approves only the list the person
  was shown. The server's 409 `file_online_only` response names the files and
  adds a `digest` of the list under `online_only`, and `POST /v1/estimate`
  returns it as `online_only_digest`. Send it back as `online_only_digest`
  with `allow_online_only=1`. A job whose online-only files changed in
  between, for example a file that went online-only or a different FASTA, is
  refused again with the new list instead of running, and `allow_online_only=1`
  without the digest no longer approves anything. The digest also covers
  each reference FASTA the server couldn't confirm. The response names the
  folders or manifests that caused this in `online_only.references` (the
  estimate returns them as `online_only_references`), its 409
  `reference_unconfirmed` response carries a digest too, and a reference that
  became unconfirmed after the approval is shown again
  ([#2411, digest follow-ups](https://github.com/WGSExtract/wgsextract-cli/issues/2411)).
  Reruns, alternate output folders and analysis batches check the same way
  ([#2375, approval tied to the list shown](https://github.com/WGSExtract/wgsextract-cli/issues/2375)).
