<script lang="ts">
  import { File } from "@lucide/svelte";
  import { tick } from "svelte";
  import Logo from "../logo.svg";
  import { desktop, type DesktopSettings, type Inventory, type Network as NetworkChoice } from "./api.ts";
  import Network from "./Network.svelte";
  import WorkspaceMove from "./WorkspaceMove.svelte";
  import { settingsText as t } from "./strings.ts";
  let {
    settings,
    changed,
    canAdd,
    hasAlignment,
  }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
    canAdd: boolean;
    hasAlignment: boolean;
  } = $props();
  let checking = $state(false);
  let inventory = $state<Inventory>();
  let continueLink = $state<HTMLAnchorElement>();
  async function applyNetwork(network: NetworkChoice) {
    changed({ network });
    await tick();
    continueLink?.focus();
  }
  async function check() {
    checking = true;
    try {
      inventory = await desktop<Inventory>("next/tools", {}, undefined, settings.workspaceRevision);
    } catch {
      inventory = { status: "check_failed" };
    } finally {
      checking = false;
    }
  }
  const mandatory = $derived(
    inventory?.status === "ok"
      ? inventory.tools.filter((tool) => tool.group === "mandatory" && tool.status !== "unavailable")
      : []
  );
  const unavailable = $derived(mandatory.filter((tool) => tool.status !== "installed"));
</script>

<div class="utility-page setup-page">
  <div class="heading">
    <div class="setup-heading">
      <img src={Logo} alt="" width="44" height="44" />
      <div>
        <h1>{t.setup}</h1>
        <p>{t.setupSub}</p>
      </div>
    </div>
  </div>
  <ol class="sheet sheet-rows setup-steps" role="list">
    <li>
      <h2>{t.setupWorkspace}</h2>
      <WorkspaceMove
        workspace={settings.workspace}
        workspaceLabel={settings.workspaceLabel}
        freeBytes={settings.workspaceFreeBytes}
        revision={settings.workspaceRevision}
        label={t.change}
      />
      <p>{t.setupStorageHelp}</p>
    </li>
    <li>
      <h2>{t.analysisTools}</h2>
      <p>{t.toolsHelp}</p>
      <div class="setup-tool-check utility-spread">
        <div>
          {#if checking}
            <p role="status">{t.checking}</p>
          {:else if inventory?.status === "ok"}
            <p role="status">
              <strong>{t.toolsFound(mandatory.length - unavailable.length, mandatory.length)}</strong>
              {#if unavailable.length}<small>
                  {t.toolsUnavailable(unavailable.map((tool) => tool.name).join(", "))}
                </small>{/if}
            </p>
          {:else if inventory}
            <p role="alert">{t.checkFailures[inventory.status]}</p>
          {:else}
            <p>{t.toolsUnchecked}</p>
          {/if}
        </div>
        <div class="utility-actions">
          <a class="ui-button" data-size="small" data-kind="quiet" href="#install">{t.tools}</a>
          <button type="button" class="utility-button" disabled={checking} onclick={check}>
            {inventory ? t.check : t.checkTools}
          </button>
        </div>
      </div>
    </li>
    <li>
      <h2>{t.references}</h2>
      <p>{t.reference}</p>
      <p>{t.referenceHelp} <a href="#references">{t.reviewReferences}</a></p>
    </li>
  </ol>
  {#if settings.network.consent === "pending"}
    <Network network={settings.network} changed={applyNetwork} firstRun />
  {:else}
    <div class="setup-next utility-actions">
      <a
        bind:this={continueLink}
        class="ui-button"
        data-kind="primary"
        href={hasAlignment ? "#tools/file-info" : "#library"}
      >
        {#if hasAlignment}<File size={16} aria-hidden="true" />{t.continueAlignment}{:else}{t.library}{/if}
      </a>
      {#if canAdd}<a class="ui-button" data-kind="quiet" href="#add">{t.addFirst}</a>{/if}
      <a href="#settings">{t.networkSettings}</a>
    </div>
  {/if}
</div>
