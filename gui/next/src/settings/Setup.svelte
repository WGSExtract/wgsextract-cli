<script lang="ts">
  import { ArrowRightLeft, LibraryBig } from "@lucide/svelte";
  import { tick, untrack } from "svelte";
  import { message } from "../locale.ts";
  import Logo from "../logo.svg";
  import { desktopToken, saveUIPreference, type DesktopSettings, type Network as NetworkChoice } from "./api.ts";
  import { localWorkBusy } from "./local-work.ts";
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
    recovered,
    autoRunSetup = false,
    consumeAutoRunSetup,
  }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
    canAdd: boolean;
    recovered: (core: boolean) => void;
    autoRunSetup?: boolean;
    consumeAutoRunSetup?: () => void;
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
  const canSwitchUI = Boolean(desktopToken());
  let switching = $state(false);
  let switchError = $state(false);
  async function switchToClassic() {
    if ($localWorkBusy) return;
    switching = true;
    switchError = false;
    try {
      await saveUIPreference("classic");
    } catch {
      switching = false;
      switchError = true;
      return;
    }
    location.replace("/classic/");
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
        <CoreSetup bind:this={coreSetup} {settings} finished={refreshAfterSetup} {autoRunSetup} {consumeAutoRunSetup} />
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
      <div class="setup-step-actions">
        <a class="ui-button" data-size="small" href="/next/references/genomes">{t.reviewReferences}</a>
      </div>
    </li>
  </ol>
  {#if settings.network.consent !== "pending"}
    <div class="setup-next utility-actions">
      <a bind:this={continueLink} class="ui-button" data-kind="primary" href="/next/">
        <LibraryBig size={16} aria-hidden="true" />{t.library}
      </a>
      {#if canAdd}<a class="ui-button" data-kind="quiet" href="/next/add">{t.addFirst}</a>{/if}
      <a class="ui-button" data-kind="quiet" href="/next/settings#network">{t.networkSettings}</a>
      {#if canSwitchUI && !settings.remote}
        <button
          type="button"
          class="ui-button"
          data-kind="quiet"
          title={message("app.next.switchHelp")}
          disabled={switching || $localWorkBusy}
          onclick={switchToClassic}
        >
          <ArrowRightLeft size={16} aria-hidden="true" />{message("next.shell.switchClassic")}
        </button>
      {/if}
    </div>
    {#if switchError}
      <p role="alert">{message("app.next.switchSaveError")}</p>
    {/if}
  {:else if canSwitchUI && !settings.remote}
    <div class="setup-next utility-actions">
      <button
        type="button"
        class="ui-button"
        data-kind="quiet"
        title={message("app.next.switchHelp")}
        disabled={switching || $localWorkBusy}
        onclick={switchToClassic}
      >
        <ArrowRightLeft size={16} aria-hidden="true" />{message("next.shell.switchClassic")}
      </button>
      {#if switchError}
        <p role="alert">{message("app.next.switchSaveError")}</p>
      {/if}
    </div>
  {/if}
</div>
