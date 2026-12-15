<script lang="ts">
  import { toolTaskHref } from "../tasks/routes.ts";
  import { File } from "@lucide/svelte";
  import { tick, untrack } from "svelte";
  import Logo from "../logo.svg";
  import type { DesktopSettings, Network as NetworkChoice } from "./api.ts";
  import Network from "./Network.svelte";
  import UseTypeControl from "./UseTypeControl.svelte";
  import WorkspaceMove from "./WorkspaceMove.svelte";
  import CoreSetup from "./CoreSetup.svelte";
  import ToolCheck from "./ToolCheck.svelte";
  import { settingsText as t } from "./strings.ts";
  let {
    settings,
    changed,
    canAdd,
    hasAlignment,
    recovered,
  }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
    canAdd: boolean;
    hasAlignment: boolean;
    recovered: (core: boolean) => void;
  } = $props();
  let coreSetup = $state<{ retryPlan: () => void }>();
  let toolCheck: { check: () => Promise<void> } | undefined;
  let continueLink = $state<HTMLAnchorElement>();
  const startedFirstRun = untrack(() => settings.network.consent === "pending");
  const showUseType = $derived(startedFirstRun || settings.network.consent === "pending");
  async function applyNetwork(network: NetworkChoice) {
    changed({ network });
    await tick();
    continueLink?.focus();
  }
  function refreshAfterSetup() {
    recovered(true);
    void toolCheck?.check();
  }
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
  {#if settings.network.consent === "pending"}
    <Network network={settings.network} changed={applyNetwork} firstRun />
  {/if}
  {#if showUseType}
    <UseTypeControl {settings} {changed} firstRun />
  {/if}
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
      {#if settings.setupRevision !== undefined}
        <CoreSetup bind:this={coreSetup} {settings} finished={refreshAfterSetup} />
      {/if}
      <ToolCheck
        bind:this={toolCheck}
        auto={settings.setupRevision !== undefined && settings.network.consent !== "pending"}
        revision={settings.workspaceRevision}
        class="setup-program-summary"
        retryPlan={() => coreSetup?.retryPlan()}
      >
        <a class="ui-button" data-size="small" href="/next/programs">{t.manageOptionalTools}</a>
      </ToolCheck>
    </li>
    <li>
      <h2>{t.references}</h2>
      <p>{t.reference}</p>
      <p>{t.referenceHelp}</p>
      <a class="ui-button" data-size="small" href="/next/references/genomes">{t.reviewReferences}</a>
    </li>
  </ol>
  {#if settings.network.consent !== "pending"}
    <div class="setup-next utility-actions">
      <a
        bind:this={continueLink}
        class="ui-button"
        data-kind="primary"
        href={hasAlignment ? toolTaskHref("file-info") : "/next/"}
      >
        {#if hasAlignment}<File size={16} aria-hidden="true" />{t.continueAlignment}{:else}{t.library}{/if}
      </a>
      {#if canAdd}<a class="ui-button" data-kind="quiet" href="/next/add">{t.addFirst}</a>{/if}
      <a class="ui-button" data-kind="quiet" href="/next/settings">{t.networkSettings}</a>
    </div>
  {/if}
</div>
