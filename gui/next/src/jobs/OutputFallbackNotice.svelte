<script lang="ts">
  import StateNotice from "../components/StateNotice.svelte";
  import { message } from "../locale.ts";
  import AllowFolderShortcut from "../settings/AllowFolderShortcut.svelte";
  import type { Job } from "./api.ts";

  let { fallback, saved }: { fallback: NonNullable<Job["output_fallback"]>; saved: boolean } = $props();
  let labAllowed = $state(false);
</script>

<StateNotice
  kind="info"
  title={fallback.reason === "not_allowed"
    ? message("next.jobs.labFolderNotAllowed", { folder: fallback.lab_folder })
    : message("next.jobs.labFolderNotWritable", { folder: fallback.lab_folder })}
>
  {#snippet description()}
    {#if saved}
      <p>{message("next.jobs.savedInFolder", { folder: fallback.destination })}</p>
    {:else}
      <p>{message("next.ui.jobs.alternateOutput.output-folder")}: <bdi>{fallback.destination}</bdi></p>
    {/if}
  {/snippet}
  {#snippet actions()}
    {#if fallback.reason === "not_allowed" && !labAllowed}
      <AllowFolderShortcut
        defaultPath={fallback.lab_folder}
        label={message("next.jobs.allowLabFolder")}
        onAllowed={(folder) => {
          labAllowed = folder === fallback.lab_folder;
        }}
      />
    {/if}
  {/snippet}
</StateNotice>
