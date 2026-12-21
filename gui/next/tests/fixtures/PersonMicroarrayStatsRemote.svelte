<script lang="ts">
  import { setDesktopLocation } from "../../src/desktop-location.ts";
  import type { SavedResult } from "../../src/guided/saved-results-fetch.ts";
  import type { GenomeFile } from "../../src/library.ts";
  import PersonMicroarrayStats from "../../src/routes/library/PersonMicroarrayStats.svelte";

  let { file, saved }: { file: GenomeFile; saved: { file: GenomeFile; job: SavedResult }[] } = $props();
  setDesktopLocation({ installed: true, remote: () => true, settings: () => undefined });
</script>

<PersonMicroarrayStats files={[file]} {file} {saved} select={() => {}} showSource={false} showFileFacts={false} />
