<script lang="ts">
  import { onMount } from "svelte";
  import { setDesktopLocation } from "../../src/desktop-location.ts";
  import type { SavedResult } from "../../src/guided/saved-results-fetch.ts";
  import type { GenomeFile } from "../../src/library.ts";
  import PersonMicroarrayStats from "../../src/routes/library/PersonMicroarrayStats.svelte";

  let { file, history }: { file: GenomeFile; history: Promise<{ file: GenomeFile; job: SavedResult }[]> } = $props();
  let saved = $state<{ file: GenomeFile; job: SavedResult }[]>([]);
  let loading = $state(true);
  onMount(() => {
    void history.then((results) => {
      saved = results;
      loading = false;
    });
  });
  setDesktopLocation({ installed: true, remote: () => true, settings: () => undefined });
</script>

<PersonMicroarrayStats files={[file]} {file} {saved} {loading} select={() => {}} showSource={false} />

<p id="after-remote-stats">Following content</p>
