<script lang="ts">
  import { onDestroy, onMount } from "svelte";
  import { desktop, type DesktopSettings } from "./api.ts";
  import {
    appendLog,
    setupNeedsAttention,
    claimOneShotAutoRunSetup,
    installAllowed,
    startupSetupAllowed,
    streamSetup,
    type SetupRun,
  } from "./setup-run.ts";
  import SetupLog from "./SetupLog.svelte";
  import { setupPersistenceError } from "./setup-labels.ts";
  import { settingsText as t } from "./strings.ts";

  let {
    settings,
    finished,
    autoRunSetup = false,
    consumeAutoRunSetup,
  }: {
    settings: DesktopSettings;
    finished: () => void;
    autoRunSetup?: boolean;
    consumeAutoRunSetup?: () => void;
  } = $props();
  let setup = $state<SetupRun>();
  let checking = $state(true);
  let active = $state<AbortController>();
  let step = $state("");
  let steps = $state<Record<string, string>>({});
  let status = $state("");
  let error = $state("");
  let log = $state("");
  const scope = new AbortController();

  async function load(refresh = false) {
    if (!refresh) {
      checking = true;
      error = "";
    }
    try {
      const refreshed = await desktop<SetupRun>("next/setup", {}, scope.signal, settings.workspaceRevision);
      if (refresh && setup) {
        setup = {
          ...setup,
          lastRunError: refreshed.lastRunError,
          cliRuntimeError: refreshed.cliRuntimeError,
          cliRuntimeErrorCode: refreshed.cliRuntimeErrorCode,
          cliRuntimeReady: refreshed.cliRuntimeReady,
        };
      } else {
        setup = refreshed;
        if (refreshed.lastRun === "failed" && refreshed.lastRunError) {
          error = refreshed.lastRunError;
        }
      }
      if (!refresh && claimOneShotAutoRunSetup(autoRunSetup, setup, settings.network, consumeAutoRunSetup)) {
        void run(true);
      }
    } catch {
      if (!refresh && !scope.signal.aborted) error = t.setupPlanError;
    } finally {
      checking = false;
    }
  }

  async function run(automatic = false) {
    if (active || !setup?.steps.length) return;
    if (automatic ? !startupSetupAllowed(settings.network) : !installAllowed(settings.network)) return;
    const controller = (active = new AbortController());
    const { revision } = setup;
    step = status = error = log = "";
    steps = {};
    try {
      const outcome = await streamSetup(
        "setup/stream",
        { setupRevision: revision, automatic, allowLargeDownload: !automatic, persistResult: true },
        controller.signal,
        settings.workspaceRevision,
        (event) => {
          if (event.type === "output") log = appendLog(log, event.text);
          if (event.type === "step-start") {
            step = event.step.id;
            log = appendLog(log, `\n${event.step.label || t.setupStepFallback}\n`);
          }
          if (event.type === "step-complete") {
            steps[event.result.id] = event.result.status;
            if (step === event.result.id) step = "";
          }
        }
      );
      if (outcome.status === "failed") error = outcome.error || t.setupFailed;
      else {
        status = outcome.status === "warning" ? t.setupWarning : t.setupDone;
        error = setupPersistenceError(outcome.persistenceError);
      }
      setup = {
        ...setup,
        lastRun: outcome.status,
        lastRunError: outcome.status === "failed" ? outcome.error : undefined,
      };
      if (outcome.status !== "failed") {
        finished();
      }
    } catch (cause) {
      if (controller.signal.aborted) status = t.setupCancelled;
      else error = cause instanceof Error ? cause.message : t.setupFailed;
    } finally {
      await load(true);
      active = undefined;
      step = "";
    }
  }

  export function retryPlan() {
    if (!checking && !setup && error) void load();
  }

  onMount(() => void load());
  onDestroy(() => {
    scope.abort();
    active?.abort();
  });
</script>

<details
  class="setup-runtime"
  open={!!active ||
    !!error ||
    setupNeedsAttention(setup) ||
    (setup?.lastRun !== "ok" && !setup?.cliRuntimeReady && installAllowed(settings.network)) ||
    undefined}
>
  <summary>{t.coreRuntime}</summary>
  {#if checking}<p role="status">{t.loading}</p>
  {:else if setup?.steps.length}
    <p>{t.setupDownload}</p>
    {#if setup.steps.some(({ id }) => id === "xcode-command-line-tools")}<p>{t.setupAppleDownload}</p>{/if}
    {#if !installAllowed(settings.network)}
      <p>{t.installOffline}</p>
      <a class="ui-button" data-size="small" href="/next/settings/network">{t.networkSettings}</a>
    {/if}
    <details open={!!active || !!error || undefined}>
      <summary>{t.setupSteps}</summary>
      <ul>
        {#each setup.steps as item (item.id)}
          {@const stepStatus = steps[item.id]}
          <li>
            {item.label || t.setupStepFallback}
            {#if step === item.id}<strong> · {t.installRunning}</strong>
            {:else if stepStatus}<span> · {t.setupStepStatus(stepStatus)}</span>{/if}
          </li>
        {/each}
      </ul>
    </details>
    <div class="utility-actions">
      {#if active}
        <button class="utility-button" type="button" onclick={() => active?.abort()}>{t.cancelSetup}</button>
      {:else}
        <button
          class="utility-button"
          type="button"
          disabled={!installAllowed(settings.network)}
          onclick={() => void run(false)}
        >
          {setup.lastRun || Object.keys(steps).length ? t.rerunSetup : t.runSetup}
        </button>
      {/if}
    </div>
  {/if}
  {#if error}<p role="alert">{error}</p>{/if}
  {#if !active && !error && setup?.lastRun !== "failed" && setup?.cliRuntimeErrorCode === "setup_required"}<p
      role="alert"
    >
      {t.setupRepair}
    </p>{/if}
  <SetupLog {log} />
</details>
{#if status}<p role="status">{status}</p>{/if}

<style>
  .setup-runtime {
    margin-block: 8px;
  }
  .setup-runtime > summary {
    font-weight: 600;
    cursor: pointer;
  }
  .setup-runtime details {
    margin-block: 8px;
  }
</style>
