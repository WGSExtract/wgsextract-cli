<script lang="ts">
  import { setDesktopLocation } from "../../src/desktop-location.ts";
  import SourceField from "../../src/guided/SourceField.svelte";
  import SourceSummary from "../../src/guided/SourceSummary.svelte";
  import DownloadConsent from "../../src/jobs/DownloadConsent.svelte";
  import type { DownloadConsent as Consent } from "../../src/jobs/consent.ts";
  import type { GenomeFile } from "../../src/library.ts";
  import SequencingOverview from "../../src/routes/learn/SequencingOverview.svelte";
  import AllowFolderShortcut from "../../src/settings/AllowFolderShortcut.svelte";
  import SetupLog from "../../src/settings/SetupLog.svelte";
  import WorkspaceMove from "../../src/settings/WorkspaceMove.svelte";

  setDesktopLocation({ installed: true, remote: () => false, settings: () => undefined });
  const file: GenomeFile = { id: "file", name: "sample.vcf", tag: "VCF", size_gb: 1, status: "ready" };
  const consent: Consent = {
    origins: [],
    folders: [],
    files: [],
    downloadBytes: 1,
    mode: "full",
    approval: "fixture",
  };
  const ignore = () => undefined;
</script>

<div data-case="source-field">
  <SourceField input="" accepts={() => true} hint="" regionLabel="Fixture" people={[]} unassigned={[]} />
</div>
<div data-case="source-summary"><SourceSummary {file} /></div>
<div data-case="setup-log"><SetupLog log="fixture" /></div>
<div data-case="allow-folder"><AllowFolderShortcut onAllowed={ignore} /></div>
<div data-case="workspace-move"><WorkspaceMove workspace="/fixture" /></div>
<div data-case="download"><DownloadConsent {consent} dismiss={ignore} accept={ignore} /></div>
<div data-case="analysis-download"><DownloadConsent {consent} dismiss={ignore} accept={ignore} analysis /></div>
<div data-case="learn-diagram"><SequencingOverview /></div>
<div data-case="explicit"><SourceSummary {file} label="Fixture label" /></div>
