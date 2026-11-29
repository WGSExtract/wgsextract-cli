# Run and troubleshoot advanced analyses in the app

1. Switch to [Advanced mode](modes.md) to see additional options and workflow pages.
2. Select your input in the appropriate analysis page. Use the **VCF** page
   for working with variant files and **Workflows** for multi-step runs.
   The [analysis guide](../../docs/advanced-analysis.md) explains when to
   call, annotate, phase, impute, type or use a research panel, with CLI
   examples for tools that aren't exposed in the app.
3. Check the reference build and the command's required files. The
   [Reference Genomes](reference-genomes.md) and
   [Reference Data](reference-data.md) pages let you inspect local resources
   before deciding whether to install more.
4. After the run, open the result summary or **View Card** when available.
   Read the warnings even if the run completed: a completed run can still
   have a no-call or incomplete coverage.

If a message has a **Troubleshooting guide** link, click it to open the
corresponding public help page in your system browser. The app does not fetch
the page to display the link, and the URL does not contain your data. If
[Network mode](privacy.md) is off, use the code shown in the result to look it
up in the [troubleshooting guide](../../docs/error-codes.md) later.
