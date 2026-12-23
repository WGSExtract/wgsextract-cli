<script lang="ts">
  import { desktop, type DesktopSettings } from "./api.ts";
  import { installAllowed, type SetupRun } from "./setup-run.ts";
  import { localWorkBusy } from "./local-work.ts";
  import { pollWhileVisible } from "../poll-visible.ts";
  import { message } from "../locale.ts";

  let { settings, onSetup }: { settings: DesktopSettings; onSetup: boolean } = $props();
  let setup = $state<SetupRun>();
  const workspaceRevision = $derived(settings.workspaceRevision);
  const consent = $derived(settings.network.consent);
  $effect(() => {
    const revision = workspaceRevision;
    if (consent === "pending") return;
    setup = undefined;
    return pollWhileVisible(
      async (signal) => {
        try {
          const refreshed = await desktop<SetupRun>("next/setup", { metadataOnly: true }, signal, revision);
          if (!signal.aborted) setup = refreshed;
        } catch {
          // Keep the last known status; idle installations retry on focus.
        }
        return setup?.cliRuntimeManaged && (setup.running || (setup.cliRuntimeReady === false && setup.steps.length))
          ? undefined
          : "pause";
      },
      5000,
      { refreshOnFocus: () => true }
    );
  });
  const needed = $derived(setup?.cliRuntimeManaged === true && setup.cliRuntimeReady === false && !!setup.steps.length);
</script>

{#if needed && !onSetup && !setup?.running && !$localWorkBusy}
  <aside class="notice setup-notice">
    <div role="status">
      <strong>
        {message(
          setup?.cliRuntimeErrorCode === "setup_required" ? "app.nextSetup.failed" : "app.nextSetup.updateNeeded"
        )}
      </strong>
      {#if !installAllowed(settings.network)}<p>{message("app.nextSetup.updateOffline")}</p>{/if}
    </div>
    <a class="ui-button" data-size="small" href="/next/setup">{message("next.settings.setupLink")}</a>
  </aside>
{/if}

<style>
  .setup-notice {
    margin: 16px 24px 0;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 12px;
  }
  .setup-notice > div {
    flex: 1 1 24rem;
  }
  p {
    margin: 8px 0 0;
  }
</style>
