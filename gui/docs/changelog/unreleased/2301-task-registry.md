## Added

- Added a **Tasks** page to the New interface that lists everything WGS
  Extract can do in goal groups (sharing with DNA-testing and genealogy sites,
  lineage and ancestry, health and medicines, checking and tidying, making new
  files, specialist and advanced). Its search also finds Classic page names,
  such as *Generate dFASTA* and *yFull*. Capabilities that were only in the
  command line, such as variant lookup, FASTQ archives, private Y variants,
  runs of homozygosity and comparing two personal reports, now have tasks too.
- Each person now has a Tasks page with only the tasks that fit their files,
  reached from **More tasks for *name*** at the bottom of the person page.
- Health and medicine tasks are listed after a one-time acknowledgement that
  their results are for research, not diagnosis.

## Changed

- The person page keeps its summary and shows a short list of the most used
  tasks for that person's files, with the file already chosen.
- Task pages replace the All tools catalog: each task keeps today's forms, and
  the microarray, Convert and haplogroup pages keep their guided layout with the
  full form under a collapsed **All options** section.
- New interface addresses moved: `/next/tasks` and
  `/next/task/<task>/<person>/<file>` replace `/next/tools`, `/next/tools/<tool>`,
  `/next/dna-test`, `/next/convert` and `/next/ancestry`; the Gene page is at
  `/next/gene` and installed programs at `/next/programs`. Old bookmarks to
  these pages no longer open them.
