<script lang="ts">
  import { onDestroy } from "svelte";
  import Logo from "../logo.svg";
  import { runSetup, type DesktopSettings } from "./api.ts";
  import Network from "./Network.svelte";
  import { settingsText as t } from "./strings.ts";
  let { settings, changed, refresh }: {
    settings: DesktopSettings; changed: (patch: Partial<DesktopSettings>) => void; refresh: () => Promise<void>;
  } = $props();
  const controller = new AbortController();
  onDestroy(() => controller.abort());
  let busy = $state(false);
  let error = $state(false);
  let step = $state("");
  const status: Record<string, string> = { ok: t.completed, warning: t.warnings, failed: t.failed, running: t.running };
  const canDownload = $derived(settings.network.consent !== "pending" && settings.network.mode !== "off");

  async function install() {
    busy = true;
    error = false;
    step = "";
    try { await runSetup(settings, (label) => { step = label; }, controller.signal); }
    catch { if (!controller.signal.aborted) error = true; }
    finally {
      if (!controller.signal.aborted) await refresh();
      busy = false;
    }
  }
</script>

<div class="utility-page">
  <div class="heading"><div class="utility-actions"><img src={Logo} alt="" width="44" height="44">
    <div><h1>{t.setup}</h1><p>{t.setupSub}</p></div>
  </div></div>
  <div class="utility-sheet utility-pad">
    <ol class="setup-steps">
      <li><h2>{t.setupWorkspace}</h2><code>{settings.workspace}</code><p>{t.workspaceHelp}</p></li>
      <li><h2>{t.analysisTools}</h2><p>{t.toolsHelp}</p><a href="#install">{t.tools}</a></li>
      <li><h2>{t.setupStatus}</h2><p>{t.reference}</p>
        <strong role="status">{busy ? step || t.running : status[settings.setup] ?? t.notRun}</strong>
        {#if settings.setup !== "ok"}
          <p>{t.downloadSources} {settings.setupSizeGB ? t.downloadSize(settings.setupSizeGB) : ""}</p>
          {#if !canDownload}<p>{t.setupNeedsNetwork}</p>{/if}
          <button type="button" class="utility-button" disabled={!canDownload || busy || settings.setup === "running"} onclick={install}>{t.download}</button>
        {/if}
        {#if error}<p role="alert">{t.setupError}</p>{/if}
      </li>
    </ol>
  </div>
  <Network network={settings.network} changed={(network) => changed({ network })} />
  {#if !busy && settings.network.consent !== "pending"}<a class="primary classic" href="#library">{t.library}</a>{/if}
</div>
