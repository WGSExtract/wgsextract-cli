<script lang="ts">
  import { resolveWorkspaceDisplayPath } from "../../../app/shared/workspace-paths.ts";
  import { desktop, pickFolder, type DesktopSettings } from "./api.ts";
  import { settingsText as t } from "./strings.ts";
  let {
    settings,
    changed,
    disabled,
  }: {
    settings: DesktopSettings;
    changed: (patch: Partial<DesktopSettings>) => void;
    disabled: boolean;
  } = $props();
  let pending = $state<{ action: "add" | "remove"; folder: string }>();
  let busy = $state(false);
  let error = $state("");

  async function pick() {
    busy = true;
    error = "";
    try {
      const folder = await pickFolder(t.addRoot, settings.workspace);
      if (folder) pending = { action: "add", folder };
    } catch {
      error = t.pickError;
    } finally {
      busy = false;
    }
  }

  async function save() {
    if (!pending || busy || disabled) return;
    busy = true;
    error = "";
    try {
      changed(
        await desktop<Pick<DesktopSettings, "allowedRoots" | "allowedRootLabels" | "rootsRestartRequired">>(
          "next/settings/allowed-roots",
          {
            ...pending,
            path: settings.path,
            target: settings.target,
            expected: settings.allowedRoots,
          },
          undefined,
          settings.workspaceRevision
        )
      );
      pending = undefined;
    } catch (cause) {
      const code = cause instanceof Error ? cause.message : "";
      error =
        code === "invalidAllowedRoot" ? t.invalidRoot : code === "allowedRootsChanged" ? t.rootsChanged : t.rootError;
    } finally {
      busy = false;
    }
  }
</script>

<div class="utility-field allowed-roots">
  <span>{t.roots}<small>{t.rootsHelp}</small></span>
  <div>
    {#if settings.allowedRoots?.length}
      <ul class="roots-list">
        {#each settings.allowedRoots as folder, index (`${index}:${folder}`)}
          {@const label = resolveWorkspaceDisplayPath(settings.allowedRootLabels?.[index] ?? folder, {
            users: settings.workspace,
            bundle: settings.bundleWorkspace,
          })}
          <li class="utility-spread">
            <code>{label}</code>
            {#if !settings.remote}<button
                type="button"
                class="utility-button"
                disabled={busy || disabled || !!pending}
                aria-label={t.removeRootLabel(label)}
                onclick={() => {
                  error = "";
                  pending = { action: "remove", folder };
                }}
              >
                {t.removeRoot}
              </button>{/if}
          </li>
        {/each}
      </ul>
    {:else}
      <p class="roots-empty">{t.noRoots}</p>
    {/if}
    {#if !settings.remote}<button
        class="utility-button"
        type="button"
        disabled={busy || disabled || !!pending}
        onclick={pick}
      >
        {t.addRoot}
      </button>{/if}
    {#if pending}
      <div class="workspace-confirm" role="group" aria-labelledby="root-confirm-title">
        <strong id="root-confirm-title">{pending.action === "add" ? t.allowRoot : t.removeRootConfirm}</strong>
        <code class="workspace-destination">{pending.folder}</code>
        <p>{pending.action === "add" ? t.allowRootHelp : t.removeRootHelp}</p>
        <div class="utility-actions">
          <button type="button" class="primary" disabled={busy || disabled} onclick={save}>
            {pending.action === "add" ? t.allowRootAction : t.removeRoot}
          </button>
          <button
            type="button"
            class="utility-button"
            disabled={busy}
            onclick={() => {
              pending = undefined;
              error = "";
            }}
          >
            {t.cancel}
          </button>
        </div>
      </div>
    {/if}
    {#if settings.rootsRestartRequired}<p role="status">{t.restartRoots}</p>{/if}
    {#if error}<p role="alert">{error}</p>{/if}
  </div>
</div>
