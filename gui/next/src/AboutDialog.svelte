<script lang="ts">
  import { onMount } from "svelte";
  import AboutContent from "./AboutContent.svelte";
  import { aboutVersions, formatVersionsForCopy, refreshLocalAboutVersions } from "./about.ts";
  import type { DesktopSettings } from "./settings/api.ts";
  import type { UpdateResult } from "./settings/updates.ts";
  import { text } from "./strings.ts";
  let {
    demo = false,
    settings,
    update,
    checkUpdate,
    refresh,
    close,
  }: {
    demo?: boolean;
    settings?: DesktopSettings;
    update?: UpdateResult;
    checkUpdate?: () => void;
    refresh?: (patch: Partial<DesktopSettings>) => void;
    close: () => void;
  } = $props();
  let dialog: HTMLDialogElement;
  let closed = false;
  let copyStatus = $state<"copied" | "failed">();
  const versions = $derived(aboutVersions(settings, update?.currentVersion));

  onMount(() => {
    dialog.showModal();
    if (demo || !refresh || settings?.cliVersion) return;
    const controller = new AbortController();
    void refreshLocalAboutVersions(controller.signal).then((fresh) => {
      if (fresh && !controller.signal.aborted) refresh(fresh);
    });
    return () => controller.abort();
  });

  function dismiss() {
    if (closed) return;
    closed = true;
    if (dialog.open) dialog.close();
    close();
  }

  async function copyVersions() {
    try {
      await navigator.clipboard.writeText(formatVersionsForCopy(versions));
      copyStatus = "copied";
    } catch {
      copyStatus = "failed";
    }
  }
</script>

<dialog bind:this={dialog} class="library-dialog about-dialog" aria-labelledby="about-title" onclose={dismiss}>
  <header><h2 id="about-title">{text.aboutTitle}</h2></header>
  <div class="library-dialog-body">
    <AboutContent {settings} {update} {checkUpdate} onNavigate={dismiss} {copyStatus} />
  </div>
  <footer>
    <button type="button" class="ui-button push-start" onclick={copyVersions}>
      {text.aboutCopyVersions}
    </button>
    <button type="button" class="primary" onclick={dismiss}>{text.done}</button>
  </footer>
</dialog>
