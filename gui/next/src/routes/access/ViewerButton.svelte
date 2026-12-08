<script lang="ts">
  import { ScanLine } from "@lucide/svelte";
  import OnlineOnlyDialog from "../../components/OnlineOnlyDialog.svelte";
  import { accessText } from "./text.ts";
  import { approveOnlineOnlyTrack, type OpenViewer, type ViewerEntry } from "./viewer.ts";

  let {
    entry,
    open,
    small = false,
    label,
  }: {
    entry: ViewerEntry;
    open: OpenViewer;
    small?: boolean;
    label?: string;
  } = $props();
  const t = accessText.viewer;
  let dialog = $state<HTMLDialogElement>();
  let opener: HTMLElement | undefined;

  function trigger(button: HTMLElement) {
    if (entry.file?.status === "online_only") {
      opener = button;
      dialog?.showModal();
      return;
    }
    open(entry, button);
  }
</script>

<button
  type="button"
  class="ui-button"
  data-size={small ? "small" : undefined}
  aria-label={t.viewFile(entry.name)}
  title={label ? entry.name : undefined}
  onclick={(event) => trigger(event.currentTarget)}
>
  <ScanLine size={16} aria-hidden="true" />{label ?? t.view}
</button>
{#if entry.file?.status === "online_only"}
  <OnlineOnlyDialog
    bind:dialog
    name={entry.name}
    confirm={() => opener && open(approveOnlineOnlyTrack(entry), opener)}
  />
{/if}
