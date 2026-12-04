<script lang="ts">
  import Logo from "../logo.svg";
  import { referenceText } from "../references/strings.ts";
  import { desktop, type DesktopSettings, type Inventory } from "./api.ts";
  import Network from "./Network.svelte";
  import WorkspaceMove from "./WorkspaceMove.svelte";
  import { settingsText as t } from "./strings.ts";
  let { settings, changed }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
  } = $props();
  let checking = $state(false);
  let inventory = $state<Inventory>();
  async function check() {
    checking = true;
    try { inventory = await desktop<Inventory>("next/tools", {}, undefined, settings.workspaceRevision); }
    catch { inventory = { status: "check_failed" }; }
    finally { checking = false; }
  }
  const mandatory = $derived(inventory?.status === "ok" ? inventory.tools.filter((tool) => tool.group === "mandatory" && tool.status !== "unavailable") : []);
  const unavailable = $derived(mandatory.filter((tool) => tool.status !== "installed"));
</script>

<div class="utility-page">
  <div class="heading"><div class="utility-actions"><img src={Logo} alt="" width="44" height="44">
    <div><h1>{t.setup}</h1><p>{t.setupSub}</p></div>
  </div></div>
  <div class="utility-sheet utility-pad">
    <ol class="setup-steps">
      <li><h2>{t.setupWorkspace}</h2>
        <WorkspaceMove workspace={settings.workspace} revision={settings.workspaceRevision} label={t.change} />
        <p>{t.workspaceHelp} {t.bundleHelp}</p>
      </li>
      <li><h2>{t.analysisTools}</h2><p>{t.toolsHelp}</p>
        {#if checking}
          <p role="status">{t.checking}</p>
        {:else if inventory?.status === "ok"}
          <p role="status"><strong>{t.toolsFound(mandatory.length - unavailable.length, mandatory.length)}</strong>
            {#if unavailable.length}{t.toolsUnavailable(unavailable.map((tool) => tool.name).join(", "))}{/if}</p>
        {:else if inventory}
          <p role="alert">{t.checkFailures[inventory.status]}</p>
        {/if}
        <div class="utility-actions">
          <button type="button" class="utility-button" disabled={checking} onclick={check}>{inventory ? t.check : t.checkTools}</button>
          <a href="#install">{t.tools}</a>
        </div>
      </li>
      <li><h2>{t.references}</h2><p>{t.reference}</p>
        <div class="utility-actions">
          <a href="#references">{t.reviewReferences}</a>
          <a href="#references/examples">{referenceText.examplesLink}</a>
        </div>
      </li>
    </ol>
  </div>
  <Network network={settings.network} changed={(network) => changed({ network })} />
  {#if settings.network.consent !== "pending"}<a class="primary classic" href="#library">{t.library}</a>{/if}
</div>
